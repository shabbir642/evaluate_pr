"""Requests to GitHub and Slack against a real little server, and what is kept in memory."""
import collections
import gzip
import http.server
import json
import threading
import time

import pytest

from web import github, net
from web.kept import Kept


@pytest.fixture
def server(monkeypatch):
    """answers: what it says, one after another: (status, headers, body), or None to hang up. It notes who asked for what."""
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _any(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.client_address[1], dict(self.headers), body))
            answer = answers.popleft() if answers else (200, {}, b'{"ok": true}')
            if answer is None:
                self.close_connection = True
                return
            status, headers, body = answer
            self.send_response(status)
            for name, value in {"Content-Length": str(len(body)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = do_PUT = _any

        def log_message(self, *_):
            pass
    seen, answers = [], collections.deque()
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True).start()
    s.seen, s.answers, s.url = seen, answers, f"http://127.0.0.1:{s.server_port}"
    monkeypatch.setenv("GITHUB_API_URL", s.url)
    yield s
    s.shutdown()
    s.server_close()


def test_the_connection_stays_open(server):
    for _ in range(3):
        assert net.ask("GET", server.url + "/a", {}) == ({"ok": True}, {**_headers(server), "content-length": "12"})
    assert len({port for _, _, port, *_ in server.seen}) == 1


def _headers(server):
    _, got = net.ask("GET", server.url, {})
    return got


def test_what_is_sent(server):
    server.answers.append((200, {"Content-Encoding": "gzip"}, gzip.compress(b'{"a": "\xc3\xa9"}')))
    got, headers = net.ask("POST", server.url + "/b?c=d", {"X-Mine": "1"}, {"text": "é"})
    [(method, path, _, sent, body)] = server.seen
    assert (method, path, json.loads(body)) == ("POST", "/b?c=d", {"text": "é"}) and got == {"a": "é"}
    assert sent["Content-Type"] == "application/json" and sent["X-Mine"] == "1" and headers["content-encoding"] == "gzip"


def test_a_connection_that_broke_is_replaced_but_nothing_is_written_twice(server):
    server.answers.extend([None, (200, {}, b"[1]")])
    assert net.ask("GET", server.url, {})[0] == [1] and len(server.seen) == 2
    server.answers.extend([None, None])
    with pytest.raises(net.ApiError) as e:
        net.ask("GET", server.url, {})
    assert e.value.status == 0 and len(server.seen) == 4
    server.answers.append(None)
    with pytest.raises(net.ApiError) as e:
        net.ask("POST", server.url, {}, {}, again=False)
    assert e.value.status == 0 and len(server.seen) == 5


def test_nobody_there():
    with pytest.raises(net.ApiError) as e:
        net.ask("GET", "http://127.0.0.1:1/", {})
    assert e.value.status == 0


@pytest.mark.parametrize("answer, status, message", [
    ((404, {}, b'{"message": "Not Found"}'), 404, "Not Found"), ((500, {}, b"<html>"), 500, "Internal Server Error"),
    ((200, {}, b"<html>"), 502, "That wasn't JSON"), ((422, {}, b'["x"]'), 422, "Unprocessable")])
def test_when_it_says_no(server, answer, status, message):
    server.answers.append(answer)
    with pytest.raises(net.ApiError) as e:
        net.ask("GET", server.url, {})
    assert e.value.status == status and message in e.value.message and not isinstance(e.value, net.SlowDown)


@pytest.mark.parametrize("status, headers, body, seconds", [
    (403, {"Retry-After": "7"}, b"{}", 7), (429, {}, b"{}", 60), (403, {}, b'{"message": "You have exceeded a secondary rate limit"}', 60),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "{in 30}"}, b'{"message": "API rate limit exceeded for user"}', 30),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "5"}, b'{"message": "API rate limit exceeded for user"}', 1)])
def test_when_it_wants_us_to_slow_down(server, status, headers, body, seconds):
    server.answers.append((status, {k: v.replace("{in 30}", str(int(time.time()) + 30)) for k, v in headers.items()}, body))
    with pytest.raises(net.SlowDown) as e:
        net.ask("GET", server.url, {})
    assert e.value.status == status and seconds - 2 < e.value.seconds <= seconds


# --- one token --------------------------------------------------------------------------

def test_a_token_that_has_asked_too_much_rests_and_the_others_dont(server):
    server.answers.append((403, {"Retry-After": "50"}, b"{}"))
    for _ in range(3):
        with pytest.raises(github.SlowDown) as e:
            github.request("/user", "ghp_a")
        assert 49 < e.value.seconds <= 50
    assert len(server.seen) == 1                    # GitHub isn't even asked while it rests
    assert github.request("/user", "ghp_b")[0] == {"ok": True} and len(server.seen) == 2
    github._resting["ghp_a"] = time.monotonic() - 1
    assert github.request("/user", "ghp_a")[0] == {"ok": True}


def test_when_the_points_for_this_hour_are_used_up(server):
    """GraphQL says so with a 200."""
    server.answers.append((200, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 90)},
                           b'{"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}'))
    with pytest.raises(github.SlowDown) as e:
        github.graphql("ghp_a", "query { viewer { login } }")
    assert 88 < e.value.seconds <= 90
    with pytest.raises(github.SlowDown):
        github.request("/user", "ghp_a")
    assert len(server.seen) == 1


def test_only_reading_is_tried_again(server):
    server.answers.extend([None, (200, {}, b'{"data": {"a": 1}}')])
    assert github.graphql("ghp_a", "query { a }") == {"a": 1}
    for write in (github.approve, github.merge):
        server.seen.clear()
        server.answers.append(None)
        with pytest.raises(github.ApiError):
            write("ghp_a", "api", 1, "v1")
        assert len(server.seen) == 1


def test_one_person_approves_no_faster_than_github_allows(server, monkeypatch):
    monkeypatch.setattr(github, "_APART", 0.1)
    times = {"ghp_a": [], "ghp_b": []}

    def write(token):
        github.approve(token, "api", 1, "v1")
        times[token].append(time.monotonic())
    threads = [threading.Thread(target=write, args=(token,)) for token in times for _ in range(5)]
    began = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    for done in times.values():                     # each on their own, and not one after the other
        done.sort()
        assert len(done) == 5 and 0.38 < done[-1] - began < 0.9 and all(b - a > 0.05 for a, b in zip(done, done[1:]))


def test_github_allows_80_a_minute():
    import importlib
    import pathlib
    source = pathlib.Path(importlib.import_module("web.github").__file__).read_text()
    assert "\n_APART = 0.8 " in source               # the other tests set it to 0


# --- what is kept in memory --------------------------------------------------------------

def together(n, work):
    """Do it n times at the same time, and return what came out."""
    out, start = [], threading.Barrier(n)

    def go():
        start.wait(5)
        try:
            out.append(work())
        except Exception as e:
            out.append(type(e).__name__)
    threads = [threading.Thread(target=go) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return out


def test_one_asks_and_the_others_wait_for_it():
    asked = []

    def ask():
        time.sleep(0.05)
        asked.append(1)
        return len(asked)
    kept = Kept(60)
    assert together(20, lambda: kept.get("a", ask)) == [1] * 20 and asked == [1]
    assert kept.get("a", ask) == 1 and kept.peek("a") == 1 and kept.peek("b") is None
    assert kept.get("b", ask) == 2


def test_an_answer_that_went_wrong_isnt_kept():
    asked = []

    def ask():
        time.sleep(0.05)
        asked.append(1)
        raise ValueError
    kept = Kept(60)
    assert together(5, lambda: kept.get("a", ask)) == ["ValueError"] * 5 and len(asked) == 1
    assert kept.get("a", lambda: 5) == 5


def test_an_answer_gets_old():
    kept = Kept(0.05)
    assert [kept.get("a", lambda: 1), kept.get("a", lambda: 2)] == [1, 1]
    time.sleep(0.06)
    assert kept.peek("a") is None and kept.get("a", lambda: 3) == 3
    kept = Kept(lambda answer: 60 if answer == "good" else 0)
    assert [kept.get("a", lambda: "bad"), kept.get("a", lambda: "good"), kept.get("a", lambda: "bad")] == ["bad", "good", "good"]


@pytest.mark.parametrize("drop", [lambda kept: kept.drop("a"), lambda kept: kept.clear()])
def test_what_was_asked_before_a_change_isnt_used_after_it(drop):
    """Someone reads what was there, it changes, and only then the first one gets its answer."""
    kept, reading, changed, value, out = Kept(60), threading.Event(), threading.Event(), ["old"], []

    def slow():
        got = value[0]
        reading.set()
        changed.wait(5)
        return got
    first = threading.Thread(target=lambda: out.append(kept.get("a", slow)))
    first.start()
    assert reading.wait(5)
    value[0] = "new"
    drop(kept)
    assert kept.get("a", lambda: value[0]) == "new"           # doesn't wait for the first one either
    changed.set()
    first.join(5)
    assert out == ["old"] and kept.get("a", lambda: "newer") == "new"


def test_it_doesnt_grow_without_end():
    kept = Kept(60, most=10)
    for i in range(25):
        kept.get(i, lambda: i)
    assert len(kept._answers) <= 10 and kept.get(24, lambda: "asked again") == 24
