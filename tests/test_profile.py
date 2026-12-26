"""Editing the public profile: clearing and validating fields, and usernames.

    source testenv.sh && python -m pytest tests/test_profile.py -q
"""
import datetime
import secrets

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db
from sqlalchemy.exc import IntegrityError

import main
from models.base import AuthOtp, User, UsernameHistory
from utils.auth import generate_jwt
from utils.profile import PROFILE_FIELDS
from utils.username import ADJECTIVES, NOUNS, generate_username, is_reserved, username_format_error


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def no_cookies(client):
    client.cookies.clear()


def name():
    return f"n{secrets.token_hex(5)}"


def make_user(**kw):
    username = kw.pop("username", None) or name()
    with db():
        user = User(email=f"{secrets.token_hex(6)}@example.com", username=username, **kw)
        db.session.add(user)
        db.session.commit()
        return {"id": user.id, "email": user.email, "username": username,
                "headers": {"Authorization": f"Bearer {generate_jwt(user)}"}}


def put(client, user, **body):
    return client.put("/user", json=body, headers=user["headers"])


def rename(client, user, username):
    return client.put("/user/username", json={"username": username}, headers=user["headers"])


def available(client, user, username):
    r = client.get("/user/username-available", params={"username": username}, headers=user["headers"])
    assert r.status_code == 200
    body = r.json()
    assert (body["reason"] is None) == body["available"]
    return body["available"]


FILLED = {"display_name": "Ada", "bio": "Hikes.",
          **{f: "https://example.com/ada" for f in PROFILE_FIELDS if f.endswith("_url")}}


# --- clearing ------------------------------------------------------------------

@pytest.mark.parametrize("field", PROFILE_FIELDS)
@pytest.mark.parametrize("empty", ["", "  "])
def test_empty_string_clears_only_that_field(client, field, empty):
    user = make_user(**FILLED)
    body = put(client, user, **{field: empty}).json()
    assert {f: body[f] for f in PROFILE_FIELDS} == {**FILLED, field: None}


def test_null_and_omitted_fields_are_left_alone(client):
    """What released web and mobile clients send, and have always got."""
    user = make_user(**FILLED)
    for payload in ({"unit_weight": "IMPERIAL"}, {"email": user["email"]},
                    {"unit_weight": "METRIC", "unit_distance": "KM", "unit_temperature": "C"},
                    {"overpack_mode": "off", "overpack_include_consumables": False},
                    {f: None for f in PROFILE_FIELDS},
                    {"username": "ignored", "reddit_url": "x"}):
        r = put(client, user, **payload)
        assert r.status_code == 200
        body = r.json()
        assert {f: body[f] for f in PROFILE_FIELDS} == FILLED
        assert body["username"] == user["username"]


# --- validation ------------------------------------------------------------------

@pytest.mark.parametrize("field,limit", [("display_name", 50), ("bio", 500)])
def test_text_length(client, field, limit):
    user = make_user()
    assert put(client, user, **{field: "é" * limit}).json()[field] == "é" * limit
    r = put(client, user, **{field: "x" * (limit + 1)})
    assert r.status_code == 400 and str(limit) in r.json()["detail"]


def test_text_is_tidied(client):
    body = put(client, make_user(), display_name=" Ada\n\u202eL  \x00", bio=" one\r\ntwo\x07 ").json()
    assert body["display_name"] == "Ada L"
    assert body["bio"] == "one\ntwo"


@pytest.mark.parametrize("url", ["https://example.com", "http://example.com/a?b=c#d", "HTTPS://Example.com/@ada"])
def test_links_accept_web_addresses(client, url):
    assert put(client, make_user(), personal_url=url).json()["personal_url"] == url


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "data:text/html,x", "ftp://example.com", "//example.com", "example.com",
    "https://", "https:example.com", "https://localhost", "https://user:pw@example.com",
    "https://example.com\\@evil.com", "https://exa mple.com", "java\nscript:alert(1)",
    "https://[bad", "https://example.com/" + "a" * 500])
@pytest.mark.parametrize("field", ["personal_url", "instagram_url"])
def test_links_refuse_anything_else(client, field, url):
    user = make_user(**FILLED)
    r = put(client, user, **{field: url, "bio": "new"})
    assert r.status_code == 400 and isinstance(r.json()["detail"], str)
    # Nothing is saved when one field is bad.
    assert client.get("/user", headers=user["headers"]).json()["bio"] == FILLED["bio"]


# --- username rules ----------------------------------------------------------------

def test_generated_names_pass_the_rules():
    longest = max(ADJECTIVES, key=len) + "-" + max(NOUNS, key=len) + "999"
    assert username_format_error(longest) is None
    assert username_format_error("swift-cedar123") is None
    for _ in range(200):
        generated = generate_username(lambda _: False)
        assert username_format_error(generated) is None and not is_reserved(generated)


@pytest.mark.parametrize("bad", ["", "ab", "a" * 16, "a.b.c", "a b c", "-abc", "abc_", "a/b", "ådam", "abc\n1", "abc?"])
def test_bad_format(client, bad):
    user = make_user()
    r = rename(client, user, bad)
    assert r.status_code == 400
    assert not available(client, user, bad)


@pytest.mark.parametrize("bad", ["admin", "Admin", "ad-min", "settings", "packstack", "Pack-Stack", "packstack_hq"])
def test_reserved(client, bad):
    user = make_user()
    assert rename(client, user, bad).status_code == 409
    assert not available(client, user, bad)


# --- changing a username --------------------------------------------------------------

def test_rename_keeps_the_old_name_for_its_owner(client):
    user, other = make_user(), make_user()
    old, new = user["username"], name()
    assert available(client, user, new)
    assert rename(client, user, new).json()["username"] == new

    for taken in (old, old.upper(), new, new.upper()):
        assert not available(client, other, taken)
        assert rename(client, other, taken).status_code == 409
    with db():
        [row] = db.session.query(UsernameHistory).filter_by(user_id=user["id"])
        assert row.username == old

    # Its owner can go back, and then the newer name is the one held.
    assert available(client, user, old)
    assert rename(client, user, old).json()["username"] == old
    with db():
        [row] = db.session.query(UsernameHistory).filter_by(user_id=user["id"])
        assert row.username == new
    assert rename(client, other, new).status_code == 409


def test_changing_only_case_leaves_no_history(client):
    user = make_user()
    upper = user["username"].upper()
    assert available(client, user, upper)
    assert rename(client, user, upper).json()["username"] == upper
    assert rename(client, user, upper).status_code == 200
    with db():
        assert db.session.query(UsernameHistory).filter_by(user_id=user["id"]).count() == 0


def test_three_changes_and_no_more(client):
    user = make_user()
    first, second = user["username"], name()
    # Refused and unchanged names don't count; going back to an old one does.
    assert rename(client, user, "no").status_code == 400
    assert rename(client, user, first).json()["username_changes"] == 0
    for n, new in enumerate((second, first, second), 1):
        assert available(client, user, new)
        assert rename(client, user, new).json()["username_changes"] == n

    for new in (first, name()):
        assert not available(client, user, new)
        r = rename(client, user, new)
        assert r.status_code == 403 and "support@" in r.json()["detail"]
    # Saving the name it already has is still fine.
    assert available(client, user, second)
    assert rename(client, user, second).status_code == 200
    body = put(client, user, bio="Still editable").json()
    assert (body["username"], body["username_changes"], body["bio"]) == (second, 3, "Still editable")


def test_profile_update_cannot_reset_the_count(client):
    user = make_user()
    rename(client, user, name())
    assert put(client, user, username_changes=0).json()["username_changes"] == 1


def test_database_refuses_names_differing_only_by_case():
    user = make_user()
    with pytest.raises(IntegrityError):
        make_user(username=user["username"].upper())


def test_losing_a_race_is_a_409(client, monkeypatch):
    from api import user as user_api
    user, other = make_user(), make_user()
    monkeypatch.setattr(user_api, "_username_available", lambda *a: True)
    assert rename(client, user, other["username"]).status_code == 409
    assert client.get("/user", headers=user["headers"]).json()["username"] == user["username"]


def test_username_endpoints_need_a_session(client):
    assert client.get("/user/username-available", params={"username": "abc"}).status_code == 401
    assert client.put("/user/username", json={"username": "abcd"}).status_code == 401


def test_deleting_the_account_frees_its_names(client):
    user, other = make_user(), make_user()
    old = user["username"]
    rename(client, user, name())
    assert client.delete("/user", headers=user["headers"]).status_code == 200
    assert rename(client, other, old).status_code == 200


# --- registration, where released app builds still send a username ----------------------

def register(client, username):
    email = f"{secrets.token_hex(6)}@example.com"
    r = client.post("/user/send-otp", json={"email": email, "username": username, "is_registration": True})
    if r.status_code != 200:
        return r
    with db():
        otp = db.session.query(AuthOtp).filter_by(email=email).one().otp_code
    return client.post("/user/verify-otp", json={
        "email": email, "otp": otp, "username": username, "is_registration": True})


def test_registration_honours_a_chosen_name(client):
    chosen = name()
    assert register(client, chosen).json()["user"]["username"] == chosen


def test_registration_cannot_take_a_held_or_reserved_name(client):
    user = make_user()
    rename(client, user, name())
    assert register(client, user["username"].upper()).status_code == 409
    assert register(client, "Support").status_code == 409


def test_registration_swaps_a_name_that_would_break_a_link(client):
    r = register(client, "a/b.c")
    assert r.status_code == 200
    assert username_format_error(r.json()["user"]["username"]) is None
