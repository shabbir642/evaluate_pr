"""
Sign in with GitHub, and the sessions that follow.

The OAuth app asks for no scopes, so GitHub only tells us who someone is. That
access token is used once, for that question, and is not kept.
"""
import base64
import hashlib
import hmac
import os
import secrets
import urllib.parse

from . import db, github
from .github import ApiError

DAYS = 7
SESSION_COOKIE = "__Host-evaluate-pr"
STATE_COOKIE = "__Host-evaluate-pr-signin"


class Failed(Exception):
    """Sign-in did not go through."""


def _hash(value):
    return hashlib.sha256(value.encode()).digest()


def public_url():
    return os.environ["PUBLIC_URL"].rstrip("/")


def _redirect_uri():
    return public_url() + "/auth/github/callback"


def start():
    """(GitHub's address to send the browser to, value for STATE_COOKIE)."""
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(_hash(verifier)).rstrip(b"=").decode()
    return "https://github.com/login/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": os.environ["GH_OAUTH_CLIENT_ID"], "redirect_uri": _redirect_uri(), "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "allow_signup": "false",
    }), f"{state}.{verifier}"


def finish(code, state, cookie):
    """The person GitHub sent back, or Failed. `cookie` ties the answer to the browser that asked."""
    want, _, verifier = (cookie or "").partition(".")
    if not (code and state and want and verifier) or not hmac.compare_digest(want.encode(), state.encode()):
        raise Failed("the answer doesn't belong to a sign-in from this browser")
    try:
        got, _ = github.request("https://github.com/login/oauth/access_token", method="POST", accept="application/json", data={
            "client_id": os.environ["GH_OAUTH_CLIENT_ID"], "client_secret": os.environ["GH_OAUTH_CLIENT_SECRET"],
            "code": code, "redirect_uri": _redirect_uri(), "code_verifier": verifier})
        if not (got or {}).get("access_token"):
            raise Failed((got or {}).get("error") or "GitHub sent no access token")
        return github.person(got["access_token"])[0]
    except ApiError as e:
        raise Failed(f"GitHub answered {e.status}")


def open_session(person):
    """A new session id for the browser's cookie."""
    sid = secrets.token_urlsafe(32)

    def work(t):
        t.run("DELETE FROM {s}.sessions WHERE expires_at < now()")
        t.run("""INSERT INTO {s}.sessions (id_hash, github_id, login, name, avatar, expires_at)
                 VALUES (%s, %s, %s, %s, %s, now() + make_interval(days => %s)) ON CONFLICT DO NOTHING""",
              (_hash(sid), person["id"], person["login"], person["name"], person["avatar"], DAYS))
    db.tx(work)
    return sid


def who(sid):
    """The person this session belongs to, or None."""
    r = sid and db.row("""SELECT github_id, login, name, avatar FROM {s}.sessions
                          WHERE id_hash = %s AND expires_at > now()""", (_hash(sid),))
    return {"id": r[0], "login": r[1], "name": r[2], "avatar": r[3]} if r else None


def close_session(sid):
    if sid:
        db.run("DELETE FROM {s}.sessions WHERE id_hash = %s", (_hash(sid),))
