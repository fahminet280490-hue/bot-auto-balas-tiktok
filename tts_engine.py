import asyncio
import hashlib
import math
import os
import re
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    import pygame
except ImportError:
    pygame = None

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CACHE_DIR = BASE_DIR / ".tts_cache"
EMOJI_PATTERN = re.compile(
    "[\U0001F300-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF\uFE0F\u200D]+",
    flags=re.UNICODE,
)


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "ya", "on"}:
            return True
        if lowered in {"false", "0", "no", "tidak", "off", ""}:
            return False
    return default


def _to_int(value: Any, default: int, min_val: int = 0, max_val: int = 10000) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
        if not math.isfinite(num):
            return default
        return max(min_val, min(max_val, int(num)))
    except (TypeError, ValueError, OverflowError):
        return default


def _to_float(value: Any, default: float, min_val: float = 0.0, max_val: float = 120.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
        if not math.isfinite(num):
            return default
        return max(min_val, min(max_val, num))
    except (TypeError, ValueError, OverflowError):
        return default


def _normalize_rate(value: Any, default: str = "+5%") -> str:
    raw = str(value or "").strip()
    if not raw:
        return default
    if re.fullmatch(r"[+-]\d+%", raw):
        return raw
    if re.fullmatch(r"\d+%", raw):
        return f"+{raw}"
    print(f"[TTS] Format rate '{raw}' tidak valid (contoh: '+5%'), memakai '{default}'.")
    return default


def _normalize_pitch(value: Any, default: str = "+0Hz") -> str:
    raw = str(value or "").strip()
    if not raw:
        return default
    if re.fullmatch(r"[+-]\d+Hz", raw, flags=re.IGNORECASE):
        return f"{raw[:-2]}Hz"
    if re.fullmatch(r"\d+Hz", raw, flags=re.IGNORECASE):
        return f"+{raw[:-2]}Hz"
    print(f"[TTS] Format pitch '{raw}' tidak valid (contoh: '+0Hz'), memakai '{default}'.")
    return default


def _normalize_volume(value: Any, default: float = 1.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    is_percent_str = False
    raw = value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        if stripped.endswith("%"):
            is_percent_str = True
            stripped = stripped[:-1].strip()
        raw = stripped
    try:
        num = float(raw)
        if not math.isfinite(num):
            return default
    except (TypeError, ValueError):
        return default

    if is_percent_str or num > 1.0:
        num /= 100.0
    return max(0.0, min(1.0, num))


def _normalize_device_name(value: Any) -> Optional[str]:
    raw = str(value or "").strip()
    if not raw or raw.lower() == "default":
        return None
    return raw


def _normalize_fallback_voices(value: Any, primary_voice: str) -> List[str]:
    if isinstance(value, str):
        items = [v.strip() for v in re.split(r"[,\n;]+", value)]
    elif isinstance(value, (list, tuple, set)):
        items = [str(v).strip() for v in value if v is not None]
    else:
        return []

    seen = {primary_voice.lower()}
    result: List[str] = []
    for item in items:
        if item and item.lower() not in seen:
            seen.add(item.lower())
            result.append(item)
    return result


def _clean_text_for_tts(
    text: str,
    *,
    strip_emoji: bool = True,
    max_chars: int = 280,
    pronunciation_map: Optional[Dict[str, str]] = None,
) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""

    # Hapus URL, tag HTML, dan format markdown agar tidak dibacakan aneh
    cleaned = re.sub(r"https?://\S+|www\.\S+", " ", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = re.sub(r"@([A-Za-z0-9_.]+)", r"\1", cleaned)
    cleaned = re.sub(r"[*_`~#>|]+", " ", cleaned)

    if strip_emoji:
        cleaned = EMOJI_PATTERN.sub(" ", cleaned)

    # Kamus pelafalan kustom (prioritaskan frasa terpanjang)
    if isinstance(pronunciation_map, dict) and pronunciation_map:
        sorted_items = sorted(
            (
                (str(k).strip(), str(v).strip())
                for k, v in pronunciation_map.items()
                if k is not None and str(k).strip()
            ),
            key=lambda kv: len(kv[0]),
            reverse=True,
        )
        for src, dst in sorted_items:
            pattern = re.compile(rf"(?<!\w){re.escape(src)}(?!\w)", flags=re.IGNORECASE)
            cleaned = pattern.sub(lambda _, replacement=dst: replacement, cleaned)

    # Rapikan tanda baca berulang & spasi ganda
    cleaned = re.sub(r"([!?.,])\1+", r"\1", cleaned)
    cleaned = re.sub(r"\s+([!?.,])", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if max_chars > 0 and len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        last_space = cut.rfind(" ")
        cleaned = (cut[:last_space] if last_space >= int(max_chars * 0.6) else cut).rstrip(" ,;:-")

    return cleaned


class TTSEngine:
    def __init__(
        self,
        *,
        cache_dir: Optional[str | Path] = None,
        on_state_change: Optional[Callable[[bool, str], Any]] = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._mixer_lock = threading.RLock()
        self._current_stop_event: Optional[threading.Event] = None
        self._current_synth_task: Optional[asyncio.Task] = None
        self._queue: Optional[asyncio.Queue] = None
        self._queue_worker_task: Optional[asyncio.Task] = None

        self._warned_no_audio = False
        self._audio_ready = False
        self._requested_device: Optional[str] = None
        self._active_device: Optional[str] = None

        self._volume: float = 1.0
        self._last_cfg_volume: Optional[float] = None
        self._muted: bool = False
        self._last_cfg_muted: Optional[bool] = None
        self._paused: bool = False
        self._is_speaking: bool = False
        self._last_voice: str = "id-ID-GadisNeural"
        self._last_error: str = ""
        self._cache_enabled: bool = True
        self._default_cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self._state_cb = on_state_change
        self._voices_cache: Optional[List[Dict[str, str]]] = None

        self._ensure_audio()

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def is_paused(self) -> bool:
        return self._paused

    def _emit_state(self, speaking: bool, text: str = "") -> None:
        self._is_speaking = speaking
        if not self._state_cb:
            return
        try:
            result = self._state_cb(speaking, text)
            if asyncio.iscoroutine(result):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(result)
                except RuntimeError:
                    result.close()
        except Exception as exc:
            print(f"[TTS] Error pada callback state: {exc}")

    def list_output_devices(self) -> List[str]:
        if pygame is None:
            return []
        with self._mixer_lock:
            try:
                import pygame._sdl2.audio as sdl2_audio
            except Exception:
                return []
            try:
                if not pygame.mixer.get_init():
                    pygame.mixer.init()
                devices = sdl2_audio.get_audio_device_names(False)
                return [str(d) for d in devices] if devices else []
            except Exception:
                return []

    def _resolve_device_name(self, requested: Optional[str]) -> Optional[str]:
        if not requested:
            return None
        available = self.list_output_devices()
        if not available:
            return requested
        req_lower = requested.lower()
        for dev in available:
            if dev.lower() == req_lower:
                return dev
        for dev in available:
            if req_lower in dev.lower():
                return dev
        print(f"[TTS] Device audio '{requested}' tidak ditemukan. Memakai output default sistem.")
        return None

    def _ensure_audio(self, requested_device: Any = ..., force_reinit: bool = False) -> bool:
        if pygame is None:
            self._audio_ready = False
            if not self._warned_no_audio:
                print("[TTS] Peringatan: Library 'pygame'/'pygame-ce' belum terpasang. Output suara dinonaktifkan.")
                self._warned_no_audio = True
            return False

        with self._mixer_lock:
            device_changed = False
            if requested_device is not ...:
                normalized_req = _normalize_device_name(requested_device)
                if normalized_req != self._requested_device:
                    self._requested_device = normalized_req
                    device_changed = True

            if pygame.mixer.get_init() and not device_changed and not force_reinit:
                self._audio_ready = True
                return True

            if pygame.mixer.get_init():
                try:
                    pygame.mixer.music.stop()
                except Exception:
                    pass
                try:
                    pygame.mixer.quit()
                except Exception:
                    pass

            resolved = self._resolve_device_name(self._requested_device)
            try:
                if resolved:
                    pygame.mixer.init(devicename=resolved)
                    self._active_device = resolved
                    print(f"[TTS] Output audio diarahkan ke: {resolved}")
                else:
                    pygame.mixer.init()
                    self._active_device = None
                self._audio_ready = True
                self._warned_no_audio = False
                return True
            except Exception as exc:
                if resolved:
                    print(f"[TTS] Gagal memakai device '{resolved}' ({exc}), mencoba output default...")
                    try:
                        pygame.mixer.init()
                        self._active_device = None
                        self._audio_ready = True
                        self._warned_no_audio = False
                        return True
                    except Exception as fallback_exc:
                        exc = fallback_exc

                self._audio_ready = False
                self._last_error = str(exc)
                if not self._warned_no_audio:
                    print(f"[TTS] Peringatan: Perangkat audio belum siap ({exc}). Output suara dilewati.")
                    self._warned_no_audio = True
                return False

    def set_volume(self, volume: Any) -> float:
        self._volume = _normalize_volume(volume, default=self._volume)
        if pygame is not None:
            with self._mixer_lock:
                try:
                    if pygame.mixer.get_init():
                        pygame.mixer.music.set_volume(0.0 if self._muted else self._volume)
                except Exception:
                    pass
        return self._volume

    def set_muted(self, muted: bool) -> bool:
        self._muted = bool(muted)
        if pygame is not None:
            with self._mixer_lock:
                try:
                    if pygame.mixer.get_init():
                        pygame.mixer.music.set_volume(0.0 if self._muted else self._volume)
                except Exception:
                    pass
        return self._muted

    def toggle_mute(self) -> bool:
        return self.set_muted(not self._muted)

    def pause(self) -> None:
        if pygame is None:
            return
        with self._mixer_lock:
            try:
                if pygame.mixer.get_init() and pygame.mixer.music.get_busy():
                    pygame.mixer.music.pause()
                    self._paused = True
            except Exception:
                pass

    def resume(self) -> None:
        if pygame is None:
            return
        with self._mixer_lock:
            try:
                if pygame.mixer.get_init() and self._paused:
                    pygame.mixer.music.unpause()
                    self._paused = False
            except Exception:
                pass

    def get_status(self) -> Dict[str, Any]:
        return {
            "audioReady": self._audio_ready,
            "isSpeaking": self._is_speaking,
            "isPaused": self._paused,
            "volume": round(self._volume, 2),
            "muted": self._muted,
            "activeDevice": self._active_device or "default",
            "cacheEnabled": self._cache_enabled,
            "lastVoice": self._last_voice,
            "lastError": self._last_error,
        }

    def _resolve_cache_dir(self, tts_cfg: dict) -> Path:
        raw_dir = str(tts_cfg.get("cache_dir") or "").strip()
        if not raw_dir:
            return self._default_cache_dir
        path = Path(raw_dir)
        return path if path.is_absolute() else (BASE_DIR / path)

    @staticmethod
    def _cache_key(text: str, voice: str, rate: str, pitch: str) -> str:
        digest = hashlib.sha256(f"{text}|{voice}|{rate}|{pitch}".encode("utf-8")).hexdigest()
        return f"{digest}.mp3"

    @staticmethod
    def _remove_file(path: str) -> None:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    @staticmethod
    def _prune_cache(cache_dir: Path, max_files: int, exclude_path: Optional[Path] = None) -> None:
        if max_files <= 0 or not cache_dir.exists():
            return
        try:
            files = [
                p
                for p in cache_dir.glob("*.mp3")
                if not p.name.endswith(".tmp.mp3") and (exclude_path is None or p != exclude_path)
            ]
            if len(files) <= max_files:
                return
            files.sort(key=lambda p: p.stat().st_mtime)
            to_delete = len(files) - max_files
            for path in files[:to_delete]:
                try:
                    path.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def clear_cache(self, cache_dir: Optional[str | Path] = None) -> int:
        target_dir = Path(cache_dir) if cache_dir else self._default_cache_dir
        if not target_dir.exists():
            return 0
        removed = 0
        for path in target_dir.glob("*.mp3"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    async def list_voices(self, locale_prefix: str = "id-ID", force_refresh: bool = False) -> List[Dict[str, str]]:
        if edge_tts is None:
            raise RuntimeError("Library 'edge-tts' belum terpasang.")
        if self._voices_cache is None or force_refresh:
            raw_voices = await edge_tts.list_voices()
            parsed: List[Dict[str, str]] = []
            for item in raw_voices or []:
                if not isinstance(item, dict):
                    continue
                parsed.append(
                    {
                        "short_name": str(item.get("ShortName") or ""),
                        "gender": str(item.get("Gender") or ""),
                        "locale": str(item.get("Locale") or ""),
                        "friendly_name": str(item.get("FriendlyName") or ""),
                    }
                )
            self._voices_cache = parsed

        prefix = str(locale_prefix or "").strip().lower()
        if not prefix:
            return list(self._voices_cache)
        return [v for v in self._voices_cache if v["locale"].lower().startswith(prefix)]

    def _clear_pending_queue(self) -> None:
        if self._queue is None:
            return
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                break

    def stop(self, clear_queue: bool = True) -> None:
        if clear_queue:
            self._clear_pending_queue()
        if self._current_stop_event is not None:
            self._current_stop_event.set()
        if self._current_synth_task is not None and not self._current_synth_task.done():
            self._current_synth_task.cancel()
        if pygame is not None:
            with self._mixer_lock:
                self._paused = False
                try:
                    if pygame.mixer.get_init():
                        pygame.mixer.music.stop()
                except Exception:
                    pass

    def close(self) -> None:
        self.stop(clear_queue=True)
        if self._queue_worker_task is not None and not self._queue_worker_task.done():
            self._queue_worker_task.cancel()
            self._queue_worker_task = None
        if pygame is not None:
            with self._mixer_lock:
                try:
                    if pygame.mixer.get_init():
                        pygame.mixer.quit()
                except Exception:
                    pass
        self._audio_ready = False

    def _play_file(self, path: str, stop_event: threading.Event, delete_after_play: bool) -> None:
        try:
            with self._mixer_lock:
                if stop_event.is_set() or not self._audio_ready or not pygame or not pygame.mixer.get_init():
                    return
                self._paused = False
                pygame.mixer.music.load(path)
                pygame.mixer.music.set_volume(0.0 if self._muted else self._volume)
                pygame.mixer.music.play()

            # Polling dilakukan di luar _mixer_lock agar stop/pause/volume responsif
            while not stop_event.is_set():
                with self._mixer_lock:
                    if not pygame.mixer.get_init():
                        break
                    busy = pygame.mixer.music.get_busy()
                    paused = self._paused
                if not busy and not paused:
                    break
                if stop_event.wait(0.08):
                    break
        finally:
            with self._mixer_lock:
                self._paused = False
                if pygame is not None and pygame.mixer.get_init():
                    try:
                        pygame.mixer.music.stop()
                    except Exception:
                        pass
                    if hasattr(pygame.mixer.music, "unload"):
                        try:
                            pygame.mixer.music.unload()
                        except Exception:
                            pass
            if delete_after_play:
                self._remove_file(path)

    async def _synthesize_with_retry(
        self,
        *,
        text: str,
        voices: List[str],
        rate: str,
        pitch: str,
        tmp_path: str,
        timeout_sec: float,
        retries: int,
        stop_event: threading.Event,
    ) -> Tuple[bool, str]:
        last_exc: Optional[BaseException] = None

        for voice in voices:
            for attempt in range(retries + 1):
                if stop_event.is_set():
                    return False, ""

                communicate = edge_tts.Communicate(
                    text=text,
                    voice=voice,
                    rate=rate,
                    pitch=pitch,
                )
                synth_task = asyncio.create_task(communicate.save(tmp_path))
                self._current_synth_task = synth_task
                try:
                    await asyncio.wait_for(synth_task, timeout=timeout_sec)
                except asyncio.CancelledError:
                    curr = asyncio.current_task()
                    if not synth_task.done():
                        synth_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await synth_task
                    if stop_event.is_set() and (curr is None or curr.cancelling() == 0):
                        return False, ""
                    stop_event.set()
                    raise
                except asyncio.TimeoutError:
                    last_exc = RuntimeError(f"Timeout ({timeout_sec:.0f}s) mengunduh audio ({voice}).")
                    if not synth_task.done():
                        synth_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await synth_task
                except Exception as exc:
                    last_exc = exc
                finally:
                    if self._current_synth_task is synth_task:
                        self._current_synth_task = None

                if stop_event.is_set():
                    return False, ""

                if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
                    return True, voice

                if last_exc is None:
                    last_exc = RuntimeError(f"edge-tts menghasilkan file audio kosong ({voice}).")

                if attempt < retries:
                    backoff = min(0.5 * (2 ** attempt), 3.0)
                    await asyncio.sleep(backoff)

        raise RuntimeError(f"Semua percobaan edge-tts gagal. Error terakhir: {last_exc}")

    async def speak(
        self,
        text: str,
        tts_cfg: Optional[dict] = None,
        *,
        interrupt: bool = False,
    ) -> None:
        cfg = _as_dict(tts_cfg)

        # Terapkan volume/mute dari config hanya jika nilainya berubah dari sebelumnya
        if "volume" in cfg and cfg["volume"] is not None:
            cfg_vol = _normalize_volume(cfg["volume"], default=self._volume)
            if cfg_vol != self._last_cfg_volume:
                self._last_cfg_volume = cfg_vol
                self.set_volume(cfg_vol)
        if "muted" in cfg and cfg["muted"] is not None:
            cfg_muted = _to_bool(cfg["muted"], default=self._muted)
            if cfg_muted != self._last_cfg_muted:
                self._last_cfg_muted = cfg_muted
                self.set_muted(cfg_muted)

        clean_text = _clean_text_for_tts(
            text,
            strip_emoji=_to_bool(cfg.get("strip_emoji"), True),
            max_chars=_to_int(cfg.get("max_chars"), default=280, min_val=0, max_val=2000),
            pronunciation_map=cfg.get("pronunciation_map"),
        )
        if not clean_text:
            return

        if self._muted or self._volume <= 0.0:
            return

        if interrupt:
            self.stop(clear_queue=False)

        if not self._ensure_audio(cfg.get("output_device") if "output_device" in cfg else ...):
            return

        voice = str(cfg.get("voice_id") or "").strip() or "id-ID-GadisNeural"
        fallback_voices = _normalize_fallback_voices(cfg.get("fallback_voices"), voice)
        voices_to_try = [voice, *fallback_voices]
        rate = _normalize_rate(cfg.get("rate"), default="+5%")
        pitch = _normalize_pitch(cfg.get("pitch"), default="+0Hz")
        timeout_sec = _to_float(cfg.get("timeout_sec"), default=20.0, min_val=5.0, max_val=60.0)
        retries = _to_int(cfg.get("retries"), default=2, min_val=0, max_val=5)

        enable_cache = _to_bool(cfg.get("enable_cache"), True)
        max_cache_files = _to_int(cfg.get("max_cache_files"), default=80, min_val=10, max_val=500)
        self._cache_enabled = enable_cache

        cache_dir = self._resolve_cache_dir(cfg)
        cache_path = cache_dir / self._cache_key(clean_text, voice, rate, pitch)

        async with self._lock:
            stop_event = threading.Event()
            self._current_stop_event = stop_event
            tmp_path = ""
            play_path = ""
            delete_after_play = True
            play_started = False

            try:
                if enable_cache and cache_path.exists() and cache_path.stat().st_size > 0:
                    try:
                        os.utime(cache_path, None)
                    except OSError:
                        pass
                    play_path = str(cache_path)
                    delete_after_play = False
                    self._last_voice = voice
                else:
                    if edge_tts is None:
                        raise RuntimeError("Library 'edge-tts' belum terpasang.")

                    if enable_cache:
                        cache_dir.mkdir(parents=True, exist_ok=True)
                        fd, tmp_path = tempfile.mkstemp(
                            prefix="tts_", suffix=".tmp.mp3", dir=str(cache_dir)
                        )
                    else:
                        fd, tmp_path = tempfile.mkstemp(prefix="tts_", suffix=".mp3")
                    os.close(fd)

                    ok, used_voice = await self._synthesize_with_retry(
                        text=clean_text,
                        voices=voices_to_try,
                        rate=rate,
                        pitch=pitch,
                        tmp_path=tmp_path,
                        timeout_sec=timeout_sec,
                        retries=retries,
                        stop_event=stop_event,
                    )
                    if not ok or stop_event.is_set():
                        return

                    self._last_voice = used_voice
                    # Hanya simpan ke cache bila voice utama berhasil agar fallback tidak menimpa cache
                    if enable_cache and used_voice == voice:
                        try:
                            os.replace(tmp_path, cache_path)
                            tmp_path = ""
                            play_path = str(cache_path)
                            delete_after_play = False
                            self._prune_cache(cache_dir, max_cache_files, exclude_path=cache_path)
                        except OSError:
                            play_path = tmp_path
                            delete_after_play = True
                    else:
                        play_path = tmp_path
                        delete_after_play = True

                if stop_event.is_set():
                    return

                self._last_error = ""
                play_started = True
                self._emit_state(True, clean_text)
                await asyncio.to_thread(self._play_file, play_path, stop_event, delete_after_play)
            except asyncio.CancelledError:
                stop_event.set()
                raise
            except Exception as exc:
                self._last_error = str(exc)
                raise
            finally:
                if play_started:
                    self._emit_state(False, "")
                if self._current_stop_event is stop_event:
                    self._current_stop_event = None
                if tmp_path and (not play_started or play_path != tmp_path):
                    self._remove_file(tmp_path)

    def enqueue(
        self,
        text: str,
        tts_cfg: Optional[dict] = None,
        *,
        interrupt: bool = False,
    ) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue()
        if interrupt:
            self.stop(clear_queue=True)
        self._queue.put_nowait((text, tts_cfg))
        if self._queue_worker_task is None or self._queue_worker_task.done():
            self._queue_worker_task = asyncio.create_task(self._queue_worker())

    async def _queue_worker(self) -> None:
        assert self._queue is not None
        try:
            while True:
                text, tts_cfg = await self._queue.get()
                try:
                    await self.speak(text, tts_cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[TTS Queue] Gagal memutar audio: {exc}")
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise

    async def test_voice(
        self,
        text: str = "Halo Kak, ini tes suara AI co-host live!",
        tts_cfg: Optional[dict] = None,
    ) -> None:
        await self.speak(text, tts_cfg, interrupt=True)