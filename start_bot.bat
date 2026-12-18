@echo off
title TikTok Live AI Host Assistant
echo [1/3] Memeriksa virtual environment Python...
if not exist venv (
    python -m venv venv
)
call venv\Scripts\activate
echo [2/3] Menginstal dependensi (jika belum lengkap)...
pip install -r requirements.txt --quiet
playwright install chromium
echo [3/3] Menjalankan aplikasi desktop TikTok Live AI Host Assistant...
python main.py
pause
