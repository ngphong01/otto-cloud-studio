# Deploy YouTube Music Server cho Otto 24/7 MIỄN PHÍ (Không cần PC)

Muốn mang Otto đi bất cứ đâu mà vẫn phát được **100% kho YouTube** mà **không cần bật PC**:

## Cách 1: Hugging Face Spaces (Miễn phí 24/7, không cần thẻ Visa)
1. Vào `https://huggingface.co/new-space` -> đặt tên (VD: `otto-yt-music`), chọn SDK = **Docker (Blank)**, chọn **Public**.
2. Upload 2 file vào Space:
   - `Dockerfile` (trong thư mục `cloud-deploy/` này)
   - `otto_youtube_server.py` (copy từ thư mục `music-server/otto_youtube_server.py`)
3. Đợi ~2 phút build xong -> link Space sẽ có dạng:
   `https://<ten-tai-khoan>-otto-yt-music.hf.space`
4. Mở app **Otto Studio** trên điện thoại -> tab **Nhạc** -> dán link trên vào ô **Nguồn Nhạc** -> bấm **Lưu Cấu Hình Nhạc**.
-> Xong! Từ nay Otto phát trọn kho YouTube mọi lúc mọi nơi chỉ cần Wi-Fi/4G, tắt PC hoàn toàn.

## Cách 2: Chạy bằng Docker trên VPS bất kỳ
```bash
cp ../music-server/otto_youtube_server.py .
docker build -t otto-yt .
docker run -d --restart always -p 5005:7860 otto-yt
```
Sau đó điền `http://<IP-VPS>:5005` vào app **Otto Studio**.
