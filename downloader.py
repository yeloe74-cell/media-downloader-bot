"""Downloading with yt-dlp (+ ffmpeg for MP3 and for the basic upscale).

All yt-dlp / ffmpeg calls are blocking, so they run in a thread via
asyncio.to_thread.

Priority queue: Pro downloads use a wider semaphore (more parallel
slots) than Free downloads, so Pro users wait less. Simple and honest —
see README for the exact numbers.
"""

import asyncio
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import uuid

import aiohttp
import yt_dlp
from yt_dlp.utils import DownloadError

log = logging.getLogger(__name__)

# yt-dlp format selectors per quality button.
QUALITY_FORMATS = {
    "360": "bestvideo[height<=360]+bestaudio/best[height<=360]",
    "480": "bestvideo[height<=480]+bestaudio/best[height<=480]",
    "720": "bestvideo[height<=720]+bestaudio/best[height<=720]",
    "1080": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
}

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")

# Source format for the upscale flow: best video up to 720P, falling back
# to the best available video if the source has no <=720P version.
UPSCALE_SOURCE_FORMAT = (
    "bestvideo[height<=720]+bestaudio/best[height<=720]/bestvideo+bestaudio/best"
)

class DownloadFailed(Exception):
    """Raised when yt-dlp (or an image fetch) cannot get the media."""


class UpscaleUnavailable(Exception):
    """Raised when the upscale step cannot run (e.g. no ffmpeg)."""


# YouTube player clients to try, in order. YouTube's "Sign in to confirm
# you're not a bot" check blocks the default web client from datacenter
# IPs (e.g. Railway), so the web client alone fails there. The TV
# embedded client is not subject to that check and still returns full
# formats (via m3u8); mobile clients are a last resort — for some videos
# their formats are SABR-only and come back without URLs.
_YT_CLIENT_SETS = (
    ["web"],
    ["tv_embedded"],
    ["android", "ios"],
)


def _is_youtube_url(url: str) -> bool:
    low = url.lower()
    return "youtube.com" in low or "youtu.be" in low


def _looks_like_bot_check(message: str) -> bool:
    """True when YouTube refused with its 'Sign in to confirm you're not
    a bot' challenge (the datacenter-IP block)."""
    low = message.lower()
    return "sign in to confirm" in low or "not a bot" in low


def _with_client(opts: dict, clients: list[str] | None) -> dict:
    if not clients:
        return opts
    new = dict(opts)
    new["extractor_args"] = {"youtube": {"player_client": clients}}
    return new


def _bot_check_failed(last_exc: Exception | None) -> DownloadFailed:
    """Friendly error when every client hit YouTube's bot check."""
    if last_exc is not None and _looks_like_bot_check(str(last_exc)):
        return DownloadFailed(
            "YouTube is blocking downloads from this server right now "
            "(bot check). Please try again later."
        )
    return DownloadFailed(str(last_exc)) if last_exc else DownloadFailed(
        "Could not download this video."
    )

# Free users share 1 download slot; Pro users share 3. Paid users get in
# faster and can run more downloads at once. Tune in config if needed.
NORMAL_SEMAPHORE = asyncio.Semaphore(1)
PRIORITY_SEMAPHORE = asyncio.Semaphore(3)


def ffmpeg_location() -> str | None:
    """System ffmpeg if present, else the static binary bundled by imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def detect_platform(url: str) -> str:
    """Rough platform label used for the reply text."""
    low = url.lower()
    if "youtube.com" in low or "youtu.be" in low:
        return "YouTube"
    if "tiktok.com" in low:
        return "TikTok"
    if "instagram.com" in low:
        return "Instagram"
    if "twitter.com" in low or "x.com" in low:
        return "X / Twitter"
    if "facebook.com" in low or "fb.watch" in low:
        return "Facebook"
    return "link"


def is_image_url(url: str) -> bool:
    path = url.split("?", 1)[0].lower()
    return path.endswith(IMAGE_EXTENSIONS)


def _base_opts(out_dir: str, max_file_mb: int) -> dict:
    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "geo_bypass": True,
        # This VM (and some hosts) sit behind a TLS-intercepting egress
        # proxy whose CA is not in yt-dlp/certifi's bundle, so verified
        # requests fail with CERTIFICATE_VERIFY_FAILED. Skipping cert
        # verification lets public-video downloads work here; the URLs
        # themselves are still only public media links the user sent.
        "nocheckcertificate": True,
        "max_filesize": max_file_mb * 1024 * 1024,
    }
    ffmpeg = ffmpeg_location()
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    return opts


def _find_file(out_dir: str) -> str | None:
    files = [f for f in glob.glob(os.path.join(out_dir, "*")) if os.path.isfile(f)]
    if not files:
        return None
    # If several files exist (e.g. video + thumbnail), take the largest.
    return max(files, key=os.path.getsize)


def _extract_info_sync(url: str, out_dir: str, max_file_mb: int) -> dict:
    base = _base_opts(out_dir, max_file_mb)
    # YouTube only: try each player client until one returns the video.
    # The web client is best when the host IP is not flagged; when it is
    # flagged the bot check fails and tv_embedded takes over.
    attempts = _YT_CLIENT_SETS if _is_youtube_url(url) else (None,)
    last_exc: Exception | None = None
    for clients in attempts:
        opts = _with_client(base, clients)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except DownloadError as exc:
            last_exc = exc
            msg = str(exc)
            # Bot check, or the client returned no playable formats at all
            # (e.g. SABR-only mobile formats) — both mean "try the next
            # client". Anything else (private/removed video) fails fast.
            if _looks_like_bot_check(msg) or \
                    "requested format is not available" in msg.lower():
                log.warning("YouTube extract failed with client %s, "
                            "trying next: %.120s", clients, msg)
                continue
            raise DownloadFailed(msg) from exc
        # Some clients return metadata with no playable video (SABR-only
        # formats come back without URLs) — try the next client.
        if _is_youtube_url(url) and not has_video(info):
            log.warning("No video formats from client %s, trying next",
                        clients)
            last_exc = DownloadFailed("No playable video formats found.")
            continue
        return info
    raise _bot_check_failed(last_exc) from last_exc


async def extract_info(url: str, out_dir: str, max_file_mb: int) -> dict:
    return await asyncio.to_thread(_extract_info_sync, url, out_dir, max_file_mb)


def has_video(info: dict) -> bool:
    """True if the URL is (or contains) a video."""
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") not in (None, "none"):
            return True
    return info.get("vcodec") not in (None, "none")


def _download_sync(url: str, out_dir: str, max_file_mb: int, kind: str) -> str:
    base = _base_opts(out_dir, max_file_mb)
    if kind == "mp3":
        base["format"] = "bestaudio/best"
        base["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    elif kind == "upsrc":
        # Source for the upscale flow (best <=720P, else best available).
        base["format"] = UPSCALE_SOURCE_FORMAT
        base["merge_output_format"] = "mp4"
    else:  # video quality, e.g. "720"
        base["format"] = QUALITY_FORMATS[kind]
        base["merge_output_format"] = "mp4"
    # Same client fallback as extract_info: web first, tv_embedded when
    # the web client hits YouTube's bot check, mobile last.
    attempts = _YT_CLIENT_SETS if _is_youtube_url(url) else (None,)
    last_exc: Exception | None = None
    for i, clients in enumerate(attempts):
        if i > 0:
            # A failed attempt may leave partial files behind; clear them
            # so _find_file cannot pick up a stale fragment.
            for stale in glob.glob(os.path.join(out_dir, "*")):
                try:
                    os.remove(stale)
                except OSError:
                    pass
        opts = _with_client(base, clients)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
        except DownloadError as exc:
            last_exc = exc
            msg = str(exc)
            if _looks_like_bot_check(msg) or \
                    "requested format is not available" in msg.lower():
                log.warning("YouTube download failed with client %s, "
                            "trying next: %.120s", clients, msg)
                continue
            raise DownloadFailed(msg) from exc
        path = _find_file(out_dir)
        if not path:
            raise DownloadFailed("Download finished but no file was created.")
        return path
    raise _bot_check_failed(last_exc) from last_exc


async def download_media(
    url: str, kind: str, out_dir: str, max_file_mb: int, priority: bool = False
) -> str:
    """Download a video quality ("360"/"480"/"720"/"1080") or "mp3".

    Returns the file path. `priority=True` (Pro) uses the wider
    semaphore, so paid users wait less in the queue.
    """
    sem = PRIORITY_SEMAPHORE if priority else NORMAL_SEMAPHORE
    async with sem:
        return await asyncio.to_thread(_download_sync, url, out_dir, max_file_mb, kind)


# ----------------------------------------------------------------------
# AI Upscale — INTEGRATION POINT
# ----------------------------------------------------------------------
# Honest status: there is NO real AI upscaler wired in yet. What runs today
# is a basic ffmpeg upscale (lanczos scaling to 1080p height). The bot
# labels it "basic upscale" everywhere — it never claims AI quality.
#
# To plug in a real AI upscaler later (e.g. Real-ESRGAN on a GPU server),
# replace ONLY the body of upscale_to_1080() below. Keep its contract:
#   input:  path to a downloaded video file
#   output: path to a 1080p-high video file (mp4)
#   raises: UpscaleUnavailable if the upscaler is not reachable,
#           DownloadFailed if the upscale run itself fails.
# Everything else (tier gate, button, caption, quota) already calls this
# one function, so no other code has to change.
# ----------------------------------------------------------------------

def _upscale_sync(src_path: str, dst_path: str) -> None:
    ffmpeg = ffmpeg_location()
    if not ffmpeg:
        raise UpscaleUnavailable(
            "Upscale is not connected on this server (ffmpeg is missing)."
        )
    cmd = [
        ffmpeg, "-y", "-i", src_path,
        "-vf", "scale=-2:1080:flags=lanczos",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "copy", dst_path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired as exc:
        raise DownloadFailed("Upscale took too long and was stopped.") from exc
    if result.returncode != 0 or not os.path.exists(dst_path):
        tail = (result.stderr or "")[-300:]
        raise DownloadFailed(f"Upscale failed. {tail}")


async def upscale_to_1080(src_path: str, out_dir: str) -> str:
    """Basic upscale of a video to 1080p height (ffmpeg lanczos).

    NOT a neural/AI upscale — see the integration-point note above. The bot
    always tells the user this is a basic upscale.
    """
    dst_path = os.path.join(out_dir, f"upscaled_{uuid.uuid4().hex[:8]}.mp4")
    await asyncio.to_thread(_upscale_sync, src_path, dst_path)
    return dst_path


async def download_thumbnail(info: dict, out_dir: str) -> str | None:
    """Download the video thumbnail as a photo. Returns the path or None."""
    thumb_url = info.get("thumbnail")
    if not thumb_url:
        thumbs = info.get("thumbnails") or []
        if thumbs:
            thumb_url = thumbs[-1].get("url")
    if not thumb_url:
        return None
    ext = ".jpg"
    low = thumb_url.split("?", 1)[0].lower()
    for candidate in IMAGE_EXTENSIONS:
        if low.endswith(candidate):
            ext = candidate
            break
    path = os.path.join(out_dir, f"thumb_{uuid.uuid4().hex[:8]}{ext}")
    return await _fetch_file(thumb_url, path)


async def download_image_url(url: str, out_dir: str) -> str:
    """Download a direct image link (jpg/png/webp/...)."""
    ext = ".jpg"
    low = url.split("?", 1)[0].lower()
    for candidate in IMAGE_EXTENSIONS:
        if low.endswith(candidate):
            ext = candidate
            break
    path = os.path.join(out_dir, f"image_{uuid.uuid4().hex[:8]}{ext}")
    result = await _fetch_file(url, path)
    if result is None:
        raise DownloadFailed("Could not download the image.")
    return result


def _curl_fetch(url: str, path: str | None, headers: dict[str, str] | None = None) -> bytes | str | None:
    """Fetch a URL with curl (blocking; call via asyncio.to_thread).

    aiohttp times out against this VM's TLS-intercepting egress proxy
    while curl finishes the same URLs in ~1s, so plain HTTP fetches
    (post pages, direct images) go through curl. ``-k`` skips cert
    verification for the same proxy reason yt-dlp needs
    nocheckcertificate here. Only public media URLs are fetched.
    Returns the response body (bytes) when ``path`` is None, else the
    path on success, else None.
    """
    cmd = ["curl", "-skL", "--max-time", "60", "-A",
           "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"]
    for key, value in (headers or {}).items():
        cmd += ["-H", f"{key}: {value}"]
    if path is not None:
        cmd += ["-o", path]
    cmd.append(url)
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=70)
    except Exception as exc:  # e.g. curl binary missing on the host
        log.warning("curl fetch failed for %s: %r", url, exc)
        return None
    if result.returncode != 0:
        log.warning("curl fetch failed for %s: exit %s, stderr %.200s",
                    url, result.returncode, result.stderr.decode("utf-8", "replace"))
        return None
    if path is not None:
        return path if os.path.getsize(path) > 0 else None
    return result.stdout


async def _aiohttp_fetch(url: str, path: str | None,
                        headers: dict[str, str] | None = None) -> bytes | str | None:
    """Same fetch via aiohttp, used when curl is missing or fails.

    Railway's container has no curl binary, so curl-only fetching breaks
    there; on a plain host (no intercepting proxy) aiohttp works fine.
    trust_env=True lets it honour proxy env vars when they exist.
    Returns the response body (bytes) when ``path`` is None, else the
    path on success, else None.
    """
    try:
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    log.warning("aiohttp fetch failed for %s: HTTP %s", url, resp.status)
                    return None
                if path is not None:
                    with open(path, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(65536):
                            fh.write(chunk)
                    return path if os.path.getsize(path) > 0 else None
                return await resp.read()
    except Exception as exc:
        log.warning("aiohttp fetch failed for %s: %r", url, exc)
        return None


async def _fetch_plain(url: str, headers: dict[str, str] | None = None) -> bytes | None:
    """Fetch a page/body: curl first (fast behind intercepting proxies),
    aiohttp as fallback (hosts without a curl binary, e.g. Railway)."""
    body = await asyncio.to_thread(_curl_fetch, url, None, headers)
    if isinstance(body, bytes) and body:
        return body
    return await _aiohttp_fetch(url, None, headers)


async def _fetch_file(url: str, path: str) -> str | None:
    result = await asyncio.to_thread(_curl_fetch, url, path)
    if isinstance(result, str):
        return result
    return await _aiohttp_fetch(url, path)


_POST_DATA_RE = re.compile(r"var ytInitialData = (\{.*?\});\s*</script>", re.S)


async def extract_youtube_post_images(url: str) -> list[str]:
    """Photos from a YouTube community post (/post/<id>).

    yt-dlp cannot read post URLs at all (it misparses them as a channel
    tab), so fetch the post page and pull the post's images out of
    ytInitialData (backstageImageRenderer thumbnails, largest size per
    image). Returns largest-size image URLs, in post order.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
        )
    }
    # curl first, aiohttp fallback: Railway's container has no curl binary,
    # while the Muse VM's proxy breaks aiohttp — each host uses the one that works.
    try:
        body = await _fetch_plain(url, headers)
        if body is None:
            raise DownloadFailed("Could not load the YouTube post page.")
        html = body.decode("utf-8", errors="replace")
    except DownloadFailed:
        raise
    except Exception as exc:
        raise DownloadFailed(str(exc)) from exc
    m = _POST_DATA_RE.search(html)
    if not m:
        raise DownloadFailed("Could not find the photos in this post.")
    try:
        data = json.loads(m.group(1))
    except Exception as exc:
        raise DownloadFailed("Could not read this post.") from exc

    found: dict[str, str] = {}

    def walk(node) -> None:
        if isinstance(node, dict):
            img = node.get("backstageImageRenderer")
            if isinstance(img, dict):
                thumbs = (img.get("image") or {}).get("thumbnails") or []
                if thumbs:
                    best = max(thumbs, key=lambda t: t.get("width") or 0)
                    u = best.get("url") or ""
                    if u.startswith("http"):
                        found[u.split("=s")[0]] = u
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    if not found:
        raise DownloadFailed("This post has no photos to download.")
    return list(found.values())


def make_job_dir(base_dir: str) -> str:
    """A fresh temp folder for one download; the caller deletes it afterwards."""
    path = os.path.join(base_dir, uuid.uuid4().hex[:12])
    os.makedirs(path, exist_ok=True)
    return path


def cleanup(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


URL_RE = re.compile(r"https?://[^\s]+")
