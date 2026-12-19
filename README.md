# TikTok Live AI Host Assistant (Windows Desktop)

Aplikasi desktop ringan berbasis Python (`Asyncio`, `TikTokLive`, `Playwright`, `edge-tts`, `FastAPI`, `pywebview`) untuk membaca komentar & gift TikTok Live secara real-time, membalas chat otomatis dengan Smart Queue anti-spam, dan membacakan jawaban AI via TTS.

## Cara Instalasi di Windows 10 / 11

1. Pastikan **Python 3.11+** sudah terpasang (`python --version`).
2. Ekstrak seluruh isi file ZIP ini ke folder kerja, misalnya `C:\TikTokLiveBot`.
3. Jangan simpan API key langsung di `config.json`. Set environment variable sesuai provider, misalnya `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, atau `LLM_API_KEY`. API key lama yang pernah tersimpan harus dicabut dan dibuat ulang.
4. Klik dua kali **`start_bot.bat`** (atau jalankan di terminal):
   ```bat
   python -m venv venv
   venv\Scripts\activate
   pip install -r requirements.txt
   playwright install chromium
   python main.py
   ```
5. Jika menggunakan `pywebview`, jendela desktop native akan langsung terbuka; atau akses `http://127.0.0.1:8765` di browser.

GitHub Actions otomatis membangun aplikasi Windows saat pull request atau push ke `main`. ZIP executable tersedia sebagai artifact workflow **Build Windows app**.
