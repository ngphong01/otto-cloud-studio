---
title: Otto YouTube Music
emoji: 🎵
colorFrom: cyan
colorTo: blue
sdk: docker
app_port: 7860
pinned: false
---

# Otto YouTube Music Cloud Bridge

24/7 Cloud HTTP MP3 music streaming bridge for **Otto ESP32-S3 Robot**.
- `GET /` & `GET /health` -> service status
- `GET /stream_pcm?song=<query>&artist=<artist>` -> searches YouTube (`yt-dlp`) with Audius fallback, returns Xiaozhi JSON
- `GET /play?v=<video_id>` -> streams live 44100 Hz 128 kbps MP3 directly to ESP32
