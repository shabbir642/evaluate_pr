"""The dashboard against a pretend GitHub and a real Postgres (TEST_DATABASE_URL)."""
import base64
import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
SITE = "https://evaluate-pr.test"
os.environ.update(
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL", ""), EVAL_DB_SCHEMA="evaluate_pr_test", EVAL_ORG="acme",
    PUBLIC_URL=SITE, GH_OAUTH_CLIENT_ID="client-id", GH_OAUTH_CLIENT_SECRET="client-secret",
    TOKEN_KEY=base64.urlsafe_b64encode(b"k" * 32).decode())

from web import db, github  # noqa: E402
from web.app import create_app  # noqa: E402

if not os.environ["DATABASE_URL"]:
    pytest.exit("set TEST_DATABASE_URL to a Postgres these tests may write to", returncode=2)


def repo(name, permission="WRITE", private=True, archived=False):
    return {"name": name, "isPrivate": private, "isArchived": archived, "viewerPermission": permission}


class FakeGitHub:
    """Tokens and sign-in codes it knows; `down` makes every call fail with that status."""

    def __init__(self):
        self.tokens, self.codes, self.calls, self.down = {}, {}, [], None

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
        assert url == "/graphql", url
        start = int(data["variables"]["after"] or 0)
        page = t["repos"][start:start + 2]
        more = start + 2 < len(t["repos"])
        return {"data": {"organization": {"repositories": {
            "pageInfo": {"hasNextPage": more, "endCursor": str(start + 2)}, "nodes": page}}}}, {}


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(github, "request", fake.request)
    return fake


@pytest.fixture(autouse=True)
def clean():
    for table in ("people", "sessions"):
        db.run("DELETE FROM {s}." + table)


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
