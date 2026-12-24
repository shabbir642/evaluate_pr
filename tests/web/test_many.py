"""Many at the same time, with real threads: PRs, people, clicks. Nothing twice, nothing forgotten."""
import collections
import threading
import time

import pytest
from conftest import repo

from web import automatic, db, github, people, prs, slack


@pytest.fixture
def busy(gh, monkeypatch):
    """The channel, the workers as they are when the site runs, and a GitHub that takes a moment for everything."""
    for name, value in (("SLACK_BOT_TOKEN", "xoxb-test"), ("SLACK_CHANNEL", "C1"), ("SLACK_CHANNEL_NAME", "#approvals")):
        monkeypatch.setenv(name, value)
    b = Busy(gh)
    monkeypatch.setattr(github, "request", b.request)
    monkeypatch.setattr(slack, "_history", lambda oldest, cursor: {"messages": [m for m in reversed(b.messages) if float(m["ts"]) >= oldest]})
    monkeypatch.setattr(slack, "_call", b.write)
    monkeypatch.setattr(slack, "EVERY", 0.05)
    monkeypatch.setattr(slack, "_WHOLE", 0.2)
    monkeypatch.setattr(automatic, "_MOVING", 0.1)
    monkeypatch.setattr(automatic, "_look", b.look(automatic._look))
    yield b
    b.stop()


class Busy:
    def __init__(self, gh):
        self.gh, self.messages, self.replies, self.lock = gh, [], {}, threading.Lock()
        self.now, self.most = collections.Counter(), collections.Counter()       # what is going on right now, and the most there was
        self.over, self.wrong, self.thread = threading.Event(), [], None

    def during(self, what, limit=None):
        """with: something of this kind is going on."""
        busy = self

        class During:
            def __enter__(self):
                with busy.lock:
                    busy.now[what] += 1
                    busy.most[what] = max(busy.most[what], busy.now[what])
                    if limit and busy.now[what] > limit:
                        busy.wrong.append(what)

            def __exit__(self, *_):
                with busy.lock:
                    busy.now[what] -= 1
        return During()

    def request(self, url, token=None, method="GET", data=None, accept=None):
        time.sleep(0.01)
        if url.endswith("/merge"):
            with self.during(f"merging in {url.split('/')[3]}", 1):
                time.sleep(0.01)
                return self.gh.request(url, token, method, data, accept)
        return self.gh.request(url, token, method, data, accept)

    def look(self, real):
        def look(key, post):
            with self.during(f"looking at {key}", 1), self.during("looking"):
                return real(key, post)
        return look

    def write(self, method, write):
        with self.during("writing in Slack", 1):
            time.sleep(0.002)
            with self.lock:
                i = write.get("ts") or f"r{len(self.replies) + 1}"
                self.replies[i] = (write.get("thread_ts") or self.replies[i][0], write["text"])
            return {"ts": i}

    def post(self, *links):
        text = " ".join(f"https://github.com/acme/{link.replace('/', '/pull/')}" for link in links)
        with self.lock:
            self.messages.append({"type": "message", "user": "U1", "text": text, "ts": f"{time.time() + len(self.messages) / 1000:.6f}"})

    def start(self):
        def loop():
            while not self.over.is_set():
                automatic._wake.clear()
                try:
                    wait = automatic.look_around()
                except Exception as e:
                    self.wrong.append(repr(e))
                    wait = 0.1
                automatic._wake.wait(min(wait, 0.05))
        self.thread = threading.Thread(target=loop)
        self.thread.start()

    def until(self, what, seconds=20):
        end = time.time() + seconds
        while not what():
            assert time.time() < end, f"it takes too long; {self.wrong}"
            time.sleep(0.02)

    def stop(self):
        self.over.set()
        if self.thread:
            self.thread.join(10)
        end = time.time() + 10
        while automatic._busy and time.time() < end:
            time.sleep(0.01)
        automatic._replies.submit(lambda: None).result(10)


def team(member, *logins, merge=True, repos=("api", "web", "app")):
    out = {}
    for i, login in enumerate(logins, 1):
        out[login] = member(i, login, *(repo(name) for name in repos))
        assert out[login].send("POST", "/api/automatic", {"on": True, "merge": merge}).status_code == 200
    db.run("UPDATE {s}.people SET approve_since = now() - interval '1 hour', merge_since = merge_since - interval '1 hour'")
    for i in range(1, len(logins) + 1):
        people.forget(i)
    automatic.changed()
    return out


@pytest.fixture(autouse=True)
def no_pause_between_replies(monkeypatch):
    class Clock:
        time = staticmethod(time.time)
        sleep = staticmethod(lambda _: None)
    monkeypatch.setattr(slack, "time", Clock)


def test_60_links_at_once(gh, member, busy):
    team(member, "ana", "ben", "cy", "dee")
    many = [gh.pr(("api", "web", "app")[n % 3], n, needed=1 + n % 2) for n in range(1, 61)]
    for p in many:
        busy.post(f"{p.repo}/{p.number}")
    busy.start()
    busy.until(lambda: all(p.state == "MERGED" for p in many))
    busy.until(lambda: not automatic.state()["waiting"] and not automatic.state()["busy"])
    busy.stop()
    assert busy.wrong == [] and 1 < busy.most["looking"] <= 8
    wrote = collections.Counter((what, number) for _, what, _, number, _ in gh.writes)
    assert all(wrote["reviews", p.number] == p.needed and wrote["merge", p.number] == 1 for p in many)         # and none too many
    assert all(len({who for who, what, _, number, _ in gh.writes if what == "reviews" and number == p.number}) == p.needed for p in many)
    assert db.row("SELECT count(*), count(*) FILTER (WHERE done) FROM {s}.actions") == (len(gh.writes),) * 2
    each = collections.Counter(who for who, what, *_ in gh.writes if what == "reviews")
    assert len(each) == 4 and max(each.values()) - min(each.values()) <= 12           # they take turns
    said = collections.defaultdict(list)
    for thread, text in busy.replies.values():
        said[thread].append(text)
    assert len(said) == 60 and all(len(texts) == 1 and "Merged in the name of" in texts[0] for texts in said.values())


def test_clicks_and_the_automatic_approval_at_the_same_time(gh, member, busy):
    """Everybody clicks on everything while it is approved without a click, too."""
    team_ = team(member, "ana", "ben", "cy", merge=False)
    many = [gh.pr("api", n, needed=2) for n in range(1, 13)]
    busy.post(*(f"api/{p.number}" for p in many))
    codes = collections.Counter()

    def click(b):
        for p in many:
            r = b.send("POST", f"/api/prs/api/{p.number}/approve", {"head": "v1", "seen": []})
            codes[r.status_code] += 1
    busy.start()
    clicking = [threading.Thread(target=click, args=(b,)) for b in team_.values()]
    for t in clicking:
        t.start()
    for t in clicking:
        t.join(20)
    busy.until(lambda: not automatic.state()["waiting"] and not automatic.state()["busy"])
    busy.stop()
    approvals = collections.Counter((who, number) for who, _, _, number, _ in gh.writes)
    assert busy.wrong == [] and set(approvals.values()) == {1} and set(codes) <= {200, 409, 422}
    assert all(len(p.approvals) >= 2 for p in many)
    assert db.row("SELECT count(*), count(*) FILTER (WHERE done) FROM {s}.actions") == (len(gh.writes),) * 2


def test_people_come_and_go_and_checks_end_meanwhile(gh, member, busy):
    browsers = team(member, "ana", "ben", "cy")
    many = [gh.pr("api", n, checks=[("build", "running", True)]) for n in range(1, 25)]
    for p in many:
        busy.post(f"api/{p.number}")
    busy.start()
    stop = threading.Event()

    def flip(b):
        while not stop.is_set():
            b.send("POST", "/api/automatic", {"on": False, "merge": False})
            b.send("POST", "/api/automatic", {"on": True, "merge": True})
            db.run("UPDATE {s}.people SET approve_since = now() - interval '1 hour', merge_since = now() - interval '1 hour' WHERE approve_since IS NOT NULL")
    flipping = threading.Thread(target=flip, args=(browsers["cy"],))
    flipping.start()
    for p in many:
        p.ended, p.checks = 60, [("build", "passed", True)]
        time.sleep(0.01)
    busy.until(lambda: all(p.state == "MERGED" for p in many))
    stop.set()
    flipping.join(10)
    busy.stop()
    wrote = collections.Counter((what, number) for _, what, _, number, _ in gh.writes)
    assert busy.wrong == [] and set(wrote.values()) == {1} and len(wrote) == 48


def test_github_wants_one_of_them_to_slow_down(gh, member, busy):
    """The others go on, and what was refused is done later, by whoever can."""
    team(member, "ana", "ben")
    many = [gh.pr("api", n) for n in range(1, 11)]
    gh.broken["slow down"] = [0.3] * 3
    busy.post(*(f"api/{p.number}" for p in many))
    busy.start()
    busy.until(lambda: all(p.state == "MERGED" for p in many))
    busy.stop()
    wrote = collections.Counter((what, number) for _, what, _, number, _ in gh.writes)
    assert busy.wrong == [] and set(wrote.values()) == {1}
    assert db.row("SELECT count(*), count(*) FILTER (WHERE done) FROM {s}.actions") == (20, 20)


def test_merges_in_one_repo_wait_for_each_other_and_are_read_again_when_it_takes_long(gh, member, busy, monkeypatch):
    monkeypatch.setattr(automatic, "_OLD", 0.3)
    team(member, "ana")
    many = [gh.pr("api", n, approvals=[("zoe", "v1")]) for n in range(1, 6)]
    gh.before_write = lambda p: time.sleep(0.2)
    for p in many:
        busy.post(f"api/{p.number}")
    busy.start()
    busy.until(lambda: all(p.state == "MERGED" for p in many))
    busy.stop()
    assert busy.wrong == [] and busy.most["merging in api"] == 1 and gh.asked("OnePR") > 5 and len(gh.writes) == 5


def test_the_same_list_for_many_at_once(gh, member):
    """What GitHub takes long for is the same for everyone who can see a PR, and asked once for all of them."""
    for n in range(1, 13):
        gh.pr("api", n, hours=5)
    gh.pr("secret", 99, hours=5)
    first = member(1, "ana", repo("api"), repo("secret"))
    assert len(first.get("/api/prs").json["prs"]) == 13
    asked, others = gh.asked("SlowParts"), [member(i, f"p{i}", repo("api")) for i in range(2, 12)]
    seen = []
    threads = [threading.Thread(target=lambda b=b: seen.append(b.get("/api/prs").json["prs"])) for b in others]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert gh.asked("SlowParts") == asked and [len(rows) for rows in seen] == [12] * 10
    assert all(row["repo"] == "api" for rows in seen for row in rows)


def lists(browsers):
    """The list of each of them, asked for at the same time."""
    seen, start = [], threading.Barrier(len(browsers))

    def go(b):
        start.wait(5)
        seen.append(b.get("/api/prs").json["prs"])
    threads = [threading.Thread(target=go, args=(b,)) for b in browsers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    return seen


def slowly(gh, monkeypatch, seconds, fails=()):
    """Slow parts take this long, and fail for these tokens."""
    asked = []

    def request(url, token=None, method="GET", data=None, accept=None):
        if data and "query SlowParts" in data.get("query", ""):
            time.sleep(seconds)
            asked.append((token, sorted(data["variables"]["ids"])))
            if token in fails:
                raise github.ApiError(403, "Not for you")
        return gh.request(url, token, method, data, accept)
    monkeypatch.setattr(github, "request", request)
    return asked


def test_nobody_asks_for_what_is_being_asked_for_already(gh, member, monkeypatch):
    """The first visit of many people at the same time, with nothing in memory."""
    for n in range(1, 13):
        gh.pr("api", n, hours=5)
    asked = slowly(gh, monkeypatch, 0.4)
    seen = lists([member(i, f"p{i}", repo("api")) for i in range(1, 9)])
    assert [len(rows) for rows in seen] == [12] * 8
    ids = [i for _, group in asked for i in group]
    assert sorted(ids) == sorted(f"api/{n}" for n in range(1, 13)) and not prs._slow_asked


def test_when_it_doesnt_work_for_the_one_who_asks_the_others_do_it_themselves(gh, member, monkeypatch):
    for n in range(1, 4):
        gh.pr("api", n, hours=5)
    first, second = member(1, "ana", repo("api")), member(2, "ben", repo("api"))
    asked = slowly(gh, monkeypatch, 0.3, fails=["ghp_ana"])
    codes, later = [], threading.Timer(0.1, lambda: codes.append(second.get("/api/prs")))
    later.start()
    assert first.get("/api/prs").status_code == 422
    later.join(10)
    assert len(codes[0].json["prs"]) == 3 and {token for token, _ in asked} == {"ghp_ana", "ghp_ben"} and not prs._slow_asked


def test_a_pr_that_changed_meanwhile_is_asked_for_again(gh, member, monkeypatch):
    p = gh.pr("api", hours=5, checks=[("build", "running", True)])
    first, second = member(1, "ana", repo("api")), member(2, "ben", repo("api"))
    asked, out = slowly(gh, monkeypatch, 0.3), []

    def then():
        p.push("v2")
        out.append(second.get("/api/prs").json["prs"])
    later = threading.Timer(0.1, then)
    later.start()
    first.get("/api/prs")
    later.join(10)
    assert len(asked) == 2 and len(out[0]) == 1


def test_one_pr_doesnt_wait_for_lists(gh, member, monkeypatch):
    b = member(1, "ana", repo("api"))
    gh.pr("api")
    stop = threading.Event()
    waiting = [prs._queries.submit(stop.wait, 10) for _ in range(150)]
    began = time.time()
    assert b.get("/api/prs/api/1").status_code == 200
    assert b.send("POST", "/api/prs/api/1/approve", {"head": "v1", "seen": []}).status_code == 200 and time.time() - began < 3
    stop.set()
    for w in waiting:
        w.result(10)


def test_one_list_is_fetched_once_however_many_tabs_want_it(gh, member, monkeypatch):
    gh.pr("api", hours=5)
    b = member(1, "ana", repo("api"))
    prs.forget(1)
    real, fetched = prs._fetch, []

    def slow(*args):
        fetched.append(1)
        time.sleep(0.1)
        real(*args)
    monkeypatch.setattr(prs, "_fetch", slow)
    threads = [threading.Thread(target=b.get, args=("/api/prs",)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(fetched) == 1
