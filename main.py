import socket
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response
from bot_engine import TikTokBotEngine

BASE_DIR = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765

connected_clients: set[WebSocket] = set()


async def broadcast(payload: dict) -> None:
    if not connected_clients:
        if isinstance(payload, dict) and payload.get("event"):
            print("[WS] Event diterima, tetapi belum ada dashboard yang terhubung.")
        return

    dead: list[WebSocket] = []
    for ws in list(connected_clients):
        try:
            await ws.send_json(payload)
        except Exception as exc:
            print(f"[WS] Gagal kirim ke client: {type(exc).__name__}: {exc}")
            dead.append(ws)

    for ws in dead:
        connected_clients.discard(ws)


bot = TikTokBotEngine(broadcast_cb=broadcast)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    try:
        await bot.shutdown()
    except Exception as exc:
        print(f"[Shutdown] Gagal menutup aplikasi secara bersih: {exc}")


app = FastAPI(title="TikTok Live AI Host Assistant", lifespan=lifespan)


async def _read_json_object(request: Request, allow_empty: bool = False) -> dict:
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body JSON tidak valid.")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Body JSON harus berupa objek.")
    return data


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    html = (BASE_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


@app.get("/api/status")
async def get_status():
    return bot.get_runtime_state()


@app.get("/api/config")
async def get_config():
    return bot.config


@app.post("/api/config")
async def save_config(request: Request):
    data = await _read_json_object(request)
    try:
        bot.save_config(data)
    except Exception as exc:
        print(f"[API /api/config] Error: {exc}")
        raise HTTPException(status_code=500, detail=f"Gagal menyimpan konfigurasi: {exc}")
    await broadcast(
        {
            "type": "config",
            "config": bot.config,
            "tts": bot.tts.get_status(),
            "aiStats": bot.get_ai_stats(),
        }
    )
    return {"ok": True}


@app.post("/api/start")
async def start_bot(request: Request):
    body = await _read_json_object(request)
    target_username = str(body.get("target_username") or "").strip()
    if not target_username:
        raise HTTPException(status_code=400, detail="target_username tidak boleh kosong.")
    try:
        await bot.start(target_username)
    except Exception as exc:
        print(f"[API /api/start] Error: {exc}")
        raise HTTPException(status_code=500, detail=f"Gagal menjalankan listener: {exc}")
    return {"status": bot.status}


@app.post("/api/stop")
async def stop_bot():
    try:
        await bot.stop()
    except Exception as exc:
        print(f"[API /api/stop] Error: {exc}")
        raise HTTPException(status_code=500, detail=f"Gagal menghentikan listener: {exc}")
    return {"status": bot.status}


@app.post("/api/manual-reply")
async def manual_reply(request: Request):
    body = await _read_json_object(request)
    message = str(body.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Pesan tidak boleh kosong.")
    try:
        return await bot.send_manual_reply(message)
    except Exception as exc:
        print(f"[API /api/manual-reply] Error: {exc}")
        raise HTTPException(status_code=500, detail=f"Gagal mengirim balasan manual: {exc}")


# --- Endpoint AI Brain ---
@app.post("/api/ai/test")
async def ai_test():
    try:
        return await bot.test_ai()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gagal menguji API AI: {exc}")


@app.post("/api/ai/idle-prompt")
async def ai_idle_prompt(request: Request):
    body = await _read_json_object(request, allow_empty=True)
    topic_hint = str(body.get("topic_hint") or "").strip()
    try:
        return await bot.trigger_idle_prompt(topic_hint=topic_hint)
    except Exception as exc:
        print(f"[API /api/ai/idle-prompt] Error: {exc}")
        raise HTTPException(status_code=500, detail=f"Gagal membuat idle prompt: {exc}")


@app.post("/api/ai/clear-cache")
async def ai_clear_cache():
    return await bot.clear_ai_cache()


@app.post("/api/ai/clear-memory")
async def ai_clear_memory():
    return await bot.clear_ai_memory()


# --- Endpoint TTS Engine ---
@app.get("/api/tts/voices")
async def tts_voices(locale: str = Query(default="id-ID")):
    try:
        voices = await bot.tts.list_voices(locale_prefix=locale)
        return {"voices": voices}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Gagal memuat daftar voice: {exc}")


@app.get("/api/tts/devices")
async def tts_devices():
    return {
        "devices": bot.tts.list_output_devices(),
        "activeDevice": bot.tts.get_status().get("activeDevice", "default"),
    }


@app.post("/api/tts/test")
async def tts_test(request: Request):
    body = await _read_json_object(request, allow_empty=True)
    try:
        await bot.test_tts(
            text=str(body.get("text") or ""),
            voice_id=str(body.get("voice_id") or ""),
            rate=str(body.get("rate") or ""),
            pitch=str(body.get("pitch") or ""),
            output_device=body.get("output_device"),
        )
        return {"ok": True, "tts": bot.tts.get_status()}
    except Exception as exc:
        print(f"[API /api/tts/test] Error: {exc}")
        raise HTTPException(status_code=500, detail=f"Tes suara gagal: {exc}")


@app.post("/api/tts/control")
async def tts_control(request: Request):
    body = await _read_json_object(request)
    action = str(body.get("action") or "").strip()
    if not action:
        raise HTTPException(status_code=400, detail="Field 'action' wajib diisi.")
    try:
        res = bot.control_tts(action, body.get("value"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Kontrol TTS gagal: {exc}")
    await broadcast({"type": "tts_state", "tts": res["tts"]})
    return res


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    connected_clients.add(ws)
    try:
        await ws.send_json(
            {
                "type": "init",
                "config": bot.config,
                **bot.get_runtime_state(),
            }
        )
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        print(f"[WS] Koneksi tertutup karena error: {type(exc).__name__}: {exc}")
    finally:
        connected_clients.discard(ws)


def _wait_for_server(host: str, port: int, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def run_server() -> None:
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    try:
        import webview

        server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, log_level="info"))
        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()

        if not _wait_for_server(HOST, PORT):
            print(f"[Startup] Server belum merespons di http://{HOST}:{PORT}, tetap membuka jendela...")

        try:
            webview.create_window(
                "TikTok Live AI Host Assistant",
                f"http://{HOST}:{PORT}",
                width=1280,
                height=860,
                background_color="#0B1120",
            )
            webview.start()
        except Exception as exc:
            print(f"[Desktop] pywebview tidak tersedia: {exc}")
            print(f"[Desktop] Dashboard tetap berjalan di http://{HOST}:{PORT}")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        finally:
            server.should_exit = True
            server_thread.join(timeout=5)
    except ImportError:
        run_server()