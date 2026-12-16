FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    nodejs \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install --no-cache-dir aiohttp "yt-dlp[default]" numpy edge-tts

COPY otto_youtube_server.py /app/otto_youtube_server.py
COPY otto_brain_server.py /app/otto_brain_server.py
COPY OttoStudio.apk /app/OttoStudio.apk

ENV OTTO_MUSIC_HOST=0.0.0.0
ENV OTTO_MUSIC_PORT=7860
ENV OTTO_EMBED_BRAIN=1
EXPOSE 7860

CMD ["python", "/app/otto_youtube_server.py"]
