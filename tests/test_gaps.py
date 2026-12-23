"""
Gaps that let a PR look greener or better approved than it is.

Each was found by running the engine against what GitHub really answers: a
source it could not read, an approval of an older commit, a branch that needs
two approvals, and more checks than fit on one page.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _loader import pb

ME = "shabbir"
GREEN = [{"name": "ci", "status": "completed", "conclusion": "success"}]
RED = [{"name": "e2e", "status": "completed", "conclusion": "failure"}]

res = []
def chk(name, cond):
    res.append(bool(cond)); print(f"[{'PASS' if cond else 'FAIL'}] {name}")


def cfg(**over):
    c = dict(pb.DEFAULT_CONFIG); c["audit_log"] = ""; c.update(over); return c


class FakeGH:
    """GitHub as an ordinary (non-admin) token sees it. `deny` lists what it refuses."""

    def __init__(self, reviews=(), runs=GREEN, total=None, statuses=(), rule=None, rules=(), deny=(), sha="new"):
        self.reviews, self.runs, self.total = list(reviews), list(runs), total
        self.statuses, self.rule, self.rules, self.deny = list(statuses), rule, list(rules), set(deny)
        self.sha = sha; self.posts, self.puts, self.graphql = [], [], 0

    def login(self): return ME

    def get(self, path, params=None):
        for name in self.deny:
            if name in path: raise pb.ApiError(403, "Resource not accessible by personal access token")
        if path.endswith("/pulls/1"):
            return {"number": 1, "state": "open", "merged": False, "title": "PR", "base": {"ref": "uat"},
                    "head": {"sha": self.sha}, "user": {"login": "alice", "type": "User"},
                    "author_association": "MEMBER", "draft": False, "mergeable": True, "mergeable_state": "clean",
                    "changed_files": 1, "additions": 1, "deletions": 0, "labels": []}
        if "/check-runs" in path:
            size = (params or {}).get("per_page", 30)
            return {"total_count": self.total or len(self.runs), "check_runs": self.runs[:size]}
        if path.endswith("/status"): return {"statuses": self.statuses}
        if "/rules/branches/" in path: return self.rules
        raise pb.ApiError(404, "Not Found")           # classic protection: admins only

    def get_paginated(self, path, params=None, cap=300):
        return self.reviews if "/reviews" in path else [{"filename": "src/a.js"}]

    def branch_rule(self, owner, repo, base):
        self.graphql += 1
        if "graphql" in self.deny: raise pb.ApiError(502, "bad gateway")
        return self.rule or {"approvals": None, "contexts": set()}

    def post(self, path, body):
        self.posts.append(body)
        self.reviews.append(review(ME, self.sha)); return {}

    def put(self, path, body): self.puts.append(body); return {"merged": True}


def review(who, sha="new", state="APPROVED"):
    return {"state": state, "user": {"login": who}, "commit_id": sha}


def ev(gh, **c): return pb.evaluate_pr(gh, cfg(**c), "o", "r", 1, ME)


# --- 1. a source we cannot read may hide a failing check --------------------------------
gh = FakeGH(reviews=[review("bob")], deny=["/check-runs"], statuses=[{"context": "docs", "state": "success"}])
chk("check runs refused + one green status -> MANUAL_REVIEW", ev(gh)["verdict"] == "MANUAL_REVIEW")
chk("...and it says why", "could not read checks" in " ".join(ev(gh)["reasons"]))
pb.apply_pr(gh, cfg(enable_auto_merge=True), "o", "r", 1, ME)
chk("...and nothing is approved or merged", gh.posts == [] and gh.puts == [])
gh = FakeGH(reviews=[review("bob")], deny=["/status"])
chk("statuses refused + green check runs -> MANUAL_REVIEW", ev(gh)["verdict"] == "MANUAL_REVIEW")

many = [dict(GREEN[0], name=f"ci-{i}") for i in range(30)] + RED
chk("the 31st check is looked at too", ev(FakeGH(reviews=[review("bob")], runs=many))["verdict"] == "CHECKS_FAILED")
gh = FakeGH(reviews=[review("bob")], runs=[dict(GREEN[0], name=f"ci-{i}") for i in range(100)], total=140)
chk("more checks than one page holds -> MANUAL_REVIEW", ev(gh)["verdict"] == "MANUAL_REVIEW")

# --- 2. an approval counts for the commit it was given for ------------------------------
chk("an approval of the latest commit counts", ev(FakeGH(reviews=[review("bob")]))["verdict"] == "READY_TO_MERGE")
got = ev(FakeGH(reviews=[review("bob", "old")]))
chk("an approval of an older commit does not", got["verdict"] == "NEEDS_YOUR_APPROVAL" and got["approvals"] == "0/1")
chk("...and it says whose", any("older commit" in r and "bob" in r for r in got["reasons"]))
chk("a commit that no longer exists is an older one", ev(FakeGH(reviews=[review("bob", None)]))["approvals"] == "0/1")
got = ev(FakeGH(reviews=[review("bob", "old"), review("bob")]))
chk("approving again counts again", got["approvals"] == "1/1")
gh = FakeGH(reviews=[review(ME, "old")])
pb.apply_pr(gh, cfg(enable_auto_merge=True), "o", "r", 1, ME)
chk("your own older approval is renewed before a merge", [p["commit_id"] for p in gh.posts] == ["new"] and len(gh.puts) == 1)
chk("changes requested on an older commit still block",
    ev(FakeGH(reviews=[review("bob", "old", "CHANGES_REQUESTED")]))["verdict"] == "CHANGES_REQUESTED")

# --- 3. how many approvals a branch needs, without admin rights -------------------------
two = {"approvals": 2, "contexts": {"ci"}}
got = ev(FakeGH(reviews=[review("bob")], rule=two))
chk("a branch that needs two is not ready with one", got["verdict"] == "NEEDS_YOUR_APPROVAL" and got["approvals"] == "1/2")
gh = FakeGH(rule=two)
pb.apply_pr(gh, cfg(enable_auto_merge=True), "o", "r", 1, ME)
chk("...so your approval alone does not merge it", len(gh.posts) == 1 and gh.puts == [])
gh = FakeGH(rule={"approvals": 1, "contexts": {"ci", "e2e"}})
chk("a required check that has not reported is waited for", ev(gh)["verdict"] == "CHECKS_PENDING")
rules = [{"type": "pull_request", "parameters": {"required_approving_review_count": 3}}]
chk("the stricter of rule and ruleset wins", ev(FakeGH(rule=two, rules=rules))["approvals"] == "0/3")
chk("no answer about the rule: the configured default", ev(FakeGH(deny=["graphql"]))["approvals"] == "0/1")
gh = FakeGH(rule=two)
for _ in range(3): ev(gh)
chk("asked once per branch", gh.graphql == 1)

# what GitHub.branch_rule makes of GitHub's answer
real = pb.GitHub("token", "https://api.test"); sent = []
def answer(rule):
    def post(path, body): sent.append((path, body)); return {"data": {"repository": {"ref": {"refUpdateRule": rule}}}}
    real.post = post
    return real.branch_rule("o", "r", "feature/x")
chk("reads count and checks", answer({"requiredApprovingReviewCount": 2, "requiredStatusCheckContexts": ["ci"]}) == two)
chk("no rule on the branch", answer(None) == {"approvals": None, "contexts": set()})
chk("asks for the branch by its full name", sent[0][0] == "/graphql" and sent[0][1]["variables"]["ref"] == "refs/heads/feature/x")
real.post = lambda path, body: {"data": None, "errors": [{"message": "nope"}]}
try: real.branch_rule("o", "r", "uat"); chk("an error answer is an error", False)
except pb.ApiError: chk("an error answer is an error", True)

# --- 4. merges keep the branch's commits --------------------------------------------------
gh = FakeGH(reviews=[review("bob")])
pb.apply_pr(gh, cfg(enable_auto_merge=True), "o", "r", 1, ME)
chk("merges with a merge commit by default", gh.puts == [{"merge_method": "merge", "sha": "new"}])

print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
