"""
View once (like WhatsApp's "1"): a photo or video the receiver can open one time. Once opened its
file is deleted everywhere (R2 bucket, database, the server's disk cache), the message keeps only
"opened", and the sender is told. Plus videos up to 100 MB, sent like photos.

R2 is replaced by an in-memory bucket (FakeR2), so deleting "in the bucket" is checked for real.
"""

import io
import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, or_

import media_store
from auth import create_access_token
from database import async_session_factory, init_db
from models import MediaFile, Message, User

ALICE = "+919520000001"
BOB = "+919520000002"
EVE = "+919520000003"


class FakeR2:
    """The parts of boto3's S3 client media_store uses, keeping objects in a dict."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType=None, CacheControl=None):
        self.objects[Key] = {"data": bytes(Body), "type": ContentType, "cache": CacheControl}

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs=None):
        extra = ExtraArgs or {}
        self.objects[key] = {"data": fileobj.read(), "type": extra.get("ContentType"), "cache": extra.get("CacheControl")}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        return {"Body": io.BytesIO(self.objects[Key]["data"])}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        return {"ContentLength": len(self.objects[Key]["data"])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"https://r2.test/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}&type={Params['ResponseContentType']}"


@pytest.fixture(scope="module")
def client():
    from main import app
    with TestClient(app) as c:
        async def users():
            await init_db()
            async with async_session_factory() as db:
                ids = [ALICE, BOB, EVE]
                await db.execute(delete(Message).where(or_(Message.sender_id.in_(ids), Message.receiver_id.in_(ids))))
                for uid in ids:
                    await db.merge(User(id=uid, phone_number=uid, username=uid))
                await db.commit()
        c.portal.call(users)
        yield c


@pytest.fixture
def r2(monkeypatch):
    fake = FakeR2()
    monkeypatch.setattr(media_store, "_r2_client", fake)
    monkeypatch.setattr(media_store, "R2_BUCKET", "flick-test")
    return fake


def _h(phone):
    return {"Authorization": f"Bearer {create_access_token(phone, phone, 0)}"}


def _photo(client, phone, view_once=True, data=b"\xff\xd8\xff jpeg bytes"):
    fields = {"ext": "jpg", **({"view_once": "1"} if view_once else {})}
    r = client.post("/api/upload/image", headers=_h(phone), files={"file": ("photo.jpg", data, "image/jpeg")}, data=fields)
    assert r.status_code == 200, r.text
    return r.json()


def _video(client, phone, data=b"\x00\x00\x00\x18ftypmp42 video", name="clip.mp4", mime="video/mp4", view_once=False):
    fields = {"view_once": "1"} if view_once else {}
    return client.post("/api/upload/video", headers=_h(phone), files={"file": (name, data, mime)}, data=fields)


def _send(client, metadata, text="📷 Photo", sender=ALICE, to=BOB):
    r = client.post("/api/messages/send", headers=_h(sender), json={"receiver_id": to, "content": text, "metadata": metadata})
    assert r.status_code == 200, r.text
    return r.json()["message_id"]


def _history_meta(client, phone, peer, message_id):
    page = client.get(f"/api/messages/{peer}", headers=_h(phone)).json()
    return next(m["metadata"] for m in page if m["id"] == message_id)


def _media_row(client, name):
    async def get():
        async with async_session_factory() as db:
            return await db.get(MediaFile, name)
    return client.portal.call(get)


def _open(client, message_id, phone=BOB):
    return client.post(f"/api/messages/{message_id}/view-once/opened", headers=_h(phone))


def _next(ws, wanted):
    for _ in range(30):
        frame = json.loads(ws.receive_text())
        if frame.get("type") == wanted:
            return frame
    raise AssertionError(f"no {wanted}")


def test_a_view_once_photo_can_be_opened_one_time_and_is_then_deleted_from_the_bucket(client, r2):
    up = _photo(client, ALICE)
    name = up["file_name"]
    assert name.startswith("once_") and up["view_once"] is True
    assert f"images/{name}" in r2.objects
    assert r2.objects[f"images/{name}"]["cache"] == "no-store"
    # Never kept by a browser or the app's image cache
    got = client.get(up["media_url"])
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"

    meta = {"type": "image", "media_url": up["media_url"], "view_once": True, "caption": ""}
    mid = _send(client, meta)
    assert _history_meta(client, BOB, ALICE, mid)["media_url"] == up["media_url"]

    # Only the receiver can open it: not a stranger, not the sender
    assert _open(client, mid, EVE).status_code == 404
    assert _open(client, mid, ALICE).status_code == 404

    with client.websocket_connect(f"/ws/{ALICE}?token={create_access_token(ALICE, ALICE, 0)}") as wa:
        r = _open(client, mid)
        assert r.status_code == 200 and r.json()["opened"] is True
        # The sender's bubble turns to "Opened" right away
        frame = _next(wa, "view_once_opened")["data"]
        assert frame["message_id"] == mid

    # Gone everywhere: bucket, database, the server's cache
    assert f"images/{name}" not in r2.objects
    assert _media_row(client, name) is None
    assert client.get(up["media_url"]).status_code == 404
    # Both sides keep only "opened", without the address
    for phone, peer in ((BOB, ALICE), (ALICE, BOB)):
        m = _history_meta(client, phone, peer, mid)
        assert m["opened"] is True and m["view_once"] is True and "media_url" not in m

    # Opening again changes nothing
    again = _open(client, mid)
    assert again.status_code == 200 and again.json()["opened"] is True


def test_opening_never_deletes_a_file_that_is_not_the_senders_own_view_once_file(client, r2):
    # Alice points a view-once message at Eve's view-once photo, then at a normal photo of Bob's
    eves = _photo(client, EVE)
    bobs = _photo(client, BOB, view_once=False)
    for target in (eves, bobs):
        mid = _send(client, {"type": "image", "media_url": target["media_url"], "view_once": True})
        assert _open(client, mid).status_code == 200
        assert _media_row(client, target["file_name"]) is not None
        assert client.get(target["media_url"]).status_code == 200


def test_a_normal_message_is_not_view_once(client, r2):
    up = _photo(client, ALICE, view_once=False)
    assert not up["file_name"].startswith("once_")
    mid = _send(client, {"type": "image", "media_url": up["media_url"]})
    assert _open(client, mid).status_code == 400
    assert client.get(up["media_url"]).headers["cache-control"].startswith("public")


def test_taking_back_an_unopened_view_once_photo_deletes_its_file(client, r2):
    up = _photo(client, ALICE)
    mid = _send(client, {"type": "image", "media_url": up["media_url"], "view_once": True})
    r = client.delete(f"/api/messages/{mid}?for_everyone=true", headers=_h(ALICE))
    assert r.status_code == 200
    assert f"images/{up['file_name']}" not in r2.objects
    assert _media_row(client, up["file_name"]) is None


def test_videos_go_to_the_bucket_and_play_straight_from_it(client, r2):
    data = b"\x00\x00\x00\x18ftypmp42" + b"v" * 5000
    r = _video(client, ALICE, data)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["media_url"].startswith("/uploads/videos/video_") and body["media_url"].endswith(".mp4")
    assert body["size"] == len(data) and body["mime_type"] == "video/mp4"
    assert r2.objects[f"videos/{body['file_name']}"]["data"] == data
    # The database keeps only the record (the file is in R2)
    assert _media_row(client, body["file_name"]).data == b""

    # Played from R2 directly (a signed link), so the player can jump around in it. (A video
    # this small is also in the server's disk cache: take it out, as after a restart.)
    cached = os.path.join("uploads", "videos", body["file_name"])
    if os.path.exists(cached):
        os.remove(cached)
    got = client.get(body["media_url"], follow_redirects=False)
    assert got.status_code == 302
    assert got.headers["location"].startswith(f"https://r2.test/flick-test/videos/{body['file_name']}")
    assert "type=video/mp4" in got.headers["location"]

    mid = _send(client, {"type": "video", "media_url": body["media_url"], "duration": 12, "size": len(data)}, "🎥 Video")
    assert _history_meta(client, BOB, ALICE, mid)["type"] == "video"


def test_without_r2_a_video_still_plays_and_can_be_seeked(client):
    data = bytes(range(256)) * 40
    body = _video(client, ALICE, data, name="holiday.MOV", mime="video/quicktime").json()
    assert body["media_url"].endswith(".mov")
    part = client.get(body["media_url"], headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == data[10:20]
    assert client.get(body["media_url"]).content == data


def test_a_view_once_video_is_deleted_from_the_bucket_once_opened(client, r2):
    body = _video(client, ALICE, view_once=True).json()
    assert body["file_name"].startswith("once_") and body["view_once"] is True
    mid = _send(client, {"type": "video", "media_url": body["media_url"], "view_once": True}, "🎥 Video")
    assert _open(client, mid).status_code == 200
    assert f"videos/{body['file_name']}" not in r2.objects
    assert client.get(body["media_url"], follow_redirects=False).status_code == 404


def test_videos_over_100_mb_and_other_files_are_refused(client, monkeypatch):
    import core
    import upload_routes
    assert core.MAX_VIDEO_BYTES == 100 * 1024 * 1024
    # The same check at a small size (a real 100 MB video would make the test slow)
    monkeypatch.setattr(upload_routes, "MAX_VIDEO_BYTES", 2048)
    assert _video(client, ALICE, b"v" * 2048).status_code == 200
    too_big = _video(client, ALICE, b"v" * 2049)
    assert too_big.status_code == 413 and "100 MB" in too_big.json()["detail"]
    assert _video(client, ALICE, b"MZ program", name="setup.exe", mime="application/octet-stream").status_code == 400
    assert _video(client, ALICE, b"").status_code == 400
    assert client.post("/api/upload/video", files={"file": ("a.mp4", b"x", "video/mp4")}).status_code == 401
