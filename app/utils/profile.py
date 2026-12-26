"""Validation for the profile fields a user writes about themselves. All of
them end up on public pages."""
import re
import unicodedata
from urllib.parse import urlsplit

DISPLAY_NAME_MAX_LENGTH = 50
BIO_MAX_LENGTH = 500
URL_MAX_LENGTH = 500

LINK_LABELS = {
    "personal_url": "website",
    "instagram_url": "Instagram",
    "youtube_url": "YouTube",
    "twitter_url": "X",
    "facebook_url": "Facebook",
    "snap_url": "Snapchat",
}
PROFILE_FIELDS = ("display_name", "bio", *LINK_LABELS)

# Reorder the text around them, so a name could be shown as something else.
_BIDI_CONTROLS = re.compile("[\u202a-\u202e\u2066-\u2069]")


class InvalidProfile(ValueError):
    pass


def clean_profile_field(field: str, value: str) -> str | None:
    """The value to store, or None when it was cleared. Raises InvalidProfile
    with a message for the user."""
    value = value.strip()
    if not value:
        return None
    if field == "display_name":
        return _clean_text(" ".join(value.split()), "Display name", DISPLAY_NAME_MAX_LENGTH)
    if field == "bio":
        return _clean_text(value.replace("\r\n", "\n"), "Bio", BIO_MAX_LENGTH)
    return _clean_url(value, LINK_LABELS[field])


def _clean_text(value: str, label: str, max_length: int) -> str | None:
    value = _BIDI_CONTROLS.sub("", value)
    value = "".join(c for c in value if c == "\n" or unicodedata.category(c) != "Cc").strip()
    if len(value) > max_length:
        raise InvalidProfile(f"{label} cannot exceed {max_length} characters.")
    return value or None


def _clean_url(value: str, label: str) -> str:
    if len(value) > URL_MAX_LENGTH:
        raise InvalidProfile(f"Your {label} link cannot exceed {URL_MAX_LENGTH} characters.")
    # Browsers read "\" as "/", so it can hide the real host from urlsplit.
    plain = "\\" not in value and not any(
        c.isspace() or unicodedata.category(c) in ("Cc", "Cf") for c in value)
    try:
        url = urlsplit(value)
        ok = plain and url.scheme in ("http", "https") and "@" not in url.netloc \
            and "." in (url.hostname or "").strip(".")
    except ValueError:
        ok = False
    if not ok:
        raise InvalidProfile(
            f"Your {label} link must be a full web address starting with http:// or https://.")
    return value
