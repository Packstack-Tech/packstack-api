"""Trip visibility: who can open a trip, and what an anonymous reader of a
public one is not told.

    source testenv.sh && python -m pytest tests/test_trip_visibility.py -q
"""
import datetime
import secrets
import uuid

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import main
from models.base import Pack, Trip, User
from utils.auth import generate_jwt

TODAY = datetime.datetime.utcnow().date()


def day(offset):
    return TODAY + datetime.timedelta(days=offset)


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def make_user():
    suffix = secrets.token_hex(4)
    with db():
        user = User(email=f"vis-{suffix}@example.com", username=f"vis{suffix}", is_subscribed=True)
        db.session.add(user)
        db.session.commit()
        return {"id": user.id, "headers": {"Authorization": f"Bearer {generate_jwt(user)}"}}


def make_trip(user, **kw):
    with db():
        trip = Trip(user_id=user["id"], **{"title": "Wind River", **kw})
        db.session.add(trip)
        db.session.flush()
        db.session.add(Pack(user_id=user["id"], trip_id=trip.id, title="Main"))
        db.session.commit()
        return {"id": trip.id, "uuid": str(trip.uuid)}


@pytest.fixture
def owner():
    return make_user()


def public(client, trip, **kw):
    return client.get(f"/trip/public/{trip['uuid']}", **kw)


def ai_review(client, trip, **kw):
    return client.get(f"/trip/{trip['uuid']}/ai-review", **kw)


def set_visibility(client, user, trip, visibility):
    return client.put(f"/trip/{trip['id']}/visibility", json={"visibility": visibility},
                      headers=user["headers"])


# --- each state --------------------------------------------------------------

def test_new_trips_are_unlisted(client, owner):
    trip = client.post("/trip", json={"title": "New"}, headers=owner["headers"]).json()
    assert trip["visibility"] == "unlisted"
    assert public(client, trip).status_code == 200


def set_default(client, user, visibility):
    return client.put("/user", json={"default_trip_visibility": visibility}, headers=user["headers"])


@pytest.mark.parametrize("visibility", ["private", "unlisted", "public"])
def test_new_trips_follow_the_account_default(client, owner, visibility):
    existing = make_trip(owner, visibility="unlisted")
    assert set_default(client, owner, visibility).json()["default_trip_visibility"] == visibility

    # A client can't override it here: PUT /trip/{id}/visibility does that.
    trip = client.post("/trip", json={"title": "New", "visibility": "public"}, headers=owner["headers"]).json()
    assert trip["visibility"] == visibility
    with db():
        pack = Pack(user_id=owner["id"], title="Loose")
        db.session.add(pack)
        db.session.commit()
        pack_id = pack.id
    generated = client.post(f"/pack/{pack_id}/generate", headers=owner["headers"])
    assert generated.status_code == 201
    trips = {t["id"]: t["visibility"] for t in client.get("/user", headers=owner["headers"]).json()["trips"]}
    assert trips.pop(existing["id"]) == "unlisted"
    assert set(trips.values()) == {visibility} and len(trips) == 2


def test_account_default_is_validated_and_kept(client, owner):
    assert client.get("/user", headers=owner["headers"]).json()["default_trip_visibility"] == "unlisted"
    assert set_default(client, owner, "everyone").status_code == 422
    set_default(client, owner, "private")
    # Older clients save settings without it.
    body = client.put("/user", json={"currency": "EUR"}, headers=owner["headers"]).json()
    assert body["default_trip_visibility"] == "private"


@pytest.mark.parametrize("visibility", ["unlisted", "public"])
def test_unlisted_and_public_open_by_link(client, owner, visibility):
    trip = make_trip(owner, visibility=visibility)
    assert public(client, trip).json()["trip"]["title"] == "Wind River"
    r = ai_review(client, trip)
    assert r.status_code == 200 and trip["uuid"] in r.text


def test_private_looks_exactly_like_a_missing_trip(client, owner):
    trip, missing = make_trip(owner, visibility="private"), {"uuid": str(uuid.uuid4())}
    for fetch in (public, ai_review):
        hidden, absent = fetch(client, trip), fetch(client, missing)
        assert hidden.status_code == absent.status_code == 404
        assert hidden.json() == absent.json()
        assert set(hidden.headers) == set(absent.headers)


def test_private_ai_review_opens_for_its_owner_only(client, owner):
    trip = make_trip(owner, visibility="private")
    r = ai_review(client, trip, headers=owner["headers"])
    assert r.status_code == 200 and "Wind River" in r.text
    # The link would be dead for whoever reads it.
    assert "Public page" not in r.text
    assert "no-store" in r.headers["cache-control"]

    assert ai_review(client, trip, headers=make_user()["headers"]).status_code == 404
    assert ai_review(client, trip, headers={"Authorization": "Bearer nope"}).status_code == 404
    # /public is cached by the CDN, so not even the owner gets a private trip there.
    assert public(client, trip, headers=owner["headers"]).status_code == 404


def test_a_stale_session_does_not_block_a_shared_trip(client, owner):
    trip = make_trip(owner)
    assert ai_review(client, trip, headers={"Authorization": "Bearer nope"}).status_code == 200


def test_owner_still_sees_a_private_trip(client, owner):
    trip = make_trip(owner, visibility="private")
    assert client.get(f"/trip/{trip['id']}", headers=owner["headers"]).json()["visibility"] == "private"
    [listed] = client.get("/user", headers=owner["headers"]).json()["trips"]
    assert listed["visibility"] == "private"


def test_public_response_is_cached_briefly_and_never_served_stale(client, owner):
    header = public(client, make_trip(owner)).headers["cache-control"]
    assert "s-maxage=30" in header and "stale" not in header


# --- changing it --------------------------------------------------------------

def test_owner_changes_visibility(client, owner):
    trip = make_trip(owner)
    for visibility, status in (("private", 404), ("public", 200), ("unlisted", 200)):
        r = set_visibility(client, owner, trip, visibility)
        assert r.status_code == 200 and r.json()["visibility"] == visibility
        assert public(client, trip).status_code == status


def test_only_the_owner_changes_visibility(client, owner):
    trip = make_trip(owner)
    assert set_visibility(client, make_user(), trip, "public").status_code == 404
    assert client.put(f"/trip/{trip['id']}/visibility", json={"visibility": "public"}).status_code == 401
    assert client.get(f"/trip/{trip['id']}", headers=owner["headers"]).json()["visibility"] == "unlisted"


def test_unknown_visibility_is_refused(client, owner):
    trip = make_trip(owner)
    assert set_visibility(client, owner, trip, "friends").status_code == 422
    with db(), pytest.raises(IntegrityError):
        db.session.execute(text("UPDATE trip SET visibility = 'friends' WHERE id = :id"), trip)


# --- older clients -------------------------------------------------------------

def test_older_clients_cannot_change_visibility_by_saving_a_trip(client, owner):
    trip = make_trip(owner, visibility="private")
    r = client.put("/trip", headers=owner["headers"], json={
        "id": trip["id"], "title": "Renamed", "published": True, "visibility": "public"})
    assert r.status_code == 200
    body = r.json()
    assert body["title"] == "Renamed" and body["visibility"] == "private"
    # Still sent, because released mobile builds have it in their types.
    assert body["published"] is False


def test_publish_toggle_is_gone(client, owner):
    trip = make_trip(owner)
    r = client.put(f"/trip/{trip['id']}/publish", headers=owner["headers"])
    assert r.status_code in (404, 405)


# --- copies ----------------------------------------------------------------------

@pytest.mark.parametrize("visibility", ["private", "public"])
def test_a_copy_is_unlisted_with_its_own_link(client, owner, visibility):
    trip = make_trip(owner, visibility=visibility, published=True)
    # Not even the account default: copying a private trip must not publish it.
    set_default(client, owner, "public")
    copy = client.post(f"/trip/{trip['id']}/clone", headers=owner["headers"]).json()
    assert copy["visibility"] == "unlisted" and copy["published"] is False
    assert copy["uuid"] != trip["uuid"]


# --- dates -------------------------------------------------------------------------

@pytest.mark.parametrize("start,end", [(5, 8), (-2, 3), (-3, 0), (5, None), (-400, None), (None, 5)])
def test_public_trip_hides_dates_until_it_ends(client, owner, start, end):
    dates = {"start_date": day(start) if start is not None else None,
             "end_date": day(end) if end is not None else None}
    trip = make_trip(owner, visibility="public", **dates)
    body = public(client, trip).json()["trip"]
    assert body["start_date"] is None and body["end_date"] is None
    anonymous = ai_review(client, trip).text
    other_user = ai_review(client, trip, headers=make_user()["headers"]).text
    for text_ in (anonymous, other_user):
        assert "**Dates:**" not in text_
        assert ("**Length:**" in text_) == (start is not None and end is not None)
    if start is not None:
        assert "**Dates:**" in ai_review(client, trip, headers=owner["headers"]).text


@pytest.mark.parametrize("visibility,start,end", [("public", -9, -5), ("unlisted", 5, 8)])
def test_dates_stay_on_ended_and_unlisted_trips(client, owner, visibility, start, end):
    trip = make_trip(owner, visibility=visibility, start_date=day(start), end_date=day(end))
    body = public(client, trip).json()["trip"]
    assert body["start_date"] == str(day(start)) and body["end_date"] == str(day(end))
    assert "**Dates:**" in ai_review(client, trip).text
