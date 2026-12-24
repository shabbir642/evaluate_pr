"""What the dashboard asks GitHub, always with the token of the person it is for."""
import datetime
import os
import threading
import time

from prboard import ApiError

from . import net
from .net import SlowDown

# Write access or higher: only these approvals count towards a branch's rules.
CAN_APPROVE = frozenset({"WRITE", "MAINTAIN", "ADMIN"})

_REPOS = """query Repos($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 100, after: $after, orderBy: {field: NAME, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { name isPrivate isArchived viewerPermission }
    }
  }
}"""


_LIST = """query OpenPRs($search: String!, $after: String) {
  search(query: $search, type: ISSUE, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      id number title url state isDraft createdAt updatedAt baseRefName headRefOid
      author { login ... on User { name } }
      headRepositoryOwner { login ... on User { name } }
      repository { name viewerPermission }
      labels(first: 20) { nodes { name } }
      reviewRequests(first: 20) { nodes { requestedReviewer { ... on User { login } } } }
      latestOpinionatedReviews(first: 20) { nodes { state author { login } commit { oid } } }
    } }
  }
}"""

# What GitHub takes long to work out, so it is asked for a few PRs at a time.
_SLOW = """query SlowParts($ids: [ID!]!) {
  nodes(ids: $ids) { ... on PullRequest {
    id reviewDecision
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
  } }
}"""

# When none of this has changed, the PR is as it was: see mark().
_MARK = """id state isDraft updatedAt baseRefName headRefOid reviewDecision
    commits(last: 1) { nodes { commit { statusCheckRollup { state contexts(first: 100) {
      checkRunCountsByState { state count } statusContextCountsByState { state count }
    } } } } }"""

_MARKS = """query Marks($ids: [ID!]!) {
  nodes(ids: $ids) { ... on PullRequest { """ + _MARK + """ } }
}"""

_ONE = """query OnePR($org: String!, $repo: String!, $number: Int!) {
  repository(owner: $org, name: $repo) {
    name viewerPermission
    pullRequest(number: $number) {
      """ + _MARK + """
      number title url createdAt
      mergeable mergeStateStatus additions deletions changedFiles authorAssociation
      author { __typename login ... on User { name } }
      headRepositoryOwner { login ... on User { name } }
      labels(first: 20) { nodes { name } }
      files(first: 100) { nodes { path } }
      baseRef {
        refUpdateRule { requiredApprovingReviewCount requiredStatusCheckContexts }
        rules(first: 50) { nodes { parameters {
          ... on PullRequestParameters { requiredApprovingReviewCount }
          ... on RequiredStatusChecksParameters { requiredStatusChecks { context } }
        } } }
      }
      latestOpinionatedReviews(first: 50) {
        nodes { state authorCanPushToRepository author { login ... on User { name } } commit { oid } }
      }
      commits(last: 1) { nodes { commit {
        statusCheckRollup { contexts(first: 100) { totalCount nodes {
          __typename
          ... on CheckRun { name status conclusion completedAt detailsUrl isRequired(pullRequestNumber: $number) }
          ... on StatusContext { context state createdAt targetUrl isRequired(pullRequestNumber: $number) }
        } } }
        checkSuites(first: 50) { nodes { status workflowRun { databaseId } } }
      } } }
    }
  }
}"""

_PERMISSION = """query Permission($org: String!, $repo: String!) {
  repository(owner: $org, name: $repo) { viewerPermission }
}"""

_APPROVERS = """query Approvers($org: String!, $repo: String!) {
  repository(owner: $org, name: $repo) {
    collaborators(first: 100, affiliation: ALL) { edges { permission node { login name } } }
  }
}"""


def org():
    return os.environ["EVAL_ORG"]


_lock = threading.Lock()
_resting = {}              # token -> until when GitHub wants to be left alone with it
_next = {}                 # token -> when it may write again
_APART = 0.8               # seconds between two approvals or merges with one token: GitHub allows 80 a minute


def _rest(token, seconds):
    if token:
        with _lock:
            _resting[token] = time.monotonic() + seconds


def _take_turns(token):
    """Wait until this token may write. Whoever comes later gets a later turn."""
    with _lock:
        turn = _next[token] = max(time.monotonic(), _next.get(token, 0.0) + _APART)
    time.sleep(max(0.0, turn - time.monotonic()))


def request(url, token=None, method="GET", data=None, accept="application/vnd.github+json"):
    """(parsed JSON, headers with lower-case names); raises ApiError."""
    left = _resting.get(token, 0.0) - time.monotonic()
    if left > 0:
        raise SlowDown(429, "GitHub asked us to wait", left)
    if url.startswith("/"):
        url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/") + url
    headers = {"Accept": accept, "User-Agent": "evaluate-pr", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        return net.ask(method, url, headers, data, again=method == "GET" or url.endswith("/graphql"))
    except SlowDown as e:
        _rest(token, e.seconds)
        raise


def graphql(token, query, /, whole=False, **variables):
    """The answer's data. GitHub can leave parts out and say why; with whole=True that is an error too."""
    body, headers = request("/graphql", token, "POST", {"query": query, "variables": variables})
    errors = (body or {}).get("errors")
    if errors and any(e.get("type") == "RATE_LIMITED" for e in errors):
        _rest(token, net.pause(headers))
        raise SlowDown(429, "GitHub asked us to wait", net.pause(headers))
    if not (body or {}).get("data") or (whole and errors):
        raise ApiError(502, (errors or [{}])[0].get("message") or "GitHub sent no data")
    return body["data"]


def person(token):
    """Whose token this is: {id, login, name, avatar}, and the response headers."""
    user, headers = request("/user", token)
    return {"id": user["id"], "login": user["login"], "name": user.get("name") or user["login"],
            "avatar": user.get("avatar_url") or ""}, headers


def scopes(headers):
    return {s.strip() for s in (headers.get("x-oauth-scopes") or "").split(",") if s.strip()}


def expiry(headers):
    """When a token stops working (GitHub sends '2027-01-03 07:32:05 UTC'), or None."""
    text = headers.get("github-authentication-token-expiration") or ""
    try:
        return datetime.datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def repos(token):
    """Every repo of the org this token reaches: [{name, permission, private, archived}]."""
    out, after = [], None
    while True:
        found = (graphql(token, _REPOS, org=org(), after=after).get("organization") or {}).get("repositories")
        if found is None:
            return out
        out += [{"name": r["name"], "permission": r["viewerPermission"] or "READ",
                 "private": r["isPrivate"], "archived": r["isArchived"]}
                for r in found["nodes"] if r]
        if not found["pageInfo"]["hasNextPage"]:
            return out
        after = found["pageInfo"]["endCursor"]


def open_prs(token, older, newer):
    """The org's open PRs last updated between two moments, as GitHub describes them."""
    out, after = [], None
    span = "..".join(t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in (older, newer))
    while True:
        found = graphql(token, _LIST, search=f"org:{org()} is:pr is:open archived:false updated:{span}",
                        after=after)["search"]
        out += [n for n in found["nodes"] if n]
        if not found["pageInfo"]["hasNextPage"]:
            return out
        after = found["pageInfo"]["endCursor"]


def slow_parts(token, ids):
    """{id: {reviewDecision, commits}} for these PRs."""
    return {n["id"]: n for n in graphql(token, _SLOW, ids=ids)["nodes"] if n}


def one_pr(token, repo, number):
    """(what this token may do in the repo, the PR as GitHub describes it). Missing or partly unreadable: ApiError."""
    found = graphql(token, _ONE, whole=True, org=org(), repo=repo, number=number)["repository"]
    return found["viewerPermission"], {**found["pullRequest"], "repo": found["name"]}


def mark(node):
    """What to compare to see whether anything has happened to a PR since."""
    rollup = [c["commit"]["statusCheckRollup"] or {} for c in node["commits"]["nodes"]]
    counts = [sorted((c["state"], c["count"]) for c in (r.get("contexts") or {}).get(kind) or [] if c["count"])
              for r in rollup for kind in ("checkRunCountsByState", "statusContextCountsByState")]
    return ([node[name] for name in ("state", "isDraft", "updatedAt", "baseRefName", "headRefOid", "reviewDecision")]
            + [r.get("state") for r in rollup] + counts)


def marks(token, ids):
    """{id: mark} for these PRs, at most 50: far less work for GitHub than reading them. Those it can't see are missing."""
    return {n["id"]: mark(n) for n in graphql(token, _MARKS, ids=ids)["nodes"] if n}


def permission(token, repo):
    """What this token may do in a repo. Missing: ApiError."""
    return graphql(token, _PERMISSION, whole=True, org=org(), repo=repo)["repository"]["viewerPermission"]


def approvers(token, repo):
    """People whose approval counts in this repo, or None when the token may not know."""
    found = (graphql(token, _APPROVERS, org=org(), repo=repo).get("repository") or {}).get("collaborators")
    return found and [{"login": e["node"]["login"], "name": e["node"]["name"] or e["node"]["login"]}
                      for e in found["edges"] if e["permission"] in CAN_APPROVE]


def approve(token, repo, number, sha):
    _take_turns(token)
    request(f"/repos/{org()}/{repo}/pulls/{number}/reviews", token, "POST", {"event": "APPROVE", "commit_id": sha})


def merge(token, repo, number, sha):
    """A merge commit, as the org does it; GitHub refuses if `sha` is no longer the latest commit."""
    _take_turns(token)
    request(f"/repos/{org()}/{repo}/pulls/{number}/merge", token, "PUT", {"merge_method": "merge", "sha": sha})
