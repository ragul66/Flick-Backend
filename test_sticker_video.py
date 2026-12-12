"""
Moving stickers from videos: the first seconds of a clip become a looping GIF (sticker_video.py),
stored like a photo and used like any picture sticker.
"""

import subprocess

import pytest
from fastapi.testclient import TestClient

import sticker_video
from auth import create_access_token
from database import async_session_factory, init_db
from models import User

ME = "+919410000001"

needs_ffmpeg = pytest.mark.skipif(sticker_video.ffmpeg_path() is None, reason="no ffmpeg on this machine")


@pytest.fixture(scope="module")
def client():
    from main import app
    with TestClient(app) as c:
        async def users():
            await init_db()
            async with async_session_factory() as db:
                await db.merge(User(id=ME, phone_number=ME, username=ME))
                await db.commit()
        c.portal.call(users)
        yield c


@pytest.fixture(scope="module")
def auth(client):
    return {"Authorization": f"Bearer {create_access_token(ME, ME, 0)}"}


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """A 7-second 640x360 test video (longer than a sticker, wider than one)."""
    path = tmp_path_factory.mktemp("clips") / "funny.mp4"
    subprocess.run(
        [sticker_video.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=duration=7:size=640x360:rate=30",
         "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path.read_bytes()


def _upload(client, auth, name, data, mime):
    return client.post("/api/upload/sticker-video", headers=auth, files={"file": (name, data, mime)})


def _gif_size(gif: bytes):
    """Width and height from a GIF's header."""
    return int.from_bytes(gif[6:8], "little"), int.from_bytes(gif[8:10], "little")


@needs_ffmpeg
def test_a_clip_becomes_a_small_looping_gif_of_its_first_seconds(client, auth, clip):
    r = _upload(client, auth, "funny.mp4", clip, "video/mp4")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["media_url"].startswith("/uploads/images/sticker_") and body["media_url"].endswith(".gif")
    assert body["seconds"] == sticker_video.STICKER_CLIP_SECONDS

    got = client.get(body["media_url"])
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/gif"
    gif = got.content
    assert gif.startswith(b"GIF89a") and len(gif) == body["size"]
    assert len(gif) <= sticker_video.STICKER_GIF_TARGET_BYTES
    # Shrunk to fit a sticker, keeping its shape (16:9)
    width, height = _gif_size(gif)
    assert width == 384 and 214 <= height <= 218
    # Loops forever (the NETSCAPE block), and only the first 5 of the 7 seconds are in it: one
    # graphic control block per frame at 15 frames a second
    assert b"NETSCAPE2.0" in gif
    frames = gif.count(b"\x21\xf9\x04")
    assert 60 <= frames <= 15 * sticker_video.STICKER_CLIP_SECONDS + 1


@needs_ffmpeg
def test_a_clip_from_an_iphone_mov_works_too(client, auth, clip):
    r = _upload(client, auth, "IMG_0042.MOV", clip, "video/quicktime")
    assert r.status_code == 200, r.text


@needs_ffmpeg
def test_a_broken_video_says_it_could_not_be_read(client, auth):
    r = _upload(client, auth, "broken.mp4", b"\x00\x00\x00\x18ftypmp42 not really a video" * 50, "video/mp4")
    assert r.status_code == 422
    assert "couldn’t be read" in r.json()["detail"]


def test_only_videos_are_taken(client, auth):
    r = _upload(client, auth, "notes.txt", b"hello", "text/plain")
    assert r.status_code == 400
    assert _upload(client, auth, "empty.mp4", b"", "video/mp4").status_code == 400


def test_without_ffmpeg_the_server_says_so(client, auth, monkeypatch):
    monkeypatch.setattr(sticker_video, "ffmpeg_path", lambda: None)
    r = _upload(client, auth, "funny.mp4", b"\x00" * 100, "video/mp4")
    assert r.status_code == 503
    assert "aren’t available" in r.json()["detail"]


def test_signed_in_only(client):
    assert _upload(client, {}, "funny.mp4", b"\x00" * 100, "video/mp4").status_code in (401, 403)
