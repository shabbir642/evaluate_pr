"""The dashboard against a pretend GitHub and a real Postgres (TEST_DATABASE_URL)."""
import base64
import datetime
import os
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
SITE = "https://evaluate-pr.test"
os.environ.update(
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL", ""), EVAL_DB_SCHEMA="evaluate_pr_test", EVAL_ORG="acme",
    PUBLIC_URL=SITE, GH_OAUTH_CLIENT_ID="client-id", GH_OAUTH_CLIENT_SECRET="client-secret",
    TOKEN_KEY=base64.urlsafe_b64encode(b"k" * 32).decode())

from web import automatic, db, github, people, prs, signin, slack  # noqa: E402
from web.app import create_app  # noqa: E402

if not os.environ["DATABASE_URL"]:
    pytest.exit("set TEST_DATABASE_URL to a Postgres these tests may write to", returncode=2)


def repo(name, permission="WRITE", private=True, archived=False):
    return {"name": name, "isPrivate": private, "isArchived": archived, "viewerPermission": permission}


class PR:
    """A pull request that behaves like GitHub's: approvals count, required checks block, a push makes a new version."""

    def __init__(self, repo, number=1, by="cleo", author="raiser", base="uat", needed=1, hours=2, **more):
        self.repo, self.number, self.by, self.author, self.base, self.needed = repo, number, by, author, base, needed
        self.updated = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
        self.title, self.head, self.state, self.draft = f"Change {number}", "v1", "OPEN", False
        self.approvals, self.changes, self.asked, self.labels = [], [], [], []       # approvals: (login, version)
        self.checks = [("build", "passed", True)]                                    # (name, state, required)
        self.files, self.size, self.kind, self.association = ["src/a.js"], (1, 20), "User", "MEMBER"
        self.ended = 3600           # seconds since the checks ended that aren't running
        self.more = False           # whether its workflows have jobs that haven't started
        self.readers = []           # people without write access: their approvals don't count
        self.expected = []          # required checks that haven't started
        self.hidden = []            # states of checks beyond the ones GitHub lists
        self.ruleset = None         # approvals a ruleset asks for, next to the branch's own rule
        self.status = None          # overrides what GitHub would say about merging
        self.lingers = False        # the search still finds it after it was merged
        for name, value in more.items():
            assert hasattr(self, name), name
            setattr(self, name, value)

    def push(self, head):
        self.head, self.updated = head, datetime.datetime.now(datetime.timezone.utc)

    def decision(self):
        if self.changes:
            return "CHANGES_REQUESTED"
        needed = max(self.needed, self.ruleset or 0)
        if not needed:
            return None
        return "APPROVED" if len(self.approvals) >= needed else "REVIEW_REQUIRED"

    def merge_status(self):
        if self.status:
            return self.status
        bad = [required for _, state, required in self.checks if state in ("failed", "running")] + [True for _ in self.expected]
        if self.decision() in ("CHANGES_REQUESTED", "REVIEW_REQUIRED") or any(bad):
            return "BLOCKED"
        return "UNSTABLE" if bad else "CLEAN"

    def node(self, permission):
        person = lambda login: {"login": login, "name": login.title(), "__typename": self.kind}      # noqa: E731
        states = {s for _, s, _ in self.checks} | set(self.hidden)
        end = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=self.ended)).isoformat()
        rollup = self.checks and {
            "state": "FAILURE" if "failed" in states else "PENDING" if "running" in states else "SUCCESS",
            "contexts": {"totalCount": len(self.checks) + len(self.hidden), "statusContextCountsByState": [],
                         "checkRunCountsByState": [{"state": s, "count": sum(x == s for _, x, _ in self.checks)} for s in sorted(states)],
                         "nodes": [{
                "__typename": "CheckRun", "name": name, "isRequired": required, "detailsUrl": f"https://ci.test/{name}",
                "status": "IN_PROGRESS" if state == "running" else "COMPLETED", "completedAt": None if state == "running" else end,
                "conclusion": {"passed": "SUCCESS", "failed": "FAILURE", "skipped": "SKIPPED"}.get(state)}
                for name, state, required in self.checks]}}
        reviews = [("APPROVED", who, version) for who, version in self.approvals] + [
            ("CHANGES_REQUESTED", who, self.head) for who in self.changes]
        return {
            "id": f"{self.repo}/{self.number}", "number": self.number, "title": self.title, "state": self.state,
            "url": f"https://github.com/acme/{self.repo}/pull/{self.number}", "isDraft": self.draft,
            "createdAt": "2026-12-01T08:00:00Z", "updatedAt": self.updated.isoformat(),
            "baseRefName": self.base, "headRefOid": self.head, "reviewDecision": self.decision(),
            "mergeable": "CONFLICTING" if self.status == "DIRTY" else "MERGEABLE", "mergeStateStatus": self.merge_status(),
            "changedFiles": self.size[0], "additions": self.size[1], "deletions": 0, "authorAssociation": self.association,
            "author": person(self.author), "headRepositoryOwner": person(self.by),
            "repository": {"name": self.repo, "viewerPermission": permission},
            "labels": {"nodes": [{"name": name} for name in self.labels]}, "files": {"nodes": [{"path": f} for f in self.files]},
            "reviewRequests": {"nodes": [{"requestedReviewer": {"login": who}} for who in self.asked]},
            "baseRef": {
                "refUpdateRule": (self.needed or self.expected) and {
                    "requiredApprovingReviewCount": self.needed or None,
                    "requiredStatusCheckContexts": [name for name, _, required in self.checks if required] + self.expected} or None,
                "rules": {"nodes": [{"parameters": None}] + [
                    {"parameters": {"requiredApprovingReviewCount": self.ruleset}} for _ in [0] if self.ruleset]}},
            "latestOpinionatedReviews": {"nodes": [{"state": state, "author": person(who), "commit": {"oid": version},
                                                    "authorCanPushToRepository": who not in self.readers} for state, who, version in reviews]},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup or None, "checkSuites": {"nodes": [
                {"status": "QUEUED", "workflowRun": None},       # an app that has nothing to do here
                {"status": "IN_PROGRESS" if self.more or "running" in states else "COMPLETED", "workflowRun": {"databaseId": 1}}]}}}]}}


class FakeGitHub:
    """
    Tokens, sign-in codes and PRs it knows. `down` makes every call fail with that
    status; `broken` maps a query's name to the statuses its next calls fail with.
    """

    def __init__(self):
        self.tokens, self.codes, self.calls, self.down = {}, {}, [], None
        self.prs, self.broken, self.writes, self.before_write = [], {}, [], None

    def pr(self, *args, **more):
        self.prs.append(PR(*args, **more))
        return self.prs[-1]

    def asked(self, name):
        return sum(url == "/graphql" and f"query {name}(" in data["query"] for _, url, data in self.calls)

    def token(self, token, id, login, repos=(), scopes="repo", expires=None):
        self.tokens[token] = {"id": id, "login": login, "repos": list(repos), "scopes": scopes, "expires": expires}
        return token

    def request(self, url, token=None, method="GET", data=None, accept=None):
        self.calls.append((method, url, data))
        if self.down is not None:
            raise github.ApiError(self.down, "down")
        if url.endswith("/login/oauth/access_token"):
            got = self.codes.pop(data["code"], None)
            return ({"access_token": got} if got else {"error": "bad_verification_code"}), {}
        t = self.tokens.get(token)
        if not t:
            raise github.ApiError(401, "Bad credentials")
        if url == "/user":
            headers = {"x-oauth-scopes": t["scopes"]}
            if t["expires"]:
                headers["github-authentication-token-expiration"] = t["expires"]
            return {"id": t["id"], "login": t["login"], "name": None, "avatar_url": "https://avatars.test/1"}, headers
        rights = {r["name"]: r["viewerPermission"] for r in t["repos"]}
        if url != "/graphql":
            return self._write(t, rights, method, url, data), {}
        name, v = re.match(r"query (\w+)", data["query"])[1], data["variables"]
        if self.broken.get(name):
            raise github.ApiError(self.broken[name].pop(0), "Something went wrong")
        return getattr(self, "_" + name)(t, rights, v), {}

    @staticmethod
    def _page(items, after):
        start = int(after or 0)
        return {"pageInfo": {"hasNextPage": start + 2 < len(items), "endCursor": str(start + 2)}, "nodes": items[start:start + 2]}

    def _Repos(self, t, rights, v):
        return {"data": {"organization": {"repositories": self._page(t["repos"], v["after"])}}}

    def _OpenPRs(self, t, rights, v):
        assert v["search"].startswith("org:acme is:pr is:open archived:false updated:")
        older, newer = (datetime.datetime.fromisoformat(x) for x in v["search"].split("updated:")[1].split(".."))
        found = [p.node(rights[p.repo]) for p in self.prs
                 if p.repo in rights and (p.state == "OPEN" or p.lingers) and older <= p.updated <= newer + datetime.timedelta(seconds=1)]
        slow = ("reviewDecision", "commits")
        return {"data": {"search": self._page([{k: x for k, x in n.items() if k not in slow} for n in found], v["after"])}}

    def _SlowParts(self, t, rights, v):
        assert 0 < len(v["ids"]) <= 5
        nodes = {f"{p.repo}/{p.number}": p.node(None) for p in self.prs if p.repo in rights}
        return {"data": {"nodes": [{k: nodes[i][k] for k in ("id", "reviewDecision", "commits")} for i in v["ids"]]}}

    def _OnePR(self, t, rights, v):
        for p in self.prs:
            if (p.repo.lower(), p.number) == (v["repo"].lower(), v["number"]) and p.repo in rights:
                return {"data": {"repository": {"name": p.repo, "viewerPermission": rights[p.repo], "pullRequest": p.node(rights[p.repo])}}}
        what = "a PullRequest with the number of 1" if v["repo"] in rights else "a Repository with the name"
        return {"data": {"repository": None}, "errors": [{"message": f"Could not resolve to {what}."}]}

    def _Permission(self, t, rights, v):
        may = {name.lower(): permission for name, permission in rights.items()}.get(v["repo"].lower())
        return {"data": {"repository": {"viewerPermission": may}}} if may else {
            "data": {"repository": None}, "errors": [{"message": "Could not resolve to a Repository with the name."}]}

    def _Marks(self, t, rights, v):
        assert 0 < len(v["ids"]) <= 50
        nodes = {f"{p.repo}/{p.number}": p.node(None) for p in self.prs if p.repo in rights}
        return {"data": {"nodes": [nodes.get(i) for i in v["ids"]]}}

    def _Approvers(self, t, rights, v):
        if rights.get(v["repo"]) not in github.CAN_APPROVE:
            return {"data": {"repository": {"collaborators": None}}, "errors": [{"message": "Must have push access"}]}
        return {"data": {"repository": {"collaborators": {"edges": [
            {"permission": r["viewerPermission"], "node": {"login": other["login"], "name": other["login"].title()}}
            for other in self.tokens.values() for r in other["repos"] if r["name"] == v["repo"]]}}}}

    def _write(self, t, rights, method, url, data):
        repo, number, what = re.fullmatch(r"/repos/acme/([\w.-]+)/pulls/(\d+)/(reviews|merge)", url).groups()
        if self.broken.get("slow down"):
            raise github.SlowDown(403, "You have exceeded a secondary rate limit", self.broken["slow down"].pop(0))
        p = next(p for p in self.prs if (p.repo, p.number) == (repo, int(number)))
        assert method == {"reviews": "POST", "merge": "PUT"}[what]
        if self.before_write:
            self.before_write(p)
        if self.broken.get(what):
            raise github.ApiError(self.broken[what].pop(0), "Not allowed by a rule")
        if rights[repo] not in github.CAN_APPROVE or (what == "reviews" and p.author == t["login"]):
            raise github.ApiError(422, "Unprocessable Entity")
        self.writes.append((t["login"], what, repo, p.number, data))
        if what == "reviews":
            assert data["event"] == "APPROVE"
            p.approvals = [a for a in p.approvals if a[0] != t["login"]] + [(t["login"], data["commit_id"])]
            return {}
        if data["sha"] != p.head:
            raise github.ApiError(409, "Head branch was modified. Review and try the merge again.")
        p.state = "MERGED"
        return {"merged": True}


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(github, "request", fake.request)
    return fake


@pytest.fixture(autouse=True)
def clean():
    for table in ("people", "sessions", "actions"):
        db.run("DELETE FROM {s}." + table)
    db.run("DELETE FROM {s}.answers")
    for kept in (prs._lists, prs._slow, prs._slow_asked, prs._approvers, prs._permissions, prs._acting, prs._acted_at, people._known, people._reach,
                 signin._sessions, github._resting, github._next, automatic._people, automatic._posts, automatic._busy, automatic._last):
        kept.clear()
    slack.forget()
    github._APART = 0          # test_net.py has it as it is


class Browser:
    """A browser with cookies, on our site."""

    def __init__(self, app):
        self.http = app.test_client()

    def get(self, path):
        return self.http.get(path, base_url=SITE)

    def send(self, method, path, body=None, origin=SITE):
        return self.http.open(path, method=method, json=body, base_url=SITE,
                              headers={"Origin": origin} if origin else {})

    def cookie(self, name):
        c = self.http.get_cookie(name, domain="evaluate-pr.test")
        return c and c.value


@pytest.fixture
def browser(gh):
    app = create_app()
    return lambda: Browser(app)


@pytest.fixture
def signed_in(browser, gh):
    """signed_in(id, login) -> a browser that went through GitHub's sign-in."""
    def go(id=1, login="ana"):
        b = browser()
        state = b.get("/auth/github").location.split("state=")[1].split("&")[0]
        gh.codes["code"] = gh.token(f"gho_{login}", id, login, scopes="")
        assert b.get(f"/auth/github/callback?code=code&state={state}").location == "/"
        return b
    return go


@pytest.fixture
def member(gh, signed_in):
    """member(id, login, repo(...), ...) -> the browser of someone who has added a token for these repos."""
    def go(id, login, *repos):
        b = signed_in(id, login)
        gh.token(f"ghp_{login}", id, login, repos)
        assert b.send("POST", "/api/token", {"token": f"ghp_{login}"}).status_code == 200
        return b
    return go
