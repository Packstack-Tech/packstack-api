import datetime
import logging
import uuid as uuid_module

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from fastapi_sqlalchemy import db
from pydantic import BaseModel
from typing import Literal, Optional
from sqlalchemy import or_
from sqlalchemy.orm import joinedload

from models.base import (
    User, Trip, Pack, PackItem, Item, CatalogProduct,
    TRIP_LIMIT_LIFETIME_START, trip_counts_toward_limit,
)
from tasks.enrich_trip import enrich_trip
from utils.ai_review import build_ai_review_markdown
from utils.pack_summary import serialize_pack_public
from utils.auth import authenticate, authenticate_optional
from utils.utils import clone_model

logger = logging.getLogger(__name__)

route = APIRouter()

# Number of trips a non-subscribed user may have. Counts active trips plus
# any deleted trip created on/after TRIP_LIMIT_LIFETIME_START, so deleting a
# trip doesn't free a slot (see models.base.trip_counts_toward_limit).
FREE_TRIP_LIMIT = 3


def count_trips_toward_limit(user_id: int) -> int:
    return db.session.query(Trip).filter(
        Trip.user_id == user_id,
        or_(Trip.removed == False,  # noqa: E712
            Trip.created_at >= TRIP_LIMIT_LIFETIME_START),
    ).count()


def _enforce_trip_limit(user: User):
    """Block non-subscribed users from exceeding the free trip allowance."""
    if user.is_subscribed:
        return

    if count_trips_toward_limit(user.id) >= FREE_TRIP_LIMIT:
        raise HTTPException(
            402, "Free accounts include three gear lists. Upgrade to Pro for unlimited.")


PUBLIC_TRIP_FIELDS = (
    "id", "uuid", "title", "location", "start_date", "end_date",
    "temp_min", "temp_max", "temp_category", "distance",
    "daily_elevation_gain", "terrain", "pace", "notes",
)


def _has_ended(trip: Trip) -> bool:
    """Whether the trip's last day is over everywhere on Earth: a date ends
    last at UTC-12. A trip without an end date is never known to be over."""
    today = (datetime.datetime.utcnow() - datetime.timedelta(hours=12)).date()
    return trip.end_date is not None and trip.end_date < today


def _hide_dates(trip: Trip) -> bool:
    """Public trips are listed, so exact dates would tell strangers when
    someone is (or will be) away from home. An unlisted link is only seen by
    people the owner gave it to, and keeps its dates."""
    return trip.visibility == "public" and not _has_ended(trip)


def _public_trip_fields(trip: Trip) -> dict:
    fields = {k: getattr(trip, k) for k in PUBLIC_TRIP_FIELDS}
    if _hide_dates(trip):
        fields["start_date"] = fields["end_date"] = None
    # The public site's type still has it.
    fields["published"] = trip.visibility == "public"
    return fields


def _public_packs_query(trip_id: int):
    """Packs for the public page, with a narrow CatalogProduct join.

    Item eagerly joins CatalogProduct (description, JSON specs, image url) on
    every load. The public serializer only reads the display name, so load
    just that to keep the row width and payload small for share pages.
    """
    item = joinedload(Pack.items).joinedload(PackItem.item)
    return (
        db.session.query(Pack)
        .filter_by(trip_id=trip_id)
        .options(item.joinedload(Item.catalog_product).load_only(
            CatalogProduct.product_name, CatalogProduct.status))
        .order_by(Pack.id)
    )


@route.get("/public/{trip_id}")
def fetch_public(trip_id: str, response: Response):
    """Everything the public pack page needs in one round trip: trip header,
    owner display units, and the packs in their public shape, so the page can
    render server-side without a client-side fetch after hydration.
    """
    trip = _resolve_public_trip(trip_id)

    user = db.session.query(User.username,
                            User.unit_distance,
                            User.unit_temperature,
                            User.unit_weight).filter_by(id=trip.user_id).first()
    if not user:
        raise HTTPException(404, "Trip owner not found.")

    packs = _public_packs_query(trip.id).all()

    # Public, read-only data: let the CDN and browser hold it briefly so a
    # burst of visitors to a shared link doesn't each hit Postgres. Kept short,
    # and never served stale: a cached copy outlives the owner making the trip
    # private.
    response.headers["Cache-Control"] = "public, max-age=0, s-maxage=30"

    return {
        "trip": _public_trip_fields(trip),
        "user": user._asdict(),
        "packs": [serialize_pack_public(p) for p in packs],
    }


def _resolve_public_trip(trip_id: str, viewer: Optional[User] = None) -> Trip:
    """Look up a trip by the uuid in its share link.

    Holding the uuid is what grants access, to unlisted and public trips alike.
    A private one opens only for `viewer`, the signed-in caller, if they own
    it. Integer ids are sequential, so accepting them would let anyone walk
    every trip.

    Every miss is the same 404, so a response never confirms that a trip exists.
    """
    try:
        trip_uuid = uuid_module.UUID(trip_id)
    except ValueError:
        raise HTTPException(404, "Trip not found.")

    # One trip at most: clones shared their source's uuid until April 2026, but
    # migrations/trip_visibility.sql gave each its own and made uuid unique.
    trip = db.session.query(Trip).filter(
        Trip.uuid == trip_uuid, Trip.removed.isnot(True)).first()
    if not trip:
        raise HTTPException(404, "Trip not found.")
    if trip.visibility == "private" and not (viewer and viewer.id == trip.user_id):
        raise HTTPException(404, "Trip not found.")
    return trip


def public_trip_url(trip: Trip) -> Optional[str]:
    """The trip's share link, or None when it wouldn't open for anyone."""
    if not trip.uuid or trip.visibility == "private":
        return None
    return f"https://packstack.io/pack/{trip.uuid}"


@route.get("/{trip_id}/ai-review")
def fetch_ai_review(trip_id: str, viewer: Optional[User] = Depends(authenticate_optional)):
    """Trip + packs + totals as one markdown document for pasting into an AI
    assistant. Same visibility as /public (anyone with the link), plus the
    owner's own private trips. Backs "Copy for AI" on the public pack page and
    in the web and mobile apps.
    """
    trip = _resolve_public_trip(trip_id, viewer)
    is_owner = viewer is not None and viewer.id == trip.user_id

    user = db.session.query(User.unit_distance,
                            User.unit_temperature,
                            User.overpack_include_consumables).filter_by(id=trip.user_id).first()
    if not user:
        raise HTTPException(404, "Trip owner not found.")

    packs = db.session.query(Pack).filter_by(trip_id=trip.id).order_by(Pack.id).all()
    markdown = build_ai_review_markdown(
        trip, packs, user, public_url=public_trip_url(trip),
        hide_dates=not is_owner and _hide_dates(trip))

    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


class TripType(BaseModel):
    title: str
    location: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    temp_min: Optional[float] = None
    temp_max: Optional[float] = None
    temp_category: Optional[str] = None
    distance: Optional[float] = None
    daily_elevation_gain: Optional[float] = None
    terrain: Optional[str] = None
    pace: Optional[str] = None
    notes: Optional[str] = None
    removed: Optional[bool] = None


@route.post("", status_code=201)
def create(payload: TripType, user: User = Depends(authenticate)):
    _enforce_trip_limit(user)

    new_trip = Trip(user_id=user.id, visibility=user.default_trip_visibility,
                    **payload.model_dump(exclude_none=True))

    try:
        db.session.add(new_trip)
        db.session.commit()
        db.session.refresh(new_trip)
    except Exception:
        raise HTTPException(400, "Unable to create trip.")

    if payload.location and payload.location.strip():
        new_trip.enrich_status = "pending"
        db.session.commit()
        db.session.refresh(new_trip)
        enrich_trip.delay(new_trip.id)

    return new_trip


class TripUpdate(TripType):
    id: int


@route.put("")
def update(payload: TripUpdate, user: User = Depends(authenticate)):
    trip = db.session.query(Trip).filter_by(
        id=payload.id, user_id=user.id).first()

    if not trip:
        raise HTTPException(404, "Trip not found.")

    old_location = trip.location
    old_start_date = str(trip.start_date) if trip.start_date else None
    old_end_date = str(trip.end_date) if trip.end_date else None
    fields = payload.model_dump(exclude_none=True)

    # Un-deleting a trip that doesn't already count toward the free limit
    # (one deleted before TRIP_LIMIT_LIFETIME_START) adds a trip, so gate it.
    if (trip.removed and fields.get("removed") is False
            and not trip_counts_toward_limit(trip)):
        _enforce_trip_limit(user)

    try:
        for key, value in fields.items():
            setattr(trip, key, value)

        location_changed = payload.location and payload.location != old_location
        dates_changed = (
            (payload.start_date and payload.start_date != old_start_date) or
            (payload.end_date and payload.end_date != old_end_date)
        )
        if trip.location and (location_changed or dates_changed):
            trip.enrich_status = "pending"

        db.session.commit()
        db.session.refresh(trip)
    except Exception:
        raise HTTPException(400, "An error occurred while updating trip.")

    if trip.enrich_status == "pending":
        enrich_trip.delay(trip.id)

    return trip


@route.post("/{trip_id}/clone", status_code=201)
def clone(trip_id: int, user: User = Depends(authenticate)):
    _enforce_trip_limit(user)

    trip = db.session.query(Trip).filter_by(
        id=trip_id, user_id=user.id).first()

    if not trip:
        raise HTTPException(404, "Trip not found.")

    cloned_trip_data = clone_model(
        trip, ['title', 'location', 'created_at', 'uuid', 'visibility', 'published'])
    cloned_trip = Trip(
        **cloned_trip_data,
        title=f"{trip.title} (Copy)",
        location=f"{trip.location} (Copy)",
        created_at=datetime.datetime.utcnow()
    )

    try:
        db.session.add(cloned_trip)
        db.session.flush()

        # Deliberately not gated by FREE_PACKS_PER_TRIP: a clone is a copy of
        # content the user already has, and dropping packs from it would be a
        # silent, invisible loss. The clone is still bounded by the trip limit
        # enforced above, and an over-limit source trip can only exist because
        # it was grandfathered in.
        packs = db.session.query(Pack).filter_by(trip_id=trip.id).all()
        for pack in packs:
            # hiker_profile_id is a dead column (single-profile product); don't
            # carry stale assignments into the clone.
            cloned_pack_data = clone_model(pack, ['trip_id', 'hiker_profile_id'])
            cloned_pack = Pack(**cloned_pack_data, trip_id=cloned_trip.id)
            db.session.add(cloned_pack)
            db.session.flush()

            for item in pack.items:
                cloned_item_data = clone_model(item)
                cloned_item = PackItem(
                    **cloned_item_data,
                    pack_id=cloned_pack.id,
                    item_id=item.item_id
                )
                db.session.add(cloned_item)

        db.session.commit()
        db.session.refresh(cloned_trip)
    except Exception:
        db.session.rollback()
        raise HTTPException(400, "An error occurred while cloning trip.")

    return cloned_trip


@route.delete("/{trip_id}", status_code=204)
def remove_trip(trip_id: int, user: User = Depends(authenticate)):
    trip = db.session.query(Trip).filter_by(
        id=trip_id, user_id=user.id).first()

    if not trip:
        raise HTTPException(403, "Permission denied.")

    linked_packs = db.session.query(Pack).filter_by(
        user_id=user.id, trip_id=trip.id).all()
    for pack in linked_packs:
        pack.trip_id = None

    try:
        trip.removed = True
        db.session.commit()
    except Exception:
        raise HTTPException(400, "An error occurred while deleting trip.")


class VisibilityUpdate(BaseModel):
    visibility: Literal["private", "unlisted", "public"]


@route.put("/{trip_id}/visibility")
def update_visibility(trip_id: int, payload: VisibilityUpdate, user: User = Depends(authenticate)):
    """Its own endpoint, not a PUT /trip field, so saving a stale copy of a
    trip can never make it public again."""
    trip = db.session.query(Trip).filter_by(
        id=trip_id, user_id=user.id).first()

    if not trip or trip.removed:
        raise HTTPException(404, "Trip not found.")

    trip.visibility = payload.visibility
    try:
        db.session.commit()
        db.session.refresh(trip)
    except Exception:
        raise HTTPException(400, "An error occurred.")

    return trip


@route.get("/{trip_id}")
def fetch_one(trip_id: int, user: User = Depends(authenticate)):
    trip = db.session.query(Trip).filter_by(id=trip_id, user_id=user.id).first()
    if not trip:
        raise HTTPException(404, "Trip not found.")
    return trip


@route.get("s")
def fetch_all(user: User = Depends(authenticate), limit: int = 100, offset: int = 0):
    trips = db.session.query(Trip).filter_by(
        user_id=user.id, removed=False
    ).order_by(Trip.end_date.desc()).offset(offset).limit(limit).all()

    return trips
