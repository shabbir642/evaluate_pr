"""A person's token: adding, removing and using it, and the repos it reaches."""
import datetime

from . import crypto, db, github
from .github import ApiError
from .kept import Kept

RIGHTS_MAX_AGE = datetime.timedelta(minutes=10)

# The database is far away. All changes to these go through this process, so they can be kept; see forget().
_known = Kept(300)         # github id -> what we have about them, see known()
# github id -> what repos() answers, as long as that is new
_reach = Kept(lambda got: 0 if got["stale"] else (got["checkedAt"] + RIGHTS_MAX_AGE - _now()).total_seconds())


class Refused(Exception):
    """Something the person can fix; the text is shown to them."""


BUSY = "GitHub isn't answering right now. Try again in a minute."


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def forget(github_id):
    """After anything about this person has changed: the next look asks the database again."""
    _known.drop(github_id)
    _reach.drop(github_id)


def known(github_id):
    """What we have about someone who has added a token, or None. The token is still sealed."""
    def ask():
        r = db.row("""SELECT p.approve_since, p.merge_since, p.chose_at, p.rules, p.rights_at,
                             t.sealed, t.last4, t.expires_at, t.problem, t.added_at
                      FROM {s}.people p LEFT JOIN {s}.tokens t USING (github_id) WHERE github_id = %s""", (github_id,))
        return r and dict(zip(("approveSince", "mergeSince", "choseAt", "rules", "rightsAt",
                               "sealed", "last4", "expiresAt", "problem", "addedAt"), r))
    return _known.get(github_id, ask)


def _check(me, token):
    """GitHub's answers about a token `me` wants to add, or Refused saying what is wrong with it."""
    if token.startswith("github_pat_"):
        raise Refused("That's a fine-grained token. GitHub doesn't let those read test results, "
                      "so use a classic token with the repo scope.")
    if not (token.startswith("ghp_") and token.isascii() and token.replace("_", "").isalnum()
            and len(token) <= 255):
        raise Refused("That doesn't look like a GitHub token. Classic tokens start with ghp_.")
    try:
        owner, headers = github.person(token)
        if owner["id"] != me["id"]:
            raise Refused(f"That token belongs to @{owner['login']}. You're signed in as "
                          f"@{me['login']}, so it has to come from that account.")
        if "repo" not in github.scopes(headers):
            raise Refused("That token doesn't have the repo scope. Create a new one with the link "
                          "above, where it's already ticked.")
        repos = github.repos(token)
    except ApiError as e:
        if e.status == 401:
            raise Refused("GitHub doesn't accept that token. It may have expired or been deleted.")
        raise Refused(BUSY)
    if not any(r["private"] for r in repos):
        raise Refused(f"That token can't open any of {github.org()}'s private repos.")
    return owner, headers, repos


def _save_rights(run, github_id, repos):
    """In one trip; `run` is db.run or a transaction's. It locks the person: two tabs refreshing at once take turns."""
    run("""WITH person AS (UPDATE {s}.people SET rights_at = now() WHERE github_id = %(id)s RETURNING github_id),
                gone AS (DELETE FROM {s}.repo_rights WHERE github_id = %(id)s AND repo <> ALL(%(names)s::text[]))
           INSERT INTO {s}.repo_rights (github_id, repo, permission, archived)
           SELECT github_id, r.* FROM person, unnest(%(names)s::text[], %(permissions)s::text[], %(archived)s::boolean[]) AS r
           ON CONFLICT (github_id, repo) DO UPDATE SET permission = EXCLUDED.permission, archived = EXCLUDED.archived""",
        {"id": github_id, "names": [r["name"] for r in repos], "permissions": [r["permission"] for r in repos],
         "archived": [r["archived"] for r in repos]})


def add_token(me, token):
    token = token.strip()
    owner, headers, repos = _check(me, token)
    sealed = crypto.seal(token, me["id"])

    def work(t):
        # Approving and merging without a click is on for whoever is new here. The page says so, before and after.
        t.run("""INSERT INTO {s}.people (github_id, login, name, avatar, approve_since, merge_since)
                 VALUES (%s, %s, %s, %s, now(), now())
                 ON CONFLICT (github_id) DO UPDATE SET login = EXCLUDED.login, name = EXCLUDED.name,
                   avatar = EXCLUDED.avatar""", (me["id"], owner["login"], owner["name"], owner["avatar"]))
        t.run("""INSERT INTO {s}.tokens (github_id, sealed, last4, expires_at) VALUES (%s, %s, %s, %s)
                 ON CONFLICT (github_id) DO UPDATE SET sealed = EXCLUDED.sealed, last4 = EXCLUDED.last4,
                   expires_at = EXCLUDED.expires_at, problem = NULL, added_at = now()""",
              (me["id"], sealed, token[-4:], github.expiry(headers)))
        _save_rights(t.run, me["id"], repos)
    db.tx(work)
    forget(me["id"])


def remove_token(me):
    """Forget the person: token, rights and all. They stay signed in."""
    db.run("DELETE FROM {s}.people WHERE github_id = %s", (me["id"],))
    forget(me["id"])


def token_info(me):
    """What the page may know about the token, or None. Never the token itself."""
    got = known(me["id"])
    return got and got["sealed"] and {name: got[name] for name in ("last4", "expiresAt", "problem", "addedAt")}


def token_of(github_id):
    """The person's token, for a call on their behalf; Refused when there is none that works."""
    got = known(github_id)
    if not got or not got["sealed"]:
        raise Refused("Add your GitHub token first.")
    if got["problem"]:
        raise Refused(got["problem"])
    try:
        return crypto.unseal(got["sealed"], github_id)
    except crypto.CannotOpen:
        raise Refused(mark_problem(github_id, "Your saved token can't be read any more. Add it again."))


def mark_problem(github_id, text):
    db.run("UPDATE {s}.tokens SET problem = %s WHERE github_id = %s", (text, github_id))
    forget(github_id)
    return text


def token_rejected(github_id, token):
    """GitHub said no to this token. Noted only while it is still the one we keep: they may just have replaced it."""
    text = "GitHub no longer accepts your token. It may have expired or been deleted. Add a new one."
    db.run("UPDATE {s}.tokens SET problem = %s WHERE github_id = %s AND last4 = %s", (text, github_id, token[-4:]))
    forget(github_id)
    return text


def repos(me, refresh=False):
    """
    {repos, checkedAt, stale} for the person's token, asked again from GitHub when
    the stored answer is older than RIGHTS_MAX_AGE. When GitHub is down the stored
    answer is returned with stale: True.
    """
    token = token_of(me["id"])
    if refresh:
        _reach.drop(me["id"])
    return _reach.get(me["id"], lambda: _repos(me, token, refresh))


def _repos(me, token, refresh):
    at, stale = known(me["id"])["rightsAt"], False
    if refresh or at is None or _now() - at > RIGHTS_MAX_AGE:
        try:
            found = github.repos(token)
            _save_rights(db.run, me["id"], found)
            _known.drop(me["id"])
            at = _now()
        except ApiError as e:
            if e.status == 401:
                raise Refused(token_rejected(me["id"], token))
            stale = True
    got = db.rows("SELECT repo, permission, archived FROM {s}.repo_rights WHERE github_id = %s ORDER BY lower(repo)",
                  (me["id"],))
    return {"checkedAt": at, "stale": stale, "org": github.org(),
            "repos": [{"name": n, "permission": p, "archived": a,
                       "canApprove": p in github.CAN_APPROVE and not a} for n, p, a in got]}
