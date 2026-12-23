"""What the dashboard asks GitHub, always with the token of the person it is for."""
import datetime
import os

import prboard
from prboard import ApiError

# Write access or higher: only these approvals count towards a branch's rules.
CAN_APPROVE = frozenset({"WRITE", "MAINTAIN", "ADMIN"})

_REPOS = """query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 100, after: $after, orderBy: {field: NAME, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { name isPrivate isArchived viewerPermission }
    }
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


def graphql(token, query, **variables):
    body, _ = request("/graphql", token, "POST", {"query": query, "variables": variables})
    if not (body or {}).get("data"):
        errors = (body or {}).get("errors") or [{}]
        raise ApiError(502, errors[0].get("message") or "GitHub sent no data")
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
