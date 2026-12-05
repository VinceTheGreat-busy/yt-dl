"""YouTube download routes powered by yt-dlp."""

import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yt_dlp
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, field_validator

logger = logging.getLogger("yt-dl")
router = APIRouter()

# --------------------------------------------------------------------------- #
# Configuration (all optional, override with environment variables)
# --------------------------------------------------------------------------- #
BASE_DIR = Path(__file__).resolve().parents[2]
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# How many downloads run at the same time; the rest wait in the queue.
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
# Max queued + running tasks before new requests get HTTP 429.
MAX_ACTIVE_TASKS = int(os.getenv("MAX_ACTIVE_TASKS", "10"))
# Longest video accepted, in seconds.
MAX_DURATION_SECONDS = int(os.getenv("MAX_DURATION_SECONDS", "3600"))
# Highest video resolution (height in pixels) to download for mp4.
MAX_HEIGHT = int(os.getenv("MAX_HEIGHT", "1080"))
# How long finished tasks and their files are kept before being deleted.
TASK_TTL_SECONDS = int(os.getenv("TASK_TTL_SECONDS", "1800"))
# Optional Netscape-format cookies file, helps when YouTube asks to "sign in
# to confirm you're not a bot" (common on cloud/datacenter IPs).
COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE")

ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}

ACTIVE_STATUSES = {"queued", "downloading", "processing"}

# --------------------------------------------------------------------------- #
# Task storage
#
# Tasks live in memory, so this app must run as ONE process (no --workers N)
# and tasks are lost on restart. Use Redis/a database if you need more.
# --------------------------------------------------------------------------- #
download_tasks: dict[str, dict] = {}
_tasks_lock = threading.Lock()
executor = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENT_DOWNLOADS,
    thread_name_prefix="ytdl",
)


class DownloadRequest(BaseModel):
    url: str
    format: Literal["mp4", "mp3"]

    @field_validator("url")
    @classmethod
    def only_youtube_urls(cls, value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)

        if (
            parsed.scheme not in ("http", "https")
            or parsed.hostname not in ALLOWED_HOSTS
        ):
            raise ValueError("Only YouTube links are supported.")

        return value


class UnsupportedMedia(Exception):
    """Raised when a video is valid for yt-dlp but not allowed by this API."""


def update_task(task_id: str, **fields) -> None:
    """Thread-safe task update. Does nothing if the task was already cleaned up."""
    with _tasks_lock:
        task = download_tasks.get(task_id)
        if task is not None:
            task.update(fields)


def public_task(task: dict) -> dict:
    """What the client is allowed to see (no server file paths)."""
    return {
        "status": task["status"],
        "progress": task["progress"],
        "speed": task["speed"],
        "eta": task["eta"],
        "message": task["message"],
        "filename": task.get("filename"),
    }


# --------------------------------------------------------------------------- #
# Progress tracking
# --------------------------------------------------------------------------- #
class ProgressTracker:
    """yt-dlp progress hook.

    An mp4 download usually fetches the video and audio streams separately, and
    each one reports its own 0-100% and its own "finished" event. We spread the
    0-95% range across all streams, and never let the value go down (yt-dlp
    sometimes revises its size estimate mid-download).
    """

    def __init__(self, task_id: str, total_streams: int):
        self.task_id = task_id
        self.total_streams = max(total_streams, 1)
        self.finished_streams = 0
        self.last_progress = 0.0

    def __call__(self, data: dict) -> None:
        if data["status"] == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            fraction = (
                min((data.get("downloaded_bytes") or 0) / total, 1) if total else 0
            )
            overall = (self.finished_streams + fraction) / self.total_streams
            self.last_progress = max(self.last_progress, round(overall * 95, 1))

            update_task(
                self.task_id,
                status="downloading",
                progress=self.last_progress,
                speed=data.get("speed"),
                eta=data.get("eta"),
                message="Downloading...",
            )

        elif data["status"] == "finished":
            self.finished_streams += 1

            if self.finished_streams >= self.total_streams:
                update_task(
                    self.task_id,
                    status="processing",
                    progress=99,
                    speed=None,
                    eta=None,
                    message="Processing media...",
                )


# --------------------------------------------------------------------------- #
# Download worker
# --------------------------------------------------------------------------- #
def build_ydl_options(task_dir: Path, file_format: str) -> dict:
    options = {
        "outtmpl": str(task_dir / "%(title)s.%(ext)s"),
        "noplaylist": True,  # never download a whole playlist by accident
        "quiet": True,
        "noprogress": True,
        "no_color": True,  # no ANSI escape codes in error messages
        "windowsfilenames": True,
        "trim_file_name": 100,
        "socket_timeout": 30,
        "retries": 3,
    }

    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        # yt-dlp rewrites its cookie file, so give it a private copy.
        cookies_copy = task_dir / "cookies.txt"
        shutil.copyfile(COOKIES_FILE, cookies_copy)
        options["cookiefile"] = str(cookies_copy)

    if file_format == "mp4":
        options.update(
            {
                "format": "bv*+ba/b",
                # Prefer H.264 + AAC so the file plays on phones, Windows, and
                # QuickTime, and cap the resolution.
                "format_sort": [f"res:{MAX_HEIGHT}", "vcodec:h264", "acodec:aac"],
                "merge_output_format": "mp4",
            }
        )
    else:
        options.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )

    return options


def check_media_allowed(info: dict | None) -> None:
    if not info:
        raise UnsupportedMedia("Could not read information about this video.")

    if info.get("_type") == "playlist" or info.get("entries"):
        raise UnsupportedMedia(
            "Playlists are not supported. Use a link to a single video."
        )

    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise UnsupportedMedia("Live streams are not supported.")

    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SECONDS:
        raise UnsupportedMedia(
            f"This video is too long. The limit is {MAX_DURATION_SECONDS // 60} minutes."
        )


def process_download(task_id: str, url: str, file_format: str) -> None:
    task_dir = DOWNLOAD_DIR / task_id

    try:
        task_dir.mkdir(parents=True, exist_ok=True)
        update_task(task_id, status="downloading", message="Fetching video info...")

        with yt_dlp.YoutubeDL(build_ydl_options(task_dir, file_format)) as ydl:
            # Step 1: read metadata + pick formats, without downloading yet.
            info = ydl.extract_info(url, download=False)
            check_media_allowed(info)

            # Step 2: download what was selected above.
            streams = len(info.get("requested_formats") or [])
            ydl.add_progress_hook(ProgressTracker(task_id, total_streams=streams or 1))
            result = ydl.process_ie_result(info, download=True)

        # yt-dlp tells us exactly where the final file (after merge/convert) is.
        output_file = Path(result["requested_downloads"][0]["filepath"])

        if not output_file.is_file():
            raise FileNotFoundError("Downloaded file could not be found.")

        update_task(
            task_id,
            status="completed",
            progress=100,
            speed=None,
            eta=None,
            message="Download completed successfully!",
            file_path=str(output_file),
            filename=output_file.name,
            finished_at=time.time(),
        )

    except UnsupportedMedia as error:
        fail_task(task_id, str(error))

    except yt_dlp.utils.DownloadError as error:
        logger.warning("yt-dlp failed for task %s: %s", task_id, error)
        fail_task(task_id, str(error).removeprefix("ERROR: ")[:300])

    except Exception:
        logger.exception("Unexpected error in task %s", task_id)
        fail_task(task_id, "Something went wrong while downloading. Please try again.")


def fail_task(task_id: str, message: str) -> None:
    update_task(
        task_id,
        status="error",
        speed=None,
        eta=None,
        message=message,
        finished_at=time.time(),
    )
    # Nothing worth keeping from a failed download.
    shutil.rmtree(DOWNLOAD_DIR / task_id, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Cleanup helpers (called from app/main.py)
# --------------------------------------------------------------------------- #
def cleanup_expired_tasks() -> None:
    """Delete finished tasks (and their files) older than TASK_TTL_SECONDS."""
    now = time.time()

    with _tasks_lock:
        expired = [
            task_id
            for task_id, task in download_tasks.items()
            if task.get("finished_at") and now - task["finished_at"] > TASK_TTL_SECONDS
        ]
        for task_id in expired:
            del download_tasks[task_id]

    for task_id in expired:
        shutil.rmtree(DOWNLOAD_DIR / task_id, ignore_errors=True)


def purge_orphaned_downloads() -> None:
    """On startup, remove leftover folders from before a restart.

    The task dict is empty after a restart, so nothing can serve those files.
    """
    for child in DOWNLOAD_DIR.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def shutdown_executor() -> None:
    executor.shutdown(wait=False, cancel_futures=True)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@router.post("/download")
def start_download(request: DownloadRequest):
    with _tasks_lock:
        active = sum(
            1 for task in download_tasks.values() if task["status"] in ACTIVE_STATUSES
        )

        if active >= MAX_ACTIVE_TASKS:
            raise HTTPException(
                status_code=429,
                detail="The server is busy right now. Please try again in a minute.",
            )

        task_id = str(uuid.uuid4())
        download_tasks[task_id] = {
            "status": "queued",
            "progress": 0,
            "speed": None,
            "eta": None,
            "message": "Download queued...",
            "filename": None,
        }

    executor.submit(process_download, task_id, request.url, request.format)

    return {
        "task_id": task_id,
        "message": "Download started!",
    }


@router.get("/download/{task_id}")
def get_download_progress(task_id: str):
    with _tasks_lock:
        task = download_tasks.get(task_id)
        snapshot = public_task(task) if task else None

    if snapshot is None:
        raise HTTPException(
            status_code=404,
            detail="Download task not found.",
        )

    return snapshot


@router.get("/download/{task_id}/file")
def get_download_file(task_id: str):
    with _tasks_lock:
        task = download_tasks.get(task_id)
        file_path = (
            task.get("file_path") if task and task["status"] == "completed" else None
        )

    if not file_path:
        raise HTTPException(status_code=404, detail="Download file is not ready.")

    file_path = Path(file_path)

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found.")

    media_type = "video/mp4" if file_path.suffix.lower() == ".mp4" else "audio/mpeg"

    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type=media_type,
    )
