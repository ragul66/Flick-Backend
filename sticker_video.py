"""
Moving stickers from videos: the first seconds of a short clip become a looping GIF sticker.

A GIF, not a video or an animated WebP, because it's the one moving picture that every Flick plays
the same way, with no video player: Android, iPhone (React Native animates only GIFs there) and
Flick Web all show it like any other picture sticker. No sound, like every sticker.

ffmpeg does the work: FFMPEG_BINARY if set, else an ffmpeg on the PATH, else the one that comes with
the imageio-ffmpeg package (requirements.txt), so nothing has to be installed on the server itself.
"""

import asyncio
import functools
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Optional

logger = logging.getLogger("Main")

# How much of the clip becomes the sticker, from its start
STICKER_CLIP_SECONDS = 5
# Tried in turn until the GIF is small enough to load quickly: (longest side in px, frames a second)
_ATTEMPTS = ((384, 15), (320, 12), (256, 10))
STICKER_GIF_TARGET_BYTES = 3 * 1024 * 1024
# The longest one clip may take, all attempts together
CONVERT_TIMEOUT_SECONDS = 90
# Converting is heavy work: two clips at a time, the others wait their turn
MAX_CONVERSIONS_AT_ONCE = 2
_slots: Optional[asyncio.Semaphore] = None


class StickerVideoError(Exception):
    """The clip couldn't be made into a sticker; the message says why, for the person."""


@functools.lru_cache(maxsize=1)
def ffmpeg_path() -> Optional[str]:
    """The ffmpeg program to run, or None when the server has none."""
    configured = os.getenv("FFMPEG_BINARY")
    if configured:
        return configured if os.path.isfile(configured) else None
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as e:  # not installed, or no build for this machine
        logger.warning("[Sticker] No ffmpeg, so no stickers from videos: %s", e)
        return None


def _gif_filter(side: int, fps: int) -> str:
    # One palette made for this clip (instead of the 256 standard colours) keeps a GIF sharp and small
    return (
        f"fps={fps},scale={side}:{side}:force_original_aspect_ratio=decrease:flags=lanczos,"
        "split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];"
        "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle"
    )


def _convert(ffmpeg: str, src: str, workdir: str) -> bytes:
    out = os.path.join(workdir, "sticker.gif")
    deadline = time.monotonic() + CONVERT_TIMEOUT_SECONDS
    gif = b""
    for side, fps in _ATTEMPTS:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        args = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-t", str(STICKER_CLIP_SECONDS), "-i", src,  # read only the first seconds
            "-an", "-sn", "-dn",  # the picture only: no sound, subtitles or data
            "-filter_complex", _gif_filter(side, fps),
            "-loop", "0", "-f", "gif", out,
        ]
        try:
            done = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=left)
        except subprocess.TimeoutExpired:  # run() has stopped ffmpeg already
            break
        if done.returncode != 0 or not os.path.isfile(out):
            logger.warning("[Sticker] ffmpeg couldn't convert a clip: %s", done.stderr.decode(errors="replace")[-400:])
            raise StickerVideoError("That video couldn’t be read. Try another clip.")
        with open(out, "rb") as f:
            gif = f.read()
        if not gif.startswith(b"GIF8"):
            raise StickerVideoError("That video couldn’t be read. Try another clip.")
        if len(gif) <= STICKER_GIF_TARGET_BYTES:
            break
    if not gif:
        raise StickerVideoError("That video took too long to turn into a sticker. Try a shorter clip.")
    return gif  # the smallest one made, when even that is over the target


async def clip_to_gif(src_path: str) -> bytes:
    """The first STICKER_CLIP_SECONDS of the video at src_path as a looping GIF (raises StickerVideoError)."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise StickerVideoError("Stickers from videos aren’t available right now.")
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(MAX_CONVERSIONS_AT_ONCE)
    async with _slots:
        with tempfile.TemporaryDirectory(prefix="flick-sticker-") as workdir:
            started = time.monotonic()
            gif = await asyncio.to_thread(_convert, ffmpeg, src_path, workdir)
    logger.info("[Sticker] Made a %d-byte GIF from a clip in %.1fs", len(gif), time.monotonic() - started)
    return gif
