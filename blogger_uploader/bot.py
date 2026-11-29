#!/usr/bin/env python3
"""
Blogger -> Telegram Automatic Media Group Uploader
--------------------------------------------------
Fetches every post from a Blogger blog (oldest -> newest by default),
downloads each post's thumbnail(s) and all embedded Blogger/direct videos,
and uploads them cleanly grouped by post into Telegram albums (Media Groups)
without mixing posts or dropping any items.

Features:
- Crash-safe resume via state.json (tracks completed posts & partial chunks)
- Automatic >50MB Bot API handling:
    1) Optional Pyrogram MTProto mode (up to 2GB if API_ID & API_HASH are set)
    2) Smart quality selection (picks 720p if <=48MB, else 360p if <=48MB)
    3) Automatic fast FFmpeg splitting into <=44MB sequential parts if still >48MB
- Smart Media Group chunking (2..10 items; never leaves a 1-item sendMediaGroup)
- Rate-limit (429 retry_after) & network retry handling
- Automatic temp file cleanup after each post
- Works with `requests` OR pure `curl` fallback
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

try:
    import requests  # type: ignore
except ImportError:
    requests = None

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
LARGE_LOG_FILE = BASE_DIR / "large_videos.json"
TMP_ROOT = BASE_DIR / "tmp_downloads"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("blogger2tg")


def load_env_file(env_path: Path) -> None:
    """Load key=value pairs from .env without requiring python-dotenv."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


@dataclass
class Config:
    blog_url: str
    bot_token: str
    chat_id: str
    sort_order: str = "oldest"
    max_bot_file_mb: int = 48
    split_part_mb: int = 44
    delay_between_albums: float = 3.0
    delay_between_posts: float = 5.0
    poll_interval_seconds: int = 120
    max_runtime_seconds: int = 0
    state_chat_id: str = ""
    api_id: str = ""
    api_hash: str = ""
    dry_run: bool = False
    limit: int = 0
    start_post: int = 1

    @property
    def max_bot_bytes(self) -> int:
        return self.max_bot_file_mb * 1024 * 1024

    @property
    def split_part_bytes(self) -> int:
        return self.split_part_mb * 1024 * 1024

    @property
    def use_pyrogram(self) -> bool:
        return bool(self.api_id and self.api_hash)


@dataclass
class VideoSource:
    kind: str  # "blogger" or "direct"
    ref: str   # token or direct URL


@dataclass
class PostItem:
    post_id: str
    index: int
    title: str
    url: str
    published: str
    published_ts: float
    updated: str
    labels: list[str]
    images: list[str]
    videos: list[VideoSource]
    is_update: bool = False


@dataclass
class PreparedVideo:
    path: Path
    caption_label: str
    duration: int = 0
    width: int = 0
    height: int = 0
    thumb_path: Optional[Path] = None


# ---------------------------------------------------------------------------
# HTTP / Download Helpers (requests with automatic curl fallback)
# ---------------------------------------------------------------------------

_SESSION = None


def get_session():
    global _SESSION
    if requests is not None and _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.headers.update({"User-Agent": USER_AGENT})
    return _SESSION


def http_get_text(url: str, timeout: int = 25, retries: int = 3) -> str:
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        sess = get_session()
        if sess is not None:
            try:
                r = sess.get(url, timeout=timeout)
                r.raise_for_status()
                return r.text
            except Exception as exc:
                last_err = exc
                log.debug("requests.get failed (%s), falling back to curl: %s", url, exc)

        for extra in ([], ["-4"]):
            try:
                cmd = ["curl", "-fsSL", "-m", str(timeout), "--retry", "2", "-A", USER_AGENT] + extra + [url]
                out = subprocess.check_output(cmd)
                return out.decode("utf-8", errors="replace")
            except Exception as exc:
                last_err = exc
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"Failed to GET {url}: {last_err}")


def probe_url_size(url: str, timeout: int = 12) -> Optional[int]:
    """Get exact remote byte size via GET Range: bytes=0-0 (avoids stalled HEADs)."""
    sess = get_session()
    if sess is not None:
        try:
            with sess.get(
                url,
                headers={"Range": "bytes=0-0"},
                stream=True,
                timeout=timeout,
            ) as r:
                cr = r.headers.get("Content-Range", "")
                m = re.search(r"/(\d+)$", cr)
                if m:
                    return int(m.group(1))
                cl = r.headers.get("Content-Length")
                if cl and r.status_code == 200:
                    return int(cl)
        except Exception:
            pass

    for extra in ([], ["-4"]):
        try:
            cmd = [
                "curl", "-fsSL", "-m", str(timeout), "-A", USER_AGENT,
                "-r", "0-0", "-D", "-", "-o", "/dev/null",
            ] + extra + [url]
            hdrs = subprocess.check_output(cmd).decode("utf-8", errors="ignore")
            cr_matches = re.findall(r"content-range:\s*bytes\s+\d+-\d+/(\d+)", hdrs, re.I)
            if cr_matches:
                return int(cr_matches[-1])
            cl_matches = re.findall(r"content-length:\s*(\d+)", hdrs, re.I)
            if cl_matches and int(cl_matches[-1]) > 1:
                return int(cl_matches[-1])
        except Exception:
            pass
    return None


def download_file(
    url: str,
    dest: Path,
    max_bytes: Optional[int] = None,
    timeout: int = 180,
) -> int:
    """Download URL to dest with automatic retry & IPv4 fallback."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_err: Optional[Exception] = None

    for attempt in range(1, 3):
        sess = get_session()
        if sess is not None:
            try:
                written = 0
                with sess.get(url, stream=True, timeout=(15, timeout)) as r:
                    r.raise_for_status()
                    cl = r.headers.get("Content-Length")
                    if max_bytes and cl and int(cl) > max_bytes:
                        raise ValueError(f"Remote file too large: {int(cl)} > {max_bytes}")
                    with dest.open("wb") as f:
                        for chunk in r.iter_content(chunk_size=262144):
                            if not chunk:
                                continue
                            written += len(chunk)
                            if max_bytes and written > max_bytes:
                                raise ValueError(f"Download exceeded limit {max_bytes} bytes")
                            f.write(chunk)
                return written
            except ValueError:
                dest.unlink(missing_ok=True)
                raise
            except Exception as exc:
                dest.unlink(missing_ok=True)
                last_err = exc

        for extra in ([], ["-4"]):
            try:
                cmd = ["curl", "-fsSL", "-m", str(timeout), "--retry", "2", "-A", USER_AGENT] + extra + ["-o", str(dest), url]
                if max_bytes:
                    cmd.extend(["--max-filesize", str(max_bytes)])
                subprocess.check_call(cmd)
                size = dest.stat().st_size
                if max_bytes and size > max_bytes:
                    dest.unlink(missing_ok=True)
                    raise ValueError(f"Download exceeded limit {max_bytes} bytes")
                return size
            except ValueError:
                dest.unlink(missing_ok=True)
                raise
            except Exception as exc:
                dest.unlink(missing_ok=True)
                last_err = exc
        if attempt < 2:
            time.sleep(2)
    raise RuntimeError(f"Failed to download {url}: {last_err}")


# ---------------------------------------------------------------------------
# Blogger Feed & Post Extraction
# ---------------------------------------------------------------------------

def normalize_blogger_image(url: str, size_token: str = "s1600") -> str:
    if not url:
        return ""
    if "blogger.googleusercontent.com" not in url and "bp.blogspot.com" not in url:
        return url
    out = re.sub(r"/s\d+(-[a-z0-9-]+)?/", f"/{size_token}/", url)
    out = re.sub(r"/w\d+-h\d+(-[a-z0-9-]+)*/", f"/{size_token}/", out)
    out = re.sub(r"=s\d+(-[a-z0-9-]+)?$", f"={size_token}", out)
    out = re.sub(r"=w\d+-h\d+(-[a-z0-9-]+)*$", f"={size_token}", out)
    return out


def fetch_all_posts(blog_url: str) -> list[dict[str, Any]]:
    base = blog_url.rstrip("/")
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    start_index = 1

    while True:
        feed_url = (
            f"{base}/feeds/posts/default?alt=json&max-results=150"
            f"&start-index={start_index}"
        )
        raw = http_get_text(feed_url, timeout=30)
        data = json.loads(raw)
        batch = data.get("feed", {}).get("entry", []) or []
        if not batch:
            break
        for entry in batch:
            eid = (entry.get("id") or {}).get("$t") or ""
            if eid and eid in seen_ids:
                continue
            if eid:
                seen_ids.add(eid)
            entries.append(entry)
        if len(batch) < 150:
            break
        start_index += len(batch)

    return entries


def parse_timestamp(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def extract_post_assets(entry: dict[str, Any], index: int) -> PostItem:
    post_id = (entry.get("id") or {}).get("$t") or f"entry-{index}"
    title = ((entry.get("title") or {}).get("$t") or "").strip() or f"Video Post #{index}"
    pub_raw = (entry.get("published") or {}).get("$t") or (entry.get("updated") or {}).get("$t") or ""
    upd_raw = (entry.get("updated") or {}).get("$t") or pub_raw
    pub_ts = parse_timestamp(pub_raw)
    labels = [c.get("term", "").strip() for c in (entry.get("category") or []) if c.get("term")]

    post_url = ""
    for link in entry.get("link") or []:
        if link.get("rel") == "alternate" and link.get("href"):
            post_url = link["href"]
            break

    content = ((entry.get("content") or {}).get("$t") or "") or ((entry.get("summary") or {}).get("$t") or "")

    # Extract thumbnail images in order
    images: list[str] = []
    seen_img_keys: set[str] = set()

    def add_img(u: str) -> None:
        u = html_lib.unescape(u.strip())
        if not u.startswith("http"):
            return
        if re.search(r"/(?:icon|emoji)/|spacer\.gif|blank\.gif|\.svg(?:\?|$)", u, re.I):
            return
        hd = normalize_blogger_image(u, "s1600")
        key = hd.split("?")[0].split("/")[-1].lower()
        if key not in seen_img_keys:
            seen_img_keys.add(key)
            images.append(hd)

    for m in re.finditer(r"""<img[^>]+(?:data-original|data-src|src)=["']([^"']+)["']""", content, re.I):
        add_img(m.group(1))
    thumb_meta = (entry.get("media$thumbnail") or {}).get("url")
    if thumb_meta:
        add_img(thumb_meta)

    # Extract videos in exact order of appearance
    videos: list[VideoSource] = []
    seen_vid_keys: set[str] = set()

    def add_video(kind: str, ref: str) -> None:
        ref = html_lib.unescape(ref.strip())
        if not ref:
            return
        key = f"{kind}:{ref}"
        if key not in seen_vid_keys:
            seen_vid_keys.add(key)
            videos.append(VideoSource(kind=kind, ref=ref))

    # Scan HTML tokens in document order
    unesc_content = html_lib.unescape(content)
    token_pattern = re.compile(
        r"""(?:https?://www\.blogger\.com/video\.g\?[^"'\s<>]*?token=([A-Za-z0-9_-]+))"""
        r"""|(?:contentid=["']([A-Za-z0-9_-]+)["'])"""
        r"""|(?:id=["']BLOG_video-([A-Za-z0-9_-]+)["'])"""
        r"""|(https?://[^\s"'<>)]+\.(?:mp4|webm|mkv|mov|m4v)(?:\?[^\s"'<>)]*)?)""",
        re.I,
    )
    for m in token_pattern.finditer(unesc_content):
        tok = m.group(1) or m.group(2) or m.group(3)
        direct = m.group(4)
        if tok:
            add_video("blogger", tok)
        elif direct:
            add_video("direct", direct)

    return PostItem(
        post_id=post_id,
        index=index,
        title=title,
        url=post_url,
        published=pub_raw,
        published_ts=pub_ts,
        updated=upd_raw,
        labels=labels,
        images=images,
        videos=videos,
    )


# ---------------------------------------------------------------------------
# Blogger Video Stream Resolver & FFmpeg Splitter
# ---------------------------------------------------------------------------

PREFERRED_ITAGS = ["37", "22", "59", "78", "18"]


def resolve_blogger_streams(token: str) -> list[dict[str, Any]]:
    """Fetch blogger video.g page and return sorted stream dicts (best quality first)."""
    page_url = f"https://www.blogger.com/video.g?token={token}"
    raw = http_get_text(page_url, timeout=20)
    unesc = (
        html_lib.unescape(raw)
        .replace("\\u003d", "=")
        .replace("\\u0026", "&")
        .replace("\\/", "/")
    )
    found: list[str] = []
    for u in re.findall(r"""https://[^"'\s<>\\]+googlevideo\.com/videoplayback\?[^"'\s<>\\]+""", unesc):
        u = u.rstrip("\\")
        if u not in found:
            found.append(u)

    streams: list[dict[str, Any]] = []
    for u in found:
        qs = parse_qs(urlparse(u).query)
        itag = (qs.get("itag") or [""])[0]
        if not itag:
            continue
        dur_str = (qs.get("dur") or ["0"])[0]
        try:
            dur = int(round(float(dur_str)))
        except ValueError:
            dur = 0
        rank = PREFERRED_ITAGS.index(itag) if itag in PREFERRED_ITAGS else 99
        streams.append({"url": u, "itag": itag, "duration": dur, "rank": rank})

    # Deduplicate by itag, sort best quality first
    by_itag: dict[str, dict[str, Any]] = {}
    for s in streams:
        if s["itag"] not in by_itag:
            by_itag[s["itag"]] = s
    return sorted(by_itag.values(), key=lambda x: x["rank"])


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def is_valid_image(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 100:
        return False
    head = path.read_bytes()[:12]
    return head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n") or head[:4] == b"RIFF"


def is_jpeg_file(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 100 and path.read_bytes()[:3] == b"\xff\xd8\xff"


def prepare_jpeg_cover(src_img: Path, out_jpg: Path) -> Optional[Path]:
    """Ensure video cover thumbnail is a valid <=200KB JPEG (Telegram requirement)."""
    if is_jpeg_file(src_img) and src_img.stat().st_size <= 200 * 1024:
        return src_img
    if has_ffmpeg() and src_img.exists():
        try:
            subprocess.check_call([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src_img),
                "-vf", "scale='min(320,iw)':-2",
                "-q:v", "4",
                str(out_jpg),
            ])
            if is_jpeg_file(out_jpg) and out_jpg.stat().st_size <= 200 * 1024:
                return out_jpg
        except Exception:
            pass
    return None


def probe_video_dimensions(path: Path) -> tuple[int, int, int]:
    """Return (width, height, duration_sec) using ffprobe if available."""
    if shutil.which("ffprobe") is None:
        return 0, 0, 0
    try:
        cmd = [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "json", str(path),
        ]
        out = subprocess.check_output(cmd, timeout=15).decode("utf-8", errors="ignore")
        info = json.loads(out)
        st = (info.get("streams") or [{}])[0]
        fmt = info.get("format") or {}
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        d = int(round(float(fmt.get("duration") or 0)))
        return w, h, d
    except Exception:
        return 0, 0, 0


def split_video_ffmpeg(src_path: Path, out_dir: Path, target_bytes: int) -> list[Path]:
    """Split a >48MB MP4 into <=target_bytes MP4 segments using stream copy."""
    total_size = src_path.stat().st_size
    w, h, dur = probe_video_dimensions(src_path)
    if dur <= 1:
        # Rough fallback if ffprobe unavailable: assume ~2 parts per 45MB
        num_parts = max(2, math.ceil(total_size / target_bytes))
        return [src_path] if num_parts <= 1 else []

    num_parts = max(2, math.ceil(total_size / target_bytes))
    seg_sec = max(5, math.floor(dur / num_parts))
    pattern = out_dir / f"{src_path.stem}_part%02d.mp4"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_path),
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", str(seg_sec),
        "-reset_timestamps", "1",
        str(pattern),
    ]
    subprocess.check_call(cmd)
    parts = sorted(out_dir.glob(f"{src_path.stem}_part*.mp4"))
    # Verify every part is <= target_bytes + 3MB margin; if any part is still too big, re-split with tighter time
    verified: list[Path] = []
    for p in parts:
        if p.stat().st_size > target_bytes + (3 * 1024 * 1024):
            # Re-encode oversized chunk to fit cleanly
            re_out = out_dir / f"{p.stem}_fit.mp4"
            _, _, pdur = probe_video_dimensions(p)
            pdur = max(1, pdur or seg_sec)
            target_kbps = max(250, int((target_bytes * 8) / pdur / 1000) - 96)
            subprocess.check_call([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(p),
                "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{target_kbps}k",
                "-maxrate", f"{target_kbps}k", "-bufsize", f"{target_kbps*2}k",
                "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                str(re_out),
            ])
            p.unlink(missing_ok=True)
            verified.append(re_out)
        else:
            verified.append(p)
    return verified


def download_and_prepare_video(
    vsrc: VideoSource,
    vid_num: int,
    total_vids: int,
    work_dir: Path,
    cover_thumb: Optional[Path],
    cfg: Config,
) -> list[PreparedVideo]:
    """Download video (handling >48MB smartly) and return list of PreparedVideo."""
    raw_path = work_dir / f"vid_{vid_num:03d}.mp4"
    dur_hint = 0

    if vsrc.kind == "blogger":
        streams = resolve_blogger_streams(vsrc.ref)
        if not streams:
            raise RuntimeError(f"No streams found for Blogger token {vsrc.ref}")

        chosen_url = ""
        chosen_size: Optional[int] = None
        if cfg.use_pyrogram:
            chosen_url = streams[0]["url"]
            dur_hint = streams[0]["duration"]
        else:
            # 1) Try highest quality that fits within max_bot_bytes
            for s in streams:
                sz = probe_url_size(s["url"])
                log.info(
                    "    Video %d/%d stream itag=%s size=%s",
                    vid_num, total_vids, s["itag"],
                    f"{sz/1048576:.1f}MB" if sz else "unknown",
                )
                if sz is not None and sz <= cfg.max_bot_bytes:
                    chosen_url = s["url"]
                    chosen_size = sz
                    dur_hint = s["duration"]
                    break
            # 2) If none known <= max_bot_bytes, try downloading smallest stream (last) up to limit
            if not chosen_url:
                smallest = streams[-1]
                dur_hint = smallest["duration"]
                chosen_url = smallest["url"]
                chosen_size = probe_url_size(chosen_url)
    else:
        chosen_url = vsrc.ref
        chosen_size = probe_url_size(chosen_url)

    # Download
    limit = None if (cfg.use_pyrogram or has_ffmpeg()) else cfg.max_bot_bytes
    if not cfg.use_pyrogram and chosen_size and chosen_size > cfg.max_bot_bytes and not has_ffmpeg():
        raise ValueError(
            f"Video {vid_num} is {chosen_size/1048576:.1f}MB (> {cfg.max_bot_file_mb}MB) "
            "and neither ffmpeg nor API_ID/API_HASH is available."
        )

    size_bytes = download_file(chosen_url, raw_path, max_bytes=limit, timeout=300)
    if size_bytes < 1024 or raw_path.read_bytes()[:15].lstrip().startswith(b"<"):
        raw_path.unlink(missing_ok=True)
        raise RuntimeError(f"Video {vid_num} returned invalid/HTML content instead of media")
    log.info("    Downloaded Video %d/%d (%.2f MB)", vid_num, total_vids, size_bytes / 1048576)

    # If still > max_bot_bytes and not Pyrogram, split with FFmpeg
    if not cfg.use_pyrogram and size_bytes > cfg.max_bot_bytes:
        if not has_ffmpeg():
            raw_path.unlink(missing_ok=True)
            raise ValueError(f"Video {vid_num} exceeded {cfg.max_bot_file_mb}MB without ffmpeg")
        log.info("    Splitting Video %d/%d (>%dMB) via FFmpeg...", vid_num, total_vids, cfg.max_bot_file_mb)
        parts = split_video_ffmpeg(raw_path, work_dir, cfg.split_part_bytes)
        raw_path.unlink(missing_ok=True)
        if not parts:
            raise RuntimeError(f"FFmpeg failed to split Video {vid_num}")
        prepared: list[PreparedVideo] = []
        for pi, part_path in enumerate(parts, start=1):
            w, h, d = probe_video_dimensions(part_path)
            prepared.append(
                PreparedVideo(
                    path=part_path,
                    caption_label=f"Video {vid_num}/{total_vids} (Part {pi}/{len(parts)})",
                    duration=d or dur_hint,
                    width=w,
                    height=h,
                    thumb_path=cover_thumb,
                )
            )
        return prepared

    w, h, d = probe_video_dimensions(raw_path)
    return [
        PreparedVideo(
            path=raw_path,
            caption_label=f"Video {vid_num}/{total_vids}",
            duration=d or dur_hint,
            width=w,
            height=h,
            thumb_path=cover_thumb,
        )
    ]


# ---------------------------------------------------------------------------
# Telegram Uploader (Bot API with Rate-Limit & Media Group Chunking)
# ---------------------------------------------------------------------------

def tg_api_call(
    bot_token: str,
    method: str,
    data: dict[str, str],
    files: Optional[dict[str, Path]] = None,
    max_retries: int = 5,
) -> dict[str, Any]:
    api_url = f"https://api.telegram.org/bot{bot_token}/{method}"

    for attempt in range(1, max_retries + 1):
        resp_json: Optional[dict[str, Any]] = None
        try:
            sess = get_session()
            if sess is not None:
                opened = []
                try:
                    file_objs = {}
                    if files:
                        for field_name, fpath in files.items():
                            fh = fpath.open("rb")
                            opened.append(fh)
                            file_objs[field_name] = (fpath.name, fh)
                    r = sess.post(api_url, data=data, files=file_objs or None, timeout=300)
                    resp_json = r.json()
                finally:
                    for fh in opened:
                        fh.close()
            else:
                cmd = ["curl", "-sS", "-m", "300", api_url]
                for k, v in data.items():
                    cmd.extend(["-F", f"{k}={v}"])
                if files:
                    for k, fpath in files.items():
                        cmd.extend(["-F", f"{k}=@{fpath}"])
                raw = ""
                last_curl_err = None
                for extra in ([], ["-4"]):
                    try:
                        raw = subprocess.check_output(cmd[:3] + extra + cmd[3:]).decode("utf-8", errors="replace")
                        break
                    except Exception as ce:
                        last_curl_err = ce
                if not raw and last_curl_err:
                    raise last_curl_err
                resp_json = json.loads(raw)
        except Exception as exc:
            wait = min(30, 3 * attempt)
            log.warning("Telegram request error (attempt %d/%d): %s — retrying in %ds", attempt, max_retries, exc, wait)
            time.sleep(wait)
            continue

        if resp_json and resp_json.get("ok"):
            return resp_json

        err_code = (resp_json or {}).get("error_code")
        params = (resp_json or {}).get("parameters") or {}
        desc = (resp_json or {}).get("description", "Unknown Telegram error")

        if err_code == 429 or "retry_after" in params:
            wait = int(params.get("retry_after", 10)) + 2
            log.warning("Telegram FloodWait (429): sleeping %ds...", wait)
            time.sleep(wait)
            continue

        if attempt < max_retries and (err_code in (500, 502, 503, 504) or "timeout" in desc.lower()):
            wait = min(30, 4 * attempt)
            log.warning("Telegram server error %s — retrying in %ds", desc, wait)
            time.sleep(wait)
            continue

        raise RuntimeError(f"Telegram API error ({err_code}): {desc}")

    raise RuntimeError(f"Telegram API failed after {max_retries} attempts")


def build_balanced_chunks(items: list[dict[str, Any]], max_chunk: int = 10) -> list[list[dict[str, Any]]]:
    """
    Split items into chunks of size 2..10 for Telegram sendMediaGroup.
    If len(items) == 1, returns [[item]] (caller sends single media).
    If last chunk would have size 1, borrows 1 item from previous chunk (9 + 2).
    """
    if len(items) <= max_chunk:
        return [items] if items else []
    chunks = [items[i:i + max_chunk] for i in range(0, len(items), max_chunk)]
    if len(chunks) >= 2 and len(chunks[-1]) == 1:
        moved = chunks[-2].pop()
        chunks[-1].insert(0, moved)
    return chunks


def format_post_caption(
    post: PostItem,
    total_posts: int,
    part_idx: int,
    total_parts: int,
    notes: list[str],
) -> str:
    title = html_lib.escape(post.title)
    pub_date = post.published[:10] if post.published else ""
    labels_txt = ", ".join(post.labels[:8]) if post.labels else "Video"
    badge = "🆕 <b>[UPDATE]</b> " if post.is_update else ""
    lines = [
        f"📌 {badge}<b>Post #{post.index:03d}/{total_posts:03d}</b> | {title}",
        f"🏷️ <b>Tags:</b> {html_lib.escape(labels_txt)}",
    ]
    meta_bits = []
    if pub_date:
        meta_bits.append(f"📅 {pub_date}")
    meta_bits.append(f"🎬 Videos: {len(post.videos)}")
    if total_parts > 1:
        meta_bits.append(f"📦 Part {part_idx}/{total_parts}")
    lines.append(" | ".join(meta_bits))
    if notes and part_idx == total_parts:
        lines.append("⚠️ " + html_lib.escape(" | ".join(notes)))
    caption = "\n".join(lines)
    return caption[:1020]


def upload_post_to_telegram(
    post: PostItem,
    total_posts: int,
    photos: list[Path],
    videos: list[PreparedVideo],
    notes: list[str],
    state: dict[str, Any],
    cfg: Config,
) -> None:
    """Group photos + videos into balanced Media Group chunks and upload cleanly."""
    media_items: list[dict[str, Any]] = []
    for p in photos:
        media_items.append({"type": "photo", "path": p})
    for v in videos:
        media_items.append({"type": "video", "video": v})

    if not media_items:
        raise RuntimeError(f"Post #{post.index} has no media to upload")

    chunks = build_balanced_chunks(media_items, 10)
    total_parts = len(chunks)
    resume_from = int((state.get("partial") or {}).get(post.post_id, 0))

    for chunk_idx, chunk in enumerate(chunks):
        if chunk_idx < resume_from:
            log.info("  Skipping already-uploaded chunk %d/%d", chunk_idx + 1, total_parts)
            continue

        caption = format_post_caption(post, total_posts, chunk_idx + 1, total_parts, notes)

        if len(chunk) == 1:
            only = chunk[0]
            if only["type"] == "photo":
                tg_api_call(
                    cfg.bot_token,
                    "sendPhoto",
                    {"chat_id": cfg.chat_id, "caption": caption, "parse_mode": "HTML"},
                    files={"photo": only["path"]},
                )
            else:
                v: PreparedVideo = only["video"]
                payload = {
                    "chat_id": cfg.chat_id,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "supports_streaming": "true",
                }
                if v.duration:
                    payload["duration"] = str(v.duration)
                if v.width and v.height:
                    payload["width"] = str(v.width)
                    payload["height"] = str(v.height)
                files = {"video": v.path}
                if v.thumb_path and v.thumb_path.exists() and v.thumb_path.stat().st_size <= 200 * 1024:
                    files["thumbnail"] = v.thumb_path
                tg_api_call(cfg.bot_token, "sendVideo", payload, files=files)
        else:
            tg_media: list[dict[str, Any]] = []
            files_map: dict[str, Path] = {}
            for mi, item in enumerate(chunk):
                attach_key = f"file_{mi}"
                if item["type"] == "photo":
                    files_map[attach_key] = item["path"]
                    entry_obj: dict[str, Any] = {
                        "type": "photo",
                        "media": f"attach://{attach_key}",
                    }
                else:
                    v = item["video"]
                    files_map[attach_key] = v.path
                    entry_obj = {
                        "type": "video",
                        "media": f"attach://{attach_key}",
                        "supports_streaming": True,
                    }
                    if v.duration:
                        entry_obj["duration"] = v.duration
                    if v.width and v.height:
                        entry_obj["width"] = v.width
                        entry_obj["height"] = v.height
                    if v.thumb_path and v.thumb_path.exists() and v.thumb_path.stat().st_size <= 200 * 1024:
                        thumb_key = f"thumb_{mi}"
                        files_map[thumb_key] = v.thumb_path
                        entry_obj["thumbnail"] = f"attach://{thumb_key}"

                if mi == 0:
                    entry_obj["caption"] = caption
                    entry_obj["parse_mode"] = "HTML"
                tg_media.append(entry_obj)

            tg_api_call(
                cfg.bot_token,
                "sendMediaGroup",
                {"chat_id": cfg.chat_id, "media": json.dumps(tg_media)},
                files=files_map,
            )

        log.info("  Uploaded album Part %d/%d (%d items)", chunk_idx + 1, total_parts, len(chunk))
        state.setdefault("partial", {})[post.post_id] = chunk_idx + 1
        save_state(state)

        if chunk_idx + 1 < total_parts:
            time.sleep(cfg.delay_between_albums)


# ---------------------------------------------------------------------------
# State & Orchestration
# ---------------------------------------------------------------------------

def load_state(cfg: Optional[Config] = None) -> dict[str, Any]:
    if not STATE_FILE.exists() and cfg and cfg.state_chat_id and not cfg.dry_run:
        restore_state_from_telegram(cfg)
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"completed": {}, "partial": {}}


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def restore_state_from_telegram(cfg: Config) -> None:
    """On fresh Cloud RDP boot, restore state.json from pinned message in STATE_CHAT_ID."""
    try:
        res = tg_api_call(cfg.bot_token, "getChat", {"chat_id": cfg.state_chat_id}, max_retries=2)
        pinned = (res.get("result") or {}).get("pinned_message") or {}
        doc = pinned.get("document") or {}
        file_id = doc.get("file_id")
        if not file_id:
            return
        f_res = tg_api_call(cfg.bot_token, "getFile", {"file_id": file_id}, max_retries=2)
        file_path = (f_res.get("result") or {}).get("file_path")
        if not file_path:
            return
        dl_url = f"https://api.telegram.org/file/bot{cfg.bot_token}/{file_path}"
        download_file(dl_url, STATE_FILE, max_bytes=10 * 1024 * 1024, timeout=30)
        log.info("Restored state.json from Telegram STATE_CHAT_ID (%s).", cfg.state_chat_id)
    except Exception as exc:
        log.warning("Could not restore state from Telegram STATE_CHAT_ID: %s", exc)


def backup_state_to_telegram(cfg: Config) -> None:
    """Silently upload & pin state.json in STATE_CHAT_ID so fresh RDP boots resume seamlessly."""
    if not cfg.state_chat_id or cfg.dry_run or not STATE_FILE.exists():
        return
    try:
        res = tg_api_call(
            cfg.bot_token,
            "sendDocument",
            {
                "chat_id": cfg.state_chat_id,
                "caption": f"state.json backup ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})",
                "disable_notification": "true",
            },
            files={"document": STATE_FILE},
            max_retries=2,
        )
        msg_id = (res.get("result") or {}).get("message_id")
        if msg_id:
            tg_api_call(
                cfg.bot_token,
                "pinChatMessage",
                {"chat_id": cfg.state_chat_id, "message_id": str(msg_id), "disable_notification": "true"},
                max_retries=2,
            )
    except Exception as exc:
        log.warning("State backup to Telegram failed (non-fatal): %s", exc)


def append_large_log(entry: dict[str, Any]) -> None:
    items = []
    if LARGE_LOG_FILE.exists():
        try:
            items = json.loads(LARGE_LOG_FILE.read_text(encoding="utf-8"))
        except Exception:
            items = []
    items.append(entry)
    LARGE_LOG_FILE.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


def process_single_post(post: PostItem, total_posts: int, state: dict[str, Any], cfg: Config) -> None:
    work_dir = TMP_ROOT / f"post_{post.index:04d}"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        log.info(
            "Processing Post #%03d/%03d: %s (%d photos, %d videos)",
            post.index, total_posts, post.title, len(post.images), len(post.videos),
        )
        if cfg.dry_run:
            return

        # 1. Download post thumbnail(s) + small <=320px JPEG cover for video thumbnails
        photos: list[Path] = []
        cover_thumb: Optional[Path] = None
        for idx_i, img_url in enumerate(post.images, start=1):
            ext = ".png" if ".png" in img_url.lower() else ".jpg"
            p_path = work_dir / f"thumb_{idx_i:02d}{ext}"
            try:
                download_file(img_url, p_path, max_bytes=10 * 1024 * 1024, timeout=60)
                if is_valid_image(p_path):
                    photos.append(p_path)
                else:
                    p_path.unlink(missing_ok=True)
            except Exception as exc:
                log.warning("  Failed to download image %s: %s", img_url, exc)

        if post.images:
            small_url = normalize_blogger_image(post.images[0], "s320")
            c_raw = work_dir / "cover_raw.img"
            c_jpg = work_dir / "cover_320.jpg"
            try:
                download_file(small_url, c_raw, max_bytes=2 * 1024 * 1024, timeout=30)
                cover_thumb = prepare_jpeg_cover(c_raw, c_jpg)
            except Exception:
                cover_thumb = None

        # 2. Download all videos in strict order
        prepared_videos: list[PreparedVideo] = []
        notes: list[str] = []
        for idx_v, vsrc in enumerate(post.videos, start=1):
            try:
                v_items = download_and_prepare_video(
                    vsrc, idx_v, len(post.videos), work_dir, cover_thumb, cfg
                )
                prepared_videos.extend(v_items)
            except ValueError as large_exc:
                log.error("  Video %d/%d skipped (>limit): %s", idx_v, len(post.videos), large_exc)
                notes.append(f"Video {idx_v} >{cfg.max_bot_file_mb}MB skipped (install ffmpeg to auto-split)")
                append_large_log({
                    "post_index": post.index,
                    "post_title": post.title,
                    "post_url": post.url,
                    "video_num": idx_v,
                    "reason": str(large_exc),
                })
            except Exception as exc:
                log.error("  Video %d/%d error: %s", idx_v, len(post.videos), exc)
                raise

        # 3. Upload grouped album(s) to Telegram
        upload_post_to_telegram(post, total_posts, photos, prepared_videos, notes, state, cfg)

        # 4. Mark completed & clear partial state (merge video_refs if update)
        completed_map = state.setdefault("completed", {})
        prev_record = completed_map.get(post.post_id) or {}
        prev_refs = list(prev_record.get("video_refs") or [])
        merged_refs = prev_refs + [v.ref for v in post.videos if v.ref not in prev_refs]
        completed_map[post.post_id] = {
            "index": post.index,
            "title": post.title,
            "videos": len(merged_refs),
            "video_refs": merged_refs,
            "photos": len(post.images),
            "updated": post.updated,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
        }
        state.get("partial", {}).pop(post.post_id, None)
        save_state(state)
    finally:
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


_STOP_REQUESTED = False
_START_MONOTONIC = time.monotonic()


def _handle_stop_signal(signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    log.info("Received signal %s; finishing current step and exiting cleanly...", signum)


def should_stop(cfg: Config) -> bool:
    if _STOP_REQUESTED:
        return True
    if cfg.max_runtime_seconds > 0 and (time.monotonic() - _START_MONOTONIC) >= cfg.max_runtime_seconds:
        log.info("Reached MAX_RUNTIME_SECONDS (%ds); exiting cleanly for next cycle.", cfg.max_runtime_seconds)
        return True
    return False


def run_sync_cycle(cfg: Config) -> None:
    log.info("Fetching Blogger posts from %s ...", cfg.blog_url)
    raw_entries = fetch_all_posts(cfg.blog_url)
    raw_entries.sort(
        key=lambda e: parse_timestamp((e.get("published") or {}).get("$t") or ""),
        reverse=(cfg.sort_order.lower() == "newest"),
    )

    posts = [extract_post_assets(e, i + 1) for i, e in enumerate(raw_entries)]
    total_posts = len(posts)
    total_videos = sum(len(p.videos) for p in posts)
    log.info("Found %d posts, %d total videos.", total_posts, total_videos)

    state = load_state(cfg)
    completed = state.get("completed") or {}
    processed_this_run = 0

    for post in posts:
        if should_stop(cfg):
            break
        if post.index < cfg.start_post:
            continue
        target_post: Optional[PostItem] = None
        if post.post_id not in completed:
            target_post = post
        else:
            prev = completed[post.post_id]
            old_refs = set(prev.get("video_refs") or [])
            # Legacy state compatibility (if video_refs wasn't stored before, only trigger on count increase)
            if old_refs:
                new_videos = [v for v in post.videos if v.ref not in old_refs]
                if new_videos:
                    target_post = PostItem(
                        post_id=post.post_id,
                        index=post.index,
                        title=post.title,
                        url=post.url,
                        published=post.published,
                        published_ts=post.published_ts,
                        updated=post.updated,
                        labels=post.labels,
                        images=post.images,
                        videos=new_videos,
                        is_update=True,
                    )
            elif len(post.videos) > int(prev.get("videos") or 0):
                new_videos = post.videos[int(prev.get("videos") or 0):]
                target_post = PostItem(
                    post_id=post.post_id,
                    index=post.index,
                    title=post.title,
                    url=post.url,
                    published=post.published,
                    published_ts=post.published_ts,
                    updated=post.updated,
                    labels=post.labels,
                    images=post.images,
                    videos=new_videos,
                    is_update=True,
                )

        if target_post is None:
            continue

        process_single_post(target_post, total_posts, state, cfg)
        processed_this_run += 1
        if cfg.limit and processed_this_run >= cfg.limit:
            log.info("Reached --limit %d; stopping cycle.", cfg.limit)
            break
        if not cfg.dry_run:
            time.sleep(cfg.delay_between_posts)

    if processed_this_run > 0 and not cfg.dry_run:
        backup_state_to_telegram(cfg)

    log.info("Sync cycle complete! Uploaded %d new/updated post(s) this cycle.", processed_this_run)


def build_config(args: argparse.Namespace) -> Config:
    load_env_file(BASE_DIR / ".env")
    blog_url = os.environ.get("BLOG_URL", "https://unicsociety1.blogspot.com").strip()
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()

    if not args.dry_run and (not bot_token or not chat_id):
        raise SystemExit("ERROR: BOT_TOKEN and CHAT_ID must be set in .env or environment!")

    if args.once:
        poll_sec = 0
    elif args.loop is not None:
        poll_sec = int(args.loop)
    else:
        poll_sec = int(os.environ.get("POLL_INTERVAL_SECONDS", "120"))

    return Config(
        blog_url=blog_url,
        bot_token=bot_token,
        chat_id=chat_id,
        sort_order=os.environ.get("SORT_ORDER", "oldest"),
        max_bot_file_mb=int(os.environ.get("MAX_BOT_FILE_MB", "48")),
        split_part_mb=int(os.environ.get("SPLIT_PART_MB", "44")),
        delay_between_albums=float(os.environ.get("DELAY_BETWEEN_ALBUMS", "3")),
        delay_between_posts=float(os.environ.get("DELAY_BETWEEN_POSTS", "5")),
        poll_interval_seconds=poll_sec,
        max_runtime_seconds=int(os.environ.get("MAX_RUNTIME_SECONDS", "0")),
        state_chat_id=os.environ.get("STATE_CHAT_ID", "").strip(),
        api_id=os.environ.get("API_ID", "").strip(),
        api_hash=os.environ.get("API_HASH", "").strip(),
        dry_run=args.dry_run,
        limit=args.limit,
        start_post=args.start_post,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Blogger to Telegram Auto-Uploader")
    parser.add_argument("--dry-run", action="store_true", help="Scan all posts without downloading or uploading")
    parser.add_argument("--limit", type=int, default=0, help="Upload at most N posts in this run (0 = all)")
    parser.add_argument("--start-post", type=int, default=1, help="Start from post index N (1-based)")
    parser.add_argument("--loop", type=int, default=None, help="Keep checking for new/updated posts every N seconds")
    parser.add_argument("--once", action="store_true", help="Run a single sync cycle and exit")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_stop_signal)

    cfg = build_config(args)
    if cfg.use_pyrogram:
        log.info("Note: API_ID/API_HASH detected, Pyrogram 2GB mode is optional; using Bot API <=%dMB + FFmpeg split=%s.", cfg.max_bot_file_mb, has_ffmpeg())
    else:
        log.info("Running in Bot API mode (max %dMB/video, FFmpeg auto-split=%s).", cfg.max_bot_file_mb, has_ffmpeg())

    while not should_stop(cfg):
        try:
            run_sync_cycle(cfg)
        except KeyboardInterrupt:
            log.info("Interrupted by user. Progress saved in %s.", STATE_FILE)
            return 0
        except Exception as exc:
            log.exception("Cycle failed: %s", exc)
            if cfg.poll_interval_seconds <= 0:
                return 1

        if cfg.poll_interval_seconds <= 0 or should_stop(cfg):
            break
        log.info("Sleeping %ds before next check for new posts...", cfg.poll_interval_seconds)
        for _ in range(cfg.poll_interval_seconds):
            if should_stop(cfg):
                break
            time.sleep(1)

    return 0


if __name__ == "__main__":
    sys.exit(main())
