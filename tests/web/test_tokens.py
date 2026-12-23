import datetime

import pytest
from conftest import repo

from web import crypto, db, github, people

TOKEN = "ghp_" + "a" * 32 + "WXYZ"


def stored():
    return db.row("SELECT count(*) FROM {s}.people")[0] + db.row("SELECT count(*) FROM {s}.tokens")[0]


def add(b, token=TOKEN):
    return b.send("POST", "/api/token", {"token": token})


def test_a_token_is_stored_encrypted_and_never_shown_again(gh, signed_in):
    b = signed_in(1, "ana")
    gh.token(TOKEN, 1, "ana", [repo("one")], scopes="read:org, repo", expires="2027-01-03 07:32:05 UTC")
    r = add(b, f"  {TOKEN}\n")
    assert r.status_code == 200
    assert r.json["token"]["last4"] == "WXYZ" and r.json["token"]["expiresAt"] == "2027-01-03T07:32:05+00:00"
    sealed = bytes(db.row("SELECT sealed FROM {s}.tokens")[0])
    assert TOKEN.encode() not in sealed and crypto.unseal(sealed, 1) == TOKEN
    for path in ("/api/me", "/api/repos", "/", "/debug"):
        assert TOKEN.encode() not in b.get(path).data


@pytest.mark.parametrize("token, says", [
    ("github_pat_11ABC", "fine-grained"),
    ("hunter2", "doesn't look like"),
    ("ghp_" + "é" * 20, "doesn't look like"),
    ("ghp_unknown", "doesn't accept"),
    ("ghp_other", "belongs to @ben"),
    ("ghp_noscope", "repo scope"),
    ("ghp_outsider", "can't open any of acme's private repos"),
    ("ghp_nothing", "can't open any of acme's private repos"),
])
def test_a_token_that_would_not_work_is_refused_with_the_reason(gh, signed_in, token, says):
    b = signed_in(1, "ana")
    gh.token("ghp_other", 2, "ben", [repo("one")])
    gh.token("ghp_noscope", 1, "ana", [repo("one")], scopes="public_repo, repo:status")
    gh.token("ghp_outsider", 1, "ana", [repo("open", "READ", private=False)])
    gh.token("ghp_nothing", 1, "ana", [])
    r = add(b, token)
    assert r.status_code == 422 and says in r.json["message"]
    assert stored() == 0 and b.get("/api/me").json["token"] is None


def test_nothing_is_stored_while_github_is_down(gh, signed_in):
    b = signed_in()
    gh.token(TOKEN, 1, "ana", [repo("one")])
    gh.down = 502
    assert "Try again" in add(b).json["message"] and stored() == 0


def test_an_empty_or_odd_body_is_refused(signed_in):
    b = signed_in()
    for body in ({}, {"token": "  "}, {"token": 5}, ["x"]):
        assert b.send("POST", "/api/token", body).status_code in (400, 422)


def test_replacing_and_removing(gh, signed_in):
    b = signed_in(1, "ana")
    gh.token(TOKEN, 1, "ana", [repo("one"), repo("two")])
    gh.token("ghp_newer9999", 1, "ana", [repo("two")])
    add(b)
    assert add(b, "ghp_newer9999").json["token"]["last4"] == "9999"
    assert [r["name"] for r in b.get("/api/repos").json["repos"]] == ["two"]
    assert b.send("DELETE", "/api/token").json["token"] is None
    assert stored() == 0 and db.row("SELECT count(*) FROM {s}.repo_rights")[0] == 0
    assert b.get("/api/me").status_code == 200 and "Add your GitHub token" in b.get("/api/repos").json["message"]


def test_a_failed_replacement_keeps_the_working_token(gh, signed_in):
    b = signed_in(1, "ana")
    gh.token(TOKEN, 1, "ana", [repo("one")])
    add(b)
    assert add(b, "ghp_wrong").status_code == 422
    assert people.token_of(1) == TOKEN


def test_tries_are_limited(gh, signed_in):
    b = signed_in(1, "ana")
    assert [add(b, "ghp_wrong").status_code for _ in range(11)] == [422] * 10 + [429]
    other = signed_in(2, "ben")
    assert add(other, "ghp_wrong").status_code == 422


def test_a_sealed_token_opens_only_for_its_owner_and_key(monkeypatch):
    sealed = crypto.seal(TOKEN, 1)
    assert crypto.seal(TOKEN, 1) != sealed
    with pytest.raises(crypto.CannotOpen):
        crypto.unseal(sealed, 2)
    monkeypatch.setenv("TOKEN_KEY", "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg=")
    with pytest.raises(crypto.CannotOpen):
        crypto.unseal(sealed, 1)


def test_a_token_sealed_with_a_lost_key_asks_for_a_new_one(gh, signed_in, monkeypatch):
    b = signed_in(1, "ana")
    gh.token(TOKEN, 1, "ana", [repo("one")])
    add(b)
    monkeypatch.setenv("TOKEN_KEY", "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg=")
    assert "Add it again" in b.get("/api/repos").json["message"]
    assert "Add it again" in b.get("/api/me").json["token"]["problem"]
    assert add(b).json["token"]["problem"] is None


def test_expiry_header():
    assert github.expiry({}) is None and github.expiry({"github-authentication-token-expiration": "soon"}) is None
    assert github.expiry({"github-authentication-token-expiration": "2027-01-03 13:02:05 +0530"}).year == 2027
    assert isinstance(people._now(), datetime.datetime)
