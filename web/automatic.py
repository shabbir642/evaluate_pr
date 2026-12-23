"""
Approving, and merging, without a click: only PRs that people link to in the team's Slack channel.

It is done in the name of everyone who has added a token and not switched it off, for links posted since then, and under
stricter rules than a click (see _held_back). What is posted is read from Slack, and how a PR stands from GitHub, at every look: a restart
loses nothing, and deleting the message takes the request back. How it went is said in the thread under the link.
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
_TRIES = 3                 # per person and post, when GitHub keeps refusing; and per reply, when Slack does
_FRESH = 120               # a link is often posted right after its PR was raised, before the checks have started

DONE, STOP, WAIT = "\u2705", "\u23f8\ufe0f", "\u23f3"          # how a reply starts: approved; it needs a person; wait
_AGAIN = "It couldn't be read just now. The next try is in a minute."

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

    def __init__(self, at, thread):
        self.at, self.thread = at, thread        # when it was posted, and where to reply
        self.due = 0.0             # when to look at it again; None: it is finished
        self.green = None          # (version, since when all its checks are green)
        self.pr, self.text, self.sign = None, "Not looked at yet.", None         # sign: None, when it isn't worth a reply
        self.ours = None           # {(login, version)} approved here without a click
        self.answer = None         # our latest reply: (sign, text, its id)
        self.failed = None, 0      # what couldn't be said, and how often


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
    """What this person wants. It never covers what was posted before."""
    if not db.run("""UPDATE {s}.people SET chose_at = now(),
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
    """Why this PR may not be approved or merged without a click, when to look again, and the sign; or None."""
    checks, green, post.green = pr["checks"], post.green, None
    if pr["state"] != "open":
        return pr["you"]["cannotApprove"], None, None
    if pr["draft"]:
        return pr["you"]["cannotApprove"], _LATER, STOP
    if pr["base"] != BASE:
        return f"It goes into {pr['base']}, not {BASE}.", _LATER, STOP
    against, _ = _warnings(pr, "approve")
    if against:
        only_wait = against == prs.check_warnings({**checks, "failed": []})
        return " ".join(against), EVERY if checks["running"] or checks["missing"] else _LATER, WAIT if only_wait else STOP
    if pr["conflict"]:
        return f"It conflicts with {BASE}.", _LATER, STOP
    if not checks["passed"] and checks["failed"]:
        return "None of its checks passed.", _LATER, STOP
    if not checks["passed"]:
        fresh = time.time() - post.at < _FRESH
        return ("No checks have started on it yet.", EVERY, None) if fresh else ("No checks ran on it.", _LATER, STOP)
    if checks["state"] != "passed" and (checks["unlisted"] or not checks["failed"]):
        return "GitHub says that not all of its checks passed.", _LATER, STOP      # one that it doesn't list
    if pr["settling"]:
        return "GitHub is still working out whether it can be merged.", EVERY, None
    version, since = green if green and green[0] == pr["head"] else (pr["head"], time.time())
    post.green = version, since
    if time.time() - since < _STEADY:
        return "All its checks passed. It's next, unless another one starts within a minute.", EVERY, None
    return None


def _missing(pr):
    """How many approvals of the latest version it still needs. The author's own doesn't count."""
    given = sum(p["latest"] and p["counts"] and not p["ownCode"] for p in pr["approvals"]["given"])
    short = max(pr["approvals"]["needed"] or 0, 1) - given
    return max(short, 1 if pr["approval"] == "needed" else 0)


def _approved(pr, post):
    """Who has approved the latest version, and in whose name that was done here; "" when nobody has."""
    given = [p for p in pr["approvals"]["given"] if p["latest"]]
    ours = [p["name"] for p in given if (p["login"], pr["head"]) in post.ours]
    clicked = [p["name"] for p in given if (p["login"], pr["head"]) not in post.ours]
    parts = [f"in the name of {prs._names(ours)}"] if ours else []
    parts += [f"by {prs._names(clicked)}"] if clicked else []
    return f"Approved {' and '.join(parts)}." if parts else ""


def _told(held, approved):
    """What keeps it back, in full; `approved` says by whom, when only merging is left."""
    text, wait, sign = held
    if sign == STOP:
        text = f"{approved} Not merged automatically. {text}" if approved else f"Not approved automatically. {text}"
    return text, wait, sign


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
    One look at a PR, which approves or merges it when it's time. Returns what to say about it, in how many
    seconds to look again (None: there is no more to do), and the sign for the reply (None: nothing to reply yet).
    """
    if post.ours is None:
        _recall(key, post)
    pr, held, gave, notes, passing = None, None, False, [], False
    for me in _turns("approve", post):
        try:
            with prs.one_at_a_time((me["id"], *key)):
                pr = post.pr = prs.read(me, me["token"], *key, who=False)
                held = _held_back(pr, post)
                if held or not _missing(pr):
                    break
                if not pr["you"]["wroteSome"] and not pr["you"]["cannotApprove"] and _go(me, "approve", pr, post, notes):
                    gave, _last[me["id"]] = True, time.time()
                    post.ours.add((me["login"], pr["head"]))
                    pr["approvals"]["given"].append({"login": me["login"], "name": me["name"], "latest": True,
                                                     "ownCode": False, "counts": True})
        except Refused as e:       # GitHub isn't answering or no longer takes their token, or they are clicking right now
            _reload()
            passing = passing or str(e) != prs.NOT_THERE
    if pr is None:
        return (_AGAIN, EVERY, None) if passing else (
            "Nobody with automatic approval on can open it.", _LATER, STOP)
    approved = _approved(pr, post)
    if gave:
        return approved, EVERY, DONE
    if pr["state"] != "open":
        return held
    missing, merging = _missing(pr), _turns("merge", post)
    if not missing and not merging:
        return approved, None, DONE
    if held:
        return _told(held, "" if missing else approved)
    if missing and (notes or passing):
        text = notes[0] if notes else _AGAIN
        return (text, EVERY, None) if text in (_AGAIN, prs.UNCLEAR) else (text, _LATER, STOP)
    if missing:
        needs = f"It needs {prs._count(missing, 'more approval' if approved else 'approval')}, and nobody"
        return (f"{approved} {needs} else with automatic approval on can give one." if approved else
                f"{needs} with automatic approval on can give one."), _LATER, DONE if approved else STOP

    for me in merging:
        try:
            with prs.one_at_a_time((me["id"], *key)):
                pr = post.pr = prs.read(me, me["token"], *key, who=False)
                held = _held_back(pr, post)
                if held:
                    return _told(held, _approved(pr, post))
                against = [pr["you"]["cannotMerge"]] if pr["you"]["cannotMerge"] else _warnings(pr, "merge")[0]
                notes += against
                if not against and _go(me, "merge", pr, post, notes):
                    return f"{approved} Merged in the name of {me['name']}.", None, DONE
        except Refused:
            _reload()
            passing = True
    if prs.UNCLEAR in notes or (passing and not notes):
        return _AGAIN, EVERY, None
    return " ".join([approved, *notes[:1]]), _LATER, DONE


# --- replying in Slack --------------------------------------------------------------------

def _recall(key, post):
    """What a restart made us forget: in whose name it was approved here, and what the bot has replied."""
    post.answer = db.row("SELECT sign, text, reply FROM {s}.answers WHERE posted = %s AND repo = %s AND number = %s",
                         (f"{post.at:.6f}", *key))
    post.ours = set(db.rows("""SELECT login, sha FROM {s}.actions WHERE kind = 'approve' AND how = 'automatic' AND done
                               AND repo = %s AND number = %s""", key))


def _reply(key, post, alone):
    """
    Say under the link how it stands. A new reply tells whoever posted it that something has happened; when only the
    words have changed, the last one is changed. Waiting is said only as long as nothing else has been.
    """
    now, before = (post.sign, post.text), post.answer
    if not post.sign or (before and (before[:2] == now or (post.sign == WAIT and before[0] != WAIT))):
        return
    tries = post.failed[1] if post.failed[0] == now else 0
    if tries >= _TRIES:
        return
    (repo, number), which = key, "" if alone else f"{key[0]} #{key[1]}: "
    try:
        reply = slack.reply(post.thread, f"{post.sign} {which}{slack.plain(post.text)} "
                            f"<{os.environ['PUBLIC_URL']}/#prs/{repo}/{number}|Open it on Evaluate PR>",
                            before[2] if before and before[0] == post.sign else None)
    except slack.Problem as e:
        post.failed = now, tries + 1
        log.warning("automatic: no reply about %s #%d: %s", repo, number, e)
        return
    post.answer = (*now, reply)
    db.run("""INSERT INTO {s}.answers (posted, repo, number, sign, text, reply) VALUES (%s, %s, %s, %s, %s, %s)
              ON CONFLICT (posted, repo, number)
              DO UPDATE SET sign = EXCLUDED.sign, text = EXCLUDED.text, reply = EXCLUDED.reply""",
           (f"{post.at:.6f}", repo, number, *post.answer))


# --- all of them --------------------------------------------------------------------------

def look_around():
    """One round: everything that is linked to in the channel right now and is due for a look."""
    if not _on():
        _posts.clear()
        return
    posted = slack.posted()
    for key in set(_posts) - set(posted):
        del _posts[key]
    for key, (at, thread) in sorted(posted.items(), key=lambda item: item[1]):
        post = _posts.get(key)
        if post is None or post.at != at:
            post = _posts[key] = _Post(at, thread)
        if post.due is not None and time.time() >= post.due:
            if not _turns("approve", post):
                post.text, post.sign = "Posted before anyone had this on.", None
                continue
            try:
                post.text, wait, post.sign = _look(key, post)
            except Exception:
                log.exception("automatic")
                post.text, wait, post.sign = "Something went wrong here. The next try is in a few minutes.", _LATER, None
            post.due = wait and time.time() + wait
        try:
            _reply(key, post, alone=[a for a, _ in posted.values()].count(at) == 1)
        except Exception:
            log.exception("automatic")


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


def switches(me):
    """What this person has on, and whether they said so themselves."""
    on, merging, chose = db.row("SELECT approve_since, merge_since, chose_at FROM {s}.people WHERE github_id = %s",
                                (me["id"],)) or (None, None, None)
    return {"on": on is not None, "merge": merging is not None, "chosen": chose is not None, "channel": slack.channel()}


def page(me):
    """This person's switches, the rules, and what is posted in the channel in repos they can see."""
    problem = None
    try:
        slack.posted()
    except slack.Problem as e:
        problem = str(e)
    visible = {r["name"] for r in people.repos(me)["repos"]}
    posts = sorted(((key, post) for key, post in list(_posts.items()) if key[0] in visible),
                   key=lambda item: item[1].at, reverse=True)
    return {**switches(me), "problem": problem, "rules": rules(), "posts": [
        {"repo": repo, "number": number, "url": f"https://github.com/{github.org()}/{repo}/pull/{number}",
         "title": post.pr and post.pr["title"], "by": post.pr and post.pr["by"]["name"], "text": post.text,
         "at": datetime.datetime.fromtimestamp(post.at, datetime.timezone.utc)}
        for (repo, number), post in posts]}
