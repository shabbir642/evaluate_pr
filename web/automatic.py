"""
Approving, and merging, without a click: only PRs that are linked to in the team's Slack channel.

It is done in the name of everyone who has added a token and not switched it off, for links posted since then, and under
stricter rules than a click (see _held_back). Some of the rules everyone can change for themselves (see Rules). What is
posted is read from Slack, and how a PR stands from GitHub, at every look: a restart loses nothing, and deleting the
message takes the request back. How it went is said in the thread under the link.

One thread goes round every few seconds (look_around). It reads the channel and gives every PR that is due to one of the
workers, so that links don't wait for each other; a PR is never with two of them (_busy). For the PRs that wait for
something, one light request for all of them together finds those that have changed (_compare).
"""
import concurrent.futures
import datetime
import fnmatch
import json
import logging
import os
import threading
import time
from typing import NamedTuple

import prboard

from . import crypto, db, github, people, prs, slack
from .github import ApiError
from .kept import Kept
from .people import Refused

log = logging.getLogger("evaluate-pr")

BASE = "uat"
_WORKERS = 8               # PRs that are looked at at the same time
_MOVING, _STUCK = 5, 20    # seconds between two light looks at a PR: when it waits for checks, and when for a person
_LATER = 300               # seconds until the next full look when nothing has changed
_SOON = -1                 # look again in 2 seconds, then in 4, 8 and so on, up to a minute
_SETTLE = 15               # seconds since the last check ended: one job can be done before the next one starts. On 309
_STEADY = 50               # real PRs that took 10 at most. _STEADY: when GitHub says that jobs are still to come
_COUNTED = 20              # seconds that GitHub gets to count an approval, before it's clear that it wants another one
_TRIES = 3                 # per person and post, when GitHub keeps refusing
_FRESH = 120               # seconds that the checks of a new version get to start
_OLD = 10                  # seconds after which a PR is read again before it's merged
_SAY = 5                   # how often Slack is asked to take a reply, after 15 seconds, then 1, 4 and 16 minutes
_NOBODY, _TROUBLE = 60, 15          # seconds until the next round when nobody has it on, and when something failed
_RARELY = 30               # seconds between two changes of a reply that only says what it waits for
_LISTED = 100              # GitHub lists this many files of a PR; a sensitive one could hide behind them

DONE, STOP, WAIT = "\u2705", "\u23f8\ufe0f", "\u23f3"          # how a reply starts: approved; it needs a person; wait
_AGAIN = "GitHub didn't answer just now. The next try is in a moment."

_workers = concurrent.futures.ThreadPoolExecutor(_WORKERS + 1, thread_name_prefix="automatic")       # one is for _compare
_replies = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="replies")       # one after another, as Slack wants
_wake = threading.Event()
_people = Kept(float("inf"))         # who has it on, with their tokens
_lock = threading.Lock()   # for all of these, and for what a _Post says about when to look at it
_posts = {}                # (repo in lower case, number) -> _Post
_busy = set()              # those that a worker has right now
_comparing = False         # whether _compare is running
_last = {}                 # github id -> when something was last approved in their name
_merges = {}               # repo -> Lock: two merges into one branch at once get in each other's way
_ended = None              # when the last round ended


# --- the rules ----------------------------------------------------------------------------

class Rules(NamedTuple):
    """What everyone can change for themselves. The other rules are the same for all: see _held_back."""
    failing: tuple             # checks that may fail where the branch doesn't require them: names, or patterns with *
    files: int                 # how big a PR may be
    lines: int
    unchecked: bool = False    # approve PRs on which no checks ran, too
    sensitive: bool = False    # merge PRs that change sensitive files, too, once people have approved them with a click
    skip: tuple = ()           # repos where nothing is done in their name


def _limit(name):
    return next(r["when"][name] for r in prboard.gate_rules_for(prboard.DEFAULT_CONFIG) if name in r.get("when", {}))


def _names(texts):
    return tuple(dict.fromkeys(text.strip() for text in texts if text.strip()))


def _rules(own=None):
    """The rules for someone who has changed `own`, {name: value}."""
    default = Rules(_names(os.environ.get("IGNORED_CHECKS", "").split(",")),
                    _limit("changed_files_gt"), _limit("changed_lines_gt"))
    return default._replace(**{name: tuple(value) if isinstance(value, list) else value
                               for name, value in (own or {}).items() if name in Rules._fields})


def _in_words(rules):
    """What _held_back goes by, for the page."""
    return [
        f"It goes into {BASE}, and isn't a draft or on hold.",
        ("At least one check passed, or none ran at all, and none failed" if rules.unchecked else
         "At least one check passed, and none failed") + (
            "." if not rules.failing else " that the branch requires." if "*" in rules.failing
            else f". These may fail where the branch doesn't require them: {', '.join(rules.failing)}."),
        "It has no conflicts, and nobody asked for changes.",
        f"It's at most {prs._count(rules.files, 'file')} and {prs._count(rules.lines, 'line')}.",
        "It leaves sensitive files alone: migrations, package files, workflows, secrets, Docker and deployment settings."
        + (" If it doesn't, it's only merged, once people have approved it with a click." if rules.sensitive else ""),
        "It comes from someone in the org, and you didn't open it. Your own code in it is fine.",
        *([f"It isn't in {prs._names(rules.skip)}."] if rules.skip else []),
    ]


def complete(wanted):
    """Whether these are all the rules, each of its kind."""
    kinds = Rules.__annotations__.items()
    return (isinstance(wanted, dict) and wanted.keys() == set(Rules._fields)
            and all(type(wanted[name]) is (list if kind is tuple else kind) for name, kind in kinds)
            and all(isinstance(text, str) for text in wanted["failing"] + wanted["skip"]))


def set_rules(me, wanted):
    """Keep what this person has changed. PRs that are posted already are looked at again with it."""
    repos = {r["name"].lower(): r["name"] for r in people.repos(me)["repos"]}
    failing, skip = _names(wanted["failing"]), _names(wanted["skip"])
    for name in skip:
        if name.lower() not in repos:
            raise Refused(f"You can't see a repo called {name}. Check the name.")
    if not 1 <= wanted["files"] <= _LISTED:
        raise Refused(f"Pick 1 to {_LISTED} files. GitHub lists no more than that, so a sensitive one could be missed.")
    if not 1 <= wanted["lines"] <= 100000:
        raise Refused("Pick 1 to 100,000 lines.")
    if len(failing) > 50 or any(len(name) > 100 for name in failing):
        raise Refused("That's too many checks, or a name that is too long.")
    new = Rules(**{**wanted, "failing": failing, "skip": tuple(dict.fromkeys(repos[name.lower()] for name in skip))})
    own = {name: value for name, value in new._asdict().items() if value != getattr(_rules(), name)}
    db.run("UPDATE {s}.people SET rules = %s::jsonb WHERE github_id = %s", (json.dumps(own), me["id"]))
    people.forget(me["id"])
    changed()


class _Post:
    """A PR that is linked to in the channel, and how far it is."""

    def __init__(self, at, thread, repo, alone):
        self.at, self.thread, self.repo = at, thread, repo         # when it was posted, where to reply, and its name
        self.alone = alone         # whether that message links to nothing else
        self.due = 0.0             # when to look at it again; None: it is finished
        self.again = False         # something has happened to it during the look that is going on
        self.soon = 0              # how often in a row it was to be looked at again soon
        self.reader = self.id = self.mark = None       # who read it, GitHub's id for it, and github.mark() of it then
        self.compared = 0.0        # when it was last compared with that
        self.gave = 0.0            # when it last got an approval here
        self.version = None, 0.0   # its latest commit, and since when it has been that, as far as we know
        self.pr, self.text, self.sign = None, "Not looked at yet.", None         # sign: None, when it isn't worth a reply
        self.ours = None           # {(login, version)} approved here without a click
        self.answer = None         # our latest reply: (sign, text, its id)
        self.said = 0.0            # when that was
        self.failed = None, 0      # what couldn't be said, and how often
        self.say = None            # when to try to say it again
        self.read = 0.0            # when GitHub's last answer about it arrived, however long that took


# --- who has it on ------------------------------------------------------------------------

def _on():
    """The people who have it on and a token that works. From memory, so that the database can sleep between posts."""
    def ask():
        writes = {}
        for i, repo in db.rows(
                """SELECT r.github_id, lower(r.repo) FROM {s}.repo_rights r JOIN {s}.people p USING (github_id)
                   WHERE p.approve_since IS NOT NULL AND r.permission = ANY(%s)""", (sorted(github.CAN_APPROVE),)):
            writes.setdefault(i, set()).add(repo)
        found = []
        for i, login, name, approve, merge, own, sealed in db.rows(
                """SELECT p.github_id, p.login, p.name, p.approve_since, p.merge_since, p.rules, t.sealed
                   FROM {s}.people p JOIN {s}.tokens t USING (github_id)
                   WHERE p.approve_since IS NOT NULL AND t.problem IS NULL ORDER BY p.approve_since, p.github_id"""):
            try:
                token = crypto.unseal(sealed, i)
            except crypto.CannotOpen:
                continue
            found.append({"id": i, "login": login, "name": name, "token": token, "rules": _rules(own),
                          "writes": writes.get(i, set()),
                          "approve": approve.timestamp(), "merge": merge and merge.timestamp()})
        return found
    return _people.get("on", ask)


def _reload():
    _people.drop("on")


def _poke(key, post):
    """Look at it now, or once more if somebody is at it. With _lock."""
    if key in _busy:
        post.again = True
    elif post.due is not None:
        post.due = 0.0


def changed(repo=None, number=None):
    """After someone's switches, rules or token changed, or this PR did here: go by that from now on."""
    if not repo:
        _reload()
    with _lock:
        for key, post in _posts.items():
            if not repo or key == (repo.lower(), number):
                _poke(key, post)
    _wake.set()


def switch(me, approve, merge):
    """What this person wants. It never covers what was posted before."""
    if not db.run("""UPDATE {s}.people SET chose_at = now(),
                       approve_since = CASE WHEN %(approve)s THEN coalesce(approve_since, now()) END,
                       merge_since = CASE WHEN %(merge)s THEN coalesce(merge_since, now()) END
                     WHERE github_id = %(id)s""", {"id": me["id"], "approve": approve, "merge": approve and merge}):
        raise Refused("Add your GitHub token first.")
    people.forget(me["id"])
    changed()


def _turns(kind, key, post):
    """
    Whose name it can be done in for this post, starting with whoever had their last turn longest ago. People who
    couldn't write to the repo when they were last here come at the end: they may be able to by now.
    """
    return sorted((p for p in _on() if p[kind] and p[kind] <= post.at
                   and key[0] not in (name.lower() for name in p["rules"].skip)),
                  key=lambda p: (key[0] not in p["writes"], _last.get(p["id"], 0.0)))


# --- one PR -------------------------------------------------------------------------------

def _warnings(pr, kind, rules):
    """(what counts against it under these rules, what they let through although a click would warn of it)"""
    checks, big = pr["checks"], prs.size_warning(pr["files"], pr["lines"])
    ignored = [c for c in checks["failed"] if not c["required"]
               and any(name == c["name"] or fnmatch.fnmatchcase(c["name"], name) for name in rules.failing)]
    against = prs.check_warnings({**checks, "failed": [c for c in checks["failed"] if c not in ignored]})
    despite = prs.check_warnings({"failed": ignored, "running": [], "missing": []})
    if not checks["passed"] and not checks["failed"]:
        despite.append("No checks ran on it.")
    too_big = pr["files"] > rules.files or pr["lines"] > rules.lines
    for warning in dict.fromkeys(pr["warnings"]["approve"] + pr["warnings"][kind] + [big] * too_big):
        if warning in prs.check_warnings(checks):
            continue
        fine = not too_big if warning == big else warning == prs.ONLY_OWN or (
            kind == "merge" and rules.sensitive and warning.startswith(prs.SENSITIVE))
        (despite if fine else against).append(warning)
    return against, despite


def _held_back(pr, kind, post, rules):
    """Why this PR may not be approved, or merged, under these rules, when to look again, and the sign; or None."""
    checks, now = pr["checks"], time.time()
    if pr["draft"]:
        return pr["you"]["cannotApprove"], _LATER, STOP
    if pr["base"] != BASE:
        return f"It goes into {pr['base']}, not {BASE}.", _LATER, STOP
    against, _ = _warnings(pr, kind, rules)
    if against:
        only_wait = against == prs.check_warnings({**checks, "failed": []})
        return " ".join(against), _LATER, WAIT if only_wait else STOP
    if pr["conflict"]:
        return f"It conflicts with {BASE}.", _LATER, STOP
    if not checks["passed"] and checks["failed"]:
        return "None of its checks passed.", _LATER, STOP
    fresh = post.version[1] + _FRESH - now
    if not checks["passed"] and fresh > 0:
        return "No checks have started on it yet.", fresh, None
    if not checks["passed"] and not rules.unchecked:
        return "No checks ran on it.", _LATER, STOP
    if checks["state"] not in ("passed", "none") and (checks["unlisted"] or not checks["failed"]):
        return "GitHub says that not all of its checks passed.", _LATER, STOP      # one that it doesn't list
    if checks["unfinished"] and now - checks["endedAt"] < _STEADY:
        return ("All its checks passed so far. More of them are about to start.",
                max(_MOVING, checks["endedAt"] + _SETTLE - now), None)
    if now - checks["endedAt"] < _SETTLE:
        return ("All its checks passed. It's next, unless another one starts right now.",
                checks["endedAt"] + _SETTLE - now, None)
    if pr["settling"]:
        return "GitHub is still working out whether it can be merged.", _SOON, None
    return None


def _missing(pr, post):
    """How many approvals of the latest version it still needs. As on GitHub, one from whoever wrote the code counts."""
    given = sum(p["latest"] and p["counts"] for p in pr["approvals"]["given"])
    short = max(pr["approvals"]["needed"] or 0, 1) - given
    wants_more = pr["approval"] == "needed" and time.time() - post.gave > _COUNTED
    return max(short, 1 if wants_more else 0)


def _approved(pr, post):
    """Who has approved the latest version, and in whose name that was done here; "" when nobody has."""
    given = [p for p in pr["approvals"]["given"] if p["latest"]]
    ours = [p["name"] for p in given if (p["login"], pr["head"]) in post.ours]
    clicked = [p["name"] for p in given if (p["login"], pr["head"]) not in post.ours]
    parts = [f"in the name of {prs._names(ours)}"] if ours else []
    parts += [f"by {prs._names(clicked)}"] if clicked else []
    return f"Approved {' and '.join(parts)}." if parts else ""


def _told(held, approved):
    """
    What keeps it back, in full, from {rules: what _held_back said}: where it's nearest to being over, when not
    everyone has the same rules. `approved` says by whom, when only merging is left.
    """
    text, _, sign = min(held.values(), key=lambda why: (None, WAIT, STOP).index(why[2]))
    if sign == STOP:
        text = f"{approved} Not merged automatically. {text}" if approved else f"Not approved automatically. {text}"
    return text, min(why[1] for why in held.values()), sign


def _go(me, kind, key, pr, post, notes, read_at):
    """Do it in their name, unless they answered this post already or have switched it off a moment ago."""
    with prs.one_at_a_time(me, *key, since=read_at):
        done, tries = db.row("""SELECT coalesce(bool_or(done), false), count(*) FROM {s}.actions WHERE github_id = %s
                                AND kind = %s AND lower(repo) = %s AND number = %s AND at >= to_timestamp(%s)""",
                             (me["id"], kind, *key, post.at))
        if done:
            notes.append("The approval it got no longer counts. Post the link again for a new one.")
        elif tries >= _TRIES:
            notes.append(f"GitHub refused it {_TRIES} times. Try it with a click.")
        elif any(p["id"] == me["id"] for p in _turns(kind, key, post)):
            try:
                prs.do(me, me["token"], kind, pr, _warnings(pr, kind, me["rules"])[1], "automatic")
            except prs.NotDone as e:
                notes.append(str(e))
                return False
            log.info("automatic: %s %s #%d as %s, %.0f s after it was posted",
                     kind, pr["repo"], pr["number"], me["login"], time.time() - post.at)
            return True
    return False


def _approve(me, key, pr, post, notes, read_at):
    if not _go(me, "approve", key, pr, post, notes, read_at):
        return False
    post.gave = time.time()
    post.ours.add((me["login"], pr["head"]))
    with _lock:
        _last[me["id"]] = time.time()
    return True


def _merge(me, key, pr, post, notes, read_at):
    """As _go. None, when other PRs of the repo came first and this one has to be read again."""
    with _lock:
        turn = _merges.setdefault(key[0], threading.Lock())
    with turn:
        return _go(me, "merge", key, pr, post, notes, read_at) if time.time() - post.read < _OLD else None


def _refused(e):
    """Whether it may be different the next time. When it's their token that no longer works, they don't have it on."""
    if str(e) != people.BUSY:
        _reload()
    return str(e) != prs.NOT_THERE


def _look(key, post):
    """
    One look at a PR, which approves or merges it when it's time. Returns what to say about it, in how many
    seconds to look again (None: there is no more to do), and the sign for the reply (None: nothing to reply yet).

    One of the people reads it. For the others it is the same PR, so GitHub is only asked what they may do in the repo.
    """
    if post.ours is None:
        _recall(key, post)
    asked = _turns("approve", key, post)
    reader, unsure, read_at = None, False, time.time()
    for me in asked:
        try:
            may, node = prs.look(me, me["token"], *key)
            reader = me
            break
        except Refused as e:       # GitHub isn't answering, or no longer takes their token
            unsure = _refused(e) or unsure
    if not asked and any(p["approve"] <= post.at for p in _on()):
        return f"Nobody has automatic approval on for {post.repo}.", _LATER, STOP
    if not asked:
        return "Posted before anyone had this on.", _LATER, None
    if not reader:
        return (_AGAIN, _SOON, None) if unsure else ("Nobody with automatic approval on can open it.", _LATER, STOP)
    post.reader, post.id, post.mark, post.read = reader["id"], node["id"], github.mark(node), time.time()

    def seen_by(me):
        return prs.seen_by(me, may if me is reader else prs.permission(me, me["token"], key[0]), node)

    pr = post.pr = seen_by(reader)
    post.repo, now = pr["repo"], time.time()
    if post.version[0] != pr["head"]:
        post.version = pr["head"], now if post.version[0] else prs.moment(pr["updatedAt"])
    if pr["state"] != "open":
        return pr["you"]["cannotApprove"], None, None

    missing, given, unsure, held, notes, own = _missing(pr, post), 0, False, {}, [], []
    asked.sort(key=lambda p: p["login"] == pr["by"]["login"])       # whoever wrote it is the last to be asked
    for me in asked:
        if given == missing:
            break
        if me["rules"] not in held:
            held[me["rules"]] = _held_back(pr, "approve", post, me["rules"])
        if held[me["rules"]]:
            continue
        try:
            if me["login"] == pr["raisedBy"]["login"]:       # GitHub takes no approval from whoever opened it
                own.append(me["name"])
                continue
            mine = seen_by(me)
            if not mine["you"]["cannotApprove"] and _approve(me, key, mine, post, notes, read_at):
                given += 1
                node = prs.after(me, "approve", node)
        except Refused as e:       # as above, or they are clicking right now
            unsure = _refused(e) or unsure
    approved = _approved(seen_by(reader), post)
    if given:
        return approved, 0, DONE
    if missing and held and all(held.values()):
        return _told(held, "")
    if missing and (notes or unsure):
        text = notes[0] if notes else _AGAIN
        return (text, _SOON, None) if text in (_AGAIN, prs.UNCLEAR) else (text, _LATER, STOP)
    if missing:
        needs = f"It needs {prs._count(missing, 'more approval' if approved else 'approval')}, and nobody"
        text = (f"{approved} {needs} else with automatic approval on can give one." if approved else
                f"{needs} with automatic approval on can give one.")
        return f"{text} {prs._names(own)} raised it." if own else text, _LATER, DONE if approved else STOP

    counting = time.time() - post.gave < _COUNTED       # GitHub may not have counted what it just got
    merging, unsure, held, blocked = _turns("merge", key, post), False, {}, []
    if not merging:
        return approved, _SOON if counting and pr["approval"] == "needed" else None, DONE
    for me in merging:
        if me["rules"] not in held:
            held[me["rules"]] = _held_back(pr, "merge", post, me["rules"])
        if held[me["rules"]]:
            continue
        try:
            mine = seen_by(me)
            if mine["you"]["cannotMerge"]:
                blocked.append(mine["you"]["cannotMerge"])
                continue
            merged = _merge(me, key, mine, post, notes, read_at)
            if merged:
                return f"{approved} Merged in the name of {me['name']}.", None, DONE
            if merged is None:
                return approved, 1, DONE
        except Refused as e:
            unsure = _refused(e) or unsure
    if prs.UNCLEAR in notes or (unsure and not notes + blocked):
        return _AGAIN, _SOON, None
    if all(held.values()):
        return _told(held, approved)
    if counting and blocked and not notes:
        return approved, _SOON, DONE
    return " ".join([approved, *(notes + blocked)[:1]]), _LATER, DONE


# --- replying in Slack --------------------------------------------------------------------

def _recall(key, post):
    """What a restart made us forget: in whose name it was approved here, and what the bot has replied."""
    found = db.rows("""SELECT login, sha, NULL FROM {s}.actions WHERE kind = 'approve' AND how = 'automatic' AND done
                       AND lower(repo) = %s AND number = %s
                       UNION ALL
                       SELECT sign, text, reply FROM {s}.answers WHERE posted = %s AND lower(repo) = %s AND number = %s""",
                    (*key, f"{post.at:.6f}", *key))
    post.answer = next((row for row in found if row[2]), None)
    post.ours = {row[:2] for row in found if not row[2]}


def _reply(key, post):
    """
    Say under the link how it stands. A new reply tells whoever posted it that something has happened; when only the
    words have changed, the last one is changed. Waiting is said only as long as nothing else has been.
    """
    with _lock:
        now, before, post.say = (post.sign, post.text), post.answer, None
    if not now[0] or (before and (before[:2] == now or (now[0] == WAIT and before[0] != WAIT))):
        return
    if before and before[0] == WAIT == now[0] and time.time() - post.said < _RARELY:
        post.say = post.said + _RARELY          # checks end one after another; that isn't worth a change each time
        return
    tries = post.failed[1] if post.failed[0] == now else 0
    if tries >= _SAY:
        return
    number, which = key[1], "" if post.alone else f"{post.repo} #{key[1]}: "
    try:
        reply = slack.reply(post.thread, f"{now[0]} {which}{slack.plain(now[1])} "
                            f"<{os.environ['PUBLIC_URL']}/#prs/{post.repo}/{number}|Open it on Evaluate PR>",
                            before[2] if before and before[0] == now[0] else None)
    except slack.Problem as e:
        if not e.wait:
            post.failed = now, tries + 1
        post.say = time.time() + (e.wait or _TROUBLE * 4 ** tries)
        log.warning("automatic: no reply about %s #%d: %s", post.repo, number, e)
        return
    post.answer, post.said = (*now, reply), time.time()
    db.run("""INSERT INTO {s}.answers (posted, repo, number, sign, text, reply) VALUES (%s, %s, %s, %s, %s, %s)
              ON CONFLICT (posted, repo, number)
              DO UPDATE SET sign = EXCLUDED.sign, text = EXCLUDED.text, reply = EXCLUDED.reply""",
           (f"{post.at:.6f}", *key, *post.answer))


# --- all of them --------------------------------------------------------------------------

def _handle(key, post):
    """A worker's job: look at one PR, and say how it stands."""
    try:
        text, wait, sign = _look(key, post)
    except Exception:
        log.exception("automatic")
        text, wait, sign = "Something went wrong here. The next try is in a moment.", _SOON, None
    with _lock:
        post.text, post.sign, post.compared = text, sign, time.time()
        post.soon = post.soon + 1 if wait == _SOON else 0
        if wait == _SOON:
            wait = min(2 ** post.soon, 60)
        post.due = None if wait is None else time.time() + wait
        _busy.discard(key)
        if post.again:
            post.again = False
            _poke(key, post)
    _wake.set()
    _replies.submit(_answer, key, post)


def _answer(key, post):
    try:
        _reply(key, post)
    except Exception:
        log.exception("automatic")


def _compare(waiting):
    """Whether something has happened to these PRs, 50 to a request. Those get a full look."""
    global _comparing
    try:
        groups, tokens = {}, {p["id"]: p["token"] for p in _on()}
        for key, post in waiting:
            groups.setdefault(tokens.get(post.reader), []).append((key, post))
        for token, group in groups.items():
            for i in range(0, len(group), 50):
                try:
                    marks = github.marks(token, [post.id for _, post in group[i:i + 50]]) if token else {}
                except ApiError as e:
                    log.warning("automatic: comparing: %s", e)
                    with _lock:
                        for key, post in group[i:i + 50]:
                            post.compared += 60
                            if e.status == 401:         # somebody else has to read it
                                _poke(key, post)
                    continue
                with _lock:
                    for key, post in group[i:i + 50]:
                        if marks.get(post.id) != post.mark:
                            _poke(key, post)
    finally:
        with _lock:
            _comparing = False
        _wake.set()


def look_around():
    """
    One round: whatever is new in the channel, and jobs for the workers. They wake us up when they are done. Returns
    after how many seconds to go round again if nothing happens.
    """
    global _comparing
    if not _on():
        with _lock:
            _posts.clear()
        slack.forget()
        return _NOBODY
    posted = slack.posted()
    now, times = time.time(), [at for at, *_ in posted.values()]
    with _lock:
        for key in set(_posts) - set(posted):
            del _posts[key]
        for key, (at, thread, repo) in posted.items():
            if key not in _busy and (key not in _posts or _posts[key].at != at):
                _posts[key] = _Post(at, thread, repo, alone=times.count(at) == 1)
        unsaid = [(key, post) for key, post in _posts.items() if post.say and post.say <= now]
        for _, post in unsaid:
            post.say = None
        free = {key: post for key, post in _posts.items() if post.due is not None and key not in _busy}
        due = sorted((key for key, post in free.items() if post.due <= now), key=lambda key: (free[key].due, free[key].at))
        jobs = [(key, free[key]) for key in due[:_WORKERS - len(_busy)]]
        _busy.update(key for key, _ in jobs)
        waiting = [] if _comparing else [
            (key, post) for key, post in free.items() if post.due > now and post.mark
            and now - post.compared >= (_MOVING if post.sign in (None, WAIT) else _STUCK)]
        for _, post in waiting:
            post.compared = now
        _comparing = _comparing or bool(waiting)
        next_due = min((post.due - now for post in free.values() if post.due > now), default=slack.EVERY)
    for key, post in jobs:
        _workers.submit(_handle, key, post)
    for key, post in unsaid:
        _replies.submit(_answer, key, post)
    if waiting:
        _workers.submit(_compare, waiting)
    return max(0.05, min(slack.EVERY, next_due))


def _loop():
    global _ended
    while True:
        try:
            wait = look_around()
        except Exception as e:
            log.warning("automatic: %s", e if isinstance(e, slack.Problem) else type(e).__name__)
            wait = max(_TROUBLE, getattr(e, "wait", 0))
        _ended = time.time()
        _wake.wait(wait)
        _wake.clear()


def start():
    """Go round from now on, if Slack is set up. For one process only, or things would be done twice."""
    if slack.ready():
        threading.Thread(target=_loop, name="automatic", daemon=True).start()


def state():
    """For /debug."""
    with _lock:
        waiting = sum(post.due is not None for post in _posts.values())
        return {"slack": slack.ready(), "people": len(_people.peek("on") or ()), "posts": len(_posts),
                "waiting": waiting, "busy": len(_busy), "secondsAgo": _ended and round(time.time() - _ended)}


def switches(me):
    """What this person has on, and whether they said so themselves."""
    mine = people.known(me["id"]) or {}
    return {"on": bool(mine.get("approveSince")), "merge": bool(mine.get("mergeSince")), "chosen": bool(mine.get("choseAt")),
            "channel": slack.channel()}


def page(me):
    """This person's switches, the rules, and what is posted in the channel in repos they can see."""
    visible = {r["name"].lower(): r["name"] for r in people.repos(me)["repos"]}
    with _lock:
        posts = sorted(((key, post) for key, post in _posts.items() if key[0] in visible),
                       key=lambda item: item[1].at, reverse=True)
        moving = any(key in _busy or (post.due is not None and (
            post.sign in (None, WAIT) or post.due < time.time() + _MOVING)) for key, post in posts)
    rules = _rules(people.known(me["id"])["rules"])
    return {**switches(me), "problem": slack.problem(), "moving": moving,
            "rules": _in_words(rules), "own": rules._asdict(), "default": _rules()._asdict(), "posts": [
                {"repo": visible[repo], "number": number,
                 "url": f"https://github.com/{github.org()}/{visible[repo]}/pull/{number}",
                 "title": post.pr and post.pr["title"], "by": post.pr and post.pr["by"]["name"], "text": post.text,
                 "at": datetime.datetime.fromtimestamp(post.at, datetime.timezone.utc)}
                for (repo, number), post in posts]}
