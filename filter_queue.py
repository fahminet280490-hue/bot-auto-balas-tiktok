import math
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


EMOJI_PATTERN = re.compile(
    "[\U0001F300-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF\uFE0F\u200D]+",
    flags=re.UNICODE,
)


@dataclass
class FilterDecision:
    accepted: bool
    reason: str
    matched_keyword: Optional[str] = None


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


def _to_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str) and not value.strip():
        return default
    try:
        num = float(value)
        return int(num) if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _to_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str) and not value.strip():
        return default
    try:
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _normalize_keywords(raw_keywords: Any) -> List[str]:
    if isinstance(raw_keywords, str):
        items = re.split(r"[,\n;]+", raw_keywords)
    elif isinstance(raw_keywords, (list, tuple, set)):
        items = raw_keywords
    else:
        return []

    seen = set()
    result: List[str] = []
    for item in items:
        if item is None:
            continue
        kw = str(item).strip().lower()
        if kw and kw not in seen:
            seen.add(kw)
            result.append(kw)
    return result


def strip_emojis_and_symbols(text: str) -> str:
    without_emoji = EMOJI_PATTERN.sub("", str(text or ""))
    cleaned = re.sub(r"[^\w\s?]", "", without_emoji, flags=re.UNICODE)
    cleaned = cleaned.replace("_", "")
    return cleaned.strip()


def should_respond_to_comment(text: str, filter_cfg: Optional[dict]) -> FilterDecision:
    trimmed = str(text or "").strip()
    if not trimmed:
        return FilterDecision(False, "Komentar kosong")

    cfg = _as_dict(filter_cfg)
    ignore_emoji = _to_bool(cfg.get("ignore_emoji_only"), True)
    min_len = max(0, _to_int(cfg.get("min_length"), 4))
    mode = str(cfg.get("mode") or "keywords").strip().lower()
    keywords = _normalize_keywords(cfg.get("keywords"))

    plain = strip_emojis_and_symbols(trimmed)
    if ignore_emoji and len(plain) == 0:
        return FilterDecision(False, "Hanya emoji atau simbol")

    effective_len = len(plain) if ignore_emoji else len(trimmed)
    if effective_len < min_len:
        return FilterDecision(False, f"Terlalu pendek ({effective_len} < {min_len} karakter)")

    lowered = trimmed.lower()

    if mode == "questions_only":
        is_q = "?" in lowered or bool(
            re.search(
                r"\b(apa|siapa|kapan|dimana|di\s+mana|berapa|gimana|bagaimana|kenapa|kok|bisa|cara|spill|ready)\b",
                lowered,
            )
        )
        return (
            FilterDecision(True, "Terdeteksi sebagai pertanyaan")
            if is_q
            else FilterDecision(False, "Bukan pertanyaan (Mode Tanya Jawab)")
        )

    if mode == "keywords":
        for kw in keywords:
            if kw in lowered:
                return FilterDecision(True, f'Cocok kata kunci "{kw}"', kw)
        if "?" in lowered:
            return FilterDecision(True, "Mengandung tanda tanya (?)")
        if not keywords:
            return FilterDecision(False, "Daftar kata kunci masih kosong")
        return FilterDecision(False, "Tidak cocok kata kunci target")

    return FilterDecision(True, "Lolos filter komentar valid")


class AntiSpamRateLimiter:
    def __init__(self) -> None:
        self.user_last_replied: Dict[str, float] = {}
        self.hourly_timestamps: List[float] = []

    def can_reply(self, username: str, queue_cfg: Optional[dict]) -> Tuple[bool, str]:
        cfg = _as_dict(queue_cfg)
        now = time.time()
        one_hour_ago = now - 3600.0
        self.hourly_timestamps = [ts for ts in self.hourly_timestamps if ts >= one_hour_ago]

        max_per_hour = max(0, _to_int(cfg.get("max_replies_per_hour"), 90))
        if len(self.hourly_timestamps) >= max_per_hour:
            return False, f"Batas aman {max_per_hour} balasan/jam tercapai"

        clean_user = str(username or "").strip().lstrip("@").lower()
        cooldown = max(0.0, _to_float(cfg.get("user_cooldown_sec"), 20.0))

        # Bersihkan entri user lama agar memori tidak membengkak pada sesi live panjang
        if len(self.user_last_replied) > 500:
            expire_before = now - max(cooldown, 3600.0)
            self.user_last_replied = {
                u: ts for u, ts in self.user_last_replied.items() if ts >= expire_before
            }

        last_ts = self.user_last_replied.get(clean_user)
        if last_ts is not None and (now - last_ts) < cooldown:
            rem = int(cooldown - (now - last_ts)) + 1
            return False, f"Cooldown @{clean_user} ({rem}s tersisa)"

        return True, "Aman dikirim"

    def mark_sent(self, username: str) -> None:
        clean_user = str(username or "").strip().lstrip("@").lower()
        if not clean_user:
            return
        now = time.time()
        self.user_last_replied[clean_user] = now
        self.hourly_timestamps.append(now)


def random_delay_seconds(queue_cfg: Optional[dict]) -> float:
    cfg = _as_dict(queue_cfg)
    min_d = max(1.0, _to_float(cfg.get("min_delay_sec"), 3.0))
    max_d = max(min_d, _to_float(cfg.get("max_delay_sec"), 7.0))
    return round(random.uniform(min_d, max_d), 2)