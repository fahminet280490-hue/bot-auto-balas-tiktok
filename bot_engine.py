import asyncio
import json
import math
import os
import shutil
import tempfile
import time
import traceback
import uuid
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from TikTokLive import TikTokLiveClient
from TikTokLive.events import (
    CommentEvent,
    ConnectEvent,
    DisconnectEvent,
    GiftEvent,
    JoinEvent,
)

from ai_brain import (
    clear_cache as clear_ai_cache_fn,
    clear_memory as clear_ai_memory_fn,
    close_clients as close_ai_clients,
    generate_ai_reply,
    generate_event_reply,
    generate_idle_prompt,
    get_stats as get_ai_stats_fn,
    record_host_reply,
    test_connection as test_ai_connection,
)
from filter_queue import AntiSpamRateLimiter, random_delay_seconds, should_respond_to_comment
from playwright_sender import TikTokPlaywrightSender
from tts_engine import TTSEngine

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = str(BASE_DIR / "config.json")


def _safe_float(value: Any, default: float, min_val: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
        return max(min_val, num) if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


class TikTokBotEngine:
    def __init__(self, broadcast_cb: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
        self.broadcast_cb = broadcast_cb
        self._config_broken: bool = False
        self.config: Dict[str, Any] = self.load_config()
        self.status: str = "disconnected"
        self.client: Optional[TikTokLiveClient] = None
        self.sender: Optional[TikTokPlaywrightSender] = None
        self.tts = TTSEngine(on_state_change=self._on_tts_state_change)
        self.rate_limiter = AntiSpamRateLimiter()
        self.reply_queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._listener_task: Optional[asyncio.Task] = None
        self._idle_task: Optional[asyncio.Task] = None
        self._idle_lock = asyncio.Lock()
        self._stopping: bool = False
        self._last_activity_ts: float = time.monotonic()
        self._speaking_text: str = ""
        self.stats = {
            "commentsTotal": 0,
            "commentsIgnored": 0,
            "repliesSent": 0,
            "giftsReceived": 0,
            "viewersJoined": 0,
        }
        self._apply_tts_volume_from_cfg(self._cfg_dict("tts"))

    def _cfg_dict(self, key: str) -> Dict[str, Any]:
        val = self.config.get(key)
        return val if isinstance(val, dict) else {}

    def _apply_tts_volume_from_cfg(self, tts_cfg: Dict[str, Any]) -> None:
        if "volume" in tts_cfg and tts_cfg["volume"] is not None:
            self.tts.set_volume(tts_cfg["volume"])
        if "muted" in tts_cfg and tts_cfg["muted"] is not None:
            self.tts.set_muted(bool(tts_cfg["muted"]))

    @staticmethod
    def _normalize_username(raw: Optional[str]) -> str:
        value = str(raw or "").strip()
        if "tiktok.com/" in value:
            for part in value.split("/"):
                part = part.split("?")[0].strip()
                if part.startswith("@") and len(part) > 1:
                    return part.lstrip("@").strip()
        return value.split("?")[0].strip().lstrip("@").strip()

    @staticmethod
    def _extract_user(event: Any) -> tuple[str, str]:
        user_obj = getattr(event, "user", None)
        unique_id = (
            getattr(user_obj, "unique_id", None)
            or getattr(user_obj, "username", None)
            or "viewer"
        )
        nickname = getattr(user_obj, "nickname", None) or unique_id
        return str(unique_id), str(nickname)

    def get_ai_stats(self) -> Dict[str, Any]:
        return get_ai_stats_fn()

    def get_runtime_state(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "stats": dict(self.stats),
            "aiStats": self.get_ai_stats(),
            "tts": self.tts.get_status(),
            "speakingText": self._speaking_text,
            "queueSize": self.reply_queue.qsize(),
        }

    def load_config(self) -> Dict[str, Any]:
        if not os.path.exists(CONFIG_FILE):
            return {}
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[Config] Gagal membaca {CONFIG_FILE}: {exc}")
            backup_path = f"{CONFIG_FILE}.broken.bak"
            try:
                if os.path.exists(CONFIG_FILE):
                    shutil.copy2(CONFIG_FILE, backup_path)
                    print(f"[Config] Salinan file rusak disimpan ke {backup_path}")
            except OSError:
                pass
            self._config_broken = True
            return {}

    def save_config(self, new_cfg: Dict[str, Any]) -> None:
        if not isinstance(new_cfg, dict):
            raise ValueError("Konfigurasi harus berupa objek JSON.")
        if self._config_broken:
            raise RuntimeError(
                f"File {CONFIG_FILE} sedang bermasalah. Perbaiki syntax JSON-nya lalu restart aplikasi."
            )

        # Tulis atomik agar config.json tidak korup bila aplikasi ditutup mendadak
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix="config_", suffix=".tmp", dir=str(BASE_DIR)
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(new_cfg, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, CONFIG_FILE)
            tmp_path = ""
        finally:
            if tmp_path and os.path.exists(tmp_path):
                with suppress(OSError):
                    os.remove(tmp_path)

        self.config = new_cfg
        self._apply_tts_volume_from_cfg(self._cfg_dict("tts"))

    async def _safe_broadcast(self, payload: Dict[str, Any]) -> None:
        try:
            await self.broadcast_cb(payload)
        except Exception as exc:
            print(f"[Broadcast] Gagal mengirim payload: {type(exc).__name__}: {exc}")

    async def _on_tts_state_change(self, speaking: bool, text: str) -> None:
        self._speaking_text = text if speaking else ""
        await self._safe_broadcast(
            {
                "type": "tts_state",
                "tts": self.tts.get_status(),
                "speakingText": self._speaking_text,
            }
        )

    async def emit_event(
        self, kind: str, username: str, nickname: str, text: str, **extra: Any
    ) -> None:
        payload = {
            "type": "feed_event",
            "event": {
                "id": str(uuid.uuid4()),
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "kind": kind,
                "type": kind,
                "username": username,
                "nickname": nickname,
                "text": text,
                **extra,
            },
            "stats": dict(self.stats),
            "aiStats": self.get_ai_stats(),
            "tts": self.tts.get_status(),
            "speakingText": self._speaking_text,
            "queueSize": self.reply_queue.qsize(),
            "status": self.status,
        }
        await self._safe_broadcast(payload)

    async def start(self, target_username: Optional[str] = None) -> None:
        raw_target = (
            target_username if target_username is not None else self.config.get("target_username")
        )
        username = self._normalize_username(raw_target)
        if not username:
            raise ValueError("Username TikTok target wajib diisi.")

        if target_username is not None and not self._config_broken:
            updated = dict(self.config)
            updated["target_username"] = f"@{username}"
            self.save_config(updated)

        await self.stop(emit_status=False)
        self._stopping = False
        self.reply_queue = asyncio.Queue()
        self._last_activity_ts = time.monotonic()
        self.status = "connecting"

        await self._safe_broadcast(
            {
                "type": "status",
                "status": self.status,
                "stats": dict(self.stats),
                "aiStats": self.get_ai_stats(),
                "tts": self.tts.get_status(),
            }
        )
        await self.emit_event("system", "system", "System", f"Menghubungkan ke live @{username}...")

        self._worker_task = asyncio.create_task(self._queue_worker())
        self._idle_task = asyncio.create_task(self._idle_worker())
        client = TikTokLiveClient(unique_id=f"@{username}")
        self.client = client

        @client.on(ConnectEvent)
        async def on_connect(_: ConnectEvent) -> None:
            if client is not self.client:
                return
            self.status = "connected"
            self._last_activity_ts = time.monotonic()
            print(f"[Listener] Terhubung ke live @{username}")
            await self.emit_event("system", "system", "System", f"Terhubung ke live @{username}")

        @client.on(DisconnectEvent)
        async def on_disconnect(_: DisconnectEvent) -> None:
            if self._stopping or client is not self.client:
                return
            self.status = "reconnecting"
            print(f"[Listener] Koneksi terputus dari @{username}, menunggu reconnect...")
            await self.emit_event(
                "system", "system", "System", "Koneksi terputus, mencoba reconnect..."
            )

        @client.on(CommentEvent)
        async def on_comment(event: CommentEvent) -> None:
            if client is not self.client:
                return
            try:
                user, nick = self._extract_user(event)
                text = str(getattr(event, "comment", "") or "")
                self.stats["commentsTotal"] += 1
                self._last_activity_ts = time.monotonic()
                print(f"[Comment] @{user}: {text}")

                auto_reply = bool(self._cfg_dict("toggles").get("auto_reply_chat", True))
                if not auto_reply:
                    self.stats["commentsIgnored"] += 1
                    await self.emit_event(
                        "comment",
                        user,
                        nick,
                        text,
                        filterStatus="ignored",
                        filterReason="auto_reply_off",
                    )
                    return

                try:
                    decision = should_respond_to_comment(text, self._cfg_dict("filter"))
                    accepted = bool(decision.accepted)
                    reason = str(getattr(decision, "reason", ""))
                except Exception as exc:
                    print(f"[Filter] Error di should_respond_to_comment: {exc}")
                    accepted = False
                    reason = f"filter_error: {exc}"

                if not accepted:
                    self.stats["commentsIgnored"] += 1
                    await self.emit_event(
                        "comment", user, nick, text, filterStatus="ignored", filterReason=reason
                    )
                    return

                try:
                    allowed, limit_reason = self.rate_limiter.can_reply(
                        user, self._cfg_dict("queue")
                    )
                except Exception as exc:
                    print(f"[RateLimiter] Error di can_reply: {exc}")
                    allowed = False
                    limit_reason = f"rate_limit_error: {exc}"

                if not allowed:
                    await self.emit_event(
                        "comment",
                        user,
                        nick,
                        text,
                        filterStatus="rate_limited",
                        filterReason=str(limit_reason),
                    )
                    return

                await self.emit_event(
                    "comment", user, nick, text, filterStatus="queued", filterReason=reason
                )
                await self.reply_queue.put(
                    {"kind": "comment", "username": user, "nickname": nick, "text": text}
                )
            except Exception as exc:
                print(f"[Comment] Error memproses komentar: {exc}")
                traceback.print_exc()
                await self.emit_event("error", "system", "System", f"Error memproses komentar: {exc}")

        @client.on(GiftEvent)
        async def on_gift(event: GiftEvent) -> None:
            if client is not self.client:
                return
            try:
                self.stats["giftsReceived"] += 1
                self._last_activity_ts = time.monotonic()
                user, nick = self._extract_user(event)
                gift_obj = getattr(event, "gift", None)
                gift_name = str(getattr(gift_obj, "name", None) or "Gift")
                count = getattr(event, "repeat_count", 1) or 1
                await self.emit_event(
                    "gift",
                    user,
                    nick,
                    f"Mengirim {count}x {gift_name}",
                    giftName=gift_name,
                    giftCount=count,
                )
                if self._cfg_dict("toggles").get("auto_thanks_gift", True):
                    await self.reply_queue.put(
                        {
                            "kind": "gift",
                            "username": user,
                            "nickname": nick,
                            "gift_name": gift_name,
                            "gift_count": int(count),
                        }
                    )
            except Exception as exc:
                print(f"[Gift] Error memproses gift: {exc}")
                await self.emit_event("error", "system", "System", f"Error memproses gift: {exc}")

        @client.on(JoinEvent)
        async def on_join(event: JoinEvent) -> None:
            if client is not self.client:
                return
            try:
                self.stats["viewersJoined"] += 1
                if self._cfg_dict("toggles").get("auto_welcome_viewer", False):
                    user, nick = self._extract_user(event)
                    await self.reply_queue.put(
                        {"kind": "join", "username": user, "nickname": nick}
                    )
            except Exception as exc:
                print(f"[Join] Error memproses join: {exc}")

        # Jalankan listener lebih dulu agar Playwright tidak menghambat pembacaan komentar
        self._listener_task = asyncio.create_task(self._run_listener(client, username))

        # Inisialisasi Playwright sender secara aman
        session_cfg = self._cfg_dict("session")
        raw_cookies = session_cfg.get("cookies_file") or "tiktok_cookies.json"
        cookies_path = Path(raw_cookies)
        if not cookies_path.is_absolute() and not cookies_path.exists():
            alt = BASE_DIR / raw_cookies
            if alt.exists():
                cookies_path = alt

        if cookies_path.exists():
            sender = TikTokPlaywrightSender(
                cookies_file=str(cookies_path),
                headless=bool(session_cfg.get("headless_browser", True)),
            )
            try:
                await sender.start(username)
                if not self._stopping and self.client is client:
                    self.sender = sender
                else:
                    await sender.stop()
            except Exception as exc:
                await sender.stop()
                print(f"[PlaywrightSender] Gagal start: {exc}")
                await self.emit_event(
                    "error",
                    "system",
                    "System",
                    f"Playwright sender gagal (listener komentar tetap aktif): {exc}",
                )
        else:
            print(
                f"[PlaywrightSender] File cookie tidak ditemukan ({cookies_path}). "
                "Mode baca komentar & TTS tetap aktif."
            )

    async def _run_listener(self, client: TikTokLiveClient, username: str) -> None:
        try:
            print(f"[Listener] Memulai TikTokLiveClient untuk @{username}...")
            result = await client.start()
            if isinstance(result, asyncio.Task):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._stopping or client is not self.client:
                return
            err_msg = f"{type(exc).__name__}: {exc}"
            print(f"[Listener] ERROR: {err_msg}")
            traceback.print_exc()
            self.status = "error"
            await self.emit_event("error", "system", "System", f"Listener gagal: {err_msg}")
        else:
            is_still_connected = bool(getattr(client, "connected", False))
            if (
                not is_still_connected
                and not self._stopping
                and client is self.client
                and self.status != "disconnected"
            ):
                self.status = "disconnected"
                await self.emit_event(
                    "system", "system", "System", f"Sesi listener @{username} berakhir."
                )

    async def _idle_worker(self) -> None:
        try:
            while True:
                await asyncio.sleep(5)
                if self._stopping or self.status != "connected":
                    continue
                if not bool(self._cfg_dict("toggles").get("auto_idle_prompt", False)):
                    continue
                interval = _safe_float(
                    self._cfg_dict("queue").get("idle_interval_sec"),
                    default=90.0,
                    min_val=20.0,
                )
                if (time.monotonic() - self._last_activity_ts) < interval:
                    continue
                if not self.reply_queue.empty() or self.tts.is_speaking or self._idle_lock.locked():
                    continue
                await self.trigger_idle_prompt()
        except asyncio.CancelledError:
            raise

    async def _queue_worker(self) -> None:
        try:
            while True:
                item = await self.reply_queue.get()
                try:
                    delay = random_delay_seconds(self._cfg_dict("queue"))
                    await asyncio.sleep(delay)

                    kind = item.get("kind", "comment")
                    if kind in ("gift", "join"):
                        reply_text = await generate_event_reply(
                            kind,
                            item["username"],
                            self.config,
                            gift_name=item.get("gift_name", ""),
                            gift_count=int(item.get("gift_count", 1) or 1),
                        )
                    elif "direct_reply" in item:
                        reply_text = str(item["direct_reply"]).strip()
                        record_host_reply(reply_text, item["username"])
                    else:
                        reply_text = await generate_ai_reply(
                            item["username"], item["text"], self.config
                        )

                    if not reply_text:
                        continue

                    if self.sender:
                        human_typing = bool(
                            self._cfg_dict("queue").get("human_typing_simulation", True)
                        )
                        sent = await self.sender.send_chat(reply_text, human_typing=human_typing)
                        if not sent:
                            await self.emit_event(
                                "error",
                                "system",
                                "System",
                                f"Gagal mengirim balasan ke @{item['username']} (cek login/selector Playwright).",
                            )
                            continue

                    self.rate_limiter.mark_sent(item["username"])
                    self.stats["repliesSent"] += 1
                    self._last_activity_ts = time.monotonic()
                    await self.emit_event(
                        "reply_ai",
                        "ai_host",
                        "AI Host",
                        reply_text,
                        replyToUsername=item["username"],
                        source=kind,
                    )

                    if self._cfg_dict("toggles").get("auto_tts_voice", False):
                        try:
                            await self.tts.speak(reply_text, self._cfg_dict("tts"))
                        except Exception as tts_exc:
                            print(f"[TTS] Error: {tts_exc}")
                            await self.emit_event(
                                "error", "system", "System", f"TTS gagal: {tts_exc}"
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[QueueWorker] Error: {exc}")
                    await self.emit_event(
                        "error", "system", "System", f"Gagal memproses balasan: {exc}"
                    )
                finally:
                    self.reply_queue.task_done()
        except asyncio.CancelledError:
            raise

    async def send_manual_reply(self, message: str) -> Dict[str, Any]:
        clean_msg = str(message or "").strip()
        if not clean_msg:
            return {"ok": False, "sentToChat": False, "error": "Pesan kosong."}

        self._last_activity_ts = time.monotonic()
        sent_to_chat = True

        if self.sender:
            sent_to_chat = await self.sender.send_chat(clean_msg, human_typing=True)
            if not sent_to_chat:
                await self.emit_event(
                    "error",
                    "system",
                    "System",
                    "Balasan manual gagal terkirim ke chat TikTok (cek cookies/selector).",
                )

        if sent_to_chat:
            record_host_reply(clean_msg)
            self.stats["repliesSent"] += 1
            await self.emit_event("reply_manual", "host_manual", "Host (Manual)", clean_msg)

        if sent_to_chat and self._cfg_dict("toggles").get("auto_tts_voice", False):
            try:
                await self.tts.speak(clean_msg, self._cfg_dict("tts"), interrupt=True)
            except Exception as tts_exc:
                print(f"[TTS] Error: {tts_exc}")
                await self.emit_event("error", "system", "System", f"TTS gagal: {tts_exc}")

        return {
            "ok": sent_to_chat,
            "sentToChat": sent_to_chat,
            "error": "" if sent_to_chat else "Gagal mengirim balasan manual ke chat TikTok.",
        }

    async def trigger_idle_prompt(self, topic_hint: str = "") -> Dict[str, Any]:
        async with self._idle_lock:
            self._last_activity_ts = time.monotonic()
            reply_text = await generate_idle_prompt(self.config, topic_hint=topic_hint)
            if not reply_text:
                return {"ok": False, "message": "", "sentToChat": False, "error": "Prompt kosong."}

            sent_to_chat = True
            if self.sender:
                human_typing = bool(self._cfg_dict("queue").get("human_typing_simulation", True))
                sent_to_chat = await self.sender.send_chat(reply_text, human_typing=human_typing)
                if not sent_to_chat:
                    await self.emit_event(
                        "error",
                        "system",
                        "System",
                        "Idle prompt gagal terkirim ke chat TikTok (cek cookies/selector).",
                    )

            if sent_to_chat:
                self.stats["repliesSent"] += 1
                await self.emit_event(
                    "reply_ai", "ai_host", "AI Host (Idle)", reply_text, source="idle"
                )

            if sent_to_chat and self._cfg_dict("toggles").get("auto_tts_voice", False):
                try:
                    await self.tts.speak(reply_text, self._cfg_dict("tts"))
                except Exception as tts_exc:
                    print(f"[TTS] Error: {tts_exc}")
                    await self.emit_event("error", "system", "System", f"TTS gagal: {tts_exc}")

            return {
                "ok": sent_to_chat,
                "message": reply_text,
                "sentToChat": sent_to_chat,
                "error": "" if sent_to_chat else "Gagal mengirim idle prompt ke chat TikTok.",
            }

    async def test_ai(self) -> Dict[str, Any]:
        result = await test_ai_connection(self.config)
        await self._safe_broadcast(
            {"type": "ai_stats", "aiStats": self.get_ai_stats()}
        )
        return result

    async def clear_ai_cache(self) -> Dict[str, Any]:
        removed = clear_ai_cache_fn()
        ai_stats = self.get_ai_stats()
        await self._safe_broadcast({"type": "ai_stats", "aiStats": ai_stats})
        return {"ok": True, "removed": removed, "aiStats": ai_stats}

    async def clear_ai_memory(self) -> Dict[str, Any]:
        clear_ai_memory_fn()
        ai_stats = self.get_ai_stats()
        await self._safe_broadcast({"type": "ai_stats", "aiStats": ai_stats})
        return {"ok": True, "aiStats": ai_stats}

    async def test_tts(
        self,
        *,
        text: str = "",
        voice_id: str = "",
        rate: str = "",
        pitch: str = "",
        output_device: Optional[str] = None,
    ) -> None:
        tts_cfg = dict(self._cfg_dict("tts"))
        if voice_id.strip():
            tts_cfg["voice_id"] = voice_id.strip()
        if rate.strip():
            tts_cfg["rate"] = rate.strip()
        if pitch.strip():
            tts_cfg["pitch"] = pitch.strip()
        if output_device is not None and str(output_device).strip():
            tts_cfg["output_device"] = str(output_device).strip()
        sample_text = text.strip() or "Halo Kak, ini tes suara AI co-host live!"
        await self.tts.test_voice(sample_text, tts_cfg)

    def control_tts(self, action: str, value: Any = None) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        extra: Dict[str, Any] = {}
        if act == "volume":
            extra["volume"] = self.tts.set_volume(value)
        elif act == "mute":
            extra["muted"] = self.tts.set_muted(bool(value))
        elif act == "toggle_mute":
            extra["muted"] = self.tts.toggle_mute()
        elif act == "pause":
            self.tts.pause()
        elif act == "resume":
            self.tts.resume()
        elif act == "stop":
            self.tts.stop(clear_queue=True)
        elif act == "clear_cache":
            extra["removed"] = self.tts.clear_cache()
        else:
            raise ValueError(f"Aksi TTS tidak dikenal: '{act}'.")
        return {"ok": True, **extra, "tts": self.tts.get_status()}

    async def stop(self, emit_status: bool = True) -> None:
        self._stopping = True
        self.tts.stop(clear_queue=True)

        listener_task = self._listener_task
        worker_task = self._worker_task
        idle_task = self._idle_task
        client = self.client
        sender = self.sender

        self._listener_task = None
        self._worker_task = None
        self._idle_task = None
        self.client = None
        self.sender = None

        if client:
            try:
                await client.disconnect()
            except Exception:
                pass

        for task in (listener_task, worker_task, idle_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        if sender:
            try:
                await sender.stop()
            except Exception as exc:
                print(f"[PlaywrightSender] Gagal stop: {exc}")

        self.status = "disconnected"
        self._stopping = False

        if emit_status:
            await self._safe_broadcast(
                {
                    "type": "status",
                    "status": self.status,
                    "stats": dict(self.stats),
                    "aiStats": self.get_ai_stats(),
                    "tts": self.tts.get_status(),
                }
            )

    async def shutdown(self) -> None:
        await self.stop(emit_status=False)
        self.tts.close()
        await close_ai_clients()