"""Avatar upload, replacement and removal. Spaces is faked.

    source testenv.sh && python -m pytest tests/test_avatar.py -q
"""
import secrets
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from fastapi_sqlalchemy import db
from PIL import Image as PILImage

import main
from api import user as user_api
from models.base import Image, LikeImage, User
from utils import spaces
from utils.auth import generate_jwt
from utils.avatar import MAX_UPLOAD_BYTES


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def files(client, monkeypatch):
    """The bucket, as {key: bytes}."""
    client.cookies.clear()
    stored = {}
    monkeypatch.setattr(spaces, "DO_CDN", "https://cdn.test")
    monkeypatch.setattr(spaces, "upload_public", lambda key, body, ct: stored.__setitem__(key, body))
    monkeypatch.setattr(spaces, "delete_files", lambda keys: [stored.pop(k, None) for k in keys])
    monkeypatch.setattr(user_api, "enqueue_revenuecat_forget", lambda *a, **kw: None)
    return stored


def make_user():
    suffix = secrets.token_hex(4)
    with db():
        u = User(email=f"av-{suffix}@example.com", username=f"av{suffix}", email_verified=True)
        db.session.add(u)
        db.session.commit()
        return u.id, {"Authorization": f"Bearer {generate_jwt(u)}"}


def picture(size=(600, 600), fmt="JPEG", color="red", mode="RGB", **save):
    out = BytesIO()
    PILImage.new(mode, size, color).save(out, fmt, **save)
    return out.getvalue()


def post(client, headers, data):
    return client.post("/user/avatar", headers=headers, files={"file": ("a", data, "image/jpeg")})


def avatar_rows(uid):
    with db():
        return db.session.query(Image).filter_by(user_id=uid, avatar=True).count()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_upload_stores_square_webp_in_two_sizes(client, files, fmt):
    uid, headers = make_user()
    res = post(client, headers, picture((900, 600), fmt))
    assert res.status_code == 201, res.text
    avatar = res.json()["avatar"]
    assert avatar["s3_url"] == f"https://cdn.test/{avatar['s3_key']}"
    assert client.get("/user", headers=headers).json()["avatar"]["id"] == avatar["id"]
    for key, size in ((avatar["s3_key"], 512), (avatar["s3_key_thumb"], 128)):
        img = PILImage.open(BytesIO(files[key]))
        assert (img.format, img.size) == ("WEBP", (size, size))


def test_metadata_is_stripped_after_applying_orientation(client, files):
    _, headers = make_user()
    src = PILImage.new("RGB", (400, 400), "red")
    src.paste("blue", (0, 0, 400, 200))  # blue on top
    exif = PILImage.Exif()
    exif[0x0112] = 3  # rotated 180
    exif.get_ifd(0x8825)[1] = "N"
    out = BytesIO()
    src.save(out, "JPEG", exif=exif)
    key = post(client, headers, out.getvalue()).json()["avatar"]["s3_key"]
    img = PILImage.open(BytesIO(files[key]))
    assert not img.getexif()
    r, _, b = img.convert("RGB").getpixel((256, 50))
    assert r > b


def test_transparency_becomes_white(client, files):
    _, headers = make_user()
    data = picture(fmt="PNG", mode="RGBA", color=(0, 0, 0, 0))
    key = post(client, headers, data).json()["avatar"]["s3_key"]
    assert min(PILImage.open(BytesIO(files[key])).convert("RGB").getpixel((5, 5))) > 250


def test_replacing_removes_the_old_files_and_row(client, files):
    uid, headers = make_user()
    first = post(client, headers, picture()).json()["avatar"]
    with db():
        db.session.add(LikeImage(user_id=uid, image_id=first["id"]))
        db.session.commit()
    second = post(client, headers, picture(color="blue")).json()["avatar"]
    assert second["s3_key"] != first["s3_key"]
    assert set(files) == {second["s3_key"], second["s3_key_thumb"]}
    assert avatar_rows(uid) == 1


def test_delete_avatar(client, files):
    uid, headers = make_user()
    post(client, headers, picture())
    res = client.delete("/user/avatar", headers=headers)
    assert res.status_code == 200 and res.json()["avatar"] is None
    assert files == {} and avatar_rows(uid) == 0
    assert client.delete("/user/avatar", headers=headers).status_code == 200


def test_deleting_the_account_removes_its_files(client, files):
    _, headers = make_user()
    post(client, headers, picture())
    assert files
    assert client.delete("/user", headers=headers).status_code == 200
    assert files == {}


@pytest.mark.parametrize("data", [
    b"", b"not an image", b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    picture()[:300], picture(fmt="GIF"), picture((8000, 6000), "PNG"),
])
def test_bad_files_are_rejected(client, files, data):
    uid, headers = make_user()
    assert post(client, headers, data).status_code == 400
    assert files == {} and avatar_rows(uid) == 0


def test_oversized_file_is_rejected(client, files):
    _, headers = make_user()
    assert post(client, headers, b"x" * (MAX_UPLOAD_BYTES + 1)).status_code == 413


def test_storage_failure_keeps_the_current_avatar(client, files, monkeypatch):
    uid, headers = make_user()
    first = post(client, headers, picture()).json()["avatar"]

    def fail(*a):
        raise spaces.StorageError("down")
    monkeypatch.setattr(spaces, "upload_public", fail)
    assert post(client, headers, picture()).status_code == 502
    assert client.get("/user", headers=headers).json()["avatar"]["id"] == first["id"]
    assert first["s3_key"] in files


def test_requires_a_session(client):
    assert post(client, {}, picture()).status_code == 401
    assert client.delete("/user/avatar").status_code == 401
