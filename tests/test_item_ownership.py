"""What a signed-in caller can read: their own gear, never another user's, and
never the credentials stored on their own account.

    source testenv.sh && python -m pytest tests/test_item_ownership.py -q
"""
import secrets

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db

import main
from models.base import Item, Kit, KitItem, Pack, PackItem, Trip, User
from utils.auth import generate_jwt

SECRET_PRICE = 98765.43
SECRET_COLUMNS = ("password", "apple_refresh_token", "google_refresh_token", "stripe_customer_id",
                  "stripe_sub_id", "google_id", "apple_id")
MISSING_ID = 2_000_000_000


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def make_user():
    with db():
        suffix = secrets.token_hex(4)
        user = User(email=f"own-{suffix}@example.com", username=f"own{suffix}", email_verified=True,
                    is_subscribed=True, **{c: f"SECRET-{c}-{suffix}" for c in SECRET_COLUMNS})
        db.session.add(user)
        db.session.flush()
        item = Item(user_id=user.id, name=f"Tent {suffix}", weight=900, unit="g", price=SECRET_PRICE)
        trip = Trip(user_id=user.id, title="Trip")
        db.session.add_all([item, trip])
        db.session.commit()
        return {"id": user.id, "item": item.id, "item_name": item.name, "trip": trip.id,
                "headers": {"Authorization": f"Bearer {generate_jwt(user)}"}}


@pytest.fixture
def me(client):
    return make_user()


@pytest.fixture
def victim(client):
    return make_user()


def rows(*ids, **kw):
    return [{"item_id": i, "quantity": 1, **kw} for i in ids]


def ids(body):
    return [i["item_id"] for i in body["items"]]


@pytest.mark.parametrize("path,name", [("/pack", "title"), ("/kit", "name")])
def test_create_and_update_drop_items_the_caller_does_not_own(client, me, victim, path, name):
    mixed = {name: "x", "items": rows(me["item"], victim["item"], MISSING_ID)}

    created = client.post(path, json=mixed, headers=me["headers"])
    assert created.status_code == 201, created.text
    updated = client.put(f"{path}/{created.json()['id']}", json={**mixed, name: "renamed"},
                         headers=me["headers"])
    assert updated.status_code == 200, updated.text
    listed = client.get(f"{path}s", headers=me["headers"])

    # The rest of the save still goes through.
    assert ids(created.json()) == ids(updated.json()) == [me["item"]]
    assert updated.json()[name] == "renamed"
    for r in (created, updated, listed):
        assert victim["item_name"] not in r.text


@pytest.mark.parametrize("path,parent,child,fk,name", [
    ("/pack", Pack, PackItem, "pack_id", "title"), ("/kit", Kit, KitItem, "kit_id", "name")])
def test_saving_keeps_a_foreign_item_that_was_already_there(client, me, victim, path, parent, child, fk, name):
    with db():
        row = parent(user_id=me["id"], **{name: "old"})
        db.session.add(row)
        db.session.flush()
        db.session.add(child(**{fk: row.id}, item_id=victim["item"], quantity=1))
        db.session.commit()
        row_id = row.id
    r = client.put(f"{path}/{row_id}", json={name: "new", "items": rows(victim["item"], me["item"])},
                   headers=me["headers"])
    assert r.status_code == 200, r.text
    assert sorted(ids(r.json())) == sorted([victim["item"], me["item"]])


def test_pack_update_without_items_does_not_empty_the_pack(client, me):
    pack = client.post("/pack", json={"title": "x", "items": rows(me["item"])}, headers=me["headers"]).json()
    client.put(f"/pack/{pack['id']}", json={"title": "x"}, headers=me["headers"])
    assert ids(client.get(f"/pack/{pack['id']}", headers=me["headers"]).json()) == [me["item"]]


def test_trip_no_longer_carries_the_user_row(client, me):
    r = client.get(f"/trip/{me['trip']}", headers=me["headers"])
    assert r.status_code == 200
    assert r.json()["id"] == me["trip"] and r.json()["user_id"] == me["id"]
    assert "user" not in r.json()


def test_no_read_returns_stored_credentials(client, me):
    """Every GET that needs no argument, plus the by-id reads of my own rows."""
    pack = client.post("/pack", json={"title": "p", "trip_id": me["trip"], "items": rows(me["item"])},
                       headers=me["headers"]).json()
    kit = client.post("/kit", json={"name": "k", "items": rows(me["item"])}, headers=me["headers"]).json()
    paths = {p for p, ops in main.app.openapi()["paths"].items() if "get" in ops and "{" not in p}
    paths |= {f"/trip/{me['trip']}", f"/pack/{pack['id']}", f"/pack/trip/{me['trip']}",
              f"/kit/{kit['id']}", f"/item/{me['item']}/log"}
    for path in sorted(p for p in paths if not p.startswith(("/oauth/", "/.well-known/"))):
        r = client.get(path, headers=me["headers"])
        assert r.status_code == 200, (path, r.text[:200])
        assert "SECRET-" not in r.text, path
