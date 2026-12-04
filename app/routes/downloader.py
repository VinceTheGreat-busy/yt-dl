from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import FileResponse
from pathlib import Path
from pydantic import BaseModel
from typing import Literal
import yt_dlp
import uuid

router = APIRouter()

BASE_DIR = Path(__file__).resolve().parents[2]
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Temporary storage for download progress
download_tasks = {}


class DownloadRequest(BaseModel):
    url: str
    format: Literal["mp4", "mp3"]


def process_download(task_id: str, url: str, file_format: str):

    task_dir = Path(DOWNLOAD_DIR) / task_id
    task_dir.mkdir(parents=True, exist_ok=True)

    def progress_hook(data):
        if data["status"] == "downloading":
            downloaded = data.get("downloaded_bytes", 0)
            total = data.get("total_bytes") or data.get("total_bytes_estimate")

            percentage = (downloaded / total * 100) if total else 0

            download_tasks[task_id].update(
                {
                    "status": "downloading",
                    "progress": round(percentage, 1),
                    "speed": data.get("speed"),
                    "eta": data.get("eta"),
                }
            )

        elif data["status"] == "finished":
            download_tasks[task_id].update(
                {
                    "status": "processing",
                    "progress": 99,
                    "message": "Processing media...",
                }
            )

    ydl_opts = {
        "outtmpl": str(task_dir / "%(title)s.%(ext)s"),
        "progress_hooks": [progress_hook],
    }

    if file_format == "mp4":
        ydl_opts.update(
            {
                "format": "bv*+ba/b",
                "merge_output_format": "mp4",
            }
        )

    elif file_format == "mp3":
        ydl_opts.update(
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

    try:
        download_tasks[task_id]["status"] = "downloading"

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        # Find the finished output file
        files = list(task_dir.glob(f"*.{file_format}"))

        if not files:
            raise Exception("Downloaded file could not be found.")

        output_file = max(files, key=lambda file: file.stat().st_mtime)

        download_tasks[task_id].update(
            {
                "status": "completed",
                "progress": 100,
                "message": "Download completed successfully!",
                "file_path": str(output_file),
            }
        )

    except Exception as error:
        download_tasks[task_id].update(
            {
                "status": "error",
                "message": str(error),
            }
        )


@router.post("/download")
def start_download(
    request: DownloadRequest,
    background_tasks: BackgroundTasks,
):

    task_id = str(uuid.uuid4())

    download_tasks[task_id] = {
        "status": "queued",
        "progress": 0,
        "speed": None,
        "eta": None,
        "message": "Download queued...",
    }

    background_tasks.add_task(
        process_download,
        task_id,
        request.url,
        request.format,
    )

    return {
        "task_id": task_id,
        "message": "Download started!",
    }


@router.get("/download/{task_id}")
def get_download_progress(task_id: str):

    task = download_tasks.get(task_id)

    if not task:
        raise HTTPException(
            status_code=404,
            detail="Download task not found.",
        )

    return task


@router.get("/download/{task_id}/file")
def get_download_file(task_id: str):
    task = download_tasks.get(task_id)

    if not task or task["status"] != "completed":
        raise HTTPException(status_code=404, detail="Download file is not ready.")

    file_path = Path(task["file_path"])

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found.")

    media_type = "video/mp4" if file_path.suffix == ".mp4" else "audio/mpeg"

    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type=media_type,
    )
