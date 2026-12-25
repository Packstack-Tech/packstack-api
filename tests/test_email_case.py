"""Emails match ignoring case and are stored lowercase.

    source testenv.sh && python -m pytest tests/test_email_case.py -q
"""
import secrets

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db

import main
from api import user as user_api
from models.base import AuthOtp, User
from utils.auth import generate_jwt


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def isolate(client, monkeypatch):
    # Logging in sets a cookie, which would outrank the next test's header.
    client.cookies.clear()
    monkeypatch.setattr(user_api, "enqueue_user_sync", lambda *a, **kw: None)


def make_user(email=None):
    suffix = secrets.token_hex(4)
    email = email or f"Case-{suffix}@Example.com"
    with db():
        u = User(email=email, username=f"case{suffix}", email_verified=True)
        db.session.add(u)
        db.session.commit()
        return {"id": u.id, "email": u.email,
                "headers": {"Authorization": f"Bearer {generate_jwt(u)}"}}


def stored_email(user_id):
    with db():
        return db.session.get(User, user_id).email


@pytest.mark.parametrize("typed", [str, str.lower, str.upper])
def test_login_finds_account_stored_with_capitals(client, typed):
    u = make_user()
    email = typed(u["email"])
    r = client.post("/user/send-otp", json={"email": email, "is_registration": False})
    assert r.status_code == 200, r.text
    with db():
        code = db.session.query(AuthOtp).filter_by(email=u["email"].lower()).one().otp_code
    r = client.post("/user/verify-otp", json={"email": email, "otp": code, "is_registration": False})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == u["id"]


def test_signup_refuses_email_that_differs_only_by_case(client):
    u = make_user()
    r = client.post("/user/send-otp", json={"email": u["email"].lower(), "is_registration": True})
    assert r.status_code == 409, r.text


def test_settings_stores_new_email_lowercase(client):
    u = make_user()
    new = f" New-{secrets.token_hex(4)}@Example.com "
    r = client.put("/user", json={"email": new}, headers=u["headers"])
    assert r.status_code == 200, r.text
    assert stored_email(u["id"]) == new.strip().lower()


def test_settings_refuses_email_of_another_account(client):
    u, other = make_user(), make_user()
    r = client.put("/user", json={"email": other["email"].lower()}, headers=u["headers"])
    assert r.status_code == 409, r.text
    assert stored_email(u["id"]) == u["email"]


def test_settings_save_with_unchanged_email(client):
    u = make_user()
    r = client.put("/user", json={"email": u["email"], "bio": "hi"}, headers=u["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["bio"] == "hi"


def test_google_signup_stores_lowercase(client, monkeypatch):
    sub = secrets.token_hex(8)
    email = f"Goog-{sub}@Example.com"
    monkeypatch.setattr(user_api, "GOOGLE_CLIENT_IDS", ["test"])
    monkeypatch.setattr(user_api.google_id_token, "verify_oauth2_token",
                        lambda *a: {"sub": sub, "email": email})
    r = client.post("/user/google-auth", json={"credential": "x"})
    assert r.status_code == 200, r.text
    assert stored_email(r.json()["user"]["id"]) == email.lower()
