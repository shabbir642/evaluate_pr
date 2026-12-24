import datetime
import threading
import time

import pytest
from conftest import repo

from web import prs


def rows(b, path="/api/prs"):
    return {(r["repo"], r["number"]): r for r in b.get(path).json["prs"]}


def refreshed(b):
    """The list after a new fetch has finished."""
    b.get("/api/prs?refresh=1")
    for _ in range(100):
        if not b.get("/api/prs").json["loading"]:
            return b.get("/api/prs").json
        time.sleep(0.02)
    raise AssertionError("still loading")


@pytest.mark.parametrize("what, waiting", [
    (dict(), True),
    (dict(needed=2, approvals=[("ben", "v1")]), True),
    (dict(needed=2, approvals=[("ana", "v0")]), True),                 # her approval was for an older version
    (dict(needed=0, asked=["ana"]), True),
    (dict(needed=0), False),
    (dict(approvals=[("ben", "v1")]), False),
    (dict(needed=2, approvals=[("ana", "v1")]), False),
    (dict(draft=True), False),
    (dict(by="ana"), False),
    (dict(author="ana"), False),
    (dict(labels=["WIP"]), False),
    (dict(repo="infra"), False),                                       # she can only read that one
])
def test_what_waits_for_you(gh, member, what, waiting):
    ana = member(1, "ana", repo("api"), repo("infra", "READ"))
    gh.pr(**{"repo": "api", **what})
    [row] = rows(ana).values()
    assert row["waiting"] is waiting


def test_a_row_says_what_matters(gh, member):
    ana = member(1, "ana", repo("api"))
    gh.pr("api", 1, hours=5, checks=[("lint", "failed", False), ("e2e", "running", True)], approvals=[("cleo", "v1")], needed=2)
    gh.pr("api", 2, hours=1, by="acme", author="ben", base="master", checks=[], changes=["ben"])
    gh.pr("api", 3, hours=9, by="ana", needed=0, checks=[("e2e", "running", True)])
    got = ana.get("/api/prs").json
    assert [r["number"] for r in got["prs"]] == [2, 1, 3] and got["at"] and got["stale"] is False
    second, first, third = got["prs"]
    assert (first["by"]["name"], first["base"], first["checks"], first["approval"]) == ("Cleo", "uat", "failed", "needed")
    assert first["selfApproved"] is True and second["selfApproved"] is False
    assert (second["by"]["name"], second["base"], second["checks"], second["approval"]) == ("Ben", "master", "none", "changes")
    assert third["yours"] is True and third["checks"] == "running" and third["approval"] == "not needed"


def test_two_weeks_with_no_gaps_and_nothing_twice(gh, member):
    ana = member(1, "ana", repo("api"))
    hours = [0, 23, 25, 47, 49, 95, 97, 167, 169, 215, 217, 263, 265, 335]
    for number, h in enumerate(hours, 1):
        gh.pr("api", number, hours=h)
    gh.pr("api", 99, hours=14 * 24 + 1)
    assert [r["number"] for r in ana.get("/api/prs").json["prs"]] == list(range(1, len(hours) + 1))


def test_people_see_only_what_their_own_token_reaches(gh, member):
    ana, ben = member(1, "ana", repo("api")), member(2, "ben", repo("secret-plans"))
    gh.pr("api")
    gh.pr("secret-plans")
    assert list(rows(ana)) == [("api", 1)] and list(rows(ben)) == [("secret-plans", 1)]
    gh.tokens["ghp_ana"]["repos"] = [repo("web")]                      # a new token with other rights
    ana.send("POST", "/api/token", {"token": "ghp_ana"})
    assert rows(ana) == {}


def test_a_list_is_kept_and_renewed_behind_the_scenes(gh, member, monkeypatch):
    ana = member(1, "ana", repo("api"))
    old, busy = gh.pr("api", 1), gh.pr("api", 2, checks=[("e2e", "running", True)])
    ana.get("/api/prs")
    asked = gh.asked("OpenPRs")
    assert ana.get("/api/prs").json["loading"] is False and gh.asked("OpenPRs") == asked

    old.title, busy.checks = "Not seen until it is asked for", [("e2e", "passed", True)]
    answer, whole = threading.Event(), gh._OpenPRs
    monkeypatch.setattr(gh, "_OpenPRs", lambda *a: answer.wait(5) and whole(*a))
    monkeypatch.setattr(prs, "FRESH", 0)
    got = ana.get("/api/prs").json                                     # the last one, without waiting
    assert got["loading"] is True and {r["title"] for r in got["prs"]} == {"Change 1", "Change 2"}
    monkeypatch.setattr(prs, "FRESH", 45)
    answer.set()
    after = {r["number"]: r for r in refreshed(ana)["prs"]}
    assert after[1]["title"].startswith("Not seen") and after[2]["checks"] == "passed"


def test_a_first_list_that_takes_long_doesnt_hold_up_the_site(gh, member, monkeypatch):
    """The page asks again then. When many wait for theirs already, the others are told so at once."""
    ana = member(1, "ana", repo("api"))
    gh.pr("api")
    answer, whole = threading.Event(), gh._OpenPRs
    monkeypatch.setattr(gh, "_OpenPRs", lambda *a: answer.wait(5) and whole(*a))
    monkeypatch.setattr(prs, "_patient", threading.Semaphore(1))
    out = []
    waiting = threading.Thread(target=lambda: out.append(ana.get("/api/prs").json))
    waiting.start()
    while prs._patient._value:
        time.sleep(0.01)
    began = time.time()
    got = ana.get("/api/prs").json
    assert got["prs"] is None and got["loading"] is True and time.time() - began < 1
    answer.set()
    waiting.join(5)
    assert len(out[0]["prs"]) == len(ana.get("/api/prs").json["prs"]) == 1 and prs._patient._value == 1


def test_an_empty_list_is_a_list(gh, member):
    got = member(1, "ana", repo("api")).get("/api/prs").json
    assert got["prs"] == [] and got["at"] and got["loading"] is False


def test_the_slow_parts_are_asked_only_for_prs_that_need_it(gh, member):
    ana = member(1, "ana", repo("api"))
    first, second, third = (gh.pr("api", n) for n in (1, 2, 3))
    third.checks = [("e2e", "running", True)]
    ana.get("/api/prs")
    gh.calls.clear()
    first.push("v2")
    refreshed(ana)
    [ids] = [data["variables"]["ids"] for _, url, data in gh.calls if url == "/graphql" and "query SlowParts" in data["query"]]
    assert sorted(ids) == ["api/1", "api/3"]


def test_checks_that_only_start_after_a_push_are_noticed(gh, member):
    ana = member(1, "ana", repo("api"))
    p = gh.pr("api", hours=0.1, checks=[])
    assert rows(ana)["api", 1]["checks"] == "none"
    p.checks = [("e2e", "failed", True)]
    assert refreshed(ana)["prs"][0]["checks"] == "failed"


def test_what_you_just_merged_does_not_come_back(gh, member, monkeypatch):
    ana = member(1, "ana", repo("api"))
    p = gh.pr("api", approvals=[("ben", "v1")], lingers=True)
    assert len(rows(ana)) == 1
    asked, answer, whole = threading.Event(), threading.Event(), gh._SlowParts

    def slow(*a):
        found = whole(*a)
        asked.set()
        answer.wait(5)
        return found
    monkeypatch.setattr(gh, "_SlowParts", slow)
    p.checks = [("e2e", "running", False)]
    p.updated += datetime.timedelta(minutes=1)
    ana.get("/api/prs?refresh=1")                                      # still running when she merges
    assert asked.wait(5)
    p.checks = []
    assert ana.send("POST", "/api/prs/api/1/merge", {"head": "v1", "seen": []}).status_code == 200
    answer.set()
    for _ in range(20):
        assert ana.get("/api/prs").json["prs"] == []
        time.sleep(0.01)
    assert refreshed(ana)["prs"] == []


def test_when_github_says_slow_down_it_is_not_asked_again_at_once(gh, member):
    ana = member(1, "ana", repo("api"))
    gh.pr("api")
    gh.broken = {"OpenPRs": [403] * 7}
    assert ana.get("/api/prs").status_code == 422
    spans = [data["variables"]["search"] for _, url, data in gh.calls if url == "/graphql" and "query OpenPRs" in data["query"]]
    assert 0 < len(spans) == len(set(spans))


def test_one_dropped_answer_does_not_matter(gh, member):
    ana = member(1, "ana", repo("api"))
    gh.pr("api")
    gh.broken = {"OpenPRs": [502], "SlowParts": [502]}
    assert len(rows(ana)) == 1


def test_github_being_down(gh, member):
    ana = member(1, "ana", repo("api"))
    gh.pr("api")
    gh.down = 502
    r = ana.get("/api/prs")
    assert r.status_code == 422 and "Try again" in r.json["message"]
    gh.down = None
    assert len(rows(ana)) == 1
    gh.down = 502
    got = refreshed(ana)
    assert got["stale"] is True and len(got["prs"]) == 1


def test_a_token_that_stopped_working(gh, member):
    ana = member(1, "ana", repo("api"))
    del gh.tokens["ghp_ana"]
    r = ana.get("/api/prs")
    assert r.status_code == 422 and "no longer accepts" in r.json["message"]
    assert "no longer accepts" in ana.get("/api/me").json["token"]["problem"]


def test_no_token_no_list(signed_in, browser):
    assert "Add your GitHub token" in signed_in().get("/api/prs").json["message"]
    assert browser().get("/api/prs").status_code == 401
