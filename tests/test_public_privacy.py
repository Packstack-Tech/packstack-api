"""What an anonymous caller can read: a shared gear list by its uuid, and
nothing else about the person who made it.

    source testenv.sh && python -m pytest tests/test_public_privacy.py -q
"""
import datetime
import re
import secrets
import uuid

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db
from sqlalchemy import null

import main
from models.base import Brand, Category, Item, ItemCategory, Pack, PackItem, Trip, User
from utils.auth import generate_jwt

# Values planted in private columns. None may appear in an anonymous response.
PRIVATE_RETAILER = "SecretRetailer"
PRIVATE_PRICE = "98765.43"

TRIP_KEYS = {"id", "uuid", "title", "location", "start_date", "end_date", "temp_min", "temp_max",
             "temp_category", "distance", "daily_elevation_gain", "terrain", "pace", "notes", "published"}
USER_KEYS = {"username", "unit_distance", "unit_temperature", "unit_weight"}
PACK_KEYS = {"id", "title", "items"}
PACK_ITEM_KEYS = {"item_id", "quantity", "worn", "worn_quantity", "sort_order", "item"}
ITEM_KEYS = {"id", "name", "weight", "unit", "calories", "consumable", "notes", "product_url", "color",
             "category_id", "category", "brand", "product", "product_variant"}


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def make_trip(**trip_kw):
    """A user with one trip, one pack and one item with every private field set."""
    with db():
        suffix = secrets.token_hex(4)
        user = User(email=f"priv-{suffix}@example.com", username=f"priv{suffix}",
                    email_verified=True, is_subscribed=True)
        brand = Brand(name=f"Brand {suffix}")
        db.session.add_all([user, brand])
        db.session.flush()
        category = Category(name=f"Shelter {suffix}", user_id=user.id)
        db.session.add(category)
        db.session.flush()
        item_category = ItemCategory(user_id=user.id, category_id=category.id, sort_order=3)
        db.session.add(item_category)
        db.session.flush()
        item = Item(user_id=user.id, name="Tent", weight=900, unit="g", brand_id=brand.id,
                    category_id=item_category.id, price=PRIVATE_PRICE,
                    purchase_retailer=PRIVATE_RETAILER, acquired_date=datetime.date(2020, 1, 2))
        trip = Trip(user_id=user.id, title="Shared trip", **trip_kw)
        db.session.add_all([item, trip])
        db.session.flush()
        pack = Pack(user_id=user.id, trip_id=trip.id, title="Pack")
        db.session.add(pack)
        db.session.flush()
        db.session.add(PackItem(pack_id=pack.id, item_id=item.id, quantity=1))
        db.session.commit()
        return {"id": trip.id, "uuid": str(trip.uuid) if trip.uuid else None,
                "user_id": user.id, "username": user.username, "email": user.email,
                "brand": {"id": brand.id, "name": brand.name},
                "category": {"id": item_category.id, "category_id": category.id, "sort_order": 3,
                             "category": {"id": category.id, "name": category.name}},
                "headers": {"Authorization": f"Bearer {generate_jwt(user)}"}}


def shared_urls(key):
    return [f"/trip/public/{key}", f"/trip/{key}/ai-review"]


# --- uuid share links --------------------------------------------------------

@pytest.mark.parametrize("published", [False, True, None])
def test_uuid_link_works_whatever_published_says(client, published):
    trip = make_trip(published=null() if published is None else published)
    for url in shared_urls(trip["uuid"]):
        r = client.get(url)
        assert r.status_code == 200, (url, r.text)
        assert "Tent" in r.text


def test_uuid_link_works_when_removed_is_null(client):
    trip = make_trip(removed=null())
    for url in shared_urls(trip["uuid"]):
        assert client.get(url).status_code == 200


def test_public_trip_returns_only_allowlisted_fields(client):
    trip = make_trip()
    body = client.get(f"/trip/public/{trip['uuid']}").json()
    assert set(body) == {"trip", "user", "packs"}
    assert set(body["trip"]) == TRIP_KEYS
    assert set(body["user"]) == USER_KEYS
    [pack] = body["packs"]
    assert set(pack) == PACK_KEYS
    [pack_item] = pack["items"]
    assert set(pack_item) == PACK_ITEM_KEYS
    assert set(pack_item["item"]) == ITEM_KEYS
    # Exact, so a new column on these rows can't slip through.
    assert pack_item["item"]["brand"] == trip["brand"]
    assert pack_item["item"]["category"] == trip["category"]


def test_shared_trip_never_carries_private_values(client):
    trip = make_trip()
    for url in shared_urls(trip["uuid"]):
        text = client.get(url).text
        for private in (trip["email"], PRIVATE_RETAILER, PRIVATE_PRICE, "2020-01-02", "user_id"):
            assert private not in text, (url, private)


def test_removed_trip_is_404(client):
    trip = make_trip(removed=True)
    for url in shared_urls(trip["uuid"]) + shared_urls(trip["id"]):
        assert client.get(url).status_code == 404, url


def test_shared_uuid_skips_a_removed_clone(client):
    """Clones used to copy the uuid; deleting one must not kill the other's link."""
    shared = uuid.uuid4()
    make_trip(uuid=shared, removed=True)
    live = make_trip(uuid=shared)
    make_trip(uuid=shared)
    r = client.get(f"/trip/public/{shared}")
    assert r.status_code == 200
    assert r.json()["trip"]["id"] == live["id"]


# --- integer ids -------------------------------------------------------------

@pytest.mark.parametrize("published", [False, True])
def test_integer_id_is_404(client, published):
    trip = make_trip(published=published)
    for url in shared_urls(trip["id"]):
        assert client.get(url).status_code == 404, url


def test_integer_id_is_404_even_without_a_uuid(client):
    trip = make_trip(uuid=null())
    assert trip["uuid"] is None
    for url in shared_urls(trip["id"]):
        assert client.get(url).status_code == 404, url


@pytest.mark.parametrize("key", ["nope", "0", "-1", "²", "99999999999", pytest.param("9" * 5000, id="huge"), str(uuid.UUID(int=0))])
def test_unknown_keys_are_404(client, key):
    for url in shared_urls(key):
        assert client.get(url).status_code == 404


# --- removed endpoints -------------------------------------------------------

def test_leaky_endpoints_are_gone(client):
    trip = make_trip(published=True, end_date=datetime.date(2021, 1, 1))
    for url in (f"/user/id/{trip['user_id']}", f"/user/profile/{trip['username']}",
                f"/trip/info/{trip['uuid']}", f"/trip/info/{trip['id']}",
                f"/trip/meta/{trip['uuid']}", f"/trip/meta/{trip['id']}",
                f"/pack/trip/{trip['id']}/public", "/trip", "/trip/sitemap"):
        r = client.get(url)
        assert r.status_code in (401, 404, 405), (url, r.status_code)
        assert trip["email"] not in r.text and "Shared trip" not in r.text


def test_own_account_response_is_unchanged(client):
    trip = make_trip()
    for r in (client.get("/user", headers=trip["headers"]),
              client.put("/user", json={"bio": "hi"}, headers=trip["headers"])):
        assert r.status_code == 200
        body = r.json()
        assert body["email"] == trip["email"]
        assert body["is_subscribed"] is True and body["email_verified"] is True
        assert [t["id"] for t in body["trips"]] == [trip["id"]]
    assert client.get("/user").status_code == 401


# --- every other route -------------------------------------------------------

# Routes reachable without a session. Adding one here is a decision to publish
# what it returns: use an explicit field allowlist, never a raw row.
ANONYMOUS_ROUTES = {
    ("GET", "/health-check"),
    # Signing in and out
    ("POST", "/user/send-otp"), ("POST", "/user/verify-otp"),
    ("POST", "/user/google-auth"), ("POST", "/user/apple-auth"), ("POST", "/user/logout"),
    # Shared trips, by uuid
    ("GET", "/trip/public/{trip_id}"), ("GET", "/trip/{trip_id}/ai-review"),
    # Gear catalog: no user data
    ("GET", "/resources/brands"), ("GET", "/resources/brand/{brand_id}"),
    ("GET", "/resources/catalog/search"), ("GET", "/resources/catalog/categories"),
    ("GET", "/resources/catalog/browse/{slug}"), ("GET", "/resources/catalog/products/search"),
    # Checks its own bearer secret
    ("POST", "/webhook/revenuecat"),
}


def test_every_other_route_demands_a_session(client):
    operations = {(method.upper(), path) for path, item in main.app.openapi()["paths"].items()
                  for method in item}
    # The MCP connector's OAuth routes (only when MCP_ENABLED) are public by spec.
    operations = {o for o in operations if not o[1].startswith(("/oauth/", "/.well-known/"))}
    assert ANONYMOUS_ROUTES <= operations

    # authenticate() runs before the body is validated, so a bare request will do.
    open_routes = {(method, path) for method, path in operations - ANONYMOUS_ROUTES
                   if client.request(method, re.sub(r"{\w+}", "1", path)).status_code != 401}
    assert not open_routes
