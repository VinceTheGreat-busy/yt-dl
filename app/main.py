import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv

# Load .env BEFORE importing our own modules, because downloader.py reads its
# settings from environment variables at import time.
load_dotenv()

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from app.routes.downloader import (  # noqa: E402
    cleanup_expired_tasks,
    purge_orphaned_downloads,
    shutdown_executor,
)
from app.routes.downloader import router as download_route  # noqa: E402

logger = logging.getLogger("yt-dl")

CLEANUP_INTERVAL_SECONDS = 300


def get_allowed_origins() -> list[str]:
    """Read FRONTEND_URL (one URL, or several separated by commas).

    Browsers send the origin WITHOUT a trailing slash, so we strip it, otherwise
    "https://site.com/" would never match and every request would fail CORS.
    """
    raw = os.getenv("FRONTEND_URL", "")
    origins = [
        origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()
    ]

    if not origins:
        raise RuntimeError(
            "FRONTEND_URL is not set. Set it to your frontend's URL, "
            "e.g. FRONTEND_URL=https://yt-front-ruddy.vercel.app/ "
            "(use commas to allow several)."
        )

    return origins


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(cleanup_expired_tasks)
        except Exception:
            logger.exception("Cleanup run failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    purge_orphaned_downloads()
    cleanup_task = asyncio.create_task(cleanup_loop())

    yield

    cleanup_task.cancel()
    shutdown_executor()


allowed_origins = get_allowed_origins()

app = FastAPI(
    title="Youtube Download API",
    lifespan=lifespan,
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
    },
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
    # Lets the frontend read the filename from the file download response.
    expose_headers=["Content-Disposition"],
)


@app.get("/")
def home():
    return {"Message": "Youtube Download API is running"}


@app.get("/health")
def health():
    return {"status": "ok"}


app.include_router(download_route)
