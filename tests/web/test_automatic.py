"""Approving without a click: only PRs that people link to in the Slack channel."""
import os
import time

import prboard
import psycopg
import pytest
from conftest import repo

from web import automatic, db, net, people, prs, slack


class Channel:
    """The Slack channel as the bot reads it, and a clock that rounds can move forward."""

    def __init__(self):
        self.messages, self.reads, self.error, self.ahead = [], 0, None, 0.0
        self.threads, self.thread_reads, self.thread_error, self.asked_who = [], [], None, 0
        self.replies, self.tries, self.refuses = [], 0, False

    def time(self):
        return time.time() + self.ahead

    def sleep(self, seconds):
        self.ahead += seconds

    def ended(self, pr, ago=0):
        """The last check of this PR ended just now."""
        pr.ended = ago - self.ahead

    def post(self, *links, ago=30, **more):
        """Someone writes a message with links to PRs, given as "api/1"."""
        text = "please " + " ".join(f"<https://github.com/acme/{link.replace('/', '/pull/')}|a link>" for link in links)
        message = {"type": "message", "user": "U1", "text": text, "ts": f"{time.time() - ago:.6f}", **more}
        (self.threads if "thread_ts" in more and "subtype" not in more else self.messages).append(message)
        return message

    def thread(self, m):
        """What is under a message: what the bot has replied, and what people have written there."""
        return [{"user": "UBOT", "ts": r["ts"], "text": r["text"], "thread_ts": m["ts"]} for r in self.replies if r["thread"] == m["ts"]] + [
            r for r in self.threads if r["thread_ts"] == m["ts"]]

    def with_thread(self, m):
        """A message as Slack lists it: only that there are replies, and by whom."""
        under = self.thread(m)
        return {**m, "reply_count": len(under), "latest_reply": under[-1]["ts"], "reply_users": sorted({r["user"] for r in under})} if under else m

    def history(self, oldest, cursor):
        self.reads += 1
        if self.error:
            raise slack.Problem(self.error)
        found, start = [m for m in reversed(self.messages) if float(m["ts"]) >= oldest], int(cursor or 0)
        return {"messages": [self.with_thread(m) for m in found[start:start + 2]], "response_metadata": {"next_cursor": str(start + 2) if start + 2 < len(found) else ""}}

    def call(self, method, write=None, **query):
        """Slack shows a thread, or takes what the bot writes."""
        if method == "auth.test":
            self.asked_who += 1
            return {"user_id": "UBOT"}
        if method == "conversations.replies":
            self.thread_reads.append(query["ts"])
            if self.thread_error:
                raise self.thread_error
            parent = next(m for m in self.messages if m["ts"] == query["ts"])
            return {"messages": [parent, *self.thread(parent)]}
        self.tries += 1
        if self.refuses:
            raise slack.Problem("Slack says: no.")
        assert write["channel"] == "C1"
        if method == "chat.postMessage":
            assert write["unfurl_links"] is False
            self.replies.append({"ts": f"r{len(self.replies) + 1}", "thread": write["thread_ts"], "text": write["text"], "changed": 0})
            return self.replies[-1]
        assert method == "chat.update"
        mine = next(r for r in self.replies if r["ts"] == write["ts"])
        mine.update(text=write["text"], changed=mine["changed"] + 1)
        return mine

    def said(self):
        """The replies without their link."""
        return [r["text"].rpartition(" <")[0] for r in self.replies]

    def rounds(self, n=1, seconds=60):
        """Wait `seconds`, then do all that is due, and what follows from it at once; n times."""
        for _ in range(n):
            self.ahead += seconds
            for _ in range(20):
                automatic._wake.clear()
                automatic.look_around()
                if not automatic._wake.is_set():
                    break
            else:
                raise AssertionError("it doesn't come to rest")


class AtOnce:
    """Does a job in the moment it is submitted."""

    @staticmethod
    def submit(work, *args):
        work(*args)


@pytest.fixture
def channel(monkeypatch):
    c = Channel()
    for name, value in (("SLACK_BOT_TOKEN", "xoxb-test"), ("SLACK_CHANNEL", "C1"), ("SLACK_CHANNEL_NAME", "#approvals")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(slack, "_history", c.history)
    monkeypatch.setattr(slack, "_call", c.call)
    monkeypatch.setattr(slack, "time", c)
    monkeypatch.setattr(slack, "_next", 0.0)
    monkeypatch.setattr(automatic, "time", c)
    monkeypatch.setattr(prs, "time", c)
    monkeypatch.setattr(automatic, "_workers", AtOnce)
    monkeypatch.setattr(automatic, "_replies", AtOnce)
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


OK, HELD, SOON = "\u2705 ", "\u23f8\ufe0f ", "\u23f3 "         # how the bot's replies start


def posts(b):
    return b.get("/api/automatic").json["posts"]


def said(b):
    return posts(b)[0]["text"]


def done(gh):
    return [(who, what, number, data.get("commit_id") or data.get("sha")) for who, what, _, number, data in gh.writes]


# --- when it approves -----------------------------------------------------------------

ON, OFF = dict(on=True, merge=True), dict(on=False, merge=False)


def switches(b):
    s = b.get("/api/me").json["automatic"]
    assert s.pop("channel") == "#approvals"
    return s


def test_nothing_happens_when_nobody_has_it_on(gh, member, channel):
    b = member(1, "ana", repo("api"))
    b.send("POST", "/api/automatic", OFF)
    channel.reads = 0
    gh.pr("api")
    channel.post("api/1", ago=-1)
    channel.rounds(4)
    assert gh.writes == [] and channel.reads == 0 and channel.replies == []
    assert b.get("/api/automatic").json["on"] is False and posts(b) == []


def test_it_is_on_by_default_merging_included(gh, member, channel):
    channel.rounds()                                                   # it has looked who has it on: nobody
    b = member(1, "ana", repo("api"))
    assert switches(b) == {**ON, "chosen": False}                      # so the page says so
    older, p = gh.pr("api", 1), gh.pr("api", 2)
    channel.post("api/1", ago=30)
    channel.post("api/2", ago=-1)
    channel.rounds(4)
    assert done(gh) == [("ana", "reviews", 2, "v1"), ("ana", "merge", 2, "v1")] and (older.state, p.state) == ("OPEN", "MERGED")


def restart():
    """The next question to the database sets up its tables again, as after a deploy, and nothing is in memory."""
    db._ready = False
    people._known.clear()
    automatic._reload()


@pytest.mark.parametrize("chosen", [OFF, dict(on=True, merge=False), ON])
def test_what_someone_has_chosen_stays(gh, member, channel, chosen):
    b = member(1, "ana", repo("api"))
    assert b.send("POST", "/api/automatic", chosen).json["chosen"] is True
    since = db.row("SELECT approve_since, merge_since FROM {s}.people")
    restart()
    assert switches(b) == {**chosen, "chosen": True}
    b.send("POST", "/api/token", {"token": gh.token("ghp_new", 1, "ana", [repo("api")])})
    assert switches(b) == {**chosen, "chosen": True} and db.row("SELECT approve_since, merge_since FROM {s}.people") == since


@pytest.mark.parametrize("before, after", [("NULL, NULL", ON), ("now() - interval '1 day', NULL", dict(on=True, merge=False)), ("now() - interval '1 day', now() - interval '1 day'", ON)])
def test_people_from_before_it_was_the_default(gh, member, channel, before, after):
    b = member(1, "ana", repo("api"))
    db.run("UPDATE {s}.people SET (approve_since, merge_since) = (" + before + ")")
    old = db.row("SELECT approve_since, merge_since FROM {s}.people")
    restart()
    assert switches(b) == {**after, "chosen": False} and [p["login"] for p in automatic._on()] == ["ana"]
    new = db.row("SELECT approve_since, merge_since FROM {s}.people")
    assert new == old if old[0] else new[0] == new[1] > db.row("SELECT now() - interval '1 minute'")[0]


def test_removing_the_token_forgets_the_choice_too(gh, member, channel):
    b = member(1, "ana", repo("api"))
    b.send("POST", "/api/automatic", OFF)
    b.send("DELETE", "/api/token")
    assert switches(b) == {**OFF, "chosen": False} and automatic._on() == []
    b.send("POST", "/api/token", {"token": "ghp_ana"})
    assert switches(b) == {**ON, "chosen": False}


def test_a_posted_link_is_approved_at_once(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1", ago=1)
    channel.rounds(seconds=3)
    assert gh.writes == [("ana", "reviews", "api", 1, {"event": "APPROVE", "commit_id": "v1"})]
    channel.rounds(10)
    assert len(gh.writes) == 1 and said(ana) == "Approved in the name of Ana."
    h = ana.get("/api/history").json["items"]
    assert [(a["login"], a["kind"], a["number"], a["how"], a["despite"]) for a in h] == [("ana", "approve", 1, "automatic", [])]


def test_right_after_its_last_check_another_one_may_start(gh, ana, channel):
    """One job of a workflow is done, and the next one shows up some seconds later."""
    p = gh.pr("api")
    channel.ended(p)
    channel.post("api/1", ago=1)
    channel.rounds(4, seconds=3)
    assert gh.writes == [] and "It's next" in said(ana) and channel.replies == []
    p.checks.append(("deploy", "running", False))
    channel.rounds(4, seconds=6)
    assert gh.writes == [] and "still running: deploy" in said(ana)
    p.checks[-1] = ("deploy", "failed", False)
    channel.ended(p)
    channel.rounds(20, seconds=6)
    assert gh.writes == [] and "failed: deploy" in said(ana)


def test_it_is_approved_15_seconds_after_the_last_check(gh, ana, channel):
    p = gh.pr("api", checks=[("build", "passed", True), ("deploy", "running", False)])
    channel.post("api/1", ago=1)
    channel.rounds(5)
    assert gh.writes == []
    p.checks[-1] = ("deploy", "passed", False)
    channel.ended(p)
    channel.rounds(seconds=6)                   # the light look finds it
    assert gh.writes == [] and "It's next" in said(ana)
    channel.rounds(seconds=8)
    assert gh.writes == []
    channel.rounds(seconds=2)
    assert len(gh.writes) == 1


def test_when_github_says_that_jobs_are_still_to_come(gh, ana, channel):
    p = gh.pr("api", more=True)
    channel.ended(p)
    channel.post("api/1", ago=1)
    channel.rounds(4, seconds=6)
    assert gh.writes == [] and "More of them are about to start" in said(ana)
    p.more = False
    channel.rounds(seconds=6)
    assert len(gh.writes) == 1


def test_a_workflow_that_never_ends_isnt_waited_for_longer_than_50_seconds(gh, ana, channel):
    channel.ended(gh.pr("api", more=True))
    channel.post("api/1", ago=1)
    channel.rounds(8, seconds=6)
    assert gh.writes == []
    channel.rounds(seconds=6)
    assert len(gh.writes) == 1


def test_a_new_version_has_to_pass_again(gh, ana, channel):
    p = gh.pr("api", checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds()
    p.push("v2")
    p.checks = []
    channel.rounds(3, seconds=30)
    assert gh.writes == [] and said(ana) == "No checks have started on it yet."
    p.checks = [("build", "passed", True)]
    channel.ended(p)
    channel.rounds(seconds=6)
    assert gh.writes == []
    channel.rounds(seconds=10)
    assert done(gh) == [("ana", "reviews", 1, "v2")]


def test_a_version_whose_checks_havent_started_isnt_one_without_checks(gh, ana, channel):
    """Also when the site was started again since, and for someone who lets PRs without checks through."""
    own(ana, unchecked=True)
    p = gh.pr("api", hours=0, checks=[])                    # just pushed
    channel.post("api/1", ago=50)
    channel.rounds(3, seconds=30)
    assert gh.writes == [] and channel.replies == [] and said(ana) == "No checks have started on it yet."
    channel.rounds(seconds=31)
    assert len(gh.writes) == 1 and p.head == "v1"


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


@pytest.mark.parametrize("what, why", [
    (dict(by="ana", author="ana"), " Ana raised it."), (dict(author="ana"), " Ana raised it."), (dict(repo="docs"), "")])
def test_never_in_the_name_of_whoever_opened_it_or_may_not(gh, ana, channel, what, why):
    p = gh.pr(**{"repo": "api", **what})
    channel.post(f"{p.repo}/1")
    channel.rounds(7)
    assert gh.writes == [] and said(ana) == f"It needs 1 approval, and nobody with automatic approval on can give one.{why}".replace("Ana", "ana")


def test_commits_of_ones_own_in_it_make_no_difference(gh, member, channel):
    """Dee raised it, from a fork, and Ben has pushed to it. Ben's approval counts, and can be given without a click."""
    for i, login in enumerate(("ana", "ben"), 1):
        b = on(member(i, login, repo("api")), merge=True)
    p = gh.pr("api", by="dee", author="dee", needed=2, approvals=[("ana", "v1")])
    channel.post("api/1")
    channel.rounds()
    assert done(gh)[0] == ("ben", "reviews", 1, "v1") and p.state == "MERGED"
    assert "authors" not in prs.github._ONE and "Your own code in it is fine" in " ".join(b.get("/api/automatic").json["rules"])


# --- what counts as asking ------------------------------------------------------------

def test_a_pr_that_nobody_posted_is_left_alone(gh, ana, channel):
    gh.pr("api", asked=["ana"])
    channel.rounds(4)
    assert gh.writes == [] and gh.asked("OnePR") == 0 and posts(ana) == []


PR = "https://github.com/acme/api/pull/1"


@pytest.mark.parametrize("more", [
    {"subtype": "channel_topic"}, {"subtype": "pinned_item"},
    {"text": "https://github.com/other/api/pull/1"}, {"text": "acme/api#1"}, {"text": None},
    {"text": "https://github.com/acme/api", "blocks": [{"text": "/pull/1"}]}, {"text": "https://github.com/acme/api\n/pull/1"},
    {"text": "look", "attachments": [{"from_url": "https://example.com", "text": f"needs {PR}"}]},             # previews of links
    {"text": "look", "attachments": [{"original_url": "https://example.com", "fields": [{"value": PR}]}]}])
def test_what_isnt_a_posted_link(gh, ana, channel, more):
    gh.pr("api")
    channel.post("api/1", **more)
    channel.rounds(4)
    assert gh.writes == [] and posts(ana) == []


@pytest.mark.parametrize("more", [
    {"subtype": "file_share"}, {"subtype": "thread_broadcast"}, {"text": "https://github.com/ACME/api/pull/1/files look"},
    {"text": "<@U2> <https://github.com/acme/api/pull/1#discussion_r1>"}, {"subtype": "me_message"},
    {"app_id": "A1", "mcp_app": True}, {"app_id": "A1", "bot_id": "B1"}, {"subtype": "bot_message", "user": None, "bot_id": "B1"},   # with, or by, an app
    {"text": "A new PR", "bot_id": "B1", "blocks": [{"type": "actions", "elements": [{"type": "button", "url": PR}]}]},
    {"text": None, "bot_id": "B1", "attachments": [{"title": "A new PR", "title_link": PR}]},
    {"text": "", "attachments": [{"is_msg_unfurl": True, "from_url": "https://acme.slack.com/archives/C2/p1", "text": f"<{PR}>"}]}])   # forwarded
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
    channel.ended(gh.pr("api"))
    channel.post("api/1")
    channel.rounds(seconds=3)
    assert len(posts(ana)) == 1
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
    assert said(b).startswith("Approved in the name of ")


def test_the_forks_owner_counts_when_a_colleague_opened_it(gh, member, channel):
    """Cleo wrote it, Ben opened it for Cleo. With Cleo's own approval, one more is enough."""
    for i, login in enumerate(("ana", "ben", "cleo"), 1):
        on(member(i, login, repo("api")), merge=True)
    p = gh.pr("api", author="ben", needed=2, approvals=[("cleo", "v1")])
    channel.post("api/1")
    channel.rounds()
    assert [d[:2] for d in done(gh)] == [("ana", "reviews"), (gh.writes[1][0], "merge")] and p.state == "MERGED"


def test_the_forks_owner_is_the_last_to_be_asked(gh, member, channel):
    for i, login in enumerate(("cleo", "ana", "ben"), 1):
        on(member(i, login, repo("api")))
    gh.pr("api")
    gh.pr("api", 2, needed=3)
    channel.post("api/1", ago=31)
    channel.post("api/2", ago=30)
    channel.rounds(3)
    assert [who for who, _, number, _ in done(gh) if number == 1] == ["ana"]
    assert [who for who, _, number, _ in done(gh) if number == 2] == ["ben", "ana", "cleo"]


@pytest.mark.parametrize("approvals", [[], [("cleo", "v1")]])
def test_merged_when_nobody_but_the_forks_owner_has_approved_it(gh, member, channel, approvals):
    """One approval is enough here, and nobody else is there to give it. The history says so."""
    b = on(member(1, "cleo", repo("api")), merge=True)
    p = gh.pr("api", approvals=approvals)
    channel.post("api/1")
    channel.rounds(2)
    assert p.state == "MERGED" and channel.said()[-1].endswith("Merged in the name of cleo.")
    merged = b.get("/api/history").json["items"][0]
    assert merged["kind"] == "merge" and merged["ownCode"] and merged["despite"] == ["Only the person who wrote it has approved it."]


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
    channel.ended(gh.pr("api"))
    channel.post("api/1")
    channel.rounds(seconds=3)
    assert stop(ana).status_code == 200
    channel.rounds(4)
    assert gh.writes == []


def test_switched_off_while_the_pr_is_being_read(gh, ana, channel, monkeypatch):
    gh.pr("api")
    channel.post("api/1")
    read = prs.look

    def slow(*args):
        found = read(*args)
        ana.send("POST", "/api/automatic", {"on": False, "merge": False})
        return found
    monkeypatch.setattr(prs, "look", slow)
    channel.rounds(3)
    assert gh.writes == []


def test_not_while_they_are_clicking(gh, ana, channel):
    gh.pr("api")
    channel.post("API/1")
    with prs.one_at_a_time({"id": 1}, "Api", 1):
        channel.rounds(2)
    assert gh.writes == [] and channel.replies == []
    channel.rounds()
    assert len(gh.writes) == 1


@pytest.mark.parametrize("kind, needed", [("approve", 2), ("merge", 0)])
def test_a_click_while_the_pr_is_being_read(gh, member, channel, monkeypatch, kind, needed):
    """What was read just before the click doesn't show it. That must not lead to a second approval, or merge."""
    b = on(member(1, "ana", repo("api")), merge=True)
    gh.pr("api", needed=needed, approvals=[("ben", "v1")])
    channel.post("api/1")
    read, clicked = prs.look, []

    def slow(*args):
        found = read(*args)
        if not clicked:
            clicked.append(1)
            assert b.send("POST", f"/api/prs/api/1/{kind}", {"head": "v1", "seen": []}).status_code == 200
        return found
    monkeypatch.setattr(prs, "look", slow)
    channel.rounds(3)
    whats = [what for _, what, *_ in done(gh)]
    assert whats.count({"approve": "reviews"}.get(kind, kind)) == 1 and whats[-1] == "merge"
    assert [a["how"] for a in b.get("/api/history").json["items"]][-1] == "click"
    assert not any("no longer counts" in text for text in channel.said())


# --- merging --------------------------------------------------------------------------

def test_merging_has_its_own_switch(gh, ana, channel):
    p = gh.pr("api")
    channel.post("api/1")
    channel.rounds(8)
    assert [what for _, what, *_ in done(gh)] == ["reviews"] and p.state == "OPEN"


def test_it_merges_what_is_approved(gh, member, channel):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api")
    channel.post("api/1", ago=1)
    channel.rounds(seconds=3)
    assert p.state == "MERGED" and gh.writes[1] == ("ana", "merge", "api", 1, {"merge_method": "merge", "sha": "v1"})
    assert said(b) == "Approved in the name of Ana. Merged in the name of ana."
    channel.rounds(7)
    assert len(gh.writes) == 2
    assert [(a["kind"], a["how"]) for a in b.get("/api/history").json["items"]] == [("merge", "automatic"), ("approve", "automatic")]


def test_it_waits_for_approvals_nobody_can_give_automatically(gh, member, channel):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", needed=2)
    channel.post("api/1")
    channel.rounds(8)
    assert done(gh) == [("ana", "reviews", 1, "v1")] and said(b) == (
        "Approved in the name of Ana. It needs 1 more approval, and nobody else with automatic approval on can give one.")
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


def test_another_merge_into_the_branch_came_first(gh, member, channel, monkeypatch):
    """GitHub says so when two are merged at the same time. That's no refusal: it is tried again in a moment."""
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", approvals=[("ben", "v1")])
    channel.post("api/1")
    real, times = gh.request, []

    def request(url, *args, **more):
        if url.endswith("/merge") and len(times) < 5:
            times.append(channel.ahead)
            raise prs.ApiError(405, "Base branch was modified. Review and try the merge again.")
        return real(url, *args, **more)
    monkeypatch.setattr(prs.github, "request", request)
    channel.rounds(70, seconds=1)
    assert p.state == "MERGED" and [t - times[0] for t in times] == [0, 2, 6, 14, 30]
    assert [a["kind"] for a in b.get("/api/history").json["items"]] == ["merge"]
    assert db.row("SELECT count(*) FROM {s}.actions") == (1,)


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
    (lambda p: p.push("v2"), "The approval it got no longer counts.")])
def test_what_changes_while_it_is_approved_is_not_merged(gh, member, channel, monkeypatch, change, says):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api")
    channel.post("api/1")
    read = prs.look

    def then_change(*args):
        found = read(*args)
        monkeypatch.setattr(prs, "look", read)
        change(p)
        return found
    monkeypatch.setattr(prs, "look", then_change)
    channel.rounds()
    assert [what for _, what, *_ in done(gh)] == ["reviews"] and says in said(b)


# --- everyone's own rules -------------------------------------------------------------

STANDARD = dict(failing=[], files=100, lines=8000, unchecked=False, sensitive=False, skip=[])


def own(b, **changes):
    """Change some of this person's rules."""
    r = b.send("POST", "/api/automatic/rules", {**b.get("/api/automatic").json["own"], **changes})
    assert r.status_code == 200, r.json
    return r.json


def test_only_what_someone_changes_is_their_own(gh, ana, channel, monkeypatch):
    monkeypatch.setenv("IGNORED_CHECKS", "budget, guard*")
    page = ana.get("/api/automatic").json
    assert page["own"] == page["default"] == {**STANDARD, "failing": ["budget", "guard*"]}
    page = own(ana, lines=500, skip=[" DOCS ", "docs", ""])
    assert page["own"] == {**page["default"], "lines": 500, "skip": ["docs"]}
    assert db.row("SELECT rules FROM {s}.people") == ({"lines": 500, "skip": ["docs"]},)
    monkeypatch.setenv("IGNORED_CHECKS", "lint")
    ana.send("POST", "/api/token", {"token": gh.token("ghp_new", 1, "ana", [repo("api"), repo("docs")])})
    assert ana.get("/api/automatic").json["own"] == {**STANDARD, "failing": ["lint"], "lines": 500, "skip": ["docs"]}
    assert own(ana, **STANDARD)["own"] == STANDARD and db.row("SELECT rules FROM {s}.people") == ({"failing": []},)


def test_the_rules_in_words(gh, ana, channel):
    says = own(ana, failing=["lint*", "budget"], files=1, lines=12000, unchecked=True, sensitive=True, skip=["docs", "api"])["rules"]
    assert says[1] == ("At least one check passed, or none ran at all, and none failed. "
                       "These may fail where the branch doesn't require them: lint*, budget.")
    assert says[3] == "It's at most 1 file and 12,000 lines." and "only merged, once people have approved it" in says[4]
    assert says[6] == "It isn't in docs, api." and "none failed that the branch requires." in own(ana, failing=["*"])["rules"][1]


@pytest.mark.parametrize("pr, rule, despite", [
    (dict(checks=[("build", "passed", True), ("lint", "failed", False)]), dict(failing=["li*"]), "1 check failed: lint."),
    (dict(checks=[("build", "passed", True), ("lint [js]", "failed", False)]), dict(failing=["lint [js]"]), "1 check failed: lint [js]."),
    (dict(size=(2, 9000)), dict(lines=9000), "It's big: 2 files, 9,000 lines."),
    (dict(checks=[]), dict(unchecked=True), "No checks ran on it."),
    (dict(checks=[("build", "skipped", False)]), dict(unchecked=True), "No checks ran on it."),
])
def test_what_someone_lets_through(gh, member, channel, pr, rule, despite):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", **pr)
    channel.post("api/1")
    channel.rounds(4)
    assert gh.writes == [] and channel.said()[0].startswith(HELD)
    own(b, **rule)                              # it is looked at again at once, and then in a minute
    channel.rounds(3)
    assert p.state == "MERGED" and channel.said()[1:] == [f"{OK}Approved in the name of Ana. Merged in the name of ana."]
    assert [a["despite"] for a in b.get("/api/history").json["items"]] == [[despite], [despite]]


@pytest.mark.parametrize("rule, says", [
    (dict(files=1), "Not approved automatically. It's big: 2 files, 20 lines."), (dict(lines=19), "Not approved automatically. It's big: 2 files, 20 lines."),
    (dict(failing=[]), "Not approved automatically. 1 check failed: budget."), (dict(skip=["Api"]), "Nobody has automatic approval on for api.")])
def test_what_someone_keeps_out(gh, member, channel, monkeypatch, rule, says):
    monkeypatch.setenv("IGNORED_CHECKS", "budget")
    b = on(member(1, "ana", repo("api")), merge=True)
    own(b, **rule)
    p = gh.pr("api", size=(2, 20), checks=[("build", "passed", True), ("budget", "failed", False)])
    channel.post("api/1")
    channel.rounds(6)
    assert gh.writes == [] and channel.said() == [HELD + says]
    automatic._posts.clear()                    # as after a restart
    automatic._reload()
    channel.rounds(6)
    assert len(channel.replies) == 1
    own(b, **STANDARD | {"failing": ["budget"]})
    channel.rounds(4)
    assert p.state == "MERGED"


@pytest.mark.parametrize("pr", [
    dict(base="master"), dict(draft=True), dict(status="DIRTY"), dict(changes=["cy"]), dict(kind="Bot"), dict(association="NONE"),
    dict(labels=["WIP"]), dict(size=(101, 20)), dict(checks=[("build", "failed", True), ("lint", "passed", False)]),
    dict(checks=[("build", "running", False)]), dict(expected=["e2e"]), dict(hidden=["failed"]), dict(checks=[("lint", "failed", False)]),
    dict(checks=[("docs", "skipped", False)], hidden=["failed"]), dict(files=["package.json"], approvals=[]), dict(files=["package.json"], approvals=[("ben", "v0")]),
    dict(by="ana", author="ana", approvals=[]), dict(author="ana", approvals=[])])
def test_what_nobody_can_let_through(gh, member, channel, pr):
    b = on(member(1, "ana", repo("api")), merge=True)
    own(b, failing=["*"], lines=100000, unchecked=True, sensitive=True)
    gh.pr("api", **{"approvals": [("ben", "v1")], **pr})
    channel.post("api/1")
    channel.rounds(8)
    assert gh.writes == []


def test_sensitive_files_are_merged_once_people_have_approved(gh, member, channel):
    b = on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", files=["package.json"], needed=2, approvals=[("ben", "v1")])
    channel.post("api/1")
    own(b, sensitive=True)
    channel.rounds(6)
    assert gh.writes == [] and channel.said() == [f"{HELD}Not approved automatically. It changes sensitive files: package.json."]
    p.approvals.append(("cy", "v1"))
    channel.rounds(8)
    assert done(gh) == [("ana", "merge", 1, "v1")] and channel.said()[1:] == [f"{OK}Approved by Ben, Cy. Merged in the name of ana."]
    assert b.get("/api/history").json["items"][0]["despite"] == ["It changes sensitive files: package.json."]


@pytest.fixture
def two(gh, member, channel):
    """Ana goes by the defaults, Ben lets lint fail. Both have merging on."""
    ana, ben = on(member(1, "ana", repo("api")), merge=True), on(member(2, "ben", repo("api")), merge=True)
    own(ben, failing=["lint"])
    return ana, ben


RED = [("build", "passed", True), ("lint", "failed", False)]


def test_everyone_goes_by_their_own_rules(gh, two, channel):
    p = gh.pr("api", needed=2, checks=RED)
    channel.post("api/1")
    channel.rounds(8)
    assert done(gh) == [("ben", "reviews", 1, "v1")]
    assert channel.said() == [f"{OK}Approved in the name of Ben. It needs 1 more approval, and nobody else with automatic approval on can give one."]
    p.approvals.append(("cy", "v1"))
    channel.rounds(8)
    assert done(gh)[1:] == [("ben", "merge", 1, "v1")]


def test_different_rules_that_both_let_it_through(gh, two, channel):
    p = gh.pr("api", needed=2)
    channel.post("api/1")
    channel.rounds(3)
    assert sorted(done(gh)[:2]) == [("ana", "reviews", 1, "v1"), ("ben", "reviews", 1, "v1")] and p.state == "MERGED"


def test_it_says_what_is_over_first(gh, two, channel):
    p = gh.pr("api", checks=[("build", "running", True), ("lint", "failed", False)])
    channel.post("api/1")
    channel.rounds(2)
    assert channel.said() == [f"{SOON}1 check is still running: build."]
    p.checks[0] = ("build", "passed", True)
    channel.rounds()
    assert done(gh) == [("ben", "reviews", 1, "v1"), ("ben", "merge", 1, "v1")]


def test_nobody_can_merge_it_under_their_rules(gh, two, channel):
    gh.pr("api", files=["package.json"], approvals=[("cy", "v1")])
    channel.post("api/1")
    channel.rounds(8)
    assert gh.writes == [] and channel.said() == [f"{HELD}Approved by Cy. Not merged automatically. It changes sensitive files: package.json."]


def test_what_keeps_one_from_merging_isnt_said_when_another_could(gh, two, channel):
    """The failed check is fine for Ben. What's left is that GitHub doesn't allow it."""
    gh.pr("api", checks=RED, approvals=[("cy", "v1")], status="BLOCKED")
    channel.post("api/1")
    channel.rounds(3)
    assert gh.writes == [] and channel.said() == [f"{OK}Approved by Cy. It can't be merged yet: a rule on uat is blocking it."]


def test_every_warning_of_a_click_counts():
    checks = dict(failed=[], running=[], missing=[], passed=1)
    pr = dict(checks=checks, files=1, lines=1, warnings=dict(approve=["A."], merge=["B."]))
    assert automatic._warnings(pr, "merge", automatic._rules()) == (["A.", "B."], [])
    assert automatic._warnings(pr, "approve", automatic._rules()) == (["A."], [])


@pytest.mark.parametrize("approvals", [[], [("cy", "v1")]])
@pytest.mark.parametrize("same", [False, True])
def test_someone_whose_answer_is_missing(gh, two, channel, monkeypatch, approvals, same):
    """GitHub doesn't answer one of them. What holds it back for them is known only when the other one has the same rules."""
    if same:
        own(two[1], failing=[])
    silent = "ghp_ana" if same else "ghp_ben"             # Ana is asked first
    gh.pr("api", checks=RED, approvals=approvals)
    real = gh.request

    def request(url, token=None, *args, **more):
        if token == silent and ("OnePR" in str(args) or "Permission" in str(args)):
            raise prs.ApiError(502, "down")
        return real(url, token, *args, **more)
    monkeypatch.setattr(prs.github, "request", request)
    channel.post("api/1")
    channel.rounds(3)
    assert gh.writes == [] and bool(channel.replies) == same and (same or said(two[0]) == automatic._AGAIN)
    monkeypatch.setattr(prs.github, "request", real)
    channel.rounds(3)
    assert bool(gh.writes) != same


def test_a_repo_is_left_out_however_the_link_spells_it(gh, member, channel):
    b = on(member(1, "ana", repo("Web")))
    assert own(b, skip=["web"])["own"]["skip"] == ["Web"]
    channel.post("WEB/1")
    channel.rounds(2)
    assert channel.said() == [f"{HELD}Nobody has automatic approval on for WEB."] and gh.asked("OnePR") == 0


def test_one_pr_however_the_links_spell_it(gh, ana, channel):
    gh.pr("api")
    channel.post("API/1", ago=40)
    channel.post("Api/1")
    channel.rounds(3)
    assert len(gh.writes) == 1 and len(channel.replies) == 1 and gh.writes[0][2] == "api"
    assert [p["repo"] for p in posts(ana)] == ["api"] and "/#prs/api/1|" in channel.replies[0]["text"]


def test_when_nobody_merges_it_is_done_with_the_last_approval(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.rounds(4)
    asked = gh.asked("OnePR")
    channel.rounds(10)
    assert said(ana) == "Approved in the name of Ana." and gh.asked("OnePR") == asked


def test_github_is_asked_once_for_people_with_the_same_rules(gh, member, channel):
    for i, who in enumerate(("ana", "ben", "cy"), 1):
        on(member(i, who, repo("api")), merge=True)
    gh.pr("api", checks=RED)
    channel.post("api/1")
    channel.rounds()
    assert gh.asked("OnePR") == 1


@pytest.mark.parametrize("change, says", [
    (dict(skip=["docs", "nowhere"]), "You can't see a repo called nowhere."), (dict(files=0), "1 to 100 files"), (dict(files=101), "1 to 100 files"),
    (dict(lines=0), "1 to 100,000 lines"), (dict(lines=100001), "1 to 100,000 lines"), (dict(failing=["x" * 101]), "too long"),
    (dict(failing=[f"c{i}" for i in range(51)]), "too many")])
def test_rules_that_make_no_sense(gh, ana, channel, change, says):
    r = ana.send("POST", "/api/automatic/rules", {**STANDARD, **change})
    assert r.status_code == 422 and says in r.json["message"] and ana.get("/api/automatic").json["own"] == STANDARD


@pytest.mark.parametrize("body", [
    None, [], {}, {"files": 5}, {**STANDARD, "files": "5"}, {**STANDARD, "files": True}, {**STANDARD, "files": 1.5}, {**STANDARD, "unchecked": 1},
    {**STANDARD, "skip": "api"}, {**STANDARD, "failing": [1]}, {**STANDARD, "more": 1}])
def test_rules_that_are_incomplete(gh, ana, channel, body):
    assert ana.send("POST", "/api/automatic/rules", body).status_code == 400


# --- replying in Slack ----------------------------------------------------------------

def test_it_replies_in_the_thread_under_the_link(gh, ana, channel):
    gh.pr("api", needed=2)
    message = channel.post("api/1", ago=1)
    channel.rounds(seconds=3)
    text = f"{OK}Approved in the name of Ana. It needs 1 more approval, and nobody else with automatic approval on can give one."
    link = f"<{os.environ['PUBLIC_URL']}/#prs/api/1|Open it on Evaluate PR>"
    assert channel.replies == [{"ts": "r1", "thread": message["ts"], "text": f"{text} {link}", "changed": 1}]
    channel.rounds(12)
    assert channel.said() == [text] and channel.replies[0]["changed"] == 1


def test_waiting_is_said_first_and_the_outcome_in_a_new_reply(gh, ana, channel):
    p = gh.pr("api", checks=[("build", "running", True), ("lint", "running", False)])
    channel.post("api/1")
    channel.rounds()
    assert channel.said() == [f"{SOON}2 checks are still running: build, lint."]
    p.checks[1] = ("lint", "passed", False)
    channel.rounds()
    assert channel.said() == [f"{SOON}1 check is still running: build."]
    p.checks[0] = ("build", "failed", True)
    channel.rounds()
    assert channel.said()[1:] == [f"{HELD}Not approved automatically. 1 check failed: build."]
    p.checks[0] = ("build", "running", True)                       # someone starts it again
    channel.rounds(6)
    assert len(channel.replies) == 2 and "still running" in said(ana)
    p.checks[0] = ("build", "passed", True)
    channel.rounds(4)
    assert channel.said()[2:] == [f"{OK}Approved in the name of Ana."]


def test_a_failed_check_is_not_waited_for(gh, ana, channel):
    gh.pr("api", checks=[("build", "running", True), ("lint", "failed", False)])
    channel.post("api/1")
    channel.rounds()
    assert channel.said() == [f"{HELD}Not approved automatically. 1 check failed: lint. 1 check is still running: build."]


def test_a_restart_repeats_no_reply(gh, ana, channel):
    gh.pr("api", needed=2)
    gh.pr("api", 2, base="master")
    channel.post("api/1")
    channel.post("api/2")
    channel.rounds(8)
    assert len(channel.replies) == 2
    before = [dict(r) for r in channel.replies]
    automatic._posts.clear()
    automatic._reload()
    channel.rounds(8)
    assert channel.replies == before and "in the name of Ana" in " ".join(p["text"] for p in posts(ana))


@pytest.mark.parametrize("what, ago", [(dict(state="MERGED"), 30), (dict(state="CLOSED"), 30), (dict(), 600), (dict(status="UNKNOWN"), 30)])
def test_when_there_is_nothing_to_say(gh, ana, channel, what, ago):
    gh.pr("api", **what)
    channel.post("api/1", ago=ago)
    channel.rounds(8)
    assert channel.replies == []


def test_checks_get_time_to_start(gh, ana, channel):
    p = gh.pr("api", checks=[], hours=0)                    # raised just now
    channel.post("api/1", ago=0)
    channel.rounds()
    assert channel.replies == [] and said(ana) == "No checks have started on it yet."
    p.checks = [("build", "passed", True)]
    channel.rounds()
    assert channel.said() == [f"{OK}Approved in the name of Ana."]
    gh.pr("api", 2, checks=[], hours=0)
    gh.pr("api", 3, checks=[])                              # two hours ago
    channel.post("api/2", ago=-120)
    channel.post("api/3", ago=-121)
    channel.rounds()
    assert channel.said()[1:] == [f"{HELD}Not approved automatically. No checks ran on it."] * 2


def test_the_name_of_a_file_cant_call_everyone(gh, ana, channel):
    gh.pr("api", files=["<!channel>&/package.json"])
    channel.post("api/1")
    channel.rounds()
    assert "files: &lt;!channel&gt;&amp;/package.json. <https://" in channel.replies[0]["text"]


def test_several_links_in_one_message(gh, ana, channel):
    gh.pr("api")
    gh.pr("api", 2, base="master")
    message = channel.post("api/1", "api/2")
    channel.rounds(2)
    assert sorted(channel.said()) == [f"{HELD}api #2: Not approved automatically. It goes into master, not uat.", f"{OK}api #1: Approved in the name of Ana."]
    assert {r["thread"] for r in channel.replies} == {message["ts"]}


def test_a_link_from_a_thread_that_was_also_sent_to_the_channel(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1", subtype="thread_broadcast", thread_ts="12.345600")
    channel.rounds(2)
    assert [r["thread"] for r in channel.replies] == ["12.345600"]


def test_a_link_that_is_posted_again_gets_its_own_reply(gh, ana, channel):
    p = gh.pr("api", needed=2)
    first = channel.post("api/1")
    channel.rounds(3)
    p.push("v2")
    channel.rounds(8)
    assert channel.said()[1:] == [f"{HELD}The approval it got no longer counts. Post the link again for a new one."]
    second = channel.post("api/1", ago=-660)
    channel.rounds(4)
    assert [r["thread"] for r in channel.replies] == [first["ts"], first["ts"], second["ts"]] and channel.said()[2].startswith(f"{OK}Approved in the name of")


def test_who_approved_it(gh, member, channel):
    b = on(member(1, "ana", repo("api")))
    p = gh.pr("api", needed=3, approvals=[("ben", "v1"), ("old", "v0")])
    channel.post("api/1")
    channel.rounds(9)
    assert said(b).startswith("Approved in the name of Ana and by Ben. It needs 1 more approval,")
    p.approvals.append(("cy", "v1"))
    channel.rounds(6)
    assert said(b) == "Approved in the name of Ana and by Ben, Cy."


@pytest.mark.parametrize("merge, says", [
    (True, f"{HELD}Approved by Ben. Not merged automatically. It changes sensitive files: package.json."), (False, f"{OK}Approved by Ben.")])
def test_what_people_have_approved_with_a_click(gh, member, channel, merge, says):
    on(member(1, "ana", repo("api")), merge=merge)
    gh.pr("api", approvals=[("ben", "v1")], files=["package.json"])
    channel.post("api/1")
    channel.rounds(7)
    assert gh.writes == [] and channel.said() == [says]


def test_slack_not_taking_a_reply_stops_nothing(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.refuses = True
    channel.rounds(4)
    assert len(gh.writes) == 1 and channel.replies == []
    channel.refuses = False
    channel.rounds(4)
    assert channel.said() == [f"{OK}Approved in the name of Ana."]


def test_a_reply_is_tried_again_soon_and_then_less_and_less(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    channel.refuses, when = True, []
    for second in range(0, 1500, 3):
        before = channel.tries
        channel.rounds(seconds=3)
        when += [second] * (channel.tries - before)
    assert when == [0, 0, 15, 75, 315, 1275]                # "Approved", and then the same with what is left to do
    channel.refuses = False
    channel.rounds(100)
    assert channel.replies == []


def test_when_slack_says_how_long_to_wait(gh, ana, channel, monkeypatch):
    gh.pr("api", base="master")
    channel.post("api/1")
    write, tries = channel.call, []

    def busy(*args):
        tries.append(channel.ahead)
        if len(tries) < 9:
            raise slack.Problem("Slack isn't answering right now.", 30)
        return write(*args)
    monkeypatch.setattr(slack, "_call", busy)
    channel.rounds(100, seconds=3)
    assert len(channel.replies) == 1 and [b - a for a, b in zip(tries, tries[1:])] == [30] * 8


# --- when something is down -----------------------------------------------------------

def test_github_not_answering_is_waited_out(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    gh.down = 502
    channel.rounds(3)
    assert gh.writes == [] and said(ana) == automatic._AGAIN and channel.replies == []
    gh.down = None
    channel.rounds(2)
    assert len(gh.writes) == 1


def test_github_not_answering_for_a_moment_costs_two_seconds(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1")
    gh.down = 502
    channel.rounds(seconds=3)
    gh.down = None
    channel.rounds(seconds=1)
    assert gh.writes == []
    channel.rounds(seconds=1)
    assert len(gh.writes) == 1


def test_github_not_answering_for_long_is_asked_less_and_less(gh, ana, channel):
    gh.pr("api")
    channel.post("api/1", ago=1)
    gh.down = 502
    channel.rounds(300, seconds=1)
    asked = [call for call in gh.calls if call[0] == "POST" and "OnePR" in str(call[2])]
    assert len(asked) == 9                      # after 2, 4, 8, 16, 32 seconds, and then once a minute


def test_a_pr_that_nobody_can_open(gh, ana, channel):
    channel.post("secret/1")
    channel.rounds(2)
    assert channel.said() == ["\u23f8\ufe0f Nobody with automatic approval on can open it."]


def test_a_saved_token_that_cant_be_opened_any_more(gh, member, channel, monkeypatch):
    """The key on the server was replaced: only people who have added a token since are left."""
    on(member(1, "ana", repo("api")))
    monkeypatch.setenv("TOKEN_KEY", "bm90IHRoZSBrZXkgZnJvbSBiZWZvcmUsIDMyIGJ5dGU=")
    on(member(2, "ben", repo("api")))
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    assert [who for who, *_ in done(gh)] == ["ben"] and [p["login"] for p in automatic._on()] == ["ben"]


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


@pytest.mark.parametrize("what", ["reviews", "merge"])
def test_what_may_or_may_not_have_gone_through_is_looked_at_again(gh, member, channel, what):
    on(member(1, "ana", repo("api")), merge=True)
    p = gh.pr("api", approvals=[("ben", "v1")] if what == "merge" else [])
    gh.broken[what] = [502]
    channel.post("api/1")
    channel.rounds(seconds=3)
    assert db.row("SELECT done FROM {s}.actions") == (False,) and channel.replies == []
    channel.rounds(seconds=1)
    assert p.state == "OPEN"
    channel.rounds(seconds=1)                   # 2 seconds later, and not in 5 minutes
    assert p.state == "MERGED" and channel.said()[-1].startswith(OK)


def test_slack_not_answering(gh, ana, channel):
    channel.ended(gh.pr("api"))
    channel.post("api/1")
    channel.rounds(seconds=3)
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
    fails = [slack.Problem("no"), slack.Problem("slow down", 40), psycopg.OperationalError("host=secret"), RuntimeError("secret"), None]
    seen, waits = [], []

    def look():
        seen.append(1)
        if fails[len(seen) - 1]:
            raise fails[len(seen) - 1]
        return 3

    class Wake:
        clear = staticmethod(lambda: None)

        @staticmethod
        def wait(seconds):
            waits.append(seconds)
            if len(seen) == len(fails):
                raise SystemExit
    monkeypatch.setattr(automatic, "look_around", look)
    monkeypatch.setattr(automatic, "_wake", Wake)
    with pytest.raises(SystemExit):
        automatic._loop()
    assert waits == [15, 40, 15, 15, 3] and "secret" not in caplog.text and "automatic: no" in caplog.text


# --- asking Slack ---------------------------------------------------------------------

@pytest.mark.parametrize("answer, says", [
    ({"ok": False, "error": "not_in_channel"}, "isn't in the channel"), ({"ok": False, "error": "missing_scope"}, "groups:history"),
    ({"ok": False, "error": "invalid_auth"}, "doesn't accept the bot's token"), ({"ok": False, "error": "fatal"}, "Slack says: fatal."),
    (prboard.ApiError(500, "x"), "isn't answering"), (net.SlowDown(429, "x", 7), "isn't answering")])
def test_what_slack_says_in_words(monkeypatch, answer, says):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "C1")

    def request(method, url, headers, **more):
        assert url.startswith("https://slack.com/api/conversations.history?channel=C1&oldest=") and headers["Authorization"] == "Bearer xoxb-test"
        assert method == "GET" and more["again"] is True
        if isinstance(answer, Exception):
            raise answer
        return answer, {}
    monkeypatch.setattr(net, "ask", request)
    with pytest.raises(slack.Problem) as e:
        slack.posted()
    assert says in str(e.value) and "xoxb" not in str(e.value)


def test_how_slack_is_asked_to_write(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "C1")
    asked = []

    def request(method, url, headers, data, timeout, again):
        assert again is False                   # or a message could be there twice
        asked.append((url.rstrip("?"), headers["Authorization"], method, data))
        return {"ok": True, "ts": "2.0"}, {}
    monkeypatch.setattr(net, "ask", request)
    assert slack.reply("1.0", "hi") == slack.reply("1.0", "hello", "2.0") == "2.0"
    assert asked == [
        ("https://slack.com/api/chat.postMessage", "Bearer xoxb-test", "POST",
         {"channel": "C1", "text": "hi", "thread_ts": "1.0", "unfurl_links": False, "unfurl_media": False}),
        ("https://slack.com/api/chat.update", "Bearer xoxb-test", "POST", {"channel": "C1", "text": "hello", "ts": "2.0"})]


# --- the page -------------------------------------------------------------------------

def test_without_slack_there_is_no_such_page(gh, member):
    b = member(1, "ana", repo("api"))
    assert b.get("/api/me").json["automatic"] is None and b.get("/api/automatic").status_code == 404


def test_the_switches(gh, member, signed_in, channel):
    b = member(1, "ana", repo("api"))
    page = b.get("/api/automatic").json
    assert (page["on"], page["merge"], page["chosen"], page["channel"], page["problem"]) == (True, True, False, "#approvals", None)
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
    channel.ended(gh.pr("api"))
    channel.post("api/1")
    channel.rounds(seconds=3)                   # from here on the old token is in memory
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
