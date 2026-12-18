#!/usr/bin/env python3
"""Turn a narrated screen recording into review evidence: screenshots, a transcript and a timeline.

The source is a Zoom Clips share link, a Loom share link, a video file, or a folder
(the newest video in it is used).

Output is a new folder holding manifest.json, timeline.md, timeline.json, frames/,
transcript.vtt (when a transcript was found) and audio.m4a (when the clip has sound).

Transcript sources, tried in this order:
  1. --vtt FILE                      a WebVTT file you supply
  2. a .vtt file beside a local video, with the same name
  3. Loom's own transcript           downloaded with the video
  4. Zoom's own transcript           through the Clip viewer (needs Playwright + Chromium)
  5. local speech recognition        faster-whisper on this machine (audio never leaves it)

Source: https://github.com/jedbickford/clip-review
"""

import argparse
import base64
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


CLIP_PATH = re.compile(r"/clips/share/([A-Za-z0-9_.-]+)/?")
CUE = re.compile(
    r"^(?P<start>(?:\d{2,}:)?\d{2}:\d{2}\.\d{3})[ \t]+-->[ \t]+"
    r"(?P<end>(?:\d{2,}:)?\d{2}:\d{2}\.\d{3})(?:[ \t].*)?$",
    re.MULTILINE,
)
CONFIG = (
    "ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET",
    "ZOOM_ACCESS_TOKEN", "ZOOM_BROWSER_PROFILE",
    "CLIP_REVIEW_DIR", "CLIP_REVIEW_WHISPER_MODEL", "CLIP_REVIEW_KEEP_DAYS",
)
DEFAULT_ENV_FILE = "~/.config/clip-review/.env"
DEFAULT_ROOT = "~/clip-reviews"

# Frame sampling. One frame per second is taken, then seconds where the screen did not
# visibly change are dropped: a narrated clip is mostly a still screen.
GRID_W, GRID_H = 160, 90          # size of the grayscale thumbnail used to compare seconds
CELL_DELTA = 12                   # a cell "changed" if its brightness moved by more than this (0-255)
CHANGED_FRACTION = 0.0005         # a second is kept if at least this share of cells changed
                                  # (7 of 14,400 cells: about a typed word on a 1080p screen).
                                  # Not yet tuned on a real Clip; --all-frames turns this off.
MAX_STILL_SECONDS = 5             # keep a frame at least this often, even on a still screen
DEFAULT_MAX_WIDTH = 1600
DEFAULT_MAX_MINUTES = 30
DEFAULT_KEEP_DAYS = 7             # screenshots and audio are deleted from reviews older than this


# ---------------------------------------------------------------- input checks

def get_clip_id(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    match = CLIP_PATH.fullmatch(parts.path)
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.port not in (None, 443)
            or (host != "zoom.us" and not host.endswith(".zoom.us"))
            or not match):
        raise ValueError("Use an HTTPS Zoom Clips link with /clips/share/ in the path.")
    return match[1]


LOOM_PATH = re.compile(r"/(?:share|embed)/([0-9a-f]{32})/?")
VIDEO_TYPES = (".mp4", ".mov", ".m4v", ".mkv", ".webm")


def get_loom_id(url):
    parts = urlsplit(url)
    match = LOOM_PATH.fullmatch(parts.path)
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.port not in (None, 443)
            or (parts.hostname or "") not in ("loom.com", "www.loom.com")
            or not match):
        raise ValueError("Use an HTTPS Loom link with /share/ in the path.")
    return match[1]


def classify_source(value):
    """Return (kind, detail): ("zoom", share id), ("loom", video id) or ("file", Path)."""
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        host = urlsplit(value).hostname or ""
        if host == "loom.com" or host.endswith(".loom.com"):
            return "loom", get_loom_id(value)
        if host == "zoom.us" or host.endswith(".zoom.us"):
            return "zoom", get_clip_id(value)
        raise ValueError("Use a Zoom Clips or Loom share link, or the path of a video or folder.")
    path = Path(value).expanduser()
    if path.is_dir():
        videos = [item for item in path.iterdir()
                  if item.is_file() and item.suffix.lower() in VIDEO_TYPES
                  and not item.name.startswith(".")]
        if not videos:
            raise ValueError(f"No video ({', '.join(VIDEO_TYPES)}) in that folder.")
        return "file", max(videos, key=lambda item: item.stat().st_mtime).resolve()
    if path.is_file():
        return "file", path.resolve()
    raise ValueError("Use a Zoom Clips or Loom share link, or the path of a video or folder.")


def clip_ref(share_id):
    """A short name for the clip that is not the share token (the token grants access)."""
    return hashlib.sha256(share_id.encode()).hexdigest()[:8]


def read_settings():
    path = Path(os.environ.get("CLIP_REVIEW_ENV_FILE", DEFAULT_ENV_FILE)).expanduser()
    settings = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.strip().removeprefix("export ").partition("=")
            key = key.strip()
            if separator and key in CONFIG:
                parts = shlex.split(value, comments=True)
                settings[key] = parts[0] if len(parts) == 1 else ""
    return {key: os.environ.get(key, settings.get(key, "")) for key in CONFIG}


def need_tool(name):
    if not shutil.which(name):
        raise RuntimeError(f"{name} is not installed or not on PATH.")


def redact(text, *secrets):
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


# ---------------------------------------------------------------- download

class DownloadRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("Zoom returned a download redirect without HTTPS.")
        # The bearer token is an unredirected header, so it goes to the Zoom API only.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def api_token(settings):
    if settings["ZOOM_ACCESS_TOKEN"]:
        return settings["ZOOM_ACCESS_TOKEN"]
    account, client, secret = (settings[key] for key in CONFIG[:3])
    if not all((account, client, secret)):
        if any((account, client, secret)):
            raise ValueError("Set all three Zoom Server-to-Server OAuth values.")
        return None
    encoded = base64.b64encode(f"{client}:{secret}".encode()).decode()
    data = urlencode({"grant_type": "account_credentials", "account_id": account}).encode()
    request = Request(
        "https://zoom.us/oauth/token", data=data,
        headers={"Authorization": f"Basic {encoded}",
                 "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urlopen(request, timeout=40) as response:
        return json.load(response)["access_token"]


def yt_dlp_command():
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        if shutil.which("yt-dlp"):
            return ["yt-dlp"]
    raise RuntimeError("yt-dlp is not installed.")


def download_video(url, kind, share_id, clip_id, settings, destination):
    error = None
    try:
        token = api_token(settings) if kind == "zoom" else None
        if token:
            request = Request(f"https://api.zoom.us/v2/clips/{clip_id}/download")
            request.add_unredirected_header("Authorization", f"Bearer {token}")
            with build_opener(DownloadRedirect).open(request, timeout=90) as response:
                with destination.open("wb") as file:
                    while chunk := response.read(1024 * 1024):
                        file.write(chunk)
            if destination.stat().st_size:
                return "zoom_clips_api"
            error = "Zoom API returned an empty file"
    except HTTPError as exc:
        error = f"Zoom API returned HTTP {exc.code}"
    except (ValueError, KeyError, URLError, TimeoutError):
        error = "Zoom OAuth or API download failed"
    destination.unlink(missing_ok=True)

    detail = ""
    try:
        result = subprocess.run(
            [*yt_dlp_command(), "--ignore-config", "--compat-options", "no-certifi",
             "--no-playlist", "--no-progress",
             *(["--write-subs", "--sub-langs", "all", "--sub-format", "vtt"]
               if kind == "loom" else []),
             "--print-to-file", "%(title)s", str(destination.with_suffix(".title")),
             "-o", str(destination), "--", url],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=900,
        )
        if result.returncode == 0 and destination.is_file() and destination.stat().st_size:
            return "public_zoom_clip" if kind == "zoom" else "public_loom_video"
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        # The share link is a credential: keep it out of the message.
        detail = redact(lines[-1], url, share_id)[:300] if lines else ""
    except RuntimeError as exc:
        detail = str(exc)
    except subprocess.TimeoutExpired:
        detail = "yt-dlp timed out after 15 minutes."
    message = ("Download failed. Check that the recording is shared with "
               "\"anyone with the link\" and that yt-dlp is current.")
    if detail:
        message += f" Last line from yt-dlp: {detail}"
    raise RuntimeError(f"{error}. {message}" if error else message)


# ---------------------------------------------------------------- transcript

def read_vtt(path):
    contents = Path(path).read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    if not re.match(r"^WEBVTT(?:[ \t][^\n]*)?(?:\n|$)", contents):
        raise ValueError("The transcript is not a valid WebVTT file.")
    cues = []
    for block in re.split(r"\n[ \t]*\n", contents):
        match = CUE.search(block)
        if match:
            text = re.sub(r"<[^>]+>", "", block[match.end():]).strip()
            if text:
                cues.append({"start": match["start"], "end": match["end"], "text": text})
    if not cues:
        raise ValueError("The WebVTT file has no timestamped cues.")
    return cues


def vtt_time(seconds):
    millis = max(0, round(seconds * 1000))
    hours, millis = divmod(millis, 3600000)
    minutes, millis = divmod(millis, 60000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def write_vtt(path, cues):
    lines = ["WEBVTT", ""]
    for cue in cues:
        lines.extend([f"{cue['start']} --> {cue['end']}", cue["text"], ""])
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def export_vtt(url, profile, headed, target):
    """Download Zoom's own transcript through the Clip viewer, so its permissions apply.

    NOT YET VERIFIED against a real Clip: the button names are best guesses.
    """
    from playwright.sync_api import Error, sync_playwright

    try:
        with sync_playwright() as playwright:
            export_in_browser(playwright, url, profile, headed, target)
    except Error:
        raise RuntimeError("Zoom playback controls or Chromium were unavailable.") from None


def export_in_browser(playwright, url, profile, headed, target):
    from playwright.sync_api import Error

    launch_options = {"headless": not headed}
    if not Path(playwright.chromium.executable_path).is_file() and shutil.which("chromium"):
        launch_options["executable_path"] = shutil.which("chromium")
    if profile:
        context = playwright.chromium.launch_persistent_context(
            str(Path(profile).expanduser()), accept_downloads=True, **launch_options,
        )
    else:
        browser = playwright.chromium.launch(**launch_options)
        context = browser.new_context(accept_downloads=True)
    try:
        page = context.new_page()
        downloads = []
        page.on("download", lambda download: downloads.append(download))
        page.goto(url, wait_until="domcontentloaded", timeout=45000)

        export_label = re.compile(r"download.*transcript|export.*transcript", re.I)
        export = page.get_by_role("button", name=export_label).or_(
            page.get_by_role("menuitem", name=export_label)
        ).or_(page.get_by_text(re.compile(r"^(Download|Export) transcript$", re.I)))
        transcript = page.get_by_role(
            "button", name=re.compile(r"^(Show )?(Audio )?Transcript$", re.I)
        ).or_(page.get_by_role("tab", name=re.compile(r"^Transcript$", re.I))
              ).or_(page.get_by_text("Transcript", exact=True))
        try:
            export.filter(visible=True).first.wait_for(timeout=4000)
        except Error:
            transcript.filter(visible=True).first.click(timeout=120000 if headed else 15000)
        export.filter(visible=True).first.click(timeout=10000)

        # Some viewer versions offer a format menu. Others download directly.
        choice = page.get_by_text(
            re.compile(r"^\s*(?:WebVTT(?:\s*\(\.?(?:VTT)\))?|\.?(?:VTT)(?:\s+file)?|"
                       r"Download(?: as)? \.?VTT)\s*$", re.I)
        )
        try:
            choice.filter(visible=True).first.click(timeout=2500)
        except Error:
            pass
        for _ in range(40):
            if downloads:
                break
            page.wait_for_timeout(250)
        if not downloads:
            raise RuntimeError("Zoom did not offer a transcript download.")
        downloads[-1].save_as(target)
        read_vtt(target)
    finally:
        context.close()


def transcribe_locally(media, model_name):
    """Speech recognition on this machine with faster-whisper. Returns cues.

    ffmpeg decodes the audio, so this does not depend on the PyAV version installed."""
    import numpy
    from faster_whisper import WhisperModel

    need_tool("ffmpeg")
    raw = run_ffmpeg(["-i", str(media), "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                      "-f", "f32le", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    audio = numpy.frombuffer(raw, dtype=numpy.float32)
    if not audio.size:
        raise ValueError("The video has no audio.")
    options = {"device": "cpu", "compute_type": "int8"}
    try:        # a model already on this machine: no network
        model = WhisperModel(model_name or "base", local_files_only=True, **options)
    except Exception:
        if os.environ.get("CLIP_REVIEW_OFFLINE") or os.environ.get("HF_HUB_OFFLINE"):
            raise RuntimeError("the speech model is not cached and downloads are off") from None
        model = WhisperModel(model_name or "base", **options)
    segments, _info = model.transcribe(audio, vad_filter=True)
    cues = [{"start": vtt_time(segment.start), "end": vtt_time(segment.end),
             "text": segment.text.strip()} for segment in segments if segment.text.strip()]
    if not cues:
        raise ValueError("Speech recognition found no speech.")
    return cues


def downloaded_subtitles(media):
    """Subtitle files yt-dlp saved beside the video (clip.<language>.vtt), English first."""
    found = sorted(media.parent.glob(media.stem + ".*.vtt"))
    return sorted(found, key=lambda item: not item.name.split(".")[-2].lower().startswith("en"))


def find_transcript(args, settings, kind, url, media, target):
    """Return (cues, source, issues). `issues` says why each earlier source failed."""
    issues = []
    if args.vtt:
        cues = read_vtt(args.vtt)
        write_vtt(target, cues)
        return cues, "supplied_webvtt", issues
    if kind == "file":
        beside = media.with_suffix(".vtt")
        if beside.is_file():
            try:
                cues = read_vtt(beside)
                write_vtt(target, cues)
                return cues, "webvtt_beside_video", issues
            except ValueError:
                issues.append(f"{beside.name}: not a usable WebVTT file.")
    if kind == "loom":
        for subtitle in downloaded_subtitles(media):
            try:
                cues = read_vtt(subtitle)
                write_vtt(target, cues)
                return cues, "loom_transcript", issues
            except ValueError:
                continue
        issues.append("Loom transcript: none was offered for this video.")
    if kind == "zoom" and not args.no_zoom_transcript:
        try:
            export_vtt(url, settings["ZOOM_BROWSER_PROFILE"], args.headed, target)
            return read_vtt(target), "zoom_playback_export", issues
        except ImportError:
            issues.append("Zoom transcript: Playwright is not installed.")
        except (RuntimeError, ValueError, OSError) as exc:
            issues.append(f"Zoom transcript: export failed ({type(exc).__name__}).")
        target.unlink(missing_ok=True)
    if not args.no_speech_recognition:
        try:
            cues = transcribe_locally(media, settings["CLIP_REVIEW_WHISPER_MODEL"])
            write_vtt(target, cues)
            return cues, "local_speech_recognition", issues
        except ImportError:
            issues.append("Speech recognition: faster-whisper is not installed.")
        except Exception as exc:  # model download, decoding, no audio stream
            issues.append(f"Speech recognition failed ({type(exc).__name__}: {str(exc)[:160]}).")
        target.unlink(missing_ok=True)
    return [], None, issues


# ---------------------------------------------------------------- frames

def format_time(seconds):
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def as_seconds(value):
    total = 0.0
    for part in value.split(":"):
        total = total * 60 + float(part)
    return total


def changed_fraction(previous, current):
    if previous is None or current is None or len(previous) != len(current):
        return 1.0
    moved = sum(1 for a, b in zip(previous, current) if abs(a - b) > CELL_DELTA)
    return moved / len(current)


def changed_area(previous, current):
    """Where the screen changed, as percentages of its width and height, or None."""
    if previous is None or current is None or len(previous) != len(current):
        return None
    columns, rows = [], []
    for index, (a, b) in enumerate(zip(previous, current)):
        if abs(a - b) > CELL_DELTA:
            columns.append(index % GRID_W)
            rows.append(index // GRID_W)
    if not columns or len(current) != GRID_W * GRID_H:
        return None
    return {"left": round(100 * min(columns) / GRID_W), "right": round(100 * (max(columns) + 1) / GRID_W),
            "top": round(100 * min(rows) / GRID_H), "bottom": round(100 * (max(rows) + 1) / GRID_H)}


def pick_seconds(thumbnails, keep_all=False):
    """Choose which seconds to keep. Each thumbnail is compared with the last KEPT one,
    so slow changes (a long scroll, a fade) still add up to a new frame."""
    kept, last, last_index = [], None, None
    for index, thumbnail in enumerate(thumbnails):
        score = changed_fraction(last, thumbnail)
        if (keep_all or score >= CHANGED_FRACTION
                or index - last_index >= MAX_STILL_SECONDS):
            kept.append({"seconds": index, "change": round(score, 4),
                         "changed_area": changed_area(last, thumbnail)})
            last, last_index = thumbnail, index
    return kept


def run_ffmpeg(arguments, **kwargs):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *arguments],
        check=True, timeout=1800, **kwargs,
    )


def extract_frames(video, folder, max_width, max_seconds, keep_all):
    need_tool("ffmpeg")
    frame_dir = folder / "frames"
    frame_dir.mkdir()
    sample = "setpts=PTS-STARTPTS,fps=1:start_time=0:round=up:eof_action=pass"
    limit = ["-t", str(max_seconds)]
    run_ffmpeg(["-i", str(video), *limit, "-map", "0:v:0",
                "-vf", f"{sample},scale='min({max_width},iw)':-2",
                "-q:v", "3", "-start_number", "0", str(frame_dir / "%08d.jpg")])
    raw = run_ffmpeg(["-i", str(video), *limit, "-map", "0:v:0",
                      "-vf", f"{sample},scale={GRID_W}:{GRID_H},format=gray",
                      "-f", "rawvideo", "-"], stdout=subprocess.PIPE).stdout
    size = GRID_W * GRID_H
    thumbnails = [raw[offset:offset + size] for offset in range(0, len(raw) - size + 1, size)]
    files = sorted(frame_dir.glob("*.jpg"))
    if not files:
        raise RuntimeError("FFmpeg did not extract any frames.")
    total = len(files)
    while len(thumbnails) < total:            # the two passes should agree; never drop on doubt
        thumbnails.append(None)
    keep = {entry["seconds"]: entry for entry in pick_seconds(thumbnails[:total], keep_all)}
    frames = []
    for file in files:
        seconds = int(file.stem)
        if seconds not in keep:
            file.unlink()
            continue
        timestamp = format_time(seconds)
        renamed = frame_dir / f"{timestamp.replace(':', '-')}.jpg"
        file.rename(renamed)
        frames.append({"seconds": seconds, "timestamp": timestamp,
                       "file": renamed.relative_to(folder).as_posix(),
                       "change": keep[seconds]["change"],
                       "changed_area": keep[seconds]["changed_area"]})
    return frames, total


def extract_audio(video, folder):
    target = folder / "audio.m4a"
    try:
        run_ffmpeg(["-i", str(video), "-vn", "-map", "0:a:0", "-ac", "1",
                    "-c:a", "aac", "-b:a", "48k", str(target)], stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        target.unlink(missing_ok=True)
    return target.name if target.is_file() and target.stat().st_size else None


# ---------------------------------------------------------------- timeline

def frames_for(frames, start, end):
    """The frames that show the screen during [start, end]: the frame already on screen
    when the range starts, then every kept frame up to one second after it ends."""
    first, last = max(0, math.floor(start)), math.ceil(end) + 1
    on_screen = [frame for frame in frames if frame["seconds"] <= first]
    inside = [frame for frame in frames if first < frame["seconds"] <= last]
    return on_screen[-1:] + inside


def write_timeline(folder, cues, frames, total_seconds):
    lines = [
        "# Clip timeline", "",
        "Times are elapsed from the start of the video. One frame per second was sampled; "
        f"{len(frames)} of {total_seconds} seconds are kept, the ones where the screen changed. "
        "A second with no frame looked the same as the frame before it.", "",
    ]

    def links(selection):
        return " · ".join(f"[{frame['timestamp']}]({frame['file']})" for frame in selection)

    if cues:
        for cue in cues:
            selection = frames_for(frames, as_seconds(cue["start"]), as_seconds(cue["end"]))
            cue["frames"] = [frame["file"] for frame in selection]
            lines.extend([f"## {cue['start']}–{cue['end']}", "",
                          *[f"> {line}" for line in cue["text"].splitlines()], "",
                          links(selection), ""])
    else:
        lines.extend(["No transcript was available. See manifest.json for the reasons.", "",
                      "## All frames", "", links(frames), ""])
    lines.extend(["## Where the screen changed", "",
                  "For each frame, the part of the screen that differs from the frame before it "
                  "(percent from the left and top edges). A small area is often where the user clicked, "
                  "typed or selected; a large one is a page change or a scroll.", ""])
    for frame in frames:
        area = frame.get("changed_area")
        where = (f"left {area['left']}–{area['right']}%, top {area['top']}–{area['bottom']}%"
                 if area else "whole screen or first frame")
        lines.append(f"- [{frame['timestamp']}]({frame['file']}): {where}")
    lines.append("")
    (folder / "timeline.md").write_text("\n".join(lines), encoding="utf-8")
    write_json(folder / "timeline.json", {"cues": cues, "frames": frames})


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- storage

def slug(title):
    words = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return words[:40].strip("-")


def prune(root, keep_days, now=None):
    """Delete screenshots and audio from review folders older than keep_days.
    The written review, the timeline and the transcript stay. Returns the folders pruned."""
    now = now or time.time()
    pruned = []
    for manifest in sorted(Path(root).glob("clip-*/manifest.json")):
        folder = manifest.parent
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        created = data.get("created_epoch")
        if data.get("media_removed") or not isinstance(created, (int, float)):
            continue
        if now - created < keep_days * 86400:
            continue
        shutil.rmtree(folder / "frames", ignore_errors=True)
        (folder / "audio.m4a").unlink(missing_ok=True)
        data["media_removed"] = time.strftime("%Y-%m-%d", time.localtime(now))
        write_json(manifest, data)
        pruned.append(folder.name)
    return pruned


def keep_days(settings):
    try:
        return max(0, float(settings["CLIP_REVIEW_KEEP_DAYS"] or DEFAULT_KEEP_DAYS))
    except ValueError:
        return DEFAULT_KEEP_DAYS


# ---------------------------------------------------------------- main

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", nargs="?",
                        help="Zoom Clips or Loom share link, a video file, or a folder "
                             "(the newest video in it is used)")
    parser.add_argument("--clip-id", help="Zoom API Clip ID if different from the share token")
    parser.add_argument("--video", type=Path, help="Same as giving a video file as the source")
    parser.add_argument("--vtt", type=Path, help="Use an existing WebVTT transcript")
    parser.add_argument("--out", type=Path, help="Parent directory for the review folder")
    parser.add_argument("--headed", action="store_true", help="Show Chromium while exporting")
    parser.add_argument("--no-zoom-transcript", action="store_true",
                        help="Do not open the Clip viewer to fetch Zoom's transcript")
    parser.add_argument("--no-speech-recognition", action="store_true",
                        help="Do not fall back to local speech recognition")
    parser.add_argument("--all-frames", action="store_true",
                        help="Keep every second, including ones where nothing changed")
    parser.add_argument("--max-width", type=int, default=DEFAULT_MAX_WIDTH,
                        help=f"Shrink frames wider than this (default {DEFAULT_MAX_WIDTH})")
    parser.add_argument("--max-minutes", type=int, default=DEFAULT_MAX_MINUTES,
                        help=f"Stop after this many minutes (default {DEFAULT_MAX_MINUTES})")
    parser.add_argument("--prune", action="store_true",
                        help="Only delete screenshots and audio from old reviews, then exit")
    args = parser.parse_args(argv)
    if args.source and args.video:
        parser.error("give one source: a link or path, or --video FILE")
    if not args.source and not args.video and not args.prune:
        parser.error("give a Zoom Clips or Loom share link, or the path of a video or folder")
    return args


def main(argv=None):
    args = parse_args(argv)
    settings = read_settings()
    root = (args.out or Path(settings["CLIP_REVIEW_DIR"] or DEFAULT_ROOT)).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    pruned = prune(root, keep_days(settings))
    if args.prune:
        print(json.dumps({"pruned": pruned}))
        return

    if args.video:
        if not args.video.expanduser().is_file():
            raise ValueError("The --video file does not exist.")
        kind, detail = "file", args.video.expanduser().resolve()
    else:
        kind, detail = classify_source(args.source)
    url = args.source if kind in ("zoom", "loom") else None
    share_id = detail if url else None
    clip_id = (args.clip_id or share_id) if kind == "zoom" else None
    if clip_id and (not re.fullmatch(r"[A-Za-z0-9_.-]+", clip_id) or clip_id in (".", "..")):
        raise ValueError("Invalid Zoom API Clip ID.")
    if args.vtt:
        args.vtt = args.vtt.expanduser()
        read_vtt(args.vtt)                      # fail before any download

    folder = None
    try:
        # The downloaded video lives only in this temporary folder and is deleted on exit.
        with tempfile.TemporaryDirectory(prefix="clip-review-") as temp:
            title = ""
            if kind == "file":
                video, video_source = detail, "local_video"   # the user's file is left alone
                title = video.stem
            else:
                video = Path(temp) / "clip.mp4"
                video_source = download_video(url, kind, share_id, clip_id, settings, video)
                title_file = video.with_suffix(".title")
                if title_file.is_file():
                    title = title_file.read_text(encoding="utf-8", errors="replace").strip()
            name = "-".join(part for part in (
                "clip", time.strftime("%Y%m%d-%H%M%S"), slug(title),
                clip_ref(share_id) if share_id else "local") if part)
            folder = root / name
            folder.mkdir(mode=0o700)
            max_seconds = args.max_minutes * 60
            frames, total_seconds = extract_frames(
                video, folder, args.max_width, max_seconds, args.all_frames)
            cues, transcript_source, issues = find_transcript(
                args, settings, kind, url, video, folder / "transcript.vtt")
            # Audio is kept only when there is no transcript yet, so one can be made later.
            audio = None if cues else extract_audio(video, folder)
        write_timeline(folder, cues, frames, total_seconds)
        manifest = folder / "manifest.json"
        now = time.time()
        write_json(manifest, {
            "title": title or None,
            "clip_ref": clip_ref(share_id) if share_id else None,
            "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "created_epoch": int(now),
            "source": kind,
            "video_source": video_source,
            "video_kept": False if kind != "file" else "not copied; the original file is untouched",
            "transcript_source": transcript_source,
            "transcript_issues": issues,
            "audio": audio,
            "sampled_seconds": total_seconds,
            "frame_count": len(frames),
            "frame_note": "One frame per second sampled; seconds with no visible change dropped.",
            "possibly_truncated": total_seconds >= max_seconds,
            "cue_count": len(cues),
            "timeline": "timeline.json",
            "media_removed": None,
            "media_removed_after_days": keep_days(settings),
        })
    except BaseException:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)   # no half-made review folders
        raise
    print(json.dumps({"manifest": str(manifest), "transcript_source": transcript_source,
                      "frame_count": len(frames), "cue_count": len(cues),
                      "old_reviews_pruned": pruned}))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"{Path(str(exc.cmd[0])).name} failed with exit code {exc.returncode}.")
    except subprocess.TimeoutExpired as exc:
        sys.exit(f"{Path(str(exc.cmd[0])).name} timed out.")
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
