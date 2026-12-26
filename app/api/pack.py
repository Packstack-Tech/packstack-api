import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi_sqlalchemy import db
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import noload
from typing import List, Optional

from models.base import User, Pack, PackItem, PackSnapshot, Trip
from utils.auth import authenticate
from utils.consts import FREE_PACKS_PER_TRIP
from utils.item_ownership import keep_own_items
from utils.pack_summary import serialize_pack
from utils.overpack import overpacked_items
from utils.pack_weight import effective_worn, normalize_worn

logger = logging.getLogger(__name__)

route = APIRouter()

# FREE_PACKS_PER_TRIP is read from the environment (see utils/consts.py) and is
# unlimited unless set. Note this is NOT the "3 packs" limit users see on the
# Packs tab — that one counts Trips (see FREE_TRIP_LIMIT in trip.py). This
# limits the pack variants inside one trip.


def _enforce_pack_limit(user: User, trip_id: int | None):
    """Block non-subscribed users from exceeding the free pack allowance.

    Only packs attached to a trip are counted; a pack with no trip_id is a
    legacy record and is left alone. Packs that already exist over the limit
    are untouched — this blocks creating new ones, nothing else.
    """
    if user.is_subscribed or trip_id is None:
        return

    pack_count = db.session.query(Pack).filter_by(
        user_id=user.id, trip_id=trip_id).count()

    if pack_count >= FREE_PACKS_PER_TRIP:
        raise HTTPException(
            402, "Free accounts include one pack per trip. Upgrade to Pro to add more.")


def _require_own_trip(user: User, trip_id: int | None):
    """Reject attaching a pack to a trip the caller does not own.

    This is authorization, not quota, and it is separate from the pack limit
    for a reason: the limit counts *the caller's* packs in the target trip, so
    for someone else's trip the count is 0 and the quota check passes happily.
    Without this, a pack could be attached to a stranger's trip, where it then
    renders both on their trip page (get_trip_packs returns every pack with the
    trip_id, not just the owner's) and on the public view.

    404 rather than 403, matching the rest of this module and not confirming
    whether the id exists.
    """
    if trip_id is None:
        return

    owns = db.session.query(Trip.id).filter_by(
        id=trip_id, user_id=user.id).first()

    if not owns:
        raise HTTPException(404, "Trip not found.")


def _enforce_pack_move(user: User, pack: Pack, new_trip_id: int | None):
    """Enforce the pack limit when a pack is attached to a *different* trip.

    Only a change of trip is gated, and this is the reason the `trip_id is
    None` short-circuit above is safe to keep: an unattached pack is invisible
    until something attaches it, and every path that attaches one comes through
    here. Creating a pack with a null trip_id and then assigning it -- the
    obvious way around the create-time gate -- is therefore blocked at the
    assign, not at the create.

    Gating an *unchanged* trip_id would be a serious bug rather than a stricter
    gate: the mobile sync loop PUTs every pack on every save with the trip_id
    it already has, so a grandfathered second pack would 402 on every routine
    save. Clients treat a failed save as retryable and show nothing, so the
    user would silently lose edits.
    """
    if new_trip_id is None or new_trip_id == pack.trip_id:
        return

    _require_own_trip(user, new_trip_id)
    _enforce_pack_limit(user, new_trip_id)


@route.get("s")
def get_user_packs(user: User = Depends(authenticate), limit: int = 100, offset: int = 0):
    user_packs = db.session.query(Pack).filter_by(
        user_id=user.id).offset(offset).limit(limit).all()
    return user_packs


@route.get("/trip/{trip_id}")
def get_trip_packs(trip_id: int, user: User = Depends(authenticate)):
    trip = db.session.query(Trip).filter_by(id=trip_id, user_id=user.id).first()
    if not trip:
        raise HTTPException(404, "Trip not found.")

    trip_packs = db.session.query(Pack).filter_by(trip_id=trip_id).all()
    return [serialize_pack(p) for p in trip_packs]


@route.get("/trip/{trip_id}/overpacked")
def get_trip_overpacked(trip_id: int, user: User = Depends(authenticate)):
    """Items packed across this trip's packs in greater quantity than the
    user owns, honoring the user's consumables setting. Purely informational:
    the clients compute the same thing locally, and this never gates a write.
    Kept as its own endpoint so /pack/trip/{id} stays a plain list for old
    clients."""
    trip = db.session.query(Trip).filter_by(id=trip_id, user_id=user.id).first()
    if not trip:
        raise HTTPException(404, "Trip not found.")

    trip_packs = db.session.query(Pack).filter_by(trip_id=trip_id).all()
    flagged = overpacked_items(trip_packs, include_consumables=user.overpack_include_consumables)
    return {
        "mode": user.overpack_mode,
        "include_consumables": user.overpack_include_consumables,
        "items": [{"item_id": k, **v} for k, v in flagged.items()],
    }


@route.get("/{id}")
def get_pack_by_id(id: int, user: User = Depends(authenticate)):
    pack = db.session.query(Pack).filter_by(id=id, user_id=user.id).first()
    if not pack:
        raise HTTPException(404, "Pack does not exist.")
    return serialize_pack(pack)


class PackItemType(BaseModel):
    item_id: int
    quantity: Optional[float] = None
    worn: bool = False
    # Units worn, 0..quantity. None = not sent: clients that predate the field
    # send only `worn`, and utils.pack_weight.normalize_worn then keeps the
    # stored count instead of resetting it (see update_pack).
    worn_quantity: Optional[float] = None
    checked: bool = False
    sort_order: float = 0


class PackType(BaseModel):
    title: str
    trip_id: Optional[int] = None
    items: Optional[List[PackItemType]] = None
    # The pack version this save was made against, as last read from the API.
    # None = a client that predates versions: it can't be checked, so it saves
    # unconditionally, as before.
    version: Optional[int] = None

    @field_validator("items")
    @classmethod
    def _dedupe_items(cls, items):
        # (pack_id, item_id) is the packitem key, but clients occasionally send
        # the same item twice (a double add). The save then flushes an UPDATE
        # for one copy and an INSERT for the other, which fails on
        # packitem_pkey. Keep the first copy: it's the row the client already
        # had, with its real quantity and checked state; a re-add carries
        # defaults.
        if not items:
            return items
        seen, unique = set(), []
        for item in items:
            if item.item_id not in seen:
                seen.add(item.item_id)
                unique.append(item)
        if len(unique) != len(items):
            logger.warning("Pack payload repeated %d item(s); kept first copies",
                           len(items) - len(unique))
        return unique


@route.post("", status_code=201)
def create_pack(pack: PackType, user: User = Depends(authenticate)):
    _require_own_trip(user, pack.trip_id)
    _enforce_pack_limit(user, pack.trip_id)

    new_pack = Pack(title=pack.title, trip_id=pack.trip_id, user_id=user.id)

    try:
        db.session.add(new_pack)
        db.session.flush()
    except Exception:
        logger.exception("Failed to create pack")
        raise HTTPException(400, "An error occurred while creating pack.")

    for item in keep_own_items(db.session, user.id, pack.items or []):
        worn_quantity, worn = normalize_worn(item.quantity, item.worn, item.worn_quantity)
        new_item = PackItem(pack_id=new_pack.id,
                            item_id=item.item_id,
                            quantity=item.quantity,
                            worn=worn,
                            worn_quantity=worn_quantity,
                            checked=item.checked,
                            sort_order=item.sort_order)

        db.session.add(new_item)

    try:
        db.session.commit()
        db.session.refresh(new_pack)
    except Exception:
        logger.exception("Failed to add pack items")
        raise HTTPException(400, "An error occurred while adding pack items.")

    return serialize_pack(new_pack)


def _snapshot_row(pi):
    return {"item_id": pi.item_id,
            "quantity": float(pi.quantity) if pi.quantity is not None else None,
            "worn_quantity": effective_worn(pi),
            "checked": pi.checked,
            "sort_order": float(pi.sort_order) if pi.sort_order is not None else None}


@route.put("/{id}")
def update_pack(id: int, payload: PackType, user: User = Depends(authenticate)):
    # Locked so a concurrent save can't slip between the version check and
    # the write. OF pack: the joined items are an outer join, which Postgres
    # won't lock.
    pack = (db.session.query(Pack).filter_by(user_id=user.id, id=id)
            .with_for_update(of=Pack).populate_existing().first())
    if not pack:
        raise HTTPException(404, "Pack does not exist.")

    # The client edited a copy that has since changed -- on another device, in
    # another tab, through the MCP tools. Saving it would silently drop
    # whatever changed. Hand back the current pack so the client can replay
    # its edits onto it and retry.
    if payload.version is not None and payload.version != pack.version:
        logger.info("Pack %s save rejected: client version %s, stored %s",
                    pack.id, payload.version, pack.version)
        content = jsonable_encoder({"detail": "This pack changed since it was loaded.",
                                    "code": "pack_conflict",
                                    "pack": serialize_pack(pack)})
        db.session.rollback()
        return JSONResponse(status_code=409, content=content)

    # An omitted trip_id means "leave it alone", not "detach". Pydantic v1
    # defaults it to None, so without this an update that simply doesn't
    # mention trip_id would silently orphan the pack -- and with the gate on,
    # re-attaching it could then be refused, stranding it for good. An
    # explicit null still detaches.
    trip_id_given = 'trip_id' in payload.model_fields_set
    new_trip_id = payload.trip_id if trip_id_given else pack.trip_id

    # Before any mutation, while pack.trip_id is still the stored value.
    _enforce_pack_move(user, pack, new_trip_id)

    # The rows are rebuilt from the payload below, and older mobile builds
    # resend the whole pack (without worn_quantity) on every checklist tick.
    # Read the stored counts first so normalize_worn can keep them.
    stored_worn = {pi.item_id: pi.worn_quantity for pi in pack.items}

    if payload.items is not None:
        payload.items = keep_own_items(db.session, user.id, payload.items, stored_worn)

    def _row(item):
        worn_quantity, worn = normalize_worn(
            item.quantity, item.worn, item.worn_quantity, stored_worn.get(item.item_id))
        return PackItem(pack_id=pack.id,
                        item_id=item.item_id,
                        quantity=item.quantity,
                        worn=worn,
                        worn_quantity=worn_quantity,
                        checked=item.checked,
                        sort_order=item.sort_order)

    # Every removal is a deliberate delete or a stale overwrite, and only the
    # latter needs undoing; keep what was there so it can be restored.
    removed = sorted(stored_worn.keys() - {item.item_id for item in payload.items or []})
    if removed:
        logger.info("Pack %s save removes %d item(s) (versioned=%s)",
                    pack.id, len(removed), payload.version is not None)
        db.session.add(PackSnapshot(pack_id=pack.id, user_id=user.id, version=pack.version,
                                    title=pack.title,
                                    items=[_snapshot_row(pi) for pi in pack.items],
                                    removed_item_ids=removed,
                                    versioned=payload.version is not None))

    try:
        pack.title = payload.title
        pack.trip_id = new_trip_id
        pack.items = [_row(item) for item in payload.items]
        db.session.commit()
        db.session.refresh(pack)
    except Exception:
        logger.exception("Failed to update pack")
        raise HTTPException(
            400, "An error occurred while updating pack.")

    return serialize_pack(pack)


class PackItemToggle(BaseModel):
    checked: bool


@route.put("/{pack_id}/item/{item_id}")
def update_pack_item(pack_id: int, item_id: int, payload: PackItemToggle, user: User = Depends(authenticate)):
    # Ownership, and the pack row locked before the item's (whose version
    # trigger locks the pack too) -- the same order as update_pack.
    pack = (db.session.query(Pack).filter_by(id=pack_id, user_id=user.id)
            .options(noload(Pack.items)).with_for_update().first())
    if not pack:
        raise HTTPException(404, "Pack item does not exist.")

    item = db.session.query(PackItem).filter_by(
        pack_id=pack_id, item_id=item_id).first()

    if not item:
        raise HTTPException(404, "Pack item does not exist.")

    try:
        item.checked = payload.checked
        db.session.commit()
    except Exception:
        raise HTTPException(400, "An error occurred while updating pack item.")

    return True


@route.get("/legacy/unassigned")
def get_unassigned_packs(user: User = Depends(authenticate)):
    unassigned_packs = db.session.query(Pack).filter_by(
        user_id=user.id, trip_id=None).all()

    return unassigned_packs


@route.post("/{pack_id}/generate", status_code=201)
def generate_pack(pack_id: int, user: User = Depends(authenticate)):
    pack = db.session.query(Pack).filter_by(
        id=pack_id, user_id=user.id).first()

    if not pack:
        raise HTTPException(404, "Pack does not exist.")

    trip = Trip(user_id=user.id, title=pack.title, location=pack.title,
                visibility=user.default_trip_visibility)
    try:
        db.session.add(trip)
        db.session.flush()
    except Exception:
        raise HTTPException(400, "An error occurred while generating pack.")

    pack.trip_id = trip.id
    try:
        db.session.commit()
        db.session.refresh(trip)
    except Exception:
        raise HTTPException(400, "An error occurred while associating pack.")

    return trip


class AssignPack(BaseModel):
    trip_id: Optional[int] = None


@route.put("/{pack_id}/assign")
def assign_pack(pack_id: int, payload: AssignPack, user: User = Depends(authenticate)):
    pack = db.session.query(Pack).filter_by(
        id=pack_id, user_id=user.id).first()

    if not pack:
        raise HTTPException(404, "Pack does not exist.")

    _enforce_pack_move(user, pack, payload.trip_id)

    pack.trip_id = payload.trip_id
    try:
        db.session.commit()
        db.session.refresh(pack)
    except Exception:
        raise HTTPException(400, "An error occurred while assigning pack.")

    return pack


@route.delete("/{pack_id}", status_code=204)
def delete_pack(pack_id: int, user: User = Depends(authenticate)):
    pack = db.session.query(Pack).filter_by(
        id=pack_id, user_id=user.id).first()

    if not pack:
        raise HTTPException(404, "Pack does not exist.")

    try:
        db.session.delete(pack)
        db.session.commit()
    except Exception:
        raise HTTPException(400, "An error occurred while deleting pack.")
