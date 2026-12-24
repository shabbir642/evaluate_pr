import base64
import time
import urllib.parse

import pytest

from web import db, net, signin


def start(b):
    r = b.get("/auth/github")
    return r, dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.location).query))


def test_sends_the_browser_to_github_asking_for_no_access(browser):
    r, asked = start(browser())
    assert r.status_code == 302 and r.location.startswith("https://github.com/login/oauth/authorize?")
    assert asked["client_id"] == "client-id"
    assert asked["redirect_uri"] == "https://evaluate-pr.test/auth/github/callback"
    assert asked["code_challenge_method"] == "S256" and len(asked["code_challenge"]) == 43
    assert "scope" not in asked
    cookie = r.headers["Set-Cookie"]
    assert all(part in cookie for part in ("__Host-", "Secure", "HttpOnly", "SameSite=Lax", "Path=/"))


def test_signs_in_and_out(browser, gh, signed_in):
    b = signed_in(7, "ana")
    assert b.get("/api/me").json["login"] == "ana"
    assert b"Your token" in b.get("/").data
    sid = b.cookie(signin.SESSION_COOKIE)
    assert db.row("SELECT count(*) FROM {s}.sessions WHERE id_hash::text LIKE %s", (f"%{sid}%",))[0] == 0
    assert b.send("POST", "/auth/signout").status_code == 204
    b.http.set_cookie(signin.SESSION_COOKIE, sid, domain="evaluate-pr.test", secure=True)
    assert b.get("/api/me").status_code == 401              # the old cookie is worthless, not just gone
    assert b"Sign in with GitHub" in b.get("/").data


def test_the_exchange_proves_it_is_the_same_browser(browser, gh):
    b = browser()
    _, asked = start(b)
    gh.codes["c"] = gh.token("gho_x", 1, "ana")
    b.get(f"/auth/github/callback?code=c&state={asked['state']}")
    sent = next(data for _, url, data in gh.calls if url.endswith("access_token"))
    assert base64.urlsafe_b64encode(signin._hash(sent["code_verifier"])).rstrip(b"=").decode() == asked["code_challenge"]


@pytest.mark.parametrize("break_it", ["wrong state", "no cookie", "no code", "github says no", "github down"])
def test_a_broken_sign_in_signs_nobody_in(browser, gh, break_it):
    b = browser()
    _, asked = start(b)
    state, code = asked["state"], "c"
    gh.codes["c"] = gh.token("gho_x", 1, "ana")
    if break_it == "wrong state":
        state = "x" * len(state)
    elif break_it == "no cookie":
        b = browser()
    elif break_it == "no code":
        code = ""
    elif break_it == "github says no":
        gh.codes.clear()
    else:
        gh.down = 502
    r = b.get(f"/auth/github/callback?code={code}&state={state}")
    assert r.location == "/?signin=failed"
    assert not b.cookie(signin.SESSION_COOKIE) and b.get("/api/me").status_code == 401


def test_an_answer_works_once(browser, gh):
    b = browser()
    _, asked = start(b)
    gh.codes["c"] = gh.token("gho_x", 1, "ana")
    assert b.get(f"/auth/github/callback?code=c&state={asked['state']}").location == "/"
    gh.codes["c"] = "gho_x"
    assert b.get(f"/auth/github/callback?code=c&state={asked['state']}").location == "/?signin=failed"


def test_cancelling_on_github_says_so(browser):
    b = browser()
    start(b)
    assert b.get("/auth/github/callback?error=access_denied&state=x").location == "/?signin=cancelled"


def test_a_session_ends(signed_in):
    b = signed_in()
    db.run("UPDATE {s}.sessions SET expires_at = now() - interval '1 second'")
    assert b.get("/api/me").status_code == 401
    signed_in(2, "ben")                                      # the next sign-in clears it away
    assert db.row("SELECT count(*) FROM {s}.sessions")[0] == 1


def test_a_session_ends_on_time_although_it_is_in_memory(signed_in):
    b = signed_in()
    db.run("UPDATE {s}.sessions SET expires_at = now() + interval '0.4 seconds'")
    signin._sessions.clear()
    assert b.get("/api/me").status_code == 200
    time.sleep(0.45)
    assert b.get("/api/me").status_code == 401


@pytest.mark.parametrize("origin", [None, "https://evil.test", "https://evaluate-pr.test.evil.test"])
def test_other_sites_cannot_act_for_someone(signed_in, origin):
    b = signed_in()
    for method, path in (("POST", "/api/token"), ("DELETE", "/api/token"), ("POST", "/auth/signout")):
        assert b.send(method, path, {"token": "ghp_x"}, origin=origin).status_code == 403
    assert b.get("/api/me").status_code == 200


def test_signed_out_people_get_the_sign_in_page_and_no_data(browser):
    b = browser()
    page = b.get("/")
    assert b"Sign in with GitHub" in page.data and page.headers["Cache-Control"] == "no-store"
    for path in ("/api/me", "/api/repos"):
        assert b.get(path).status_code == 401


def test_the_exchange_as_github_wants_it(monkeypatch):
    asked = []

    def answer(method, url, headers, data=None, again=True):
        asked.append((method, url, headers))
        if url.endswith("/user"):
            return {"id": 9, "login": "ana", "name": "Ana", "avatar_url": "https://a.test/9"}, {}
        return {"access_token": "gho_once"}, {}
    monkeypatch.setattr(net, "ask", answer)
    assert signin.finish("code", "s", "s.verifier") == {"id": 9, "login": "ana", "name": "Ana", "avatar": "https://a.test/9"}
    (method, url, headers), (_, user, user_headers) = asked
    assert (method, url) == ("POST", "https://github.com/login/oauth/access_token")
    assert headers["Accept"] == "application/json" and "Authorization" not in headers    # any other type gets a form back
    assert user == "https://api.github.com/user" and user_headers["Authorization"] == "Bearer gho_once"


def test_an_answer_that_is_not_json_is_a_failed_sign_in(monkeypatch):
    def garbage(*_, **__):
        raise net.ApiError(502, "That wasn't JSON")
    monkeypatch.setattr(net, "ask", garbage)
    with pytest.raises(signin.Failed):
        signin.finish("code", "s", "s.verifier")
