FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install --no-cache-dir aiohttp "yt-dlp[default]"

COPY otto_youtube_server.py /app/otto_youtube_server.py

ENV OTTO_MUSIC_HOST=0.0.0.0
ENV OTTO_MUSIC_PORT=7860
EXPOSE 7860

CMD ["python", "/app/otto_youtube_server.py"]
