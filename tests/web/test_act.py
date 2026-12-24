"""Opening one PR, approving it and merging it."""
import threading
import time

import pytest
from conftest import repo

from web import db


def look(b, number=1, name="api"):
    return b.get(f"/api/prs/{name}/{number}").json


def act(b, kind, number=1, head="v1", seen=(), name="api", **more):
    return b.send("POST", f"/api/prs/{name}/{number}/{kind}", {"head": head, "seen": list(seen)}, **more)


@pytest.fixture
def ana(gh, member):
    member(2, "ben", repo("api", "ADMIN"))
    member(3, "cleo", repo("api", "READ"))
    return member(1, "ana", repo("api"), repo("infra", "READ"))


# --- what the page is told ------------------------------------------------------------

def test_one_pr_in_full(gh, ana):
    gh.pr("api", needed=2, approvals=[("ben", "v0"), ("cleo", "v1")], size=(3, 1200),
          checks=[("lint", "failed", False), ("e2e", "running", True), ("build", "passed", True)])
    d = look(ana)
    assert (d["repo"], d["number"], d["base"], d["head"], d["state"], d["by"]["name"]) == ("api", 1, "uat", "v1", "open", "Cleo")
    assert d["approvals"]["needed"] == 2 and d["approval"] == "approved"
    assert [(p["name"], p["latest"], p["ownCode"]) for p in d["approvals"]["given"]] == [("Ben", False, False), ("Cleo", True, True)]
    assert 3590 < time.time() - d["checks"].pop("endedAt") < 3610 and d["checks"].pop("unfinished") is True
    assert d["checks"] == {"failed": [{"name": "lint", "url": "https://ci.test/lint", "required": False}],
                           "running": [{"name": "e2e", "url": "https://ci.test/e2e", "required": True}],
                           "missing": [], "passed": 1, "skipped": 0, "unlisted": 0, "state": "failed"}
    assert [p["name"] for p in d["canApprove"]] == ["Ana", "Ben"] and (d["files"], d["lines"]) == (3, 1200)
    assert d["you"] == {"ownCode": False, "approved": None, "cannotApprove": None,
                        "cannotMerge": "It can't be merged yet: a required check is still running: e2e."}


def test_links_of_checks_go_only_to_https(gh, ana, monkeypatch):
    gh.pr("api", checks=[("evil", "failed", False)])
    from conftest import PR
    real = PR.node

    def node(self, permission):
        n = real(self, permission)
        n["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"][0]["detailsUrl"] = "javascript:alert(1)"
        return n
    monkeypatch.setattr(PR, "node", node)
    assert look(ana)["checks"]["failed"][0]["url"] is None


@pytest.mark.parametrize("what, says", [
    (dict(state="MERGED"), "already merged"), (dict(state="CLOSED"), "closed"), (dict(draft=True), "draft"),
    (dict(author="ana"), "raised from your GitHub account"), (dict(approvals=[("ana", "v1")]), "You've approved it"),
    (dict(repo="infra"), "write access"),
])
def test_when_you_cannot_approve_it_says_why_and_does_nothing(gh, ana, what, says):
    p = gh.pr(**{"repo": "api", **what})
    assert says in look(ana, name=p.repo)["you"]["cannotApprove"]
    r = act(ana, "approve", name=p.repo)
    assert r.status_code == 409 and says in r.json["message"] and r.json["pr"]["number"] == 1
    assert gh.writes == [] and db.row("SELECT count(*) FROM {s}.actions")[0] == 0


@pytest.mark.parametrize("what, says", [
    (dict(), "it needs 1 more approval"),
    (dict(needed=3, approvals=[("ben", "v1")]), "it needs 2 more approvals"),
    (dict(changes=["ben"]), "Ben asked for changes"),
    (dict(needed=0, checks=[("e2e", "failed", True)]), "a required check failed: e2e"),
    (dict(needed=0, checks=[("e2e", "failed", True)], changes=["ben"]), "Ben asked for changes, and a required check failed: e2e"),
    (dict(needed=0, status="BLOCKED"), "a rule on uat is blocking it"),
    (dict(needed=0, expected=["e2e"]), "a required check has not started: e2e"),
    (dict(needed=0, ruleset=2), "it needs 2 more approvals"),
    (dict(status="DIRTY"), "conflicts with uat"), (dict(status="BEHIND"), "updated with the latest uat"),
    (dict(status="UNKNOWN"), "still working out"), (dict(draft=True), "draft"), (dict(state="MERGED"), "already merged"),
    (dict(repo="infra", needed=0), "write access"),
])
def test_when_it_cannot_be_merged_it_says_why_and_does_nothing(gh, ana, what, says):
    p = gh.pr(**{"repo": "api", **what})
    assert says in look(ana, name=p.repo)["you"]["cannotMerge"]
    r = act(ana, "merge", name=p.repo)
    assert r.status_code == 409 and says in r.json["message"] and gh.writes == []


@pytest.mark.parametrize("what, warns", [
    (dict(checks=[("lint", "failed", False), ("e2e", "failed", False)]), "2 checks failed: lint, e2e."),
    (dict(checks=[("e2e", "running", True)]), "1 check is still running: e2e."),
    (dict(expected=["e2e"]), "1 required check has not started: e2e."),
    (dict(changes=["ben"]), "Ben asked for changes."),
    (dict(files=["src/a.js", "package.json"]), "It changes sensitive files: package.json."),
    (dict(size=(101, 20)), "It's big: 101 files, 20 lines."), (dict(size=(141, 9000)), "It's big: 141 files, 9,000 lines."),
    (dict(labels=["Do not merge"]), "It's labelled as on hold."), (dict(kind="Bot"), "A bot raised it."),
    (dict(association="NONE"), "Someone from outside the org raised it."),
])
def test_what_to_check_before_approving(gh, ana, what, warns):
    gh.pr("api", **what)
    assert look(ana)["warnings"]["approve"] == [warns]
    r = act(ana, "approve")                                            # nobody has shown this to the person yet
    assert r.status_code == 409 and r.json["pr"]["warnings"]["approve"] == [warns] and gh.writes == []
    assert act(ana, "approve", seen=[warns]).status_code == 200 and len(gh.writes) == 1
    assert ana.get("/api/history").json["items"][0]["despite"] == [warns]


def test_master_is_no_warning_for_an_approval_but_one_for_a_merge(gh, ana):
    gh.pr("api", base="master", approvals=[("ben", "v1")])
    d = look(ana)
    assert d["warnings"] == {"approve": [], "merge": ["It goes into master."]}
    assert act(ana, "merge").status_code == 409 and gh.writes == []
    assert act(ana, "merge", seen=["It goes into master."]).json["state"] == "merged"


@pytest.mark.parametrize("approvals, warns", [
    ([("ben", "v0")], "Nobody has approved the latest version."), ([], "Nobody has approved the latest version."),
    ([("cleo", "v1")], "Only the person who wrote it has approved it."),
])
def test_merging_warns_when_nobody_else_looked(gh, ana, approvals, warns):
    gh.pr("api", needed=0, approvals=approvals)
    assert look(ana)["warnings"]["merge"] == [warns]


def test_a_reader_sees_who_here_can_approve(gh, ana, member):
    gh.pr("api")
    cleo = member(3, "cleo", repo("api", "READ"))
    assert [p["login"] for p in look(cleo)["canApprove"]] == ["ana", "ben"]


@pytest.mark.parametrize("name, number", [("api", 7), ("secret", 1), ("..", 1)])
def test_a_pr_you_cannot_see_does_not_exist(gh, ana, name, number):
    gh.pr("api")
    gh.pr("secret")
    for r in (ana.get(f"/api/prs/{name}/{number}"), act(ana, "approve", number, name=name)):
        assert r.status_code in (404, 405, 422) and "Change" not in r.text
    assert gh.writes == []


def test_a_pr_github_cannot_fully_read_is_not_approved(gh, ana, monkeypatch):
    gh.pr("api")
    whole = gh._OnePR
    monkeypatch.setattr(gh, "_OnePR", lambda *a: {**whole(*a), "errors": [{"message": "Timeout reading checks"}]})
    r = act(ana, "approve")
    assert r.status_code == 422 and "Try again" in r.json["message"] and gh.writes == []


# --- doing it -------------------------------------------------------------------------

def test_approving_is_done_in_your_name_for_the_version_you_saw(gh, ana):
    gh.pr("api", needed=2)
    r = act(ana, "approve")
    assert r.status_code == 200 and gh.writes == [("ana", "reviews", "api", 1, {"event": "APPROVE", "commit_id": "v1"})]
    assert r.json["you"]["approved"] == "latest" and r.json["you"]["cannotApprove"] == "You've approved it."
    assert r.json["settling"] is True and "1 more approval" in look(ana)["you"]["cannotMerge"]       # so the page looks again
    assert [p["name"] for p in r.json["approvals"]["given"]] == ["ana"]
    [item] = ana.get("/api/history").json["items"]
    assert (item["name"], item["kind"], item["repo"], item["number"], item["base"], item["ownCode"], item["despite"]) == (
        "ana", "approve", "api", 1, "uat", False, [])


def test_merging_makes_a_merge_commit_of_the_version_you_saw(gh, ana):
    gh.pr("api", approvals=[("ben", "v1")])
    ana.get("/api/prs")
    r = act(ana, "merge")
    assert r.json["state"] == "merged" and gh.writes == [("ana", "merge", "api", 1, {"merge_method": "merge", "sha": "v1"})]
    assert ana.get("/api/prs").json["prs"] == []


def test_your_own_code_can_be_approved_and_everyone_sees_it(gh, ana, member):
    gh.pr("api", by="ana")
    ben = member(2, "ben", repo("api", "ADMIN"))
    assert look(ana)["you"]["ownCode"] is True and act(ana, "approve").status_code == 200
    assert ben.get("/api/prs").json["prs"][0]["selfApproved"] is True
    assert look(ben)["approvals"]["given"][0]["ownCode"] is True
    assert ben.get("/api/history").json["items"][0]["ownCode"] is True


@pytest.mark.parametrize("kind", ["approve", "merge"])
def test_a_newer_version_stops_it(gh, ana, kind):
    p = gh.pr("api", needed=0, approvals=[("ben", "v2")])
    p.push("v2")
    r = act(ana, kind, head="v1")
    assert r.status_code == 409 and "newer version" in r.json["message"] and r.json["pr"]["head"] == "v2" and gh.writes == []
    assert act(ana, kind, head="v2").status_code == 200


def test_a_warning_that_is_new_since_you_looked_stops_it(gh, ana):
    p = gh.pr("api", checks=[("e2e", "running", True)])
    seen = look(ana)["warnings"]["approve"]
    p.checks = [("e2e", "failed", True)]
    r = act(ana, "approve", seen=seen)
    assert r.status_code == 409 and r.json["pr"]["warnings"]["approve"] == ["1 check failed: e2e."] and gh.writes == []


def test_a_version_that_arrives_in_between_is_pointed_out(gh, ana):
    gh.pr("api")
    gh.before_write = lambda p: p.push("v2")
    assert act(ana, "approve").status_code == 200 and gh.writes[0][-1]["commit_id"] == "v1"
    assert look(ana)["you"]["approved"] == "older"                      # which the page asks for right after
    gh.pr("api", 2, approvals=[("ben", "v1")])
    gh.before_write = lambda p: p.push("v2")
    r = act(ana, "merge", 2)
    assert r.status_code == 422 and "Head branch was modified" in r.json["message"]


@pytest.mark.parametrize("status, says", [(422, "GitHub refused: Not allowed by a rule"), (0, "may or may not"), (502, "may or may not")])
def test_what_github_did_not_confirm_is_not_history(gh, ana, status, says):
    gh.pr("api")
    gh.broken = {"reviews": [status]}
    r = act(ana, "approve")
    assert r.status_code == 422 and says in r.json["message"] and ana.get("/api/history").json["items"] == []
    assert db.row("SELECT kind, done FROM {s}.actions") == ("approve", False)          # but the attempt is on record


@pytest.mark.parametrize("kind", ["approve", "merge"])
def test_the_answer_doesnt_wait_for_another_look(gh, ana, kind):
    gh.pr("api", needed=0, approvals=[("ben", "v1")])
    r = act(ana, kind)
    assert r.status_code == 200 and gh.asked("OnePR") == 1 and len(gh.writes) == 1
    assert ana.get("/api/history").json["items"][0]["kind"] == kind


@pytest.mark.parametrize("kind", ["approve", "merge"])
def test_when_github_wants_us_to_slow_down(gh, ana, kind):
    """It wasn't even tried then, so nothing is on record, and trying again is fine."""
    gh.pr("api", needed=0, approvals=[("ben", "v1")])
    gh.broken["slow down"] = [30]
    r = act(ana, kind)
    assert r.status_code == 422 and "Try again" in r.json["message"] and db.rows("SELECT 1 FROM {s}.actions") == []
    assert act(ana, kind).status_code == 200


def test_a_double_click_approves_once(gh, ana):
    gh.pr("api")
    first_in, second_done, codes = threading.Event(), threading.Event(), []

    def wait(_):
        first_in.set()
        second_done.wait(5)
    gh.before_write = wait
    one = threading.Thread(target=lambda: codes.append(act(ana, "approve").status_code))
    one.start()
    assert first_in.wait(5)
    gh.before_write = None
    r = act(ana, "approve")
    second_done.set()
    one.join(5)
    assert r.status_code == 422 and "already being done" in r.json["message"] and codes == [200] and len(gh.writes) == 1


@pytest.mark.parametrize("body", [None, [], {}, {"head": "v1"}, {"head": 5, "seen": []}, {"head": "v1", "seen": "x"}, {"head": "v1", "seen": [1]}])
def test_an_incomplete_request_does_nothing(gh, ana, body):
    gh.pr("api")
    assert ana.send("POST", "/api/prs/api/1/approve", body).status_code == 400 and gh.writes == []


def test_only_this_site_can_ask_for_it(gh, ana, browser):
    gh.pr("api")
    assert act(ana, "approve", origin="https://evil.test").status_code == 403
    assert act(browser(), "approve").status_code == 401 and gh.writes == []
    assert ana.get("/api/prs/api/1/approve").status_code == 405


def test_history_shows_only_repos_you_can_see(gh, ana, member):
    gh.pr("api")
    act(ana, "approve")
    dan = member(4, "dan", repo("web"))
    assert dan.get("/api/history").json["items"] == [] and len(ana.get("/api/history").json["items"]) == 1
    ana.send("DELETE", "/api/token")                                    # leaving takes nothing out of the history
    assert len(member(2, "ben", repo("api")).get("/api/history").json["items"]) == 1


def test_a_token_that_stopped_working_while_approving(gh, ana):
    gh.pr("api")
    gh.broken = {"reviews": [401]}
    assert "no longer accepts" in act(ana, "approve").json["message"]
    assert "no longer accepts" in ana.get("/api/me").json["token"]["problem"]
