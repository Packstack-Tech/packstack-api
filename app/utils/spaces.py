"""DigitalOcean Spaces: public files, served through the CDN at DO_CDN."""
import logging
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from utils.consts import DO_BUCKET, DO_CDN, DO_REGION, DO_SPACES_KEY, DO_SPACES_SECRET_KEY

logger = logging.getLogger(__name__)

# Keys are never reused, so a stored file can be cached for good.
CACHE_CONTROL = "public, max-age=31536000, immutable"


class StorageError(Exception):
    pass


@lru_cache(maxsize=1)
def _client():
    if not all((DO_BUCKET, DO_CDN, DO_REGION, DO_SPACES_KEY, DO_SPACES_SECRET_KEY)):
        raise StorageError("Spaces is not configured (DO_* environment variables).")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{DO_REGION}.digitaloceanspaces.com",
        region_name=DO_REGION,
        aws_access_key_id=DO_SPACES_KEY,
        aws_secret_access_key=DO_SPACES_SECRET_KEY,
        config=Config(
            connect_timeout=5, read_timeout=20, retries={"max_attempts": 2},
            # Newer boto3 adds checksum headers by default that S3-compatible
            # stores don't all accept.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def public_url(key: str) -> str:
    return f"{DO_CDN.rstrip('/')}/{key}"


def upload_public(key: str, body: bytes, content_type: str) -> None:
    try:
        _client().put_object(
            Bucket=DO_BUCKET, Key=key, Body=body, ContentType=content_type,
            CacheControl=CACHE_CONTROL, ACL="public-read")
    except (BotoCoreError, ClientError) as e:
        raise StorageError(f"Upload of {key} failed") from e


def delete_files(keys) -> None:
    """Best effort: a file left behind must not fail the caller's request."""
    for key in filter(None, keys):
        try:
            _client().delete_object(Bucket=DO_BUCKET, Key=key)
        except (StorageError, BotoCoreError, ClientError):
            logger.exception("Failed to delete %s from Spaces", key)
