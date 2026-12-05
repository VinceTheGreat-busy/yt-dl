FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# FFmpeg: merges video+audio and converts to mp3. curl: used by the healthcheck.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Deno: yt-dlp needs a JavaScript runtime to solve YouTube's player challenges.
# Without it, many YouTube downloads fail or show missing formats.
# Tip: pin a version for reproducible builds, e.g. denoland/deno:bin-2.7.7
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Install Python dependencies (this layer is cached until Requirements.txt changes).
# yt-dlp is unpinned on purpose: YouTube changes often, so rebuild regularly
# (docker build --no-cache) to pick up the latest fixes.
COPY Requirements.txt .
RUN pip install --no-cache-dir -r Requirements.txt

# Copy the application
COPY . .

# Run as a normal user instead of root
RUN useradd --create-home appuser \
    && mkdir -p downloads \
    && chown -R appuser:appuser /app
USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fs "http://localhost:${PORT:-8000}/health" || exit 1

# Start FastAPI. Keep this at ONE process: download progress is stored in memory.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
