"""Turns an uploaded picture into the avatar files we store."""
import warnings
from io import BytesIO

from PIL import Image, ImageOps

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 40_000_000
FORMATS = ("JPEG", "PNG", "WEBP")
SIZE = 512
THUMB_SIZE = 128
CONTENT_TYPE = "image/webp"


class InvalidImage(ValueError):
    pass


def render_avatar(data: bytes) -> tuple[bytes, bytes]:
    """(full, thumb) as square WebP.

    Clients send an already cropped square; anything else is center-cropped.
    The pixels are always re-encoded, so no metadata (GPS included) and no
    bytes of the original file survive.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=FORMATS) as img:
                if img.width * img.height > MAX_PIXELS:
                    raise InvalidImage("Image dimensions are too large.")
                img = ImageOps.exif_transpose(img).convert("RGBA")
    except InvalidImage:
        raise
    except Exception as e:  # Pillow raises many types on malformed input
        raise InvalidImage("Upload a JPEG, PNG or WebP image.") from e

    flat = Image.new("RGB", img.size, "white")
    flat.paste(img, mask=img.getchannel("A"))
    return _square(flat, SIZE), _square(flat, THUMB_SIZE)


def _square(img: Image.Image, size: int) -> bytes:
    out = BytesIO()
    ImageOps.fit(img, (size, size), Image.Resampling.LANCZOS).save(out, "WEBP", quality=85)
    return out.getvalue()
