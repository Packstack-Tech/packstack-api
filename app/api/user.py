import datetime
import json
import logging
import random
import secrets
import time

import jwt as pyjwt
import requests as http_requests
from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from fastapi_sqlalchemy import db
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from pydantic import BaseModel
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests
from typing import Literal, Optional

from models.base import (
    User, EmailVerification, AuthOtp,
    Item, Category, ItemCategory, Kit, KitItem, Pack, PackItem,
    Post, Trip, Image, TripCondition, TripGeography,
    Comment, Follow, LikePost, LikeTrip, LikeComment, LikeImage, Reported,
    HikerProfile, UserAttribution, AdConversion,
    ItemLog, CategoryBenchmark, PackSnapshot, UsernameHistory,
)
from oauth.models import OAuthAuthorizationCode, OAuthGrant, OAuthToken
from utils.auth import authenticate, generate_jwt, set_auth_cookie
from cryptography.hazmat.primitives import serialization
from utils.profile import PROFILE_FIELDS, InvalidProfile, clean_profile_field
from utils.username import MAX_USERNAME_CHANGES, generate_username, is_reserved, username_format_error
from utils.consts import (
    DEVELOPMENT, GOOGLE_CLIENT_IDS, APPLE_CLIENT_IDS, REVIEW_EMAIL, REVIEW_OTP,
    APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY, GOOGLE_CLIENT_SECRET,
)
from utils.resend_email import (
    send_otp_email, send_welcome_email, create_contact, delete_contact,
)
from utils.user_sync import in_revenuecat
from tasks.sync_user import enqueue_user_sync, enqueue_revenuecat_forget
from tasks.ad_conversions import enqueue_ad_conversion
from utils import ad_conversions, spaces
from utils.avatar import CONTENT_TYPE, MAX_UPLOAD_BYTES, InvalidImage, render_avatar

logger = logging.getLogger(__name__)

route = APIRouter()

PROFILE_LOAD_OPTIONS = (
    selectinload(User.trips),
    selectinload(User.avatar),
)


def user_with_profile(user_id):
    """Load a User with the relationships needed by to_dict()."""
    return db.session.query(User).options(
        *PROFILE_LOAD_OPTIONS
    ).filter_by(id=user_id).first()


def normalize_email(email: str) -> str:
    """The one form emails are stored and compared in."""
    return email.strip().lower()


def user_by_email(email: str):
    """The account with this email, ignoring case.

    An exact match wins, so where two accounts differ only by case (possible
    before migrations/lowercase_emails.sql) the result is predictable.
    """
    email = normalize_email(email)
    return db.session.query(User).filter(
        func.lower(User.email) == email
    ).order_by((User.email == email).desc(), User.id).first()


OTP_EXPIRY_MINUTES = 10
APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
APPLE_JWKS_TTL = 3600

_apple_jwks_cache = {"keys": None, "fetched_at": 0}


def _get_apple_public_key(kid):
    now = time.time()
    if _apple_jwks_cache["keys"] is None or now - _apple_jwks_cache["fetched_at"] > APPLE_JWKS_TTL:
        resp = http_requests.get(APPLE_JWKS_URL, timeout=10)
        resp.raise_for_status()
        _apple_jwks_cache["keys"] = resp.json()["keys"]
        _apple_jwks_cache["fetched_at"] = now

    for key in _apple_jwks_cache["keys"]:
        if key["kid"] == kid:
            return pyjwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key))

    _apple_jwks_cache["keys"] = None
    resp = http_requests.get(APPLE_JWKS_URL, timeout=10)
    resp.raise_for_status()
    _apple_jwks_cache["keys"] = resp.json()["keys"]
    _apple_jwks_cache["fetched_at"] = time.time()

    for key in _apple_jwks_cache["keys"]:
        if key["kid"] == kid:
            return pyjwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key))

    return None


def _generate_otp() -> str:
    return f"{random.randint(0, 999999):06d}"


def _generate_apple_client_secret():
    private_key = serialization.load_pem_private_key(
        APPLE_PRIVATE_KEY.encode("utf-8"), password=None
    )
    now = int(time.time())
    payload = {
        "iss": APPLE_TEAM_ID,
        "iat": now,
        "exp": now + 86400 * 180,
        "aud": "https://appleid.apple.com",
        "sub": APPLE_CLIENT_IDS[0],
    }
    token = pyjwt.encode(payload, private_key, algorithm="ES256", headers={"kid": APPLE_KEY_ID})
    if isinstance(token, bytes):
        token = token.decode("utf-8")
    return token


def _exchange_apple_code(authorization_code):
    """Exchange an Apple authorization code for a refresh token."""
    try:
        client_secret = _generate_apple_client_secret()
        resp = http_requests.post(
            "https://appleid.apple.com/auth/token",
            data={
                "client_id": APPLE_CLIENT_IDS[0],
                "client_secret": client_secret,
                "code": authorization_code,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json().get("refresh_token")
    except Exception:
        logger.warning("Failed to exchange Apple authorization code", exc_info=True)
        return None


def _revoke_apple_token(refresh_token):
    """Revoke an Apple refresh token. Best-effort, never raises."""
    try:
        client_secret = _generate_apple_client_secret()
        http_requests.post(
            "https://appleid.apple.com/auth/revoke",
            data={
                "client_id": APPLE_CLIENT_IDS[0],
                "client_secret": client_secret,
                "token": refresh_token,
                "token_type_hint": "refresh_token",
            },
            timeout=10,
        )
    except Exception:
        logger.warning("Failed to revoke Apple token", exc_info=True)


def _exchange_google_code(server_auth_code):
    """Exchange a Google server auth code for a refresh token."""
    try:
        resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": GOOGLE_CLIENT_IDS[0],
                "client_secret": GOOGLE_CLIENT_SECRET,
                "code": server_auth_code,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json().get("refresh_token")
    except Exception:
        logger.warning("Failed to exchange Google server auth code", exc_info=True)
        return None


def _revoke_google_token(refresh_token):
    """Revoke a Google refresh token. Best-effort, never raises."""
    try:
        http_requests.post(
            "https://oauth2.googleapis.com/revoke",
            params={"token": refresh_token},
            timeout=10,
        )
    except Exception:
        logger.warning("Failed to revoke Google token", exc_info=True)


class SendOtpPayload(BaseModel):
    email: str
    username: Optional[str] = None
    is_registration: bool


@route.post("/send-otp")
def send_otp(payload: SendOtpPayload):
    email = normalize_email(payload.email)

    if REVIEW_EMAIL and email == REVIEW_EMAIL.strip().lower():
        return {"sent": True}

    if payload.is_registration:
        # Optional now: the clients no longer collect a username and the server
        # generates one at verify time. Still honoured when sent, because
        # released app builds keep sending it.
        username = (payload.username or "").strip()

        if username and len(username) > 15:
            raise HTTPException(400, "Username cannot exceed 15 characters.")

        if user_by_email(email) or (username and not _username_available(username)):
            raise HTTPException(409, "Email or username is already registered.")
    else:
        user = user_by_email(email)
        if not user:
            raise HTTPException(404, "No account found with that email.")

    db.session.query(AuthOtp).filter(
        AuthOtp.email == email,
        AuthOtp.is_registration == payload.is_registration,
    ).delete()

    otp_code = _generate_otp()
    otp = AuthOtp(
        email=email,
        otp_code=otp_code,
        username=payload.username.strip() if payload.username else None,
        is_registration=payload.is_registration,
        expires_at=datetime.datetime.utcnow() + datetime.timedelta(minutes=OTP_EXPIRY_MINUTES),
    )

    try:
        db.session.add(otp)
        db.session.commit()
    except Exception:
        logger.exception("Failed to create OTP")
        raise HTTPException(400, "An error occurred.")

    if not DEVELOPMENT:
        send_otp_email(email, otp_code)

    return {"sent": True}


class OnboardingProfilePayload(BaseModel):
    # Optional so a malformed draft can never fail the registration itself;
    # this model is validated at the request boundary, outside the helper's
    # never-raises contract. A nameless profile falls back to the account's
    # display name (see apply_onboarding).
    name: Optional[str] = None
    weight: Optional[float] = None
    height: Optional[float] = None
    year_of_birth: Optional[int] = None
    sex: Optional[str] = None
    body_type: Optional[str] = None


class OnboardingUnitsPayload(BaseModel):
    unit_weight: Optional[str] = None
    unit_distance: Optional[str] = None
    unit_temperature: Optional[str] = None


class OnboardingPayload(BaseModel):
    """Answers collected before the account existed, sent by mobile onboarding.

    Optional everywhere — web registers first and configures afterwards, so it
    sends nothing and behaves exactly as before.
    """
    profile: Optional[OnboardingProfilePayload] = None
    units: Optional[OnboardingUnitsPayload] = None


def _username_taken(candidate: str, by_other_than: Optional[int] = None) -> bool:
    """Whether an account has this username, or gave it up and still holds it.
    With `by_other_than`, that user's own names don't count.

    Advisory only. Two registrations can draw the same name between this check
    and the insert; the unique index is what actually guarantees it, and the
    caller reports that as a normal registration failure.
    """
    name = candidate.lower()
    # One statement, so a name moving from user to usernamehistory in between
    # can't be missed by both halves.
    return db.session.query(
        select(User.id).where(
            func.lower(User.username) == name,
            User.id.is_distinct_from(by_other_than)).exists()
        | select(UsernameHistory.id).where(
            func.lower(UsernameHistory.username) == name,
            UsernameHistory.user_id.is_distinct_from(by_other_than)).exists()
    ).scalar()


def _username_available(username: str, user_id: Optional[int] = None) -> bool:
    return not is_reserved(username) and not _username_taken(username, user_id)


def apply_onboarding(user: User, onboarding: Optional[OnboardingPayload]):
    """Apply pre-registration onboarding answers to a NEWLY CREATED user.

    Callers must only invoke this on the branch that just created the account.
    That restriction is the whole point: the server knows whether it created
    the user, so one person's onboarding answers can never be written into
    someone else's existing account — a guarantee no client-side check can make.

    Never raises. A malformed profile must not cost someone their registration;
    they can fill it in from the app afterwards.

    Returns a plain dict for the created profile, or None. Deliberately not the
    ORM object: the session commits again later in these handlers (the OTP
    cleanup, the social refresh-token exchange), and with expire_on_commit the
    instance is expired by then — FastAPI would encode it as an empty object.
    """
    if not onboarding:
        return None

    # Units first and on their own, so a rejected profile can't take the unit
    # preferences down with it — there is no recovery screen for those.
    if onboarding.units:
        try:
            units = onboarding.units
            if units.unit_weight:
                user.unit_weight = units.unit_weight
            if units.unit_distance:
                user.unit_distance = units.unit_distance
            if units.unit_temperature:
                user.unit_temperature = units.unit_temperature
            db.session.commit()
        except Exception:
            logger.exception(
                "Failed to apply onboarding units for user %s", user.id)
            db.session.rollback()

    payload = onboarding.profile
    if not payload:
        return None

    # The name is optional on mobile: Sign in with Apple / Google already
    # supply one, and App Review rejects asking for it again (Guideline 4,
    # Sign in with Apple). Fall back to the account's display name, then a
    # neutral default, so the account always gets its default profile and the
    # user never lands on the post-sign-in profile form.
    name = (payload.name or "").strip()
    if not name:
        name = (user.display_name or "").strip().split(" ")[0] or "Me"
    try:
        profile = HikerProfile(
            user_id=user.id,
            name=name[:255],
            weight=payload.weight,
            height=payload.height,
            year_of_birth=payload.year_of_birth,
            sex=(payload.sex or None) and payload.sex[:10],
            body_type=(payload.body_type or None) and payload.body_type[:20],
            is_default=True,
        )
        db.session.add(profile)
        db.session.commit()

        return {
            "id": profile.id,
            "user_id": profile.user_id,
            "name": profile.name,
            "weight": float(profile.weight) if profile.weight is not None else None,
            "height": float(profile.height) if profile.height is not None else None,
            "year_of_birth": profile.year_of_birth,
            "sex": profile.sex,
            "body_type": profile.body_type,
            "is_default": profile.is_default,
            "created_at": profile.created_at,
        }
    except Exception:
        logger.exception(
            "Failed to apply onboarding profile for user %s", user.id)
        db.session.rollback()
        return None


class AttributionPayload(BaseModel):
    """Ad click / UTM data the web app captured before registration
    (app/src/lib/attribution.ts). Optional, and kept only when the call
    creates the account. Lengths are clipped server-side."""
    gclid: Optional[str] = None
    gbraid: Optional[str] = None
    wbraid: Optional[str] = None
    utm_source: Optional[str] = None
    utm_medium: Optional[str] = None
    utm_campaign: Optional[str] = None
    utm_content: Optional[str] = None
    utm_term: Optional[str] = None
    landing: Optional[str] = None
    ts: Optional[float] = None
    # "granted" when the visitor accepted the EEA/UK/CH consent banner.
    consent: Optional[str] = None


def apply_attribution(user: User, attribution: Optional[AttributionPayload]):
    """New accounts only, like apply_onboarding: store where the user came
    from and, for an ad click, queue the Google Ads sign-up conversion.
    Never raises."""
    if attribution is None:
        return
    if ad_conversions.save_attribution(db.session, user.id, attribution.model_dump()):
        enqueue_ad_conversion(ad_conversions.record_signup(db.session, user.id))


class VerifyOtpPayload(BaseModel):
    email: str
    otp: str
    is_registration: bool
    username: Optional[str] = None
    onboarding: Optional[OnboardingPayload] = None
    attribution: Optional[AttributionPayload] = None


@route.post("/verify-otp")
def verify_otp(payload: VerifyOtpPayload, response: Response):
    email = normalize_email(payload.email)
    otp = payload.otp.strip()

    if (
        REVIEW_EMAIL
        and REVIEW_OTP
        and email == REVIEW_EMAIL.strip().lower()
        and otp == REVIEW_OTP.strip()
    ):
        user = user_by_email(email)
        if not user:
            raise HTTPException(404, "Account not found.")
        user = user_with_profile(user.id)
        jwt_token = generate_jwt(user)
        set_auth_cookie(response, jwt_token)
        return {"user": user.to_dict(), "token": jwt_token}

    record = db.session.query(AuthOtp).filter(
        AuthOtp.email == email,
        AuthOtp.is_registration == payload.is_registration,
        AuthOtp.expires_at > datetime.datetime.utcnow(),
    ).order_by(AuthOtp.created_at.desc()).first()

    if not record or record.otp_code != otp:
        raise HTTPException(401, "Invalid or expired code.")

    created_profile = None
    is_new_user = False

    if payload.is_registration:
        username = (payload.username or record.username or "").strip()

        # Reject a taken email regardless; only check the username when the
        # client actually chose one. A generated name is checked as it is
        # drawn, so re-checking it here would be redundant.
        if user_by_email(email) or (username and not _username_available(username)):
            raise HTTPException(409, "Email or username is already registered.")

        # Released app builds accept any characters. One that wouldn't work in a
        # profile URL is swapped for a generated name, which can be changed
        # later, rather than failing a sign-up those builds can't explain.
        if not username or username_format_error(username):
            username = generate_username(_username_taken)

        new_user = User(email=email, username=username, password=None, email_verified=True)
        try:
            db.session.add(new_user)
            db.session.commit()
            db.session.refresh(new_user)
        except Exception:
            logger.exception("Failed to create user")
            raise HTTPException(400, "An error occurred.")

        # Only on this branch — the account was just created here, so these
        # answers cannot belong to anyone else.
        created_profile = apply_onboarding(new_user, payload.onboarding)
        apply_attribution(new_user, payload.attribution)
        is_new_user = True

        if not DEVELOPMENT:
            create_contact(email)
            send_welcome_email(email)
            enqueue_user_sync(new_user.id, create_missing=True)

        user = new_user
    else:
        user = user_by_email(email)
        if not user:
            raise HTTPException(404, "Account not found.")

    db.session.query(AuthOtp).filter(AuthOtp.email == email).delete()
    db.session.commit()

    user = user_with_profile(user.id)
    jwt_token = generate_jwt(user)
    set_auth_cookie(response, jwt_token)

    return {
        "user": user.to_dict(),
        "token": jwt_token,
        # Returned so a client that sent onboarding answers can seed its
        # cache instead of refetching what it just created.
        "hiker_profile": created_profile,
        # Whether this call created the account. Google and Apple are one
        # endpoint for sign-in and sign-up, so only the server knows; the
        # mobile app reports sign-ups to analytics from this.
        "is_new_user": is_new_user,
    }


class GoogleAuthPayload(BaseModel):
    credential: str
    server_auth_code: Optional[str] = None
    onboarding: Optional[OnboardingPayload] = None
    attribution: Optional[AttributionPayload] = None


@route.post("/google-auth")
def google_auth(payload: GoogleAuthPayload, response: Response):
    if not GOOGLE_CLIENT_IDS:
        raise HTTPException(
            status_code=500, detail="Google authentication is not configured.")

    idinfo = None
    for client_id in GOOGLE_CLIENT_IDS:
        try:
            idinfo = google_id_token.verify_oauth2_token(
                payload.credential,
                google_requests.Request(),
                client_id,
            )
            break
        except ValueError:
            continue

    if not idinfo:
        raise HTTPException(status_code=401, detail="Invalid Google token.")

    created_profile = None
    is_new_user = False
    google_sub = idinfo["sub"]
    email = normalize_email(idinfo["email"])
    name = idinfo.get("name", "")

    user = db.session.query(User).filter_by(google_id=google_sub).first()

    if not user:
        user = user_by_email(email)
        if user:
            user.google_id = google_sub
            user.email_verified = True
            db.session.commit()

    if not user:
        # Not derived from the email any more. Usernames are returned by the
        # public shared-trip endpoint, so the old scheme published a
        # recognisable piece of every social signup's address to anyone with
        # a trip link.
        username = generate_username(_username_taken)

        user = User(
            email=email,
            username=username,
            password=None,
            google_id=google_sub,
            display_name=name[:50] if name else None,
            email_verified=True,
        )
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)

        # Only on this branch. Google and Apple auth are the same endpoint for
        # sign-in and sign-up, so the server discovering that it just created
        # the account is the only reliable signal that these answers belong to
        # it — a client can't tell the two apart.
        created_profile = apply_onboarding(user, payload.onboarding)
        apply_attribution(user, payload.attribution)
        is_new_user = True

        if not DEVELOPMENT:
            first_name, _, last_name = name.partition(" ") if name else ("", "", "")
            create_contact(email, first_name, last_name)
            send_welcome_email(email)
            enqueue_user_sync(user.id, create_missing=True)

    if payload.server_auth_code and GOOGLE_CLIENT_SECRET:
        refresh_token = _exchange_google_code(payload.server_auth_code)
        if refresh_token:
            user.google_refresh_token = refresh_token
            db.session.commit()

    user = user_with_profile(user.id)
    jwt_token = generate_jwt(user)
    set_auth_cookie(response, jwt_token)

    return {
        "user": user.to_dict(),
        "token": jwt_token,
        # Returned so a client that sent onboarding answers can seed its
        # cache instead of refetching what it just created.
        "hiker_profile": created_profile,
        # Whether this call created the account. Google and Apple are one
        # endpoint for sign-in and sign-up, so only the server knows; the
        # mobile app reports sign-ups to analytics from this.
        "is_new_user": is_new_user,
    }


class AppleAuthPayload(BaseModel):
    identity_token: str
    full_name: Optional[str] = None
    authorization_code: Optional[str] = None
    onboarding: Optional[OnboardingPayload] = None
    attribution: Optional[AttributionPayload] = None


@route.post("/apple-auth")
def apple_auth(payload: AppleAuthPayload, response: Response):
    if not APPLE_CLIENT_IDS:
        raise HTTPException(
            status_code=500, detail="Apple authentication is not configured.")

    try:
        header = pyjwt.get_unverified_header(payload.identity_token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid Apple token.")

    kid = header.get("kid")
    if not kid:
        raise HTTPException(status_code=401, detail="Invalid Apple token.")

    public_key = _get_apple_public_key(kid)
    if not public_key:
        raise HTTPException(status_code=401, detail="Unable to verify Apple token.")

    try:
        decoded = pyjwt.decode(
            payload.identity_token,
            public_key,
            algorithms=["RS256"],
            audience=APPLE_CLIENT_IDS,
            issuer="https://appleid.apple.com",
        )
    except pyjwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Apple token has expired.")
    except pyjwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid Apple token.")

    apple_sub = decoded["sub"]
    email = normalize_email(decoded.get("email") or "")
    name = payload.full_name or ""

    if not email:
        raise HTTPException(status_code=401, detail="Apple token missing email.")

    created_profile = None
    is_new_user = False
    user = db.session.query(User).filter_by(apple_id=apple_sub).first()

    if not user:
        user = user_by_email(email)
        if user:
            user.apple_id = apple_sub
            user.email_verified = True
            db.session.commit()

    if not user:
        # Not derived from the email any more. Usernames are returned by the
        # public shared-trip endpoint, so the old scheme published a
        # recognisable piece of every social signup's address to anyone with
        # a trip link.
        username = generate_username(_username_taken)

        user = User(
            email=email,
            username=username,
            password=None,
            apple_id=apple_sub,
            display_name=name[:50] if name else None,
            email_verified=True,
        )
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)

        # Only on this branch. Google and Apple auth are the same endpoint for
        # sign-in and sign-up, so the server discovering that it just created
        # the account is the only reliable signal that these answers belong to
        # it — a client can't tell the two apart.
        created_profile = apply_onboarding(user, payload.onboarding)
        apply_attribution(user, payload.attribution)
        is_new_user = True

        if not DEVELOPMENT:
            first_name, _, last_name = name.partition(" ") if name else ("", "", "")
            create_contact(email, first_name, last_name)
            send_welcome_email(email)
            enqueue_user_sync(user.id, create_missing=True)

    if payload.authorization_code and APPLE_PRIVATE_KEY:
        refresh_token = _exchange_apple_code(payload.authorization_code)
        if refresh_token:
            user.apple_refresh_token = refresh_token
            db.session.commit()

    user = user_with_profile(user.id)
    jwt_token = generate_jwt(user)
    set_auth_cookie(response, jwt_token)

    return {
        "user": user.to_dict(),
        "token": jwt_token,
        # Returned so a client that sent onboarding answers can seed its
        # cache instead of refetching what it just created.
        "hiker_profile": created_profile,
        # Whether this call created the account. Google and Apple are one
        # endpoint for sign-in and sign-up, so only the server knows; the
        # mobile app reports sign-ups to analytics from this.
        "is_new_user": is_new_user,
    }


@route.post("/logout")
def logout(response: Response):
    response.delete_cookie("access_token", path="/")
    return {"ok": True}


@route.delete("")
def delete_account(response: Response, user: User = Depends(authenticate)):
    user_id = user.id
    email = user.email
    known_to_revenuecat = in_revenuecat(user)

    if user.apple_refresh_token and APPLE_PRIVATE_KEY:
        _revoke_apple_token(user.apple_refresh_token)

    if user.google_refresh_token:
        _revoke_google_token(user.google_refresh_token)

    if not DEVELOPMENT:
        delete_contact(email)

    try:
        kit_ids = [r[0] for r in db.session.query(Kit.id).filter_by(user_id=user_id)]
        pack_ids = [r[0] for r in db.session.query(Pack.id).filter_by(user_id=user_id)]
        trip_ids = [r[0] for r in db.session.query(Trip.id).filter_by(user_id=user_id)]
        item_ids = [r[0] for r in db.session.query(Item.id).filter_by(user_id=user_id)]
        post_ids = [r[0] for r in db.session.query(Post.id).filter_by(user_id=user_id)]
        images = db.session.query(Image.id, Image.s3_key, Image.s3_key_thumb).filter_by(user_id=user_id).all()
        image_ids = [i.id for i in images]
        image_keys = [k for i in images for k in (i.s3_key, i.s3_key_thumb)]
        comment_ids = [r[0] for r in db.session.query(Comment.id).filter_by(user_id=user_id)]

        other_comment_filters = []
        if post_ids:
            other_comment_filters.append(Comment.post_id.in_(post_ids))
        if trip_ids:
            other_comment_filters.append(Comment.trip_id.in_(trip_ids))
        if other_comment_filters:
            other_comment_ids = [r[0] for r in db.session.query(Comment.id).filter(
                or_(*other_comment_filters),
                Comment.user_id != user_id,
            )]
        else:
            other_comment_ids = []
        all_comment_ids = list(set(comment_ids + other_comment_ids))

        # Likes on user's content + user's own likes on others' content
        if all_comment_ids:
            db.session.query(LikeComment).filter(LikeComment.comment_id.in_(all_comment_ids)).delete(synchronize_session=False)
        db.session.query(LikeComment).filter_by(user_id=user_id).delete(synchronize_session=False)

        if post_ids:
            db.session.query(LikePost).filter(LikePost.post_id.in_(post_ids)).delete(synchronize_session=False)
        db.session.query(LikePost).filter_by(user_id=user_id).delete(synchronize_session=False)

        if trip_ids:
            db.session.query(LikeTrip).filter(LikeTrip.trip_id.in_(trip_ids)).delete(synchronize_session=False)
        db.session.query(LikeTrip).filter_by(user_id=user_id).delete(synchronize_session=False)

        if image_ids:
            db.session.query(LikeImage).filter(LikeImage.image_id.in_(image_ids)).delete(synchronize_session=False)
        db.session.query(LikeImage).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Follows (both directions) and reports
        db.session.query(Follow).filter(
            (Follow.user_id == user_id) | (Follow.following_id == user_id)
        ).delete(synchronize_session=False)

        if post_ids:
            db.session.query(Reported).filter(Reported.post_id.in_(post_ids)).delete(synchronize_session=False)
        if trip_ids:
            db.session.query(Reported).filter(Reported.trip_id.in_(trip_ids)).delete(synchronize_session=False)
        db.session.query(Reported).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Comments (user's own + others' on user's content)
        if all_comment_ids:
            db.session.query(Comment).filter(Comment.id.in_(all_comment_ids)).delete(synchronize_session=False)

        # Kit items + kits
        if kit_ids:
            db.session.query(KitItem).filter(KitItem.kit_id.in_(kit_ids)).delete(synchronize_session=False)
        if item_ids:
            db.session.query(KitItem).filter(KitItem.item_id.in_(item_ids)).delete(synchronize_session=False)
        db.session.query(Kit).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Pack items + packs
        if pack_ids:
            db.session.query(PackItem).filter(PackItem.pack_id.in_(pack_ids)).delete(synchronize_session=False)
        if item_ids:
            db.session.query(PackItem).filter(PackItem.item_id.in_(item_ids)).delete(synchronize_session=False)
        db.session.query(Pack).filter_by(user_id=user_id).delete(synchronize_session=False)

        # No foreign key, but it's a copy of the user's packs
        db.session.query(PackSnapshot).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Other users' rows can point at this user's: replaced_by_id isn't
        # ownership-checked on item create/update, and older packs could be
        # attached to a stranger's trip. Unlink those rows, don't delete them.
        if trip_ids:
            db.session.query(Pack).filter(Pack.trip_id.in_(trip_ids)).update(
                {Pack.trip_id: None}, synchronize_session=False)
        if item_ids:
            db.session.query(Item).filter(
                Item.replaced_by_id.in_(item_ids), Item.user_id != user_id,
            ).update({Item.replaced_by_id: None}, synchronize_session=False)

        # Trip associations
        if trip_ids:
            db.session.query(TripCondition).filter(TripCondition.trip_id.in_(trip_ids)).delete(synchronize_session=False)
            db.session.query(TripGeography).filter(TripGeography.trip_id.in_(trip_ids)).delete(synchronize_session=False)

        # Images
        db.session.query(Image).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Posts
        db.session.query(Post).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Trips
        db.session.query(Trip).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Activity log and lifespan overrides
        if item_ids:
            db.session.query(ItemLog).filter(ItemLog.item_id.in_(item_ids)).delete(synchronize_session=False)
        db.session.query(ItemLog).filter_by(user_id=user_id).delete(synchronize_session=False)
        db.session.query(CategoryBenchmark).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Items, then item categories, then categories
        db.session.query(Item).filter_by(user_id=user_id).delete(synchronize_session=False)
        db.session.query(ItemCategory).filter_by(user_id=user_id).delete(synchronize_session=False)
        db.session.query(Category).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Hiker profiles
        db.session.query(HikerProfile).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Ad attribution and the conversion log
        db.session.query(AdConversion).filter_by(user_id=user_id).delete(synchronize_session=False)
        db.session.query(UserAttribution).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Connected apps: codes and tokens hang off the grant
        grant_ids = [r[0] for r in db.session.query(OAuthGrant.id).filter_by(user_id=user_id)]
        if grant_ids:
            db.session.query(OAuthAuthorizationCode).filter(
                OAuthAuthorizationCode.grant_id.in_(grant_ids)).delete(synchronize_session=False)
            db.session.query(OAuthToken).filter(
                OAuthToken.grant_id.in_(grant_ids)).delete(synchronize_session=False)
            db.session.query(OAuthGrant).filter(OAuthGrant.id.in_(grant_ids)).delete(synchronize_session=False)

        # Old usernames, which frees them
        db.session.query(UsernameHistory).filter_by(user_id=user_id).delete(synchronize_session=False)

        # Auth artifacts
        db.session.query(EmailVerification).filter_by(user_id=user_id).delete(synchronize_session=False)
        db.session.query(AuthOtp).filter(AuthOtp.email == email).delete(synchronize_session=False)

        # User
        db.session.query(User).filter_by(id=user_id).delete(synchronize_session=False)

        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Failed to delete account")
        raise HTTPException(500, "Failed to delete account.")

    spaces.delete_files(image_keys)

    if known_to_revenuecat:
        enqueue_revenuecat_forget(user_id)

    response.delete_cookie("access_token", path="/")
    return {"ok": True}


class UserUpdate(BaseModel):
    """Omitted and null fields are left alone, as clients have always been able
    to rely on. An empty string clears a profile field (PROFILE_FIELDS)."""
    display_name: Optional[str] = None
    email: Optional[str] = None
    bio: Optional[str] = None
    unit_weight: Optional[str] = None
    unit_distance: Optional[str] = None
    unit_temperature: Optional[str] = None
    currency: Optional[str] = None
    # Over-pack check. Omitted (None) leaves the stored value alone, which the
    # exclude_none dump below already guarantees for clients that predate it.
    overpack_mode: Optional[Literal["off", "warn", "block"]] = None
    overpack_include_consumables: Optional[bool] = None
    default_trip_visibility: Optional[Literal["private", "unlisted", "public"]] = None
    facebook_url: Optional[str] = None
    instagram_url: Optional[str] = None
    youtube_url: Optional[str] = None
    twitter_url: Optional[str] = None
    snap_url: Optional[str] = None
    personal_url: Optional[str] = None


# Fields RevenueCat or Resend hold a copy of (utils/user_sync.py).
# They also hold the username, which has its own endpoint.
SYNCED_PROFILE_FIELDS = ("email", "display_name")


@route.put("")
def update(payload: UserUpdate, user: User = Depends(authenticate)):
    fields = payload.model_dump(exclude_none=True)
    before = {key: getattr(user, key) for key in SYNCED_PROFILE_FIELDS}

    try:
        for key in PROFILE_FIELDS:
            if key in fields:
                fields[key] = clean_profile_field(key, fields[key])
    except InvalidProfile as e:
        raise HTTPException(400, str(e))

    if "email" in fields:
        fields["email"] = normalize_email(fields["email"])
        if fields["email"] == normalize_email(user.email):
            # Settings sends the email with every save; not a change.
            del fields["email"]
        elif user_by_email(fields["email"]):
            raise HTTPException(409, "Email is already registered.")

    for key, value in fields.items():
        setattr(user, key, value)

    try:
        db.session.commit()
        db.session.refresh(user)
    except Exception:
        logger.exception("Failed to update user profile")
        raise HTTPException(400, "Unable to update profile.")

    if any(getattr(user, key) != value for key, value in before.items()):
        email_changed = user.email != before["email"]
        enqueue_user_sync(user.id, previous_email=before["email"] if email_changed else None)

    return user_with_profile(user.id).to_dict()


@route.get("/username-available")
def username_available(username: str = "", user: User = Depends(authenticate)):
    """For checking as the user types. `reason` is for showing to them."""
    username = username.strip()
    if username.lower() == user.username.lower():
        return {"available": True, "reason": None}
    if user.username_changes >= MAX_USERNAME_CHANGES:
        return {"available": False, "reason": USERNAME_LIMIT_REACHED}
    reason = username_format_error(username)
    if not reason and not _username_available(username, user.id):
        reason = USERNAME_TAKEN
    return {"available": reason is None, "reason": reason}


USERNAME_TAKEN = "That username isn't available."
USERNAME_LIMIT_REACHED = (
    f"You've changed your username {MAX_USERNAME_CHANGES} times, which is the limit. "
    "Email support@packstack.io if you need to change it again.")


class UsernameUpdate(BaseModel):
    username: str


@route.put("/username")
def update_username(payload: UsernameUpdate, user: User = Depends(authenticate)):
    """Change the username. The old one stays reserved for this user, who can
    also switch back to it. Every change counts toward MAX_USERNAME_CHANGES,
    or one account could reserve any number of names."""
    user_id = user.id
    username = payload.username.strip()
    # Locked, so two changes at once can't both start from the same old name.
    user = db.session.query(User).filter_by(id=user_id).populate_existing().with_for_update().one()
    old = user.username
    if username == old:
        return user_with_profile(user_id).to_dict()

    if user.username_changes >= MAX_USERNAME_CHANGES:
        raise HTTPException(403, USERNAME_LIMIT_REACHED)
    error = username_format_error(username)
    if error:
        raise HTTPException(400, error)

    try:
        if username.lower() != old.lower():
            if not _username_available(username, user_id):
                raise HTTPException(409, USERNAME_TAKEN)
            db.session.query(UsernameHistory).filter(
                UsernameHistory.user_id == user_id,
                func.lower(UsernameHistory.username) == username.lower(),
            ).delete(synchronize_session=False)
            db.session.add(UsernameHistory(user_id=user_id, username=old))
        user.username = username
        user.username_changes += 1
        db.session.commit()
    except IntegrityError:
        # Someone took it between the check and the write.
        db.session.rollback()
        raise HTTPException(409, USERNAME_TAKEN)

    enqueue_user_sync(user_id)
    return user_with_profile(user_id).to_dict()


@route.get("")
def fetch(user: User = Depends(authenticate)):
    return user_with_profile(user.id).to_dict()


def _drop_avatars(user_id: int, before_id: Optional[int] = None) -> list:
    """Delete the user's avatar rows (only those older than `before_id`, if
    given). Returns the file keys to delete once the caller has committed."""
    query = db.session.query(Image).filter(
        Image.user_id == user_id, Image.avatar.is_(True))
    if before_id is not None:
        query = query.filter(Image.id < before_id)
    rows = query.all()
    if rows:
        ids = [r.id for r in rows]
        db.session.query(LikeImage).filter(LikeImage.image_id.in_(ids)).delete(synchronize_session=False)
        db.session.query(Image).filter(Image.id.in_(ids)).delete(synchronize_session=False)
    return [k for r in rows for k in (r.s3_key, r.s3_key_thumb)]


@route.post("/avatar", status_code=201)
def upload_avatar(file: UploadFile = File(...), user: User = Depends(authenticate)):
    """Replace the user's avatar. Clients crop and rotate before uploading."""
    user_id = user.id
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Image must be 5 MB or smaller.")
    try:
        full, thumb = render_avatar(data)
    except InvalidImage as e:
        raise HTTPException(400, str(e))

    # A new name every time: the CDN and browsers cache these for good.
    base = f"user/{user_id}/avatar/{secrets.token_hex(8)}"
    key, key_thumb = f"{base}.webp", f"{base}-thumb.webp"
    try:
        spaces.upload_public(key, full, CONTENT_TYPE)
        spaces.upload_public(key_thumb, thumb, CONTENT_TYPE)
    except spaces.StorageError:
        logger.exception("Avatar upload failed")
        spaces.delete_files([key, key_thumb])
        raise HTTPException(502, "Unable to save your photo. Please try again.")

    try:
        avatar = Image(
            user_id=user_id, avatar=True, s3_key=key, s3_key_thumb=key_thumb,
            s3_url=spaces.public_url(key), s3_url_thumb=spaces.public_url(key_thumb))
        db.session.add(avatar)
        db.session.flush()
        old_keys = _drop_avatars(user_id, before_id=avatar.id)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Failed to save avatar")
        spaces.delete_files([key, key_thumb])
        raise HTTPException(500, "Unable to save your photo. Please try again.")

    spaces.delete_files(old_keys)
    db.session.expire_all()
    return user_with_profile(user_id).to_dict()


@route.delete("/avatar")
def delete_avatar(user: User = Depends(authenticate)):
    user_id = user.id
    keys = _drop_avatars(user_id)
    db.session.commit()
    spaces.delete_files(keys)
    db.session.expire_all()
    return user_with_profile(user_id).to_dict()
