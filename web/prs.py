"""Open PRs as one person sees them, and approving and merging them in that person's name."""
import collections
import contextlib
import datetime
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import prboard

from . import db, github, people
from .github import ApiError
from .kept import Kept
from .net import SlowDown
from .people import Refused

log = logging.getLogger("evaluate-pr")

DAYS = 14
# GitHub takes over 10 s for two weeks of PRs in one go and 5 s this way: a light list in pieces (days ago), all at
# the same time, then approval and checks for a few PRs per request.
_SPANS = ((1, 0), (2, 1), (4, 2), (7, 4), (9, 7), (11, 9), (DAYS, 11))
_GROUP = 5
_SETTLED = 300             # seconds approval and checks are used again while nothing on the PR changes
_QUIET = 600               # not for PRs touched this recently: their checks may only be starting
FRESH = 45                 # seconds before a list is fetched again
_KEEP = 3600               # seconds an unused list, or what is known about a PR, stays in memory

# For lists. GitHub takes seconds for each, and counts every person's on their own.
_queries = ThreadPoolExecutor(100, thread_name_prefix="github")
_loads = ThreadPoolExecutor(30, thread_name_prefix="list")       # each waits for many of _queries
_aside = ThreadPoolExecutor(16, thread_name_prefix="pr")         # for one PR, so that it never waits for lists
_patient = threading.Semaphore(16)      # so many of the site's threads may wait for a first list; the rest stays free
_lock = threading.Lock()
_lists = {}                # github id -> _List
_slow = {}                 # PR id -> (its updatedAt, when asked, its slow parts), the same for everyone who can see it
_slow_asked = {}           # (PR id, its updatedAt) -> the Future of whoever asks for them right now
_approvers = Kept(600)     # (github id, repo) -> people
_permissions = Kept(600)   # (github id, repo) -> what they may do in it
_acting = set()            # (github id, repo, number) being approved or merged right now
_acted_at = {}             # the same -> when that was last done

NOT_THERE = "That PR doesn't exist, or your token can't see it."
UNCLEAR = "GitHub didn't answer, so it may or may not have gone through. Check the PR on GitHub before trying again."


class NotDone(Refused):
    """GitHub refused to approve or merge, or didn't say whether it has."""


class Changed(Exception):
    """The PR is not what the person was looking at. Carries it as it is now."""

    def __init__(self, message, pr):
        super().__init__(message)
        self.pr = pr


# --- reading GitHub's descriptions --------------------------------------------------------

def _person(node):
    login = (node or {}).get("login") or "ghost"
    return {"login": login, "name": (node or {}).get("name") or login}


def _code_by(node):
    """Who wrote it: the owner of the fork it comes from, else the account that raised it."""
    owner = node.get("headRepositoryOwner")
    return _person(owner if owner and owner["login"] != github.org() else node["author"])


def _labels(node):
    return [label["name"].lower() for label in node["labels"]["nodes"]]


def _approved_by(login, node):
    """'latest', 'older' or None: which version of the PR `login` has approved."""
    for r in node["latestOpinionatedReviews"]["nodes"]:
        if (r["author"] or {}).get("login") == login and r["state"] == "APPROVED":
            return "latest" if (r["commit"] or {}).get("oid") == node["headRefOid"] else "older"
    return None


def moment(text):
    return datetime.datetime.fromisoformat(text).timestamp()


def _rollup(node):
    commits = node["commits"]["nodes"]
    return (commits[0]["commit"]["statusCheckRollup"] if commits else None) or {}


_ROLLUP = {"SUCCESS": "passed", "FAILURE": "failed", "ERROR": "failed", "PENDING": "running", "EXPECTED": "running"}


def _checks_state(node):
    return _ROLLUP.get(_rollup(node).get("state"), "none")


_DECISION = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes", "REVIEW_REQUIRED": "needed"}


def _approval(node):
    return _DECISION.get(node["reviewDecision"], "not needed")


def _on_hold(labels):
    rules = [r for r in prboard.gate_rules_for(prboard.DEFAULT_CONFIG) if r.get("action") == "skip"]
    return bool(prboard.apply_gate_rules(rules, collections.defaultdict(str, labels=labels))[1])


def _row(me, node):
    """One line of the list."""
    login, by, author = me["login"], _code_by(node), _person(node["author"])
    can_approve = node["repository"]["viewerPermission"] in github.CAN_APPROVE
    asked = any((r["requestedReviewer"] or {}).get("login") == login for r in node["reviewRequests"]["nodes"])
    approval = _approval(node)
    yours = login in (by["login"], author["login"])
    you_approved = _approved_by(login, node)
    return {
        "repo": node["repository"]["name"], "number": node["number"], "title": node["title"], "url": node["url"],
        "base": node["baseRefName"], "by": by, "draft": node["isDraft"],
        "createdAt": node["createdAt"], "updatedAt": node["updatedAt"],
        "checks": _checks_state(node), "approval": approval,
        "selfApproved": bool(_approved_by(by["login"], node)), "yours": yours, "asked": asked,
        "waiting": (can_approve and not yours and not node["isDraft"] and you_approved != "latest"
                    and (asked or approval == "needed") and not _on_hold(_labels(node))),
    }


# --- the list -----------------------------------------------------------------------------

class _List:
    def __init__(self):
        self.rows, self.at, self.used, self.stale = None, 0.0, time.time(), False
        self.acted = 0.0            # when the person last approved or merged something here
        self.loading = None         # threading.Event while a fetch runs
        self.refused = None


def _twice(call, *args):
    """GitHub drops a request now and then; one more try usually works. Not when it says no or asks us to slow down."""
    try:
        return call(*args)
    except ApiError as e:
        if e.status in (401, 403, 429) or isinstance(e, SlowDown):
            raise
        return call(*args)


def _settled(node, kept, now):
    updated, asked, parts = kept
    return (updated == node["updatedAt"] and now - asked < _SETTLED and _checks_state(parts) != "running"
            and now - moment(updated) > _QUIET)


def _ask_slow_parts(token, nodes, ids):
    """{id: what _slow keeps about it} for these of the nodes."""
    now, out = time.time(), {}
    groups = [ids[i:i + _GROUP] for i in range(0, len(ids), _GROUP)]
    for found in _queries.map(lambda group: _twice(github.slow_parts, token, group), groups):
        out.update({i: (nodes[i]["updatedAt"], now, parts) for i, parts in found.items()})
    with _lock:
        _slow.update(out)
    return out


def _add_slow_parts(token, nodes):
    """
    The nodes with what GitHub takes long for, and how many had to be asked about. When many people open the site at
    the same time, each PR is asked about once: whoever is first asks, and the others wait for that.
    """
    now, mine, others = time.time(), {}, {}
    with _lock:
        for i in [i for i, kept in _slow.items() if now - kept[1] > _KEEP]:
            del _slow[i]
        slow = {i: _slow[i] for i, n in nodes.items() if i in _slow and _settled(n, _slow[i], now)}
        for i, n in nodes.items():
            if i not in slow:
                key = i, n["updatedAt"]
                if key in _slow_asked:
                    others[i] = _slow_asked[key]
                else:
                    mine[i] = _slow_asked[key] = Future()
    found = {}
    try:
        found = _ask_slow_parts(token, nodes, list(mine))
    finally:                                    # before waiting for others: they may be waiting for these
        with _lock:
            for i in mine:
                del _slow_asked[i, nodes[i]["updatedAt"]]
        for i, asked in mine.items():
            asked.set_result(found.get(i))
    slow.update(found)
    theirs = {i: asked.result() for i, asked in others.items()}
    slow.update({i: got for i, got in theirs.items() if got})
    left = [i for i, got in theirs.items() if not got]          # it didn't work for them, but it may for us
    slow.update(_ask_slow_parts(token, nodes, left))
    return [{**n, **slow[i][2]} for i, n in nodes.items() if i in slow], len(mine) + len(left)


def _fetch(me, token, entry):
    now = datetime.datetime.now(datetime.timezone.utc)
    began = time.time()
    try:
        parts = _queries.map(lambda s: _twice(github.open_prs, token, now - datetime.timedelta(days=s[0]),
                                              now - datetime.timedelta(days=s[1])), _SPANS)
        # GitHub's search can still find a PR for a moment after it was merged.
        found = {n["id"]: n for part in parts for n in part if n["state"] == "OPEN"}
        nodes, asked = _add_slow_parts(token, found)
        rows = sorted((_row(me, n) for n in nodes), key=lambda r: r["updatedAt"], reverse=True)
        with _lock:
            if entry.acted < began:         # else this is from before what they just did; the next look fetches again
                entry.rows, entry.at = rows, time.time()
        entry.stale, entry.refused = False, None
        log.info("list: %d PRs, %d looked at closely, %.1f s", len(nodes), asked, time.time() - began)
    except ApiError as e:
        entry.stale = True
        entry.refused = people.token_rejected(me["id"], token) if e.status == 401 else None
    except Exception:
        entry.stale = True
        log.exception("list")
    finally:
        done, entry.loading = entry.loading, None
        done.set()


def renew(me, refresh=False):
    """Fetch this person's list behind the scenes, unless it is new or on its way. Returns it, and what to wait for."""
    token = people.token_of(me["id"])
    now = time.time()
    with _lock:
        for key in [k for k, e in _lists.items() if now - e.used > _KEEP and not e.loading]:
            del _lists[key]
        entry = _lists.setdefault(me["id"], _List())
        entry.used = now
        if not entry.loading and (refresh or now - entry.at > FRESH):
            entry.loading = threading.Event()
            _loads.submit(_fetch, me, token, entry)
        return entry, entry.loading


def listing(me, refresh=False):
    """
    {prs, at, loading, stale}: the org's open PRs of the last DAYS days that this
    person's token can see. The first call waits for GitHub, but not for long: prs is
    None when the first list is still on its way. Later ones answer at once with the
    last list, and fetch a new one behind it when it is FRESH seconds old.
    """
    entry, loading = renew(me, refresh)
    if entry.rows is None and loading and _patient.acquire(blocking=False):
        try:
            loading.wait(10)
        finally:
            _patient.release()
    if entry.refused:
        raise Refused(entry.refused)
    if entry.rows is None and not entry.loading:
        raise Refused(people.BUSY)
    return {"prs": entry.rows, "at": datetime.datetime.fromtimestamp(entry.at, datetime.timezone.utc),
            "loading": entry.loading is not None, "stale": entry.stale, "days": DAYS}


def forget(github_id):
    """After a token is added, replaced or removed: nothing read with the old one may be shown."""
    with _lock:
        _lists.pop(github_id, None)
    _approvers.clear()
    _permissions.clear()


def _acted(me, kind, repo, number):
    """Bring the kept list in line with what was just done; the next look fetches a new one."""
    with _lock:
        if len(_acted_at) > 5000:
            _acted_at.clear()
        _acted_at[me["id"], repo.lower(), number] = time.time()
        entry = _lists.get(me["id"])
        if not entry or entry.rows is None:
            return
        entry.at, entry.acted = 0.0, time.time()
        if kind == "merge":
            entry.rows = [r for r in entry.rows if (r["repo"], r["number"]) != (repo, number)]
        else:
            entry.rows = [{**r, "waiting": False} if (r["repo"], r["number"]) == (repo, number) else r
                          for r in entry.rows]


# --- one PR -------------------------------------------------------------------------------

def _names(items, limit=3):
    return prboard._names(items, limit)


def _count(n, one, many=None):
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def _branch_asks_for(node):
    """(how many approvals, the names of checks) the target branch requires, in its own rule and in rulesets."""
    branch = node["baseRef"] or {}
    rules = [branch.get("refUpdateRule") or {}] + [r["parameters"] or {} for r in (branch.get("rules") or {}).get("nodes") or []]
    counts = [r["requiredApprovingReviewCount"] for r in rules if r.get("requiredApprovingReviewCount") is not None]
    checks = {name for r in rules for name in r.get("requiredStatusCheckContexts") or []}
    checks |= {c["context"] for r in rules for c in r.get("requiredStatusChecks") or []}
    return max(counts, default=None), checks


_CONCLUSION = {"SUCCESS": "passed", "NEUTRAL": "skipped", "SKIPPED": "skipped"}


def _checks(node, required):
    """
    {state, failed, running: [{name, url, required}], missing: [required ones that didn't start],
     passed, skipped, unlisted: counts, endedAt: when the last one ended, unfinished: whether a workflow
     still has jobs to come}. GitHub lists 100 of them; `state` is about all.
    """
    listed = _rollup(node).get("contexts") or {"totalCount": 0, "nodes": []}
    ends = [c["completedAt"] if c["__typename"] == "CheckRun" else c["createdAt"] for c in listed["nodes"]]
    runs = [run for c in node["commits"]["nodes"] for run in (c["commit"].get("checkSuites") or {}).get("nodes") or []]
    out = {"state": _checks_state(node), "failed": [], "running": [], "passed": 0, "skipped": 0,
           "unlisted": listed["totalCount"] - len(listed["nodes"]),
           "endedAt": max((moment(end) for end in ends if end), default=0.0),
           # Other apps than GitHub Actions open a suite for every version, even when they have nothing to do.
           "unfinished": any(run["workflowRun"] and run["status"] != "COMPLETED" for run in runs)}
    missing = set(required)
    for c in listed["nodes"]:
        if c["__typename"] == "CheckRun":
            name, url = c["name"], c["detailsUrl"] or ""
            state = _CONCLUSION.get(c["conclusion"], "failed") if c["status"] == "COMPLETED" else "running"
        else:
            name, url = c["context"], c["targetUrl"] or ""
            state = _ROLLUP.get(c["state"], "failed")
        missing.discard(name)
        if state in ("passed", "skipped"):
            out[state] += 1
        else:
            out[state].append({"name": name, "url": url if url.startswith("https://") else None,
                               "required": bool(c["isRequired"])})
    return {**out, "missing": sorted(missing)}


SENSITIVE = "It changes sensitive files"
ONLY_OWN = "Only the person who wrote it has approved it."


def size_warning(files, lines):
    return f"It's big: {_count(files, 'file')}, {_count(lines, 'line')}."


def _flags(node):
    """What the engine's gate rules say about it, in words for the page. The base branch is left to the caller."""
    ctx = {"base": node["baseRefName"], "repo": f"{github.org()}/{node.get('repo', '')}", "title": node["title"],
           "files": [{"filename": f["path"]} for f in node["files"]["nodes"]],
           "changed_files": node["changedFiles"], "changed_lines": node["additions"] + node["deletions"],
           "is_bot": (node["author"] or {}).get("__typename") == "Bot",
           "author_association": node["authorAssociation"], "labels": _labels(node)}
    manual, skip = prboard.apply_gate_rules(prboard.gate_rules_for(prboard.DEFAULT_CONFIG), ctx)
    big = size_warning(ctx["changed_files"], ctx["changed_lines"])
    out = []
    for reason in skip + manual:
        if reason.startswith("targets protected branch"):
            continue
        what, _, detail = reason.partition(": ")
        out.append({
            "hold / WIP label": "It's labelled as on hold.",
            "touches sensitive paths": f"{SENSITIVE}: {detail}.",
            "large diff (files)": big, "large diff (lines)": big,
            "bot author": "A bot raised it.",
            "external author": "Someone from outside the org raised it.",
        }.get(what, reason[:1].upper() + reason[1:] + "."))
    return list(dict.fromkeys(out))


def check_warnings(checks):
    out = []
    if checks["failed"]:
        out.append(f"{_count(len(checks['failed']), 'check')} failed: {_names(c['name'] for c in checks['failed'])}.")
    if checks["running"]:
        n = len(checks["running"])
        out.append(f"{_count(n, 'check')} {'is' if n == 1 else 'are'} still running: "
                   f"{_names(c['name'] for c in checks['running'])}.")
    if checks["missing"]:
        n = len(checks["missing"])
        out.append(f"{_count(n, 'required check')} {'has' if n == 1 else 'have'} not started: {_names(checks['missing'])}.")
    return out


def _not_open(node):
    if node["state"] != "OPEN":
        return "It's already merged." if node["state"] == "MERGED" else "It's closed."
    return "It's still a draft." if node["isDraft"] else None


def _conflicts(node):
    return node["mergeStateStatus"] == "DIRTY" or node["mergeable"] == "CONFLICTING"


def _cannot_merge(node, permission, checks, approvals):
    base, status = node["baseRefName"], node["mergeStateStatus"]
    if _not_open(node):
        return _not_open(node)
    if permission not in github.CAN_APPROVE:
        return "Merging needs write access to this repo."
    if status in ("CLEAN", "UNSTABLE", "HAS_HOOKS"):
        return None
    if _conflicts(node):
        return f"It conflicts with {base}. That has to be fixed first."
    if status == "BEHIND":
        return f"It has to be updated with the latest {base} first."
    if status == "UNKNOWN":
        return "GitHub is still working out whether it can be merged."
    why = []
    if approvals["changes"]:
        why.append(f"{_names(p['name'] for p in approvals['changes'])} asked for changes")
    if node["reviewDecision"] == "REVIEW_REQUIRED":
        short = (approvals["needed"] or 0) - sum(p["counts"] for p in approvals["given"])
        why.append(f"it needs {_count(short, 'more approval')}" if short > 0 else "it needs another approval")
    for state, text in (("failed", "a required check failed"), ("running", "a required check is still running")):
        names = [c["name"] for c in checks[state] if c["required"]]
        if names:
            why.append(f"{text}: {_names(names)}")
    if checks["missing"]:
        why.append(f"a required check has not started: {_names(checks['missing'])}")
    return f"It can't be merged yet: {', and '.join(why) or f'a rule on {base} is blocking it'}."


def _details(me, permission, node, can_approve):
    """Everything the page shows about one PR, and what this person may do with it."""
    login, by, author = me["login"], _code_by(node), _person(node["author"])
    reviews = node["latestOpinionatedReviews"]["nodes"]
    needed, required = _branch_asks_for(node)
    checks = _checks(node, required)
    approvals = {
        "needed": needed,
        "given": [{**_person(r["author"]), "latest": (r["commit"] or {}).get("oid") == node["headRefOid"],
                   "ownCode": _person(r["author"])["login"] == by["login"], "counts": r["authorCanPushToRepository"]}
                  for r in reviews if r["state"] == "APPROVED"],
        "changes": [_person(r["author"]) for r in reviews if r["state"] == "CHANGES_REQUESTED"]}
    you_approved = _approved_by(login, node)

    cannot_approve = _not_open(node)
    if not cannot_approve and author["login"] == login:
        cannot_approve = "It was raised from your GitHub account, and GitHub doesn't let you approve those."
    elif not cannot_approve and permission not in github.CAN_APPROVE:
        cannot_approve = "Approving needs write access to this repo."
    elif not cannot_approve and you_approved == "latest":
        cannot_approve = "You've approved it."

    flags, shared = _flags(node), check_warnings(checks)
    if approvals["changes"]:
        shared.append(f"{_names(p['name'] for p in approvals['changes'])} asked for changes.")
    merging = list(shared)
    if node["baseRefName"] in prboard.DEFAULT_CONFIG["manual_base_branches"]:
        merging.insert(0, f"It goes into {node['baseRefName']}.")
    current = [p for p in approvals["given"] if p["latest"]]
    if not current:
        merging.append("Nobody has approved the latest version.")
    elif all(p["ownCode"] for p in current):
        merging.append(ONLY_OWN)
    merging += [f for f in flags if "on hold" in f]

    return {
        "repo": node["repo"], "number": node["number"], "title": node["title"], "url": node["url"],
        "base": node["baseRefName"], "head": node["headRefOid"], "state": node["state"].lower(), "by": by,
        "draft": node["isDraft"], "conflict": _conflicts(node),
        "raisedBy": author, "createdAt": node["createdAt"], "updatedAt": node["updatedAt"],
        "files": node["changedFiles"], "lines": node["additions"] + node["deletions"],
        "checks": checks, "approval": _approval(node), "approvals": approvals, "canApprove": can_approve,
        "you": {"ownCode": by["login"] == login,
                "approved": you_approved, "cannotApprove": cannot_approve,
                "cannotMerge": _cannot_merge(node, permission, checks, approvals)},
        "settling": node["state"] == "OPEN" and node["mergeStateStatus"] == "UNKNOWN",
        "warnings": {"approve": shared + flags, "merge": merging},
    }


def _who_can_approve(me, token, repo):
    try:
        return _approvers.get((me["id"], repo), lambda: _ask_who_can_approve(token, repo))
    except ApiError:
        return []


def _ask_who_can_approve(token, repo):
    found = github.approvers(token, repo)
    if found is None:       # GitHub tells this only to people with write access; we know who has added a token here
        found = [{"login": login, "name": name} for login, name in db.rows(
            """SELECT p.login, p.name FROM {s}.people p JOIN {s}.repo_rights r USING (github_id)
               WHERE r.repo = %s AND r.permission = ANY(%s)""", (repo, sorted(github.CAN_APPROVE)))]
    return sorted(found, key=lambda p: p["name"].lower())


def _asking(me, token, ask, *args):
    """Ask GitHub about one PR or repo. What goes wrong is said in words that the person can do something with."""
    try:
        return ask(token, *args)
    except ApiError as e:
        if e.status == 401:
            raise Refused(people.token_rejected(me["id"], token))
        if "Could not resolve to" in e.message:
            raise Refused(NOT_THERE)
        log.warning("%s: %s %s", ask.__name__, e.status, e.message[:200])
        raise Refused(people.BUSY)


def look(me, token, repo, number):
    """What this person may do in the repo, and the PR as GitHub describes it now. For seen_by()."""
    return _asking(me, token, github.one_pr, repo, number)


def permission(me, token, repo):
    """What this person may do in the repo, at most ten minutes ago."""
    return _permissions.get((me["id"], repo.lower()), lambda: _asking(me, token, github.permission, repo))


def seen_by(me, permission, node, can_approve=()):
    """The PR as this person may see and change it."""
    return _details(me, permission, node, list(can_approve))


def after(me, kind, node):
    """The PR as it must be now that this person has approved or merged it, until GitHub is asked again."""
    if kind == "merge":
        return {**node, "state": "MERGED"}
    others = [r for r in node["latestOpinionatedReviews"]["nodes"] if (r["author"] or {}).get("login") != me["login"]]
    mine = {"state": "APPROVED", "author": {"login": me["login"], "name": me["name"]}, "authorCanPushToRepository": True,
            "commit": {"oid": node["headRefOid"]}}
    return {**node, "mergeStateStatus": "UNKNOWN", "latestOpinionatedReviews": {"nodes": others + [mine]}}


def details(me, repo, number):
    token = people.token_of(me["id"])
    others = _aside.submit(_who_can_approve, me, token, repo)
    return seen_by(me, *look(me, token, repo, number), others.result())


# --- approving and merging ----------------------------------------------------------------

@contextlib.contextmanager
def one_at_a_time(me, repo, number, since=None):
    """
    Two clicks, or a click and the automatic approval, never do the same thing twice. since: when the PR was read, if
    that was before this: what they have done after that, it doesn't know about.
    """
    key = me["id"], repo.lower(), number
    with _lock:
        if key in _acting or (since and _acted_at.get(key, 0.0) >= since):
            raise Refused("That's already being done. Give it a moment.")
        _acting.add(key)
    try:
        yield
    finally:
        with _lock:
            _acting.discard(key)


def do(me, token, kind, pr, despite, how="click"):
    """Approve or merge exactly the version in `pr`, which was read just now, and write down who did it and how."""
    action = db.rows("""INSERT INTO {s}.actions (github_id, login, name, kind, repo, number, title, base, sha,
                                                 own_code, despite, how)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                     (me["id"], me["login"], me["name"], kind, pr["repo"], pr["number"], pr["title"], pr["base"], pr["head"],
                      pr["you"]["ownCode"], despite, how))[0][0]
    try:
        (github.approve if kind == "approve" else github.merge)(token, pr["repo"], pr["number"], pr["head"])
    except ApiError as e:
        if isinstance(e, SlowDown) or e.message.startswith("Base branch was modified"):      # it wasn't even tried
            db.run("DELETE FROM {s}.actions WHERE id = %s", (action,))
            raise Refused(people.BUSY)
        if e.status == 401:
            raise Refused(people.token_rejected(me["id"], token))
        raise NotDone(UNCLEAR if e.status == 0 or e.status >= 500 else f"GitHub refused: {e.message}")
    db.run("UPDATE {s}.actions SET done = true WHERE id = %s", (action,))
    _acted(me, kind, pr["repo"], pr["number"])


def act(me, kind, repo, number, head, seen):
    """
    Approve or merge in the person's own name, and return the PR with that. What it changes about the rest of the PR,
    GitHub works out in the moments after; the page reads it again then.

    Everything is read again with their token first. Nothing happens when they may
    not do it (Refused), or when the PR has a newer commit than `head`, the one they
    were looking at, or a warning that is not among those they have `seen` (Changed).
    """
    token = people.token_of(me["id"])
    with one_at_a_time(me, repo, number):
        others = _aside.submit(_who_can_approve, me, token, repo)
        permission, node = look(me, token, repo, number)
        pr = seen_by(me, permission, node, others.result())
        cannot = pr["you"]["cannotApprove" if kind == "approve" else "cannotMerge"]
        if cannot:
            raise Changed(cannot, pr)
        if pr["head"] != head:
            raise Changed("There's a newer version than the one you were looking at. Check it again.", pr)
        warnings = pr["warnings"][kind]
        if not set(warnings) <= set(seen):
            raise Changed("Something about it has changed. Check it again.", pr)
        do(me, token, kind, pr, warnings)
    return seen_by(me, permission, after(me, kind, node), others.result())


def history(me, limit=100):
    """Approvals and merges made here, newest first, in repos this person can see."""
    repos = [r["name"] for r in people.repos(me)["repos"]]
    return [{"name": r[0], "login": r[1], "kind": r[2], "repo": r[3], "number": r[4], "title": r[5], "base": r[6],
             "ownCode": r[7], "despite": r[8], "at": r[9], "how": r[10],
             "url": f"https://github.com/{github.org()}/{r[3]}/pull/{r[4]}"}
            for r in db.rows("""SELECT name, login, kind, repo, number, title, base, own_code, despite, at, how FROM {s}.actions
                                WHERE done AND repo = ANY(%s) ORDER BY at DESC LIMIT %s""", (repos, limit))]
