# TikTok Live AI Host Assistant (Windows Desktop)

Aplikasi desktop ringan berbasis Python (`Asyncio`, `TikTokLive`, `Playwright`, `edge-tts`, `FastAPI`, `pywebview`) untuk membaca komentar & gift TikTok Live secara real-time, membalas chat otomatis dengan Smart Queue anti-spam, dan membacakan jawaban AI via TTS.

## Cara Instalasi di Windows 10 / 11

1. Pastikan **Python 3.11+** sudah terpasang (`python --version`).
2. Ekstrak seluruh isi file ZIP ini ke folder kerja, misalnya `C:\TikTokLiveBot`.
3. Buka `config.json` dan set environment variable `GEMINI_API_KEY` / `LLM_API_KEY` sesuai provider lalu masukan Token Api Key di "token_api_key".
4. Klik dua kali **`start_bot.bat`** (atau jalankan di terminal):
   ```bat
   python -m venv venv
   venv\Scripts\activate
   pip install -r requirements.txt
   playwright install chromium
   python main.py
   ```
5. Jika menggunakan `pywebview`, jendela desktop native akan langsung terbuka; atau akses `http://127.0.0.1:8765` di browser.
