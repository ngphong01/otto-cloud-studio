<p align="center">
  <img src="./assets/banner.svg" alt="Otto Cloud Studio" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/ngphong01/otto-youtube-cloud/releases/latest">
    <img src="https://img.shields.io/badge/Download-OttoStudio.apk%20(v3.3.2)-10b981?style=for-the-badge&logo=android&logoColor=white&labelColor=0f172a" alt="Download APK" />
  </a>
  <img src="https://img.shields.io/badge/Python-3.12-38bdf8?style=for-the-badge&logo=python&logoColor=white&labelColor=0f172a" alt="Python 3.12" />
  <img src="https://img.shields.io/badge/Docker-Ready-0ea5e9?style=for-the-badge&logo=docker&logoColor=white&labelColor=0f172a" alt="Docker" />
  <img src="https://img.shields.io/badge/Hardware-ESP32--S3-00f0ff?style=for-the-badge&logo=espressif&logoColor=white&labelColor=0f172a" alt="ESP32-S3" />
  <img src="https://img.shields.io/badge/AI-Gemini%20Super--Brain-818cf8?style=for-the-badge&logo=googlegemini&logoColor=white&labelColor=0f172a" alt="Gemini" />
</p>

<p align="center">
  <a href="#tải-ứng-dụng-android">Tải APK</a> •
  <a href="#tính-năng-chính">Tính năng</a> •
  <a href="#kiến-trúc-hệ-thống">Kiến trúc</a> •
  <a href="#api-endpoints">API Endpoints</a> •
  <a href="#triển-khai-nhanh">Triển khai</a> •
  <a href="#cấu-trúc-dự-án">Cấu trúc</a>
</p>

---

**Otto Cloud Studio** là máy chủ đám mây hợp nhất 24/7 cho robot **Otto ESP32-S3**, gộp toàn bộ **Siêu Não AI Gemini**, **Cầu phát nhạc đa nguồn (YouTube / SoundCloud / ZingMP3 / JioSaavn / Audius)**, **Bộ đàm gia đình 4G 2 chiều**, **Web điều khiển từ xa**, **Thời tiết Việt Nam (UTC+7)** và **Phân phối APK** trong một container Docker duy nhất.

---

## Tải ứng dụng Android

Tải trực tiếp gói cài đặt **OttoStudio.apk** tại mục [GitHub Releases](https://github.com/ngphong01/otto-youtube-cloud/releases/latest) hoặc tải nhanh 1 chạm:

- **Link GitHub Releases:** [OttoStudio.apk (v3.3.2)](https://github.com/ngphong01/otto-youtube-cloud/releases/latest/download/OttoStudio.apk)
- **Link Cloud dự phòng:** [https://otto-youtube-cloud.onrender.com/apk](https://otto-youtube-cloud.onrender.com/apk)

---

## Tính năng chính

| Phân hệ | Mô tả |
| :--- | :--- |
| **Nhạc toàn cầu & Link YouTube** | Hỗ trợ dán trực tiếp link `youtube.com` / `youtu.be` / `shorts`, live IPv4 Range pipe cho mix dài hàng giờ, fallback thông minh qua SoundCloud (đã lọc bản preview), ZingMP3, JioSaavn, Audius. Xử lý **Studio Micro-Speaker EQ** sang MP3 44.1 kHz / 128 kbps và hỗ trợ tua nhanh `?ss=`. |
| **Siêu Não AI Cloud 24/7** | Tích hợp trực tiếp `otto_brain_server.py` (OTA + WebSocket Xiaozhi Opus 24 kHz) dùng Gemini multimodal cùng **6 giọng Neural** (`turbo`, `nam`, `cute`, `puck`, `charon`, `aoede`). Điều khiển trực tiếp cảm xúc, động tác nhảy, nhạc và báo thức bằng giọng nói tự nhiên. |
| **Bộ đàm & Chat AI 4G 2 chiều** | Gửi giọng nói thật từ điện thoại ở xa phát thẳng ra loa Otto (`/remote/walkie/send`), trò chuyện với Otto AI qua mic điện thoại (`/remote/ai_voice`), và nhận hộp thư thoại từ nhà gửi về (`/remote/walkie/inbox`). |
| **Điều khiển 4G & Tiện ích** | Giao diện điều khiển Web trực quan tại `/remote`, cơ chế khóa độc quyền 1 máy chống tranh nhau (`/remote/lock`), thời tiết 16 tỉnh thành Việt Nam chuẩn giờ UTC+7 (`/weather`), và tải nhanh ứng dụng Android tại `/apk`. |

---

## Kiến trúc hệ thống

```mermaid
flowchart LR
    Phone["Android APK / Web Browser\n(Wi-Fi hoặc 4G từ xa)"]
    Cloud["Otto Cloud Studio (Docker / Render)\notto_youtube_server.py + otto_brain_server.py"]
    Otto["Robot Otto ESP32-S3\nLCD 240x240 • 6 Servo • Mic • Loa"]
    Media["YouTube • SoundCloud\nZingMP3 • JioSaavn • Audius"]
    AI["Gemini AI + Neural TTS\n6 Giọng nói Việt/Anh"]

    Phone <-->|"HTTPS REST / Audio 4G"| Cloud
    Cloud <-->|"WSS /remote/ws & /xiaozhi/v1/\nHTTPS MP3 Stream"| Otto
    Cloud <-->|"yt-dlp + IPv4 Pipe + FFmpeg EQ"| Media
    Cloud <-->|"Multimodal Audio / TTS"| AI
```

---

## API Endpoints

### 1. Phát nhạc & Studio EQ Streaming
| Method | Endpoint | Chức năng |
| :--- | :--- | :--- |
| `GET` | `/health` | Trạng thái dịch vụ, phiên bản, cấu hình Embedded Brain và bộ nhớ đệm |
| `GET` | `/stream_pcm?song=<q>&artist=<a>` | Tìm bài hát hoặc phân giải link YouTube, trả về JSON tương thích Xiaozhi |
| `GET` | `/proxy?id=<token>&ss=<sec>` | Transcode luồng âm thanh kèm Studio EQ (MP3 44.1 kHz / 128 kbps), hỗ trợ tua giây |
| `GET` | `/play?v=<video_id>&ss=<sec>` | Phát trực tiếp âm thanh theo YouTube Video ID |
| `GET` | `/diag?q=<query>` | Đo tốc độ phản hồi đồng thời 4 nguồn nhạc |

### 2. Siêu Não AI & OTA (Unified Cloud Mode)
| Method | Endpoint | Chức năng |
| :--- | :--- | :--- |
| `POST` | `/ota/` | Trả cấu hình WebSocket `wss://<host>/xiaozhi/v1/` và đồng bộ giờ Việt Nam |
| `WS` | `/xiaozhi/v1/` | Phiên đàm thoại giọng nói Opus 2 chiều giữa Otto ESP32-S3 và Gemini Super-Brain |
| `GET` | `/remote/brain/voices?key=<key>` | Danh sách 6 giọng AI và giọng đang kích hoạt |
| `POST` | `/remote/brain/voice?key=<key>` | Đổi giọng nói AI tức thì từ xa kèm phát thử mẫu |

### 3. Điều khiển 4G, Bộ đàm & Tiện ích
| Method | Endpoint | Chức năng |
| :--- | :--- | :--- |
| `GET` | `/remote?key=<key>` | Giao diện Web điều khiển Otto trực tiếp trên trình duyệt |
| `WS` | `/remote/ws?key=<key>` | Kênh kết nối thời gian thực từ Robot Otto lên Cloud |
| `GET` | `/remote/status?key=<key>` | Trạng thái pin, Wi-Fi, nhạc đang phát, micro và khóa điều khiển |
| `POST` | `/remote/cmd?key=<key>` | Gửi lệnh điều khiển servo, cảm xúc, nhạc, báo thức, Pomodoro tới Otto |
| `POST` | `/remote/ai_voice?key=<key>` | Chat AI từ xa bằng mic điện thoại (trả lời trên loa Otto + clip nghe lại) |
| `POST` | `/remote/walkie/send?key=<key>` | Gửi giọng nói thật dạng bộ đàm ra loa Otto kèm biểu cảm thả tim + vẫy tay |
| `GET` | `/remote/walkie/inbox?key=<key>` | Đọc hộp thư tin nhắn thoại gửi từ Otto về điện thoại |
| `GET` | `/weather?city=<slug>` | Dự báo thời tiết thời gian thực 16 tỉnh thành Việt Nam (UTC+7) |
| `GET` | `/apk` | Tải trực tiếp gói cài đặt `OttoStudio.apk` |

---

## Triển khai nhanh

### Biến môi trường

| Biến | Mặc định | Mô tả |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(bắt buộc cho AI)* | API Key Google AI Studio để kích hoạt Siêu Não Gemini |
| `OTTO_EMBED_BRAIN` | `1` | Gắn trực tiếp Super-Brain AI vào cùng cổng HTTP/WSS |
| `OTTO_MUSIC_HOST` | `0.0.0.0` | Địa chỉ lắng nghe của server |
| `OTTO_MUSIC_PORT` | `7860` | Cổng lắng nghe (tự nhận biến `PORT` trên Render) |
| `OTTO_APK_PATH` | `/app/OttoStudio.apk` | Đường dẫn file APK phục vụ tại `/apk` |

### Cách 1: Deploy 24/7 trên Render
1. Kết nối repository này trên [Render](https://render.com) với cấu hình có sẵn trong `render.yaml` (`runtime: docker`).
2. Vào **Environment** → thêm biến `GEMINI_API_KEY`.
3. Render tự động build Docker image và chạy health check tại `/health`.

### Cách 2: Chạy bằng Docker
```bash
docker build -t otto-cloud-studio .
docker run -d --restart always \
  -p 7860:7860 \
  -e OTTO_EMBED_BRAIN=1 \
  -e GEMINI_API_KEY="YOUR_GEMINI_API_KEY" \
  otto-cloud-studio
```

### Cách 3: Chạy trực tiếp bằng Python 3.12+
```bash
pip install aiohttp "yt-dlp[default]" numpy edge-tts
OTTO_EMBED_BRAIN=1 GEMINI_API_KEY="YOUR_GEMINI_API_KEY" python otto_youtube_server.py
```

---

## Cấu trúc dự án

```text
otto-youtube-cloud/
├── assets/
│   └── banner.svg
├── Dockerfile
├── render.yaml
├── OttoStudio.apk
├── otto_youtube_server.py
├── otto_brain_server.py
├── .gitignore
└── README.md
```
