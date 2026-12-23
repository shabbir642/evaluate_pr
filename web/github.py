"""What the dashboard asks GitHub, always with the token of the person it is for."""
import datetime
import os

import prboard
from prboard import ApiError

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

_ONE = """query OnePR($org: String!, $repo: String!, $number: Int!) {
  repository(owner: $org, name: $repo) {
    viewerPermission
    pullRequest(number: $number) {
      number title url state isDraft createdAt updatedAt baseRefName headRefOid reviewDecision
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
      authors: commits(last: 100) { totalCount nodes { commit { author { user { login } } } } }
      latestOpinionatedReviews(first: 50) {
        nodes { state authorCanPushToRepository author { login ... on User { name } } commit { oid } }
      }
      commits(last: 1) { nodes { commit { statusCheckRollup { state contexts(first: 100) { totalCount nodes {
        __typename
        ... on CheckRun { name status conclusion detailsUrl isRequired(pullRequestNumber: $number) }
        ... on StatusContext { context state targetUrl isRequired(pullRequestNumber: $number) }
      } } } } } }
    }
  }
}"""

_APPROVERS = """query Approvers($org: String!, $repo: String!) {
  repository(owner: $org, name: $repo) {
    collaborators(first: 100, affiliation: ALL) { edges { permission node { login name } } }
  }
}"""


def org():
    return os.environ["EVAL_ORG"]


def request(url, token=None, method="GET", data=None, accept="application/vnd.github+json"):
    """(parsed JSON, headers with lower-case names); raises ApiError."""
    if url.startswith("/"):
        url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/") + url
    headers = {"Accept": accept, "User-Agent": "evaluate-pr", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        body, got = prboard._request(url, headers, method=method, data=data, timeout=20)
    except ValueError:
        raise ApiError(502, "GitHub sent something that isn't JSON") from None
    return body, {k.lower(): v for k, v in got.items()}


def graphql(token, query, /, whole=False, **variables):
    """The answer's data. GitHub can leave parts out and say why; with whole=True that is an error too."""
    body, _ = request("/graphql", token, "POST", {"query": query, "variables": variables})
    errors = (body or {}).get("errors")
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
    return found["viewerPermission"], found["pullRequest"]


def approvers(token, repo):
    """People whose approval counts in this repo, or None when the token may not know."""
    found = (graphql(token, _APPROVERS, org=org(), repo=repo).get("repository") or {}).get("collaborators")
    return found and [{"login": e["node"]["login"], "name": e["node"]["name"] or e["node"]["login"]}
                      for e in found["edges"] if e["permission"] in CAN_APPROVE]


def approve(token, repo, number, sha):
    request(f"/repos/{org()}/{repo}/pulls/{number}/reviews", token, "POST", {"event": "APPROVE", "commit_id": sha})


def merge(token, repo, number, sha):
    """A merge commit, as the org does it; GitHub refuses if `sha` is no longer the latest commit."""
    request(f"/repos/{org()}/{repo}/pulls/{number}/merge", token, "PUT", {"merge_method": "merge", "sha": sha})
