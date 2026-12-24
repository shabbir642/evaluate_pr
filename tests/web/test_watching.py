"""How the channel is read, and how PRs that wait for something are kept an eye on, without asking for more than needed."""
import time

import pytest
from conftest import repo
from test_automatic import HELD, OK, SOON, done, on, own, posts, said  # noqa: F401
from test_automatic import ana, channel  # noqa: F401  (fixtures)

from web import automatic, db, github, people, prs, slack


def reads(channel, monkeypatch):
    """From now on: for every read of the channel, how many seconds of it."""
    out, real = [], slack._history

    def history(oldest, cursor):
        out.append(round(channel.time() - oldest))
        return real(oldest, cursor)
    monkeypatch.setattr(slack, "_history", history)
    return out


# --- the channel ------------------------------------------------------------------------

def test_mostly_only_new_messages_are_read(gh, ana, channel, monkeypatch):  # noqa: F811
    gh.pr("api", base="master")
    channel.post("api/1", ago=600)
    seen = reads(channel, monkeypatch)
    channel.rounds(21, seconds=3)
    day = 24 * 3600
    assert seen[0] == day and seen.count(day) == 2 and len(seen) == 21           # the whole day once a minute
    assert all(600 < s < 700 for s in seen[1:] if s != day)                      # else since the newest message


def test_not_more_often_than_slack_allows(gh, ana, channel, monkeypatch):  # noqa: F811
    seen = reads(channel, monkeypatch)
    channel.rounds(60, seconds=1)
    assert len(seen) <= 21


def test_a_new_link_is_seen_at_the_next_look(gh, ana, channel):  # noqa: F811
    channel.rounds()
    gh.pr("api")
    channel.post("api/1", ago=-channel.ahead)
    channel.rounds(seconds=3)
    assert done(gh) == [("ana", "reviews", 1, "v1")]


def test_a_link_that_is_added_to_a_message_later(gh, ana, channel):  # noqa: F811
    message = channel.post(ago=30)
    channel.post(ago=5)                                 # so that it's too old for the quick looks
    channel.rounds(2, seconds=3)
    gh.pr("api")
    message["text"] = "https://github.com/acme/api/pull/1"
    channel.rounds(4, seconds=3)
    assert gh.writes == []
    channel.rounds(16, seconds=3)
    assert len(gh.writes) == 1


def test_messages_that_show_up_in_another_order(gh, ana, channel):  # noqa: F811
    channel.post(ago=10)
    channel.rounds(seconds=3)
    gh.pr("api")
    channel.post("api/1", ago=12)
    channel.rounds(seconds=3)
    assert len(gh.writes) == 1


def test_a_link_in_a_thread(gh, ana, channel):  # noqa: F811
    parent = channel.post(ago=40)
    channel.rounds(seconds=3)
    gh.pr("api")
    reply = channel.post("api/1", ago=-channel.ahead, thread_ts=parent["ts"])
    channel.rounds(21, seconds=3)
    assert done(gh) == [("ana", "reviews", 1, "v1")]
    assert [(r["thread"], r["text"].partition(" <")[0]) for r in channel.replies] == [(parent["ts"], f"{OK}Approved in the name of Ana.")]
    channel.threads.remove(reply)                       # taking it back works as in the channel
    channel.rounds(21, seconds=3)
    assert posts(ana) == []


def test_a_thread_is_read_only_when_someone_has_written_there(gh, ana, channel):  # noqa: F811
    gh.pr("api", base="master")
    parent = channel.post("api/1")
    channel.rounds(3)
    assert len(channel.replies) == 1 and channel.thread_reads == []           # only the bot has
    channel.post(ago=5, thread_ts=parent["ts"])
    channel.rounds(3)
    assert channel.thread_reads == [parent["ts"]]
    channel.post(ago=4, thread_ts=parent["ts"], app_id="A1")
    channel.rounds(3)
    assert channel.thread_reads == [parent["ts"]] * 2 and channel.asked_who <= 1
    slack.forget()
    channel.rounds()
    assert channel.thread_reads == [parent["ts"]] * 3


def test_what_the_bot_itself_writes_asks_for_nothing(gh, ana, channel):  # noqa: F811
    parent = channel.post(ago=40)
    channel.post(ago=20, thread_ts=parent["ts"])
    channel.replies.append({"ts": "r1", "thread": parent["ts"], "text": "https://github.com/acme/api/pull/1", "changed": 0})
    gh.pr("api")
    channel.rounds(3)
    assert channel.thread_reads and gh.writes == [] and posts(ana) == []


@pytest.mark.parametrize("wait", [0, 100])
def test_a_thread_that_cant_be_read_stops_nothing(gh, ana, channel, wait):  # noqa: F811
    old, new = channel.post(ago=50), channel.post(ago=40)
    for parent in (old, new):
        channel.post(ago=30, thread_ts=parent["ts"])
    gh.pr("api")
    gh.pr("api", 2)
    channel.post("api/2", ago=20, thread_ts=old["ts"])
    channel.post("api/1", ago=20)
    channel.thread_error = slack.Problem("Slack isn't answering right now.", wait)
    channel.rounds(seconds=3)
    assert done(gh) == [("ana", "reviews", 1, "v1")] and len(channel.thread_reads) == 1       # the other one isn't even tried
    assert ana.get("/api/automatic").json["problem"] is None
    channel.thread_error = None
    channel.rounds(20, seconds=3)
    assert len(gh.writes) == (1 if wait else 2)                                               # as long as Slack wants
    channel.rounds(20, seconds=3)
    assert len(gh.writes) == 2


def test_a_thread_that_cant_be_read_again_stays_as_it_was(gh, ana, channel):  # noqa: F811
    parent = channel.post(ago=40)
    gh.pr("api", base="master")
    channel.post("api/1", ago=30, thread_ts=parent["ts"])
    channel.rounds(2)
    channel.thread_error = slack.Problem("Slack says: no.")
    channel.post(ago=5, thread_ts=parent["ts"])
    channel.rounds(2)
    assert len(channel.thread_reads) > 1 and [p["number"] for p in ana.get("/api/automatic").json["posts"]] == [1]


def test_threads_are_forgotten_after_a_day(gh, ana, channel):  # noqa: F811
    parent = channel.post(ago=40)
    channel.post(ago=30, thread_ts=parent["ts"])
    channel.rounds()
    assert list(slack._threads) == [parent["ts"]]
    channel.ahead += 24 * 3600
    channel.rounds()
    assert slack._threads == {}


def test_new_replies_are_a_second_apart(channel):  # noqa: F811
    began = channel.time()
    ids = [slack.reply("1.0", f"text {n}") for n in range(4)]
    assert 2.9 < channel.time() - began < 3.5 and len(set(ids)) == 4
    slack.reply("1.0", "other words", ids[0])               # Slack counts these on their own
    assert channel.time() - began < 3.5


def test_the_same_link_again_counts_from_then_on(gh, ana, channel):  # noqa: F811
    gh.pr("api", needed=2)
    first = channel.post("api/1", ago=40)
    channel.rounds(seconds=3)
    second = channel.post("api/1", ago=-channel.ahead)
    channel.rounds(seconds=3)
    assert [r["thread"] for r in channel.replies] == [first["ts"], second["ts"]]


def test_after_a_problem_everything_is_read_as_before(gh, ana, channel):  # noqa: F811
    channel.rounds()
    gh.pr("api")
    channel.error = "Slack says: no."
    with pytest.raises(slack.Problem):
        channel.rounds(seconds=3)
    channel.post("api/1", ago=-channel.ahead)
    channel.error = None
    channel.rounds(seconds=3)
    assert len(gh.writes) == 1 and ana.get("/api/automatic").json["problem"] is None


def test_slack_isnt_asked_while_it_wants_to_be_left_alone(gh, ana, channel, monkeypatch):  # noqa: F811
    asked = []

    def busy(oldest, cursor):
        asked.append(channel.ahead)
        raise slack.Problem("Slack isn't answering right now.", 20)
    monkeypatch.setattr(slack, "_history", busy)
    for _ in range(14):
        with pytest.raises(slack.Problem):
            channel.rounds(seconds=3)
    assert asked == [3, 24]


# --- PRs that wait for something ----------------------------------------------------------

def looks(gh):
    return gh.asked("OnePR"), gh.asked("Marks")


def test_many_prs_that_wait_cost_one_light_request(gh, ana, channel):  # noqa: F811
    for n in range(1, 41):
        gh.pr("api", n, checks=[("build", "running", True)])
    channel.post(*(f"api/{n}" for n in range(1, 41)))
    channel.rounds(12, seconds=1)
    full, light = looks(gh)
    assert full == 40
    channel.rounds(10, seconds=6)
    assert gh.asked("OnePR") == 40 and gh.asked("Marks") == light + 10


def test_more_than_50_are_asked_in_groups(gh, ana, channel):  # noqa: F811
    for n in range(1, 61):
        gh.pr("api", n, base="master")
    channel.post(*(f"api/{n}" for n in range(1, 61)))
    channel.rounds(12, seconds=1)
    gh.calls.clear()
    channel.rounds(seconds=21)
    assert looks(gh) == (0, 2)


@pytest.mark.parametrize("change", [
    lambda p: p.checks.append(("deploy", "running", False)), lambda p: p.checks.__setitem__(0, ("build", "failed", True)),
    lambda p: p.push("v2"), lambda p: setattr(p, "draft", True), lambda p: setattr(p, "state", "MERGED"),
    lambda p: setattr(p, "base", "staging"), lambda p: p.approvals.append(("zoe", "v1"))])
def test_what_changes_is_looked_at_again_at_once(gh, ana, channel, change):  # noqa: F811
    p = gh.pr("api", needed=2, checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds(3, seconds=6)
    assert gh.asked("OnePR") == 1
    if change.__code__.co_names[-1:] == ("append",) and "approvals" in change.__code__.co_names:
        p.needed = 1                                    # so that GitHub says "approved" with it
    change(p)
    channel.rounds(seconds=6)
    assert gh.asked("OnePR") == 2


def test_what_happens_during_a_look_is_looked_at_after_it(gh, ana, channel, monkeypatch):  # noqa: F811
    gh.pr("api", base="master")
    channel.post("api/1")
    look, times = automatic._look, []

    def slow(*args):
        times.append(1)
        found = look(*args)
        if len(times) == 1:
            automatic.changed("Api", 1)
        return found
    monkeypatch.setattr(automatic, "_look", slow)
    channel.rounds(3, seconds=3)
    assert len(times) == 2


def test_nobody_else_starts_on_a_pr_during_a_look(gh, ana, channel, monkeypatch):  # noqa: F811
    """Not even when its link is posted again meanwhile. That one's turn comes after it."""
    gh.pr("api", needed=2)
    first = channel.post("api/1", ago=40)
    look, at_it, second = automatic._look, [], []

    def slow(key, post):
        assert not at_it
        at_it.append(1)
        if not second:
            second.append(channel.post("api/1", ago=-channel.ahead))
            channel.ahead += 3
            automatic.look_around()
            assert automatic._posts[key] is post
        found = look(key, post)
        at_it.clear()
        return found
    monkeypatch.setattr(automatic, "_look", slow)
    channel.rounds(2, seconds=3)
    assert [r["thread"] for r in channel.replies] == [first["ts"], second[0]["ts"]] and len(gh.writes) == 1


def test_a_pr_that_waits_for_a_person_is_looked_at_less_often(gh, ana, channel):  # noqa: F811
    gh.pr("api", base="master")
    channel.post("api/1")
    channel.rounds(seconds=3)
    channel.rounds(40, seconds=3)
    full, light = looks(gh)
    assert full == 1 and light in (5, 6)                # every 20 seconds
    channel.rounds(70, seconds=3)
    assert gh.asked("OnePR") == 2                       # and in full after 5 minutes: not everything shows in a light look


def test_a_pr_that_is_done_costs_nothing(gh, member, channel):  # noqa: F811
    on(member(1, "ana", repo("api")), merge=True)
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    before = looks(gh)
    channel.rounds(30)
    assert looks(gh) == before


def test_when_the_light_look_fails(gh, ana, channel):  # noqa: F811
    p = gh.pr("api", checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds(seconds=3)
    gh.broken["Marks"] = [502]
    p.checks = [("build", "passed", True)]
    channel.rounds(seconds=6)
    assert gh.writes == [] and gh.asked("OnePR") == 1
    channel.rounds(9, seconds=6)
    assert gh.asked("Marks") == 1                       # a minute later, not every five seconds
    channel.rounds(3, seconds=6)
    assert gh.asked("Marks") == 2 and len(gh.writes) == 1


@pytest.mark.parametrize("gone", [
    lambda gh, b: gh.tokens.pop("ghp_ana"), lambda gh, b: b.send("DELETE", "/api/token"),
    lambda gh, b: gh.tokens["ghp_ana"].update(repos=[])])
def test_when_the_one_who_read_it_no_longer_can_somebody_else_does(gh, member, channel, gone):  # noqa: F811
    first = on(member(1, "ana", repo("api")))
    on(member(2, "ben", repo("api")))
    p = gh.pr("api", checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds(seconds=3)
    gone(gh, first)
    p.checks = [("build", "passed", True)]
    channel.rounds(3, seconds=6)
    assert done(gh) == [("ben", "reviews", 1, "v1")]


@pytest.mark.parametrize("remove", [
    lambda b: b.send("DELETE", "/api/token"), lambda b: (people.mark_problem(1, "It ended."), automatic._reload())])
def test_a_removed_token_isnt_used_again(gh, member, channel, remove):  # noqa: F811
    b = on(member(1, "ana", repo("api")))
    on(member(2, "ben", repo("api")))
    gh.pr("api", checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds(3, seconds=6)
    remove(b)
    used, real = [], gh.request

    def request(url, token=None, *args, **more):
        used.append(token)
        return real(url, token, *args, **more)
    channel_monkey = pytest.MonkeyPatch()
    channel_monkey.setattr(github, "request", request)
    channel.rounds(10, seconds=6)
    channel_monkey.undo()
    assert used and set(used) == {"ghp_ben"} and "ghp_ana" not in repr([vars(post) for post in automatic._posts.values()])


# --- one look -----------------------------------------------------------------------------

def test_the_pr_is_read_once_however_many_have_it_on(gh, member, channel):  # noqa: F811
    for i in range(1, 7):
        on(member(i, f"p{i}", repo("api")))
    gh.pr("api", needed=3)
    channel.post("api/1", ago=1)
    channel.rounds(seconds=3)
    assert len(gh.writes) == 3 and gh.asked("OnePR") == 2 and gh.asked("Permission") == 2      # to approve, and to see how it stands


def test_what_they_may_do_is_asked_again_after_ten_minutes(gh, member, channel):  # noqa: F811
    assert prs._permissions._seconds == prs._approvers._seconds == 600


def test_people_who_cant_write_to_it_are_asked_last(gh, member, channel):  # noqa: F811
    on(member(1, "ana", repo("api", "READ")))
    on(member(2, "ben", repo("api")))
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    readers = {token for token, name in ((t, "OnePR") for t in ("ghp_ana", "ghp_ben"))}
    assert readers and done(gh) == [("ben", "reviews", 1, "v1")] and gh.asked("Permission") == 0


def test_it_says_how_long_it_took(gh, ana, channel, caplog):  # noqa: F811
    gh.pr("api")
    channel.post("api/1", ago=1)
    with caplog.at_level("INFO", "evaluate-pr"):
        channel.rounds(seconds=3)
    assert "automatic: approve api #1 as ana, 4 s after it was posted" in caplog.text


def test_the_page_asks_more_often_while_something_is_going_on(gh, ana, channel):  # noqa: F811
    moving = lambda: ana.get("/api/automatic").json["moving"]      # noqa: E731
    assert moving() is False
    p = gh.pr("api", checks=[("build", "running", True)])
    channel.post("api/1")
    channel.rounds(seconds=3)
    assert moving() is True
    p.checks = [("build", "failed", True)]
    channel.rounds(seconds=6)
    assert moving() is False                            # it waits for a person now
    p.checks = [("build", "passed", True)]
    channel.rounds(seconds=21)
    assert len(gh.writes) == 1 and moving() is False


def test_an_answer_that_takes_github_long_isnt_an_old_one(gh, ana, channel, monkeypatch):  # noqa: F811
    """Or it would be read again and again, and never merged, as long as GitHub is slow."""
    real = prs.look

    def slow(*args):
        channel.ahead += automatic._OLD + 2
        return real(*args)
    monkeypatch.setattr(prs, "look", slow)
    on(ana, merge=True)
    channel.ended(gh.pr("api", approvals=[("zoe", "v1")]))
    channel.post("api/1")
    channel.rounds(2)
    assert [what for _, what, *_ in gh.writes] == ["merge"]


def test_an_old_problem_with_slack_is_gone_when_nobody_has_it_on(gh, ana, channel):  # noqa: F811
    """The site leaves Slack alone then, so it wouldn't find out that it works again."""
    channel.error = "Slack isn't answering right now."
    with pytest.raises(slack.Problem):
        channel.rounds()
    assert ana.get("/api/automatic").json["problem"] == channel.error
    ana.send("POST", "/api/automatic", {"on": False, "merge": False})
    channel.rounds()
    assert ana.get("/api/automatic").json["problem"] is None


def test_a_restart_repeats_no_reply_when_nobody_has_it_on_for_the_repo(gh, ana, channel):  # noqa: F811
    own(ana, skip=["api"])
    gh.pr("api")
    channel.post("api/1")
    channel.rounds()
    automatic._posts.clear()
    channel.rounds(3)
    assert channel.said() == [f"{HELD}Nobody has automatic approval on for api."]


def test_waiting_doesnt_change_the_reply_with_every_check(gh, ana, channel):  # noqa: F811
    p = gh.pr("api", checks=[(f"c{n}", "running", True) for n in range(6)])
    channel.post("api/1")
    channel.rounds(seconds=3)
    for n in range(4):
        p.checks[n] = (f"c{n}", "passed", True)
        channel.rounds(seconds=6)
    assert channel.replies[0]["changed"] == 0
    p.checks[4] = ("c4", "passed", True)
    channel.rounds(6, seconds=6)
    assert channel.said() == [f"{SOON}1 check is still running: c5."] and channel.replies[0]["changed"] == 2      # in over a minute
