"""Approving without a click: only PRs that people link to in the Slack channel."""
import time

import prboard
import psycopg
import pytest
from conftest import repo

from web import automatic, db, people, prs, slack


class Channel:
    """The Slack channel as the bot reads it, and a clock that rounds can move forward."""

    def __init__(self):
        self.messages, self.reads, self.error, self.ahead = [], 0, None, 0.0

    def time(self):
        return time.time() + self.ahead

    def post(self, *links, ago=30, **more):
        """Someone writes a message with links to PRs, given as "api/1"."""
        text = "please " + " ".join(f"<https://github.com/acme/{link.replace('/', '/pull/')}|a link>" for link in links)
        self.messages.append({"type": "message", "user": "U1", "text": text, "ts": f"{time.time() - ago:.6f}", **more})
        return self.messages[-1]

    def history(self, oldest, cursor):
        self.reads += 1
        if self.error:
            raise slack.Problem(self.error)
        found, start = [m for m in reversed(self.messages) if float(m["ts"]) >= oldest], int(cursor or 0)
        return {"messages": found[start:start + 2], "response_metadata": {"next_cursor": str(start + 2) if start + 2 < len(found) else ""}}

    def rounds(self, n=1):
        """n rounds, a minute apart."""
        for _ in range(n):
            self.ahead += 60
            automatic.look_around()


@pytest.fixture
def channel(monkeypatch):
    c = Channel()
    for name, value in (("SLACK_BOT_TOKEN", "xoxb-test"), ("SLACK_CHANNEL", "C1"), ("SLACK_CHANNEL_NAME", "#approvals")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(slack, "_history", c.history)
    monkeypatch.setattr(slack, "time", c)
    monkeypatch.setattr(automatic, "time", c)
    return c


def on(b, merge=False):
    """Switch it on, a minute ago: before the messages of these tests."""
    assert b.send("POST", "/api/automatic", {"on": True, "merge": merge}).json["on"]
    db.run("""UPDATE {s}.people SET approve_since = now() - interval '1 minute',
              merge_since = CASE WHEN merge_since IS NOT NULL THEN now() - interval '1 minute' END WHERE approve_since IS NOT NULL""")
    automatic.changed()
    return b


@pytest.fixture
def ana(gh, member, channel):
    return on(member(1, "ana", repo("api"), repo("docs", "READ")))


def posts(b):
    return b.get("/api/automatic").json["posts"]


def said(b):
    return posts(b)[0]["text"]


def done(gh):
    return [(who, what, number, data.get("commit_id") or data.get("sha")) for who, what, _, number, data in gh.writes]


# --- when it approves -----------------------------------------------------------------

def test_nothing_happens_until_someone_switches_it_on(gh, member, channel):
    b = member(1, "ana", repo("api"))
    gh.pr("api")
    channel.post("api/1")
    channel.rounds(4)
    assert gh.writes == [] and channel.reads == 0
    assert b.get("/api/automatic").json["on"] is False and posts(b) == []


def test_a_posted_link_is_approved_once_it_stayed_green_for_a_minute(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    assert gh.writes == [] and "It's next" in said(ana)
    channel.rounds()
    assert gh.writes == [("ana", "reviews", "api", 1, {"event": "APPROVE", "commit_id": "v1"})]
    assert said(ana) == "Approved in the name of ana."
    channel.rounds(10)
    assert len(gh.writes) == 1 and said(ana) == "Approved by Ana."
    h = ana.get("/api/history").json["items"]
    assert [(a["login"], a["kind"], a["number"], a["how"], a["despite"]) for a in h] == [("ana", "approve", 1, "automatic", [])]


def test_another_check_that_starts_within_the_minute_is_waited_for(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    p.checks.append(("deploy", "running", False))
    channel.rounds()
    assert "still running: deploy" in said(ana)
    p.checks[-1] = ("deploy", "failed", False)
    channel.rounds(6)
    assert gh.writes == [] and "failed: deploy" in said(ana)


def test_the_minute_starts_again_after_the_last_check(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    p.checks.append(("deploy", "running", False))
    channel.rounds()
    p.checks[-1] = ("deploy", "passed", False)
    channel.rounds()
    assert gh.writes == []
    channel.rounds()
    assert len(gh.writes) == 1


def test_a_new_version_starts_the_minute_again(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    p.push("v2")
    channel.rounds()
    assert gh.writes == []
    channel.rounds()
    assert done(gh) == [("ana", "reviews", 1, "v2")]


@pytest.mark.parametrize("what, says", [
    (dict(base="master"), "It goes into master, not uat."), (dict(base="staging"), "It goes into staging, not uat."),
    (dict(draft=True), "It's still a draft."), (dict(state="MERGED"), "already merged"), (dict(state="CLOSED"), "closed"),
    (dict(checks=[("build", "passed", True), ("lint", "failed", False)]), "1 check failed: lint."),
    (dict(checks=[("build", "passed", True), ("e2e", "running", False)]), "1 check is still running: e2e."),
    (dict(expected=["e2e"]), "1 required check has not started: e2e."),
    (dict(checks=[]), "No checks ran on it."), (dict(checks=[("build", "skipped", False)]), "No checks ran on it."),
    (dict(hidden=["failed"]), "not all of its checks passed"),
    (dict(changes=["cy"]), "Cy asked for changes."), (dict(status="DIRTY"), "It conflicts with uat."),
    (dict(status="UNKNOWN"), "still working out"),
    (dict(files=["src/a.js", "package.json"]), "It changes sensitive files: package.json."),
    (dict(size=(101, 20)), "It's big"), (dict(size=(2, 8001)), "It's big"), (dict(kind="Bot"), "A bot raised it."),
    (dict(association="NONE"), "from outside the org"), (dict(labels=["WIP"]), "on hold"),
])
@pytest.mark.parametrize("approvals", [[], [("ben", "v1")]])
def test_what_keeps_it_from_being_approved_and_merged(gh, member, channel, what, says, approvals):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", approvals=approvals, **what)
    before = p.state
    channel.post("api/1")
    channel.rounds(7)
    assert gh.writes == [] and p.state == before and says in said(b)


def test_a_check_on_the_list_may_fail(gh, member, channel, monkeypatch):
    monkeypatch.setenv("IGNORED_CHECKS", "budget, guard*")
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", checks=[("build", "passed", True), ("budget", "failed", False), ("guardrails", "failed", False)])
    channel.post("api/1")
    channel.rounds(3)
    assert [what for _, what, *_ in done(gh)] == ["reviews", "merge"] and p.state == "MERGED"
    assert [a["despite"] for a in b.get("/api/history").json["items"]] == [["2 checks failed: budget, guardrails."]] * 2
    assert "may fail where the branch doesn't require them: budget, guard*." in b.get("/api/automatic").json["rules"][1]


@pytest.mark.parametrize("ignored, checks, says", [
    ("budget", [("build", "passed", True), ("budget", "failed", True)], "1 check failed: budget."),
    ("budget", [("build", "passed", True), ("budget", "failed", False), ("lint", "failed", False)], "1 check failed: lint."),
    ("budget", [("budget", "failed", False)], "None of its checks passed."), ("bud", [("budget", "failed", False)], "1 check failed: budget."),
    ("budget", [("build", "passed", True), ("budget", "running", False)], "still running: budget"),
    ("*", [("build", "passed", False), ("unit", "failed", True)], "1 check failed: unit."), (" , ", [("budget", "failed", False)], "1 check failed: budget."),
])
def test_other_failures_still_stop_it(gh, member, channel, monkeypatch, ignored, checks, says):
    monkeypatch.setenv("IGNORED_CHECKS", ignored)
    b = on(member(1, "ana", repo("api")), merge=True)
    gh.pr("api", approvals=[("ben", "v1")], checks=checks)
    channel.post("api/1")
    channel.rounds(7)
    assert gh.writes == [] and says in said(b)


def test_a_failure_that_github_does_not_list(gh, member, channel, monkeypatch):
    monkeypatch.setenv("IGNORED_CHECKS", "budget")
    b = on(member(1, "ana", repo("api")))
    gh.pr("api", checks=[("build", "passed", True), ("budget", "failed", False)], hidden=["failed"])
    channel.post("api/1")
    channel.rounds(7)
    assert gh.writes == [] and "not all of its checks passed" in said(b)


@pytest.mark.parametrize("what", [dict(by="ana"), dict(author="ana"), dict(wrote=["cleo", None, "ana"]), dict(older=1), dict(repo="docs")])
def test_never_in_the_name_of_someone_who_wrote_any_of_it_or_may_not(gh, ana, channel, what):
    p = gh.pr(**{"repo": "api", **what})
    channel.post(f"{p.repo}/1")
    channel.rounds(7)
    assert gh.writes == [] and said(ana) == "It needs 1 more approval, and nobody who has this on can give one."


# --- what counts as asking ------------------------------------------------------------

def test_a_pr_that_nobody_posted_is_left_alone(gh, ana, channel):
    gh.pr("api", asked=["ana"])
    channel.rounds(4)
    assert gh.writes == [] and gh.asked("OnePR") == 0 and posts(ana) == []


@pytest.mark.parametrize("more", [
    {"bot_id": "B1"}, {"app_id": "A1"}, {"subtype": "bot_message"}, {"subtype": "channel_topic"},
    {"text": "https://github.com/other/api/pull/1"}, {"text": "acme/api#1"}, {"text": None}])
def test_only_links_that_people_post_count(gh, ana, channel, more):
    gh.pr("api")
    channel.post("api/1", **more)
    channel.rounds(4)
    assert gh.writes == [] and posts(ana) == []


@pytest.mark.parametrize("more", [
    {"subtype": "file_share"}, {"subtype": "thread_broadcast"}, {"text": "https://github.com/ACME/api/pull/1/files look"},
    {"text": "<@U2> <https://github.com/acme/api/pull/1#discussion_r1>"}])
def test_ways_to_post_a_link(gh, ana, channel, more):
    gh.pr("api")
    channel.post("api/1", **more)
    channel.rounds(2)
    assert done(gh) == [("ana", "reviews", 1, "v1")]


def test_links_from_before_the_switch_dont_count(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1", ago=600)
    channel.rounds(4)
    assert gh.writes == [] and said(ana) == "Posted before anyone had this on."


def test_a_link_counts_for_a_day(gh, ana, channel):
    gh.pr("api", checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds()
    channel.ahead += 24 * 3600
    gh.prs[0].checks = [("build", "passed", True)]
    channel.rounds(3)
    assert gh.writes == [] and posts(ana) == []


def test_taking_the_message_back_takes_the_request_back(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    channel.messages.clear()
    channel.rounds(3)
    assert gh.writes == [] and posts(ana) == []


def test_every_link_of_every_message_counts(gh, ana, channel):
    for n in range(1, 6):
        gh.pr("api", n)
    channel.post("api/1", "api/2")
    for n in (3, 4, 5):
        channel.post(f"api/{n}", ago=20)
    channel.rounds(2)
    assert sorted(number for _, _, number, _ in done(gh)) == [1, 2, 3, 4, 5]


# --- whose name -----------------------------------------------------------------------

def test_people_take_turns_and_stop_when_it_has_enough(gh, member, channel):
    for i, login in enumerate(("ana", "ben", "cy"), 1):
        b = on(member(i, login, repo("api")))
    for n in (1, 2, 3):
        gh.pr("api", n)
    channel.post("api/1", "api/2", "api/3")
    channel.rounds(4)
    assert sorted(who for who, *_ in done(gh)) == ["ana", "ben", "cy"]
    gh.pr("api", 4, needed=1, ruleset=2)
    channel.post("api/4", ago=20)
    channel.rounds(4)
    two = [who for who, _, number, _ in done(gh) if number == 4]
    assert len(two) == len(set(two)) == 2 and len(gh.writes) == 5
    assert said(b).startswith("Approved by ")


def test_an_approval_that_only_its_author_gave_is_not_enough(gh, ana, channel):
    gh.pr("api", approvals=[("cleo", "v1")])
    channel.post("api/1")
    channel.rounds(3)
    assert done(gh) == [("ana", "reviews", 1, "v1")]


def test_neither_is_one_from_someone_without_write_access(gh, ana, channel):
    gh.pr("api", approvals=[("rob", "v1")], readers=["rob"])
    channel.post("api/1")
    channel.rounds(3)
    assert done(gh) == [("ana", "reviews", 1, "v1")]


def test_what_has_its_approvals_gets_no_more(gh, ana, channel):
    gh.pr("api", approvals=[("ben", "v1")])
    channel.post("api/1")
    channel.rounds(7)
    assert gh.writes == [] and said(ana) == "Approved by Ben."


def test_one_post_asks_for_one_approval(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds(3)
    automatic._posts.clear()                    # as after a restart
    channel.rounds(3)
    assert done(gh) == [("ana", "reviews", 1, "v1")]
    p.push("v2")
    automatic._posts.clear()
    channel.rounds(7)
    assert len(gh.writes) == 1 and "Post the link again" in said(ana)
    channel.post("api/1", ago=-5)
    channel.rounds(3)
    assert done(gh)[1:] == [("ana", "reviews", 1, "v2")]


@pytest.mark.parametrize("stop", [
    lambda b: b.send("POST", "/api/automatic", {"on": False, "merge": True}), lambda b: b.send("DELETE", "/api/token")])
def test_switching_it_off_or_removing_the_token_stops_it(gh, ana, channel, stop):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    assert stop(ana).status_code == 200
    channel.rounds(4)
    assert gh.writes == []


def test_switched_off_while_the_pr_is_being_read(gh, ana, channel, monkeypatch):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    read = prs.read

    def slow(*args, **more):
        pr = read(*args, **more)
        ana.send("POST", "/api/automatic", {"on": False, "merge": False})
        return pr
    monkeypatch.setattr(prs, "read", slow)
    channel.rounds(3)
    assert gh.writes == []


def test_not_while_they_are_clicking(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    with prs.one_at_a_time((1, "api", 1)):
        channel.rounds(2)
    assert gh.writes == []
    channel.rounds(8)
    assert len(gh.writes) == 1


# --- merging --------------------------------------------------------------------------

def test_merging_has_its_own_switch(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds(8)
    assert [what for _, what, *_ in done(gh)] == ["reviews"] and p.state == "OPEN"


def test_it_merges_what_is_approved(gh, member, channel):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds(2)
    assert p.state == "OPEN"
    channel.rounds()
    assert p.state == "MERGED" and gh.writes[1] == ("ana", "merge", "api", 1, {"merge_method": "merge", "sha": "v1"})
    assert said(b) == "Merged in the name of ana."
    channel.rounds(7)
    assert len(gh.writes) == 2
    assert [(a["kind"], a["how"]) for a in b.get("/api/history").json["items"]] == [("merge", "automatic"), ("approve", "automatic")]


def test_it_waits_for_approvals_nobody_can_give_automatically(gh, member, channel):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", needed=2)
    channel.post("api/1")
    channel.rounds(8)
    assert done(gh) == [("ana", "reviews", 1, "v1")] and said(b) == "It needs 1 more approval, and nobody who has this on can give one."
    p.approvals.append(("ben", "v1"))
    channel.rounds(6)
    assert p.state == "MERGED"


@pytest.mark.parametrize("what, says", [
    (dict(status="BLOCKED"), "a rule on uat is blocking it"), (dict(status="BEHIND"), "updated with the latest uat")])
def test_when_github_would_not_merge_it(gh, member, channel, what, says):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", approvals=[("ben", "v1")], **what)
    channel.post("api/1")
    channel.rounds(7)
    assert gh.writes == [] and says in said(b) and said(b).startswith("Approved by Ben.")
    p.status = None
    channel.rounds(6)
    assert p.state == "MERGED"


def test_the_merge_switch_doesnt_cover_older_posts(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds(3)
    assert ana.send("POST", "/api/automatic", {"on": True, "merge": True}).json["merge"]
    automatic._posts.clear()
    channel.rounds(7)
    assert p.state == "OPEN"


def test_a_version_that_arrives_meanwhile_is_neither_approved_nor_merged(gh, member, channel):
    on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api")
    channel.post("api/1")

    def push(p):
        gh.before_write = None
        p.push("v2")
    gh.before_write = push
    channel.rounds(12)
    assert done(gh) == [("ana", "reviews", 1, "v1")] and p.state == "OPEN"


@pytest.mark.parametrize("change, says", [
    (lambda p: setattr(p, "base", "staging"), "It goes into staging, not uat."),
    (lambda p: p.push("v2"), "Nobody has approved the latest version.")])
def test_what_changes_between_the_last_two_looks_is_not_merged(gh, member, channel, monkeypatch, change, says):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", approvals=[("ben", "v1")])
    channel.post("api/1")
    channel.rounds()
    read = prs.read

    def then_change(*args, **more):
        pr = read(*args, **more)
        monkeypatch.setattr(prs, "read", read)
        change(p)
        return pr
    monkeypatch.setattr(prs, "read", then_change)
    monkeypatch.setattr(automatic, "_STEADY", -1)
    channel.rounds()
    assert gh.writes == [] and says in said(b)


# --- when something is down -----------------------------------------------------------

def test_github_not_answering_is_waited_out(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    gh.down = 502
    channel.rounds(3)
    assert gh.writes == [] and said(ana) == "Nobody who has this on can open it right now."
    gh.down = None
    channel.rounds(7)
    assert len(gh.writes) == 1


def test_a_token_that_github_no_longer_takes(gh, member, channel):
    on(member(1, "ana", repo("api")))
    b = on(member(2, "ben", repo("api")))
    gh.pr("api")
    del gh.tokens["ghp_ana"]
    channel.post("api/1")
    channel.rounds(3)
    assert [who for who, *_ in done(gh)] == ["ben"] and said(b).startswith("Approved")
    assert "no longer accepts" in people.token_info({"id": 1})["problem"] and [p["login"] for p in automatic._on()] == ["ben"]


def test_when_github_keeps_refusing_it_gives_up(gh, ana, channel):
    gh.pr("api")
    gh.broken["reviews"] = [422] * 20
    channel.post("api/1")
    channel.rounds(4)
    assert said(ana) == "GitHub refused: Not allowed by a rule"
    channel.rounds(40)
    assert db.row("SELECT count(*), count(*) FILTER (WHERE done) FROM {s}.actions") == (3, 0)
    assert said(ana) == "GitHub refused it 3 times. Try it with a click." and ana.get("/api/history").json["items"] == []


def test_slack_not_answering(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    channel.error = "Slack isn't answering right now."
    for _ in range(3):
        with pytest.raises(slack.Problem):
            channel.rounds()
    assert gh.writes == [] and ana.get("/api/automatic").json["problem"] == "Slack isn't answering right now."
    channel.error = None
    channel.rounds(2)
    assert len(gh.writes) == 1 and ana.get("/api/automatic").json["problem"] is None


def test_one_pr_going_wrong_doesnt_stop_the_others(gh, ana, channel, monkeypatch):
    gh.pr("api", 1)
    gh.pr("api", 2)
    channel.post("api/1", "api/2")
    look = automatic._look
    monkeypatch.setattr(automatic, "_look", lambda key, post: 1 / 0 if key[1] == 1 else look(key, post))
    channel.rounds(3)
    assert done(gh) == [("ana", "reviews", 2, "v1")]
    assert {p["number"]: p["text"][:20] for p in posts(ana)}[1] == "Something went wrong"


def test_the_loop_survives_everything(monkeypatch, caplog):
    fails, seen = [slack.Problem("no"), psycopg.OperationalError("host=secret"), RuntimeError("secret"), None], []

    def look():
        seen.append(1)
        if fails[len(seen) - 1]:
            raise fails[len(seen) - 1]

    class Wake:
        clear = staticmethod(lambda: None)

        @staticmethod
        def wait(seconds):
            assert seconds == 60
            if len(seen) == len(fails):
                raise SystemExit
    monkeypatch.setattr(automatic, "look_around", look)
    monkeypatch.setattr(automatic, "_wake", Wake)
    with pytest.raises(SystemExit):
        automatic._loop()
    assert len(seen) == 4 and "secret" not in caplog.text and "automatic: no" in caplog.text


# --- asking Slack ---------------------------------------------------------------------

@pytest.mark.parametrize("answer, says", [
    ({"ok": False, "error": "not_in_channel"}, "isn't in the channel"), ({"ok": False, "error": "missing_scope"}, "groups:history"),
    ({"ok": False, "error": "invalid_auth"}, "doesn't accept the bot's token"), ({"ok": False, "error": "fatal"}, "Slack says: fatal."),
    (prboard.ApiError(500, "x"), "isn't answering"), (ValueError(), "isn't answering")])
def test_what_slack_says_in_words(monkeypatch, answer, says):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "C1")

    def request(url, headers, **more):
        assert url.startswith("https://slack.com/api/conversations.history?channel=C1&oldest=") and headers["Authorization"] == "Bearer xoxb-test"
        if isinstance(answer, Exception):
            raise answer
        return answer, {}
    monkeypatch.setattr(prboard, "_request", request)
    with pytest.raises(slack.Problem) as e:
        slack.posted()
    assert says in str(e.value) and "xoxb" not in str(e.value)


# --- the page -------------------------------------------------------------------------

def test_without_slack_there_is_no_such_page(gh, member):
    b = member(1, "ana", repo("api"))
    assert b.get("/api/me").json["automatic"] is False and b.get("/api/automatic").status_code == 404


def test_the_switches(gh, member, signed_in, channel):
    b = member(1, "ana", repo("api"))
    page = b.get("/api/automatic").json
    assert b.get("/api/me").json["automatic"] is True
    assert (page["on"], page["merge"], page["channel"], page["problem"]) == (False, False, "#approvals", None)
    assert "It's at most 100 files and 8,000 lines." in page["rules"]

    def switch(on, merge, **more):
        return b.send("POST", "/api/automatic", {"on": on, "merge": merge}, **more)
    assert [(p["on"], p["merge"]) for p in (switch(True, False).json, switch(True, True).json, switch(False, True).json, switch(True, False).json)] == [
        (True, False), (True, True), (False, False), (True, False)]
    assert switch(False, False, origin="https://evil.test").status_code == 403 and b.get("/api/automatic").json["on"]
    for body in (None, [], {"on": True}, {"on": 1, "merge": 0}, {"on": "false", "merge": False}):
        assert b.send("POST", "/api/automatic", body).status_code == 400
    assert signed_in(2, "ben").send("POST", "/api/automatic", {"on": True, "merge": False}).status_code == 422


def test_switching_it_on_again_doesnt_move_the_start(gh, ana):
    since = db.row("SELECT approve_since FROM {s}.people")
    ana.send("POST", "/api/automatic", {"on": True, "merge": True})
    assert db.row("SELECT approve_since FROM {s}.people") == since


def test_a_token_replaced_during_a_look_is_not_blamed(gh, ana, channel, monkeypatch):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()                            # from here on the old token is in memory
    gh.token("ghp_new", 1, "ana", [repo("api")])
    del gh.tokens["ghp_ana"]
    monkeypatch.setattr(automatic, "changed", lambda: None)
    assert ana.send("POST", "/api/token", {"token": "ghp_new"}).status_code == 200
    channel.rounds()
    assert people.token_info({"id": 1})["problem"] is None and gh.writes == []
    channel.rounds(8)
    assert len(gh.writes) == 1


def test_a_new_token_keeps_it_on(gh, ana, channel):
    channel.rounds()
    gh.token("ghp_new", 1, "ana", [repo("api")])
    del gh.tokens["ghp_ana"]
    assert ana.send("POST", "/api/token", {"token": "ghp_new"}).status_code == 200
    gh.pr("api")
    channel.post("api/1")
    channel.rounds(2)
    assert len(gh.writes) == 1 and ana.get("/api/automatic").json["on"]


def test_posts_are_shown_only_to_people_who_can_see_the_repo(gh, ana, member, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    p = posts(ana)[0]
    assert (p["repo"], p["number"], p["title"], p["by"], p["url"]) == ("api", 1, "Change 1", "Cleo", "https://github.com/acme/api/pull/1")
    assert posts(member(2, "ben", repo("web"))) == []
