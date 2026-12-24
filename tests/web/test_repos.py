import datetime
import threading
import time

import pytest
from conftest import repo

from web import db, github, net, people, signin

TOKEN = "ghp_ana0"


@pytest.fixture
def ana(gh, signed_in):
    b = signed_in(1, "ana")
    gh.token(TOKEN, 1, "ana", [repo("api"), repo("Web", "ADMIN"), repo("infra", "READ"),
                               repo("old", "WRITE", archived=True), repo("docs", "TRIAGE"), repo("core", "MAINTAIN")])
    assert b.send("POST", "/api/token", {"token": TOKEN}).status_code == 200
    return b


def asked(gh):
    return sum(url == "/graphql" for _, url, _ in gh.calls)


def test_shows_every_page_of_repos_and_where_approving_counts(ana):
    got = ana.get("/api/repos").json
    assert [(r["name"], r["canApprove"]) for r in got["repos"]] == [
        ("api", True), ("core", True), ("docs", False), ("infra", False), ("old", False), ("Web", True)]
    assert got["stale"] is False and got["org"] == "acme" and got["checkedAt"]


def test_asks_github_again_only_when_the_answer_is_old_or_you_say_so(ana, gh):
    before = asked(gh)
    ana.get("/api/repos")
    assert asked(gh) == before
    gh.tokens[TOKEN]["repos"] = [repo("api", "READ")]
    assert ana.get("/api/repos?refresh=1").json["repos"] == [
        {"name": "api", "permission": "READ", "archived": False, "canApprove": False}]
    gh.tokens[TOKEN]["repos"] = []
    db.run("UPDATE {s}.people SET rights_at = now() - interval '11 minutes'")
    people.forget(1)
    assert ana.get("/api/repos").json["repos"] == []


def test_github_being_down_leaves_the_last_answer(ana, gh):
    gh.down = 502
    got = ana.get("/api/repos?refresh=1").json
    assert got["stale"] is True and len(got["repos"]) == 6


def test_a_token_that_stopped_working_says_so(ana, gh):
    del gh.tokens[TOKEN]
    r = ana.get("/api/repos?refresh=1")
    assert r.status_code == 422 and "no longer accepts" in r.json["message"]
    assert "no longer accepts" in ana.get("/api/me").json["token"]["problem"]
    calls = len(gh.calls)
    assert ana.get("/api/repos").status_code == 422 and len(gh.calls) == calls     # and is not tried again


def test_people_see_only_what_their_own_token_reaches(ana, gh, signed_in):
    ben = signed_in(2, "ben")
    gh.token("ghp_ben0", 2, "ben", [repo("secret-plans")])
    ben.send("POST", "/api/token", {"token": "ghp_ben0"})
    assert [r["name"] for r in ben.get("/api/repos").json["repos"]] == ["secret-plans"]
    assert "secret-plans" not in ana.get("/api/repos").text


def test_github_calls_carry_the_token_and_read_headers_in_any_case(monkeypatch):
    seen = {}

    def answer(method, url, headers, data=None, again=True):
        seen.update(url=url, auth=headers.get("Authorization"), again=again)
        return {"data": None, "errors": [{"message": "no"}]}, {"x-oauth-scopes": "repo, gist"}
    monkeypatch.setattr(net, "ask", answer)
    _, headers = github.request("/user", "ghp_x")
    assert seen == {"url": "https://api.github.com/user", "auth": "Bearer ghp_x", "again": True}
    assert github.scopes(headers) == {"repo", "gist"}
    with pytest.raises(github.ApiError):
        github.graphql("ghp_x", "query { viewer { login } }")
    assert seen["again"] is True
    github.approve("ghp_x", "api", 1, "v1")
    assert seen["again"] is False
    github.merge("ghp_x", "api", 1, "v1")
    assert seen["again"] is False


def test_health_and_debug(browser, ana, monkeypatch):
    b = browser()
    assert b.get("/healthz").data == b"ok"
    monkeypatch.setenv("APP_COMMIT", "abc")
    d = b.get("/debug").json
    assert d.pop("automatic").keys() == {"slack", "people", "posts", "waiting", "busy", "secondsAgo"}
    assert d == {"commit": "abc", "database": "ok", "tokenKey": "ok"}
    monkeypatch.setenv("TOKEN_KEY", "c2hvcnQ=")
    r = b.get("/debug")
    assert r.status_code == 503 and r.json["tokenKey"] == "RuntimeError" and r.json["database"] == "ok"
    assert b.get("/assets/bricolage-grotesque.woff2").content_type == "font/woff2"


def test_what_a_token_reaches_is_used_for_ten_minutes_and_no_longer(ana, gh):
    def left(minutes, stale=False):
        return people._reach._seconds({"stale": stale, "checkedAt": people._now() - datetime.timedelta(minutes=minutes)})
    assert 539 < left(1) <= 540 and left(11) < 0 and left(1, stale=True) == 0
    asked = gh.asked("Repos")
    gh.down = 502
    db.run("UPDATE {s}.people SET rights_at = now() - interval '11 minutes'")
    people.forget(1)
    assert ana.get("/api/repos").json["stale"] is True and len(ana.get("/api/repos").json["repos"]) == 6
    gh.down = None
    assert ana.get("/api/repos").json["stale"] is False and gh.asked("Repos") > asked


def test_a_repo_that_is_gone_and_one_that_changed(ana, gh):
    gh.tokens[TOKEN]["repos"] = [repo("api", "READ"), repo("Web", "ADMIN"), repo("new")]
    ana.get("/api/repos?refresh=1")
    assert db.rows("SELECT repo, permission, archived FROM {s}.repo_rights ORDER BY repo") == [
        ("Web", "ADMIN", False), ("api", "READ", False), ("new", "WRITE", False)]


def test_a_database_problem_is_said_plainly(ana, monkeypatch):
    import psycopg

    def broken(*_):
        raise psycopg.OperationalError("connection to 10.0.0.1 failed")
    monkeypatch.setattr(db, "_connected", broken)
    assert ana.get("/api/me").status_code == 200             # what is in memory needs no database
    people.forget(1)
    r = ana.get("/api/me")
    assert r.status_code == 503 and "10.0.0.1" not in r.text and "Try again" in r.json["message"]
    signin._sessions.clear()
    page = ana.get("/")
    assert page.status_code == 503 and page.text.startswith("The database isn't answering")


def test_two_tabs_refreshing_at_once(ana):
    saved, finish, codes = threading.Event(), threading.Event(), []

    def first(t):
        people._save_rights(t.run, 1, [{"name": "api", "permission": "READ", "archived": False}])
        saved.set()
        finish.wait(5)
    one = threading.Thread(target=lambda: db.tx(first))
    two = threading.Thread(target=lambda: codes.append(ana.get("/api/repos?refresh=1").status_code))
    one.start()
    assert saved.wait(5)
    two.start()
    time.sleep(0.3)                       # the second one is now waiting for the first
    finish.set()
    one.join(5)
    two.join(5)
    assert codes == [200] and len(ana.get("/api/repos").json["repos"]) == 6
