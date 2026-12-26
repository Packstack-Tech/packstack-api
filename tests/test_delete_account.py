"""DELETE /user removes every row the account owns.

    source testenv.sh && python -m pytest tests/test_delete_account.py -q
"""
import datetime
import secrets

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db
from sqlalchemy import inspect

import main
from api import user as user_api
from models.base import (
    AdConversion, AuthOtp, Base, Category, CategoryBenchmark, Comment, Condition,
    EmailVerification, Follow, Geography, HikerProfile, Image, Item, ItemCategory,
    ItemLog, Kit, KitItem, LikeComment, LikeImage, LikePost, LikeTrip, Pack,
    PackItem, PackSnapshot, Post, Reported, Trip, TripCondition, TripGeography,
    User, UserAttribution, UsernameHistory,
)
from oauth.models import OAuthAuthorizationCode, OAuthClient, OAuthGrant, OAuthToken
from utils.auth import generate_jwt

TODAY = datetime.date(2026, 1, 7)
NOW = datetime.datetime(2026, 1, 7, 12, 0)


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def isolate(client, monkeypatch):
    client.cookies.clear()
    monkeypatch.setattr(user_api, "enqueue_revenuecat_forget", lambda *a, **kw: None)


def add(row):
    db.session.add(row)
    db.session.flush()
    return row


def make_user():
    suffix = secrets.token_hex(4)
    with db():
        u = add(User(email=f"del-{suffix}@example.com", username=f"del{suffix}",
                     email_verified=True))
        db.session.commit()
        return {"id": u.id, "email": u.email,
                "headers": {"Authorization": f"Bearer {generate_jwt(u)}"}}


# --- one builder per kind of row; each returns every row that must be gone ----

def itemlog(uid):
    item = add(Item(user_id=uid, name="Tent"))
    return [item, add(ItemLog(item_id=item.id, user_id=uid, event_type="note", event_date=TODAY))]


def categorybenchmark(uid):
    return [add(CategoryBenchmark(user_id=uid, category_name="Shelter", lifespan_years=5))]


def packsnapshot(uid):
    return [add(PackSnapshot(pack_id=1, user_id=uid, version=1, title="Main", items=[],
                             removed_item_ids=[], versioned=True))]


def oauth(uid):
    oauth_client = add(OAuthClient(client_id=f"test-{secrets.token_hex(8)}", kind="dcr"))
    grant = add(OAuthGrant(user_id=uid, client_id=oauth_client.client_id, scope="read"))
    code = add(OAuthAuthorizationCode(
        code_hash=secrets.token_hex(32), grant_id=grant.id, client_id=grant.client_id,
        redirect_uri="http://localhost/cb", scope="read", code_challenge="x",
        resource="http://testserver/mcp", expires_at=NOW))
    tokens = [add(OAuthToken(
        token_hash=secrets.token_hex(32), grant_id=grant.id, kind=kind, family_id="f",
        scope="read", resource="http://testserver/mcp", expires_at=NOW))
        for kind in ("access", "refresh")]
    return [grant, code, *tokens]


def gear(uid):
    category = add(Category(user_id=uid, name="Odds"))
    ic = add(ItemCategory(user_id=uid, category_id=category.id))
    item = add(Item(user_id=uid, name="Stove", category_id=ic.id))
    old = add(Item(user_id=uid, name="Old stove", replaced_by_id=item.id))
    kit = add(Kit(user_id=uid, name="Cook"))
    return [category, ic, item, old, kit, add(KitItem(kit_id=kit.id, item_id=item.id))]


def trip(uid):
    t = add(Trip(user_id=uid, title="JMT"))
    profile = add(HikerProfile(user_id=uid, name="Me"))
    item = add(Item(user_id=uid, name="Quilt"))
    pack = add(Pack(user_id=uid, title="Main", trip_id=t.id, hiker_profile_id=profile.id))
    condition = add(Condition(name="Rain"))
    geography = add(Geography(name="Alpine"))
    return [t, profile, item, pack,
            add(PackItem(pack_id=pack.id, item_id=item.id)),
            add(TripCondition(trip_id=t.id, condition_id=condition.id)),
            add(TripGeography(trip_id=t.id, geography_id=geography.id))]


def social(uid):
    """The user's own content, with likes, comments and reports from others."""
    suffix = secrets.token_hex(4)
    other = add(User(email=f"fan-{suffix}@example.com", username=f"fan{suffix}")).id
    t = add(Trip(user_id=uid, title="PCT"))
    post = add(Post(user_id=uid, notes="hi"))
    image = add(Image(user_id=uid, trip_id=t.id))
    rows = [t, post, image, add(Follow(user_id=uid, following_id=other)),
            add(Follow(user_id=other, following_id=uid))]
    for who in (uid, other):
        comment = add(Comment(user_id=who, trip_id=t.id, comment="nice"))
        rows += [comment,
                 add(LikeComment(user_id=other, comment_id=comment.id)),
                 add(LikePost(user_id=who, post_id=post.id)),
                 add(LikeTrip(user_id=who, trip_id=t.id)),
                 add(LikeImage(user_id=who, image_id=image.id)),
                 # reported.id has no default: the key is composite, so no sequence
                 add(Reported(id=secrets.randbelow(2**31), user_id=who, trip_id=t.id))]
    return rows


def account(uid):
    email = db.session.get(User, uid).email
    return [add(EmailVerification(uid)),
            add(AuthOtp(email=email, otp_code="123456", expires_at=NOW)),
            add(UserAttribution(user_id=uid, gclid="x")),
            add(UsernameHistory(user_id=uid, username=f"old{secrets.token_hex(4)}")),
            add(AdConversion(user_id=uid, kind="sign_up", transaction_id=f"signup-{uid}",
                             event_at=NOW))]


BUILDERS = [itemlog, categorybenchmark, packsnapshot, oauth, gear, trip, social, account]


def identities(rows):
    db.session.flush()
    return [(type(r), inspect(r).identity) for r in rows]


def delete_and_check(client, user, keys):
    r = client.delete("/user", headers=user["headers"])
    assert r.status_code == 200, r.text
    with db():
        assert db.session.get(User, user["id"]) is None
        left = [model.__tablename__ for model, pk in keys
                if db.session.get(model, tuple(pk)) is not None]
        assert left == []


@pytest.mark.parametrize("build", BUILDERS, ids=lambda b: b.__name__)
def test_deletes_account_holding(client, build):
    user = make_user()
    with db():
        keys = identities(build(user["id"]))
        db.session.commit()
    delete_and_check(client, user, keys)


def test_deletes_account_holding_everything(client):
    user = make_user()
    with db():
        keys = identities([row for build in BUILDERS for row in build(user["id"])])
        db.session.commit()

    # A new table that hangs off a user must be added to delete_account and to
    # a builder above. user_id columns count even without a foreign key.
    owned = {"user"}
    while True:
        more = {t.name for t in Base.metadata.tables.values() if t.name not in owned and (
            "user_id" in t.c or any(fk.column.table.name in owned for fk in t.foreign_keys))}
        if not more:
            break
        owned |= more
    assert owned - {"user"} <= {model.__tablename__ for model, _ in keys}

    delete_and_check(client, user, keys)


def test_leaves_other_users_rows(client):
    """Another user's rows survive, unlinked from the deleted account's."""
    user, other = make_user(), make_user()
    with db():
        mine = add(Item(user_id=user["id"], name="Mine"))
        my_trip = add(Trip(user_id=user["id"], title="Mine"))
        item = add(Item(user_id=other["id"], name="Theirs", replaced_by_id=mine.id))
        pack = add(Pack(user_id=other["id"], title="Theirs", trip_id=my_trip.id))
        kept = identities([item, pack] + [
            row for build in (itemlog, categorybenchmark, packsnapshot, oauth)
            for row in build(other["id"])])
        gone = identities([mine, my_trip])
        item_id, pack_id = item.id, pack.id
        db.session.commit()

    delete_and_check(client, user, gone)
    with db():
        assert all(db.session.get(model, tuple(pk)) is not None for model, pk in kept)
        assert db.session.get(Item, item_id).replaced_by_id is None
        assert db.session.get(Pack, pack_id).trip_id is None
