"""
Approving, and merging, without a click: only PRs that people link to in the team's Slack channel.

It is done in the name of people who have switched it on, for links posted since then, and under stricter rules than a
click (see _held_back). What is posted is read from Slack, and how a PR stands from GitHub, at every look: a restart
loses nothing, and deleting the message takes the request back.
"""
import datetime
import fnmatch
import logging
import os
import threading
import time

import prboard

from . import db, github, people, prs, slack
from .people import Refused

log = logging.getLogger("evaluate-pr")

BASE = "uat"
EVERY = 60                 # seconds between two rounds
_LATER = 300               # until the next look at a PR that something else than a running check keeps back
_STEADY = 50               # seconds the checks have to stay green: one job can be done before the next one starts
_TRIES = 3                 # per person and post, when GitHub keeps refusing

_lock = threading.Lock()
_wake = threading.Event()
_people = None             # who has it on, with their tokens; None: ask the database
_posts = {}                # (repo, number) -> _Post
_last = {}                 # github id -> when something was last approved in their name
_ended = None              # when the last round ended


def _limit(name):
    return next(r["when"][name] for r in prboard.gate_rules_for(prboard.DEFAULT_CONFIG) if name in r.get("when", {}))


def _may_fail():
    """Checks that may fail where the branch doesn't require them. Patterns; "*" is all of them."""
    return [name.strip() for name in os.environ.get("IGNORED_CHECKS", "").split(",") if name.strip()]


def rules():
    """What _held_back goes by, in words for the page."""
    ignored = _may_fail()
    return [
        f"It goes into {BASE}, and isn't a draft or on hold.",
        "At least one check passed, and none failed" + (
            "." if not ignored else " that the branch requires." if "*" in ignored
            else f". These may fail where the branch doesn't require them: {', '.join(ignored)}."),
        "It has no conflicts, and nobody asked for changes.",
        f"It's at most {_limit('changed_files_gt')} files and {_limit('changed_lines_gt'):,} lines.",
        "It leaves sensitive files alone: migrations, package files, workflows, secrets, Docker and deployment settings.",
        "It comes from someone in the org, and you wrote none of it.",
    ]


class _Post:
    """A PR that is linked to in the channel, and how far it is."""

    def __init__(self, at):
        self.at = at               # when it was posted
        self.due = 0.0             # when to look at it again; None: it is finished
        self.green = None          # (version, since when all its checks are green)
        self.pr, self.text = None, "Not looked at yet."


# --- who has it on ------------------------------------------------------------------------

def _on():
    """The people who have it on and a token that works. From memory, so that the database can sleep between posts."""
    global _people
    with _lock:
        if _people is None:
            found = []
            for i, login, name, approve, merge in db.rows(
                    """SELECT github_id, login, name, approve_since, merge_since FROM {s}.people
                       WHERE approve_since IS NOT NULL ORDER BY approve_since, github_id"""):
                try:
                    token = people.token_of(i)
                except Refused:
                    continue
                found.append({"id": i, "login": login, "name": name, "token": token,
                              "approve": approve.timestamp(), "merge": merge and merge.timestamp()})
            _people = found
        return _people


def _reload():
    global _people
    with _lock:
        _people = None


def changed():
    """After someone's switches or token changed: go by that from now on."""
    _reload()
    _wake.set()


def switch(me, approve, merge):
    """Turn it on or off for this person. It never covers what was posted before."""
    if not db.run("""UPDATE {s}.people SET
                       approve_since = CASE WHEN %(approve)s THEN coalesce(approve_since, now()) END,
                       merge_since = CASE WHEN %(merge)s THEN coalesce(merge_since, now()) END
                     WHERE github_id = %(id)s""", {"id": me["id"], "approve": approve, "merge": approve and merge}):
        raise Refused("Add your GitHub token first.")
    changed()


def _turns(kind, post):
    """Whose name it can be done in for this post, starting with whoever had their last turn longest ago."""
    return sorted((p for p in _on() if p[kind] and p[kind] <= post.at), key=lambda p: _last.get(p["id"], 0.0))


# --- one PR -------------------------------------------------------------------------------

def _warnings(pr, kind):
    """(the PR's warnings that count here, those about failed checks that don't)"""
    checks, names = pr["checks"], _may_fail()
    ignored = [c for c in checks["failed"] if not c["required"] and any(fnmatch.fnmatchcase(c["name"], n) for n in names)]
    about_checks = prs.check_warnings(checks)
    counting = prs.check_warnings({**checks, "failed": [c for c in checks["failed"] if c not in ignored]})
    return (counting + [w for w in pr["warnings"][kind] if w not in about_checks],
            prs.check_warnings({"failed": ignored, "running": [], "missing": []}))


def _held_back(pr, post):
    """Why this PR may not be approved or merged without a click, and in how many seconds to look again; or None."""
    checks, green, post.green = pr["checks"], post.green, None
    if pr["state"] != "open":
        return pr["you"]["cannotApprove"], None
    if pr["draft"]:
        return pr["you"]["cannotApprove"], _LATER
    if pr["base"] != BASE:
        return f"It goes into {pr['base']}, not {BASE}.", _LATER
    against, _ = _warnings(pr, "approve")
    if against:
        return " ".join(against), EVERY if checks["running"] or checks["missing"] else _LATER
    if pr["conflict"]:
        return f"It conflicts with {BASE}.", _LATER
    if not checks["passed"]:
        return "None of its checks passed." if checks["failed"] else "No checks ran on it.", _LATER
    if checks["state"] != "passed" and (checks["unlisted"] or not checks["failed"]):
        return "GitHub says that not all of its checks passed.", _LATER      # one that it doesn't list
    if pr["settling"]:
        return "GitHub is still working out whether it can be merged.", EVERY
    version, since = green if green and green[0] == pr["head"] else (pr["head"], time.time())
    post.green = version, since
    if time.time() - since < _STEADY:
        return "All its checks passed. It's next, unless another one starts within a minute.", EVERY
    return None


def _missing(pr):
    """How many approvals of the latest version it still needs. The author's own doesn't count."""
    given = sum(p["latest"] and p["counts"] and not p["ownCode"] for p in pr["approvals"]["given"])
    short = max(pr["approvals"]["needed"] or 0, 1) - given
    return max(short, 1 if pr["approval"] == "needed" else 0)


def _go(me, kind, pr, post, notes):
    """Do it in their name, unless they answered this post already or have switched it off a moment ago."""
    done, tries = db.row("""SELECT coalesce(bool_or(done), false), count(*) FROM {s}.actions WHERE github_id = %s
                            AND kind = %s AND repo = %s AND number = %s AND at >= to_timestamp(%s)""",
                         (me["id"], kind, pr["repo"], pr["number"], post.at))
    if done:
        notes.append("The approval it got no longer counts. Post the link again for a new one.")
    elif tries >= _TRIES:
        notes.append(f"GitHub refused it {_TRIES} times. Try it with a click.")
    elif any(p["id"] == me["id"] for p in _turns(kind, post)):
        try:
            prs.do(me, me["token"], kind, pr, _warnings(pr, kind)[1], "automatic")
        except Refused as e:
            notes.append(str(e))
            return False
        log.info("automatic: %s %s #%d as %s", kind, pr["repo"], pr["number"], me["login"])
        return True
    return False


def _look(key, post):
    """
    One look at a PR, which approves or merges it when it's time. Returns what the page
    says about it, and in how many seconds to look again (None: there is no more to do).
    """
    pr, held, gave, notes = None, None, [], []
    for me in _turns("approve", post):
        try:
            with prs.one_at_a_time((me["id"], *key)):
                pr = post.pr = prs.read(me, me["token"], *key, who=False)
                held = _held_back(pr, post)
                if held or not _missing(pr):
                    break
                if not pr["you"]["wroteSome"] and not pr["you"]["cannotApprove"] and _go(me, "approve", pr, post, notes):
                    _last[me["id"]] = time.time()
                    gave.append(me["name"])
        except Refused:            # GitHub isn't answering or no longer takes their token, or they are clicking right now
            _reload()
    if gave:
        return f"Approved in the name of {' and '.join(gave)}.", EVERY
    if held:
        return held
    if pr is None:
        return "Nobody who has this on can open it right now.", _LATER
    if _missing(pr):
        return notes[0] if notes else (f"It needs {prs._count(_missing(pr), 'more approval')}, and nobody who has this on "
                                       "can give one."), _LATER

    approved = f"Approved by {prs._names(p['name'] for p in pr['approvals']['given'] if p['latest'])}."
    merging = _turns("merge", post)
    if not merging:
        return approved, None
    for me in merging:
        try:
            with prs.one_at_a_time((me["id"], *key)):
                pr = post.pr = prs.read(me, me["token"], *key, who=False)
                held = _held_back(pr, post)
                if held:
                    return held
                against = [pr["you"]["cannotMerge"]] if pr["you"]["cannotMerge"] else _warnings(pr, "merge")[0]
                notes += against
                if not against and _go(me, "merge", pr, post, notes):
                    return f"Merged in the name of {me['name']}.", None
        except Refused:
            _reload()
    return " ".join([approved, *notes[:1]]), _LATER


# --- all of them --------------------------------------------------------------------------

def look_around():
    """One round: everything that is linked to in the channel right now and is due for a look."""
    if not _on():
        _posts.clear()
        return
    posted = slack.posted()
    for key in set(_posts) - set(posted):
        del _posts[key]
    for key, at in sorted(posted.items(), key=lambda item: item[1]):
        post = _posts.get(key)
        if post is None or post.at != at:
            post = _posts[key] = _Post(at)
        if post.due is None or time.time() < post.due:
            continue
        if not _turns("approve", post):
            post.text = "Posted before anyone had this on."
            continue
        try:
            post.text, wait = _look(key, post)
        except Exception:
            log.exception("automatic")
            post.text, wait = "Something went wrong here. It's tried again in a few minutes.", _LATER
        post.due = wait and time.time() + wait


def _loop():
    global _ended
    while True:
        try:
            look_around()
        except Exception as e:
            log.warning("automatic: %s", e if isinstance(e, slack.Problem) else type(e).__name__)
        _ended = time.time()
        _wake.wait(EVERY)
        _wake.clear()


def start():
    """Go around every minute from now on, if Slack is set up. For one process only, or things would be done twice."""
    if slack.ready():
        threading.Thread(target=_loop, name="automatic", daemon=True).start()


def state():
    """For /debug."""
    return {"slack": slack.ready(), "people": len(_people or ()), "posts": len(_posts),
            "secondsAgo": _ended and round(time.time() - _ended)}


def page(me):
    """This person's switches, the rules, and what is posted in the channel in repos they can see."""
    on, merging = db.row("SELECT approve_since, merge_since FROM {s}.people WHERE github_id = %s", (me["id"],)) or (None, None)
    problem = None
    try:
        slack.posted()
    except slack.Problem as e:
        problem = str(e)
    visible = {r["name"] for r in people.repos(me)["repos"]}
    posts = sorted(((key, post) for key, post in list(_posts.items()) if key[0] in visible),
                   key=lambda item: item[1].at, reverse=True)
    return {"on": on is not None, "merge": merging is not None, "channel": slack.channel(), "problem": problem,
            "rules": rules(), "posts": [
                {"repo": repo, "number": number, "url": f"https://github.com/{github.org()}/{repo}/pull/{number}",
                 "title": post.pr and post.pr["title"], "by": post.pr and post.pr["by"]["name"], "text": post.text,
                 "at": datetime.datetime.fromtimestamp(post.at, datetime.timezone.utc)}
                for (repo, number), post in posts]}
