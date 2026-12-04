FROM python:3.12-slim

WORKDIR /app

# Install FFmpeg and other required packages
RUN apt-get update && apt-get install -y \
    ffmpeg \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY Requirements.txt .

RUN pip install --no-cache-dir -r Requirements.txt

# Copy application
COPY . .

# Create downloads directory
RUN mkdir -p downloads

# Start FastAPI
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]