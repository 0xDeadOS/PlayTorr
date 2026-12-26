"""Умные функции плеера (по мотивам Frame Player):
- нормализация языков ISO-639 и подбор дорожек между сериями (match_track / describe_track);
- якоренное распознавание глав для пропуска (skip_kind / skip_label);
- фиксированная лестница скоростей воспроизведения (SPEED_LADDER / step_speed);
- стек отмены ручной перемотки (UndoSeekStack);
- безопасный фоллбэк поиска таймкодов заставок/титров через AniSkip (неблокирующий).
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from typing import Any

# --- Языки и умное сопоставление дорожек ---

LANG_ALIASES: dict[str, str] = {
    "rus": "ru", "ru": "ru", "russian": "ru",
    "eng": "en", "en": "en", "english": "en",
    "jpn": "ja", "ja": "ja", "jp": "ja", "japanese": "ja",
    "ukr": "uk", "uk": "uk", "ukrainian": "uk",
    "deu": "de", "ger": "de", "de": "de", "german": "de",
    "fra": "fr", "fre": "fr", "fr": "fr", "french": "fr",
    "spa": "es", "es": "es", "spanish": "es",
    "ita": "it", "it": "it", "italian": "it",
    "por": "pt", "pt": "pt", "portuguese": "pt",
    "pol": "pl", "pl": "pl", "polish": "pl",
    "kor": "ko", "ko": "ko", "korean": "ko",
    "zho": "zh", "chi": "zh", "zh": "zh", "chinese": "zh",
    "bel": "be", "be": "be",
    "kaz": "kk", "kk": "kk",
    "tur": "tr", "tr": "tr",
    "ara": "ar", "ar": "ar",
    "ces": "cs", "cze": "cs", "cs": "cs",
    "nld": "nl", "dut": "nl", "nl": "nl",
    "swe": "sv", "sv": "sv",
    "fin": "fi", "fi": "fi",
    "nor": "no", "no": "no",
}

LANG_NAMES_RU: dict[str, str] = {
    "ru": "Русский",
    "en": "Английский",
    "ja": "Японский",
    "uk": "Украинский",
    "de": "Немецкий",
    "fr": "Французский",
    "es": "Испанский",
    "it": "Итальянский",
    "pt": "Португальский",
    "pl": "Польский",
    "ko": "Корейский",
    "zh": "Китайский",
    "be": "Белорусский",
    "kk": "Казахский",
    "tr": "Турецкий",
    "ar": "Арабский",
    "cs": "Чешский",
    "nl": "Нидерландский",
    "sv": "Шведский",
    "fi": "Финский",
    "no": "Норвежский",
    "und": "Не указан",
}

MATCH_FLOOR = 60


UNDEFINED_LANGS = {"und", "unk", "unknown", "none", "mul", "zxx"}
_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)


def norm_lang(lang: str | None) -> str | None:
    if not lang:
        return None
    code = str(lang).strip().lower().split("-", 1)[0].split("_", 1)[0]
    if not code or code in UNDEFINED_LANGS:
        return None
    return LANG_ALIASES.get(code, code)


def _title_tokens(title: str | None) -> set[str]:
    if not title:
        return set()
    return {tok.lower() for tok in _TOKEN_RE.findall(title) if len(tok) >= 2}


def lang_display_ru(lang: str | None) -> str:
    code = norm_lang(lang)
    if not code:
        return "Не указан"
    return LANG_NAMES_RU.get(code, code.upper())


def describe_track(track: dict[str, Any], track_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Сохраняет описание дорожки, устойчивое к смене нумерации между сериями."""
    idx = 0
    for i, item in enumerate(track_list):
        if item.get("id") == track.get("id"):
            idx = i
            break
    return {
        "lang": track.get("lang") or track.get("language") or None,
        "title": (track.get("title") or "").strip() or None,
        "codec": (track.get("codec") or "").strip().lower() or None,
        "forced": bool(track.get("forced", False)),
        "index": idx,
    }


def match_track(
    track_list: list[dict[str, Any]],
    wish: dict[str, Any] | str | None,
) -> dict[str, Any] | None:
    """Подбирает наиболее похожую дорожку по языку, названию, кодеку и флагу forced."""
    if not wish or wish == "no" or not isinstance(wish, dict):
        return None

    want_lang = norm_lang(wish.get("lang"))
    want_title = (wish.get("title") or "").strip().lower()
    want_codec = (wish.get("codec") or "").strip().lower()
    want_forced = bool(wish.get("forced", False))
    want_index = int(wish.get("index", 0) or 0)

    best_track: dict[str, Any] | None = None
    best_score = -1

    want_title_tokens = _title_tokens(want_title)
    for idx, track in enumerate(track_list):
        score = 0
        t_lang = norm_lang(track.get("lang") or track.get("language"))
        t_title = (track.get("title") or "").strip().lower()
        t_codec = (track.get("codec") or "").strip().lower()
        t_forced = bool(track.get("forced", False))

        if want_lang and t_lang and want_lang == t_lang:
            score += 100
        if want_title and t_title:
            if want_title == t_title:
                score += 60
            elif want_title_tokens:
                t_tokens = _title_tokens(t_title)
                if t_tokens and (want_title_tokens.issubset(t_tokens) or t_tokens.issubset(want_title_tokens)):
                    score += 60 if (not want_lang and not t_lang) else 45
        if want_codec and t_codec and want_codec == t_codec:
            score += 12
        if want_forced != t_forced:
            score -= 50
        if idx == want_index:
            score += 5

        if score >= MATCH_FLOOR and (best_track is None or score > best_score):
            best_track = track
            best_score = score

    return best_track


# --- Якоренное распознавание глав (точное совпадение со всем названием) ---

SKIP_MAX_WORDS = 5
MPV_UNNAMED = "(unnamed)"

_SKIP_ALTERNATIVES: tuple[tuple[str, str], ...] = (
    (
        "intro",
        r"intro(?:duction)?|opening(?:\s+(?:credits|titles?|sequence|theme|song))?|op\s*\d*"
        r"|main\s+titles?|title\s+sequence|заставка|опенинг|вступление"
        r"|(?:вступительные|начальные)\s+титры",
    ),
    (
        "recap",
        r"re-?cap|previously(?:\s+on(?:\s+.{0,40})?)?|ранее\s+в(?:\s+.{0,40})?"
        r"|в\s+предыдущих\s+сериях?|краткое\s+содержание|рекап",
    ),
    (
        "preview",
        r"(?:next\s+episode\s+)?preview|teaser|next\s+time(?:\s+on(?:\s+.{0,40})?)?"
        r"|анонс|в\s+следующей\s+серии",
    ),
    (
        "trailer",
        r"trailers?|трейлеры?",
    ),
    (
        "credits",
        r"(?:end|ending|final|closing)?\s*credits|ending(?:\s+(?:song|theme))?|outro|ed\s*\d*"
        r"|(?:финальные|заключительные|конечные)?\s*титры|концовка|эндинг",
    ),
    (
        "ad",
        r"ads?|advert(?:isement)?s?|sponsor(?:ed|ship)?|commercials?|реклама|спонсор",
    ),
)

_SKIP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        kind,
        re.compile(
            rf"^\s*(?:\d{{1,2}}\s*[.)\-–—:]\s*)?(?:{alts})\s*[.!…]*\s*$",
            re.IGNORECASE,
        ),
    )
    for kind, alts in _SKIP_ALTERNATIVES
)

SKIP_LABELS: dict[str, str] = {
    "intro": "Пропустить заставку →",
    "recap": "Пропустить рекап →",
    "preview": "Пропустить анонс →",
    "trailer": "Пропустить трейлер →",
    "credits": "Пропустить титры →",
    "ad": "Пропустить рекламу →",
}


def skip_kind(title: str | None) -> str | None:
    """Определяет тип пропускаемой главы строго по полному названию (без ложных подстрок)."""
    if not title:
        return None
    cleaned = title.strip()
    if not cleaned or cleaned == MPV_UNNAMED:
        return None
    if len(cleaned.split()) > SKIP_MAX_WORDS:
        return None
    for kind, pattern in _SKIP_PATTERNS:
        if pattern.match(cleaned):
            return kind
    return None


def skip_label(kind: str | None) -> str:
    if not kind:
        return ""
    return SKIP_LABELS.get(kind, "Пропустить →")


# --- Лестница скоростей ---

SPEED_LADDER: tuple[float, ...] = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0)


def step_speed(current: float, delta: int) -> float:
    """Переход по фиксированной лестнице скоростей вверх/вниз."""
    if delta == 0:
        return current
    if delta > 0:
        for spd in SPEED_LADDER:
            if spd > current + 0.001:
                return spd
        return SPEED_LADDER[-1]
    for spd in reversed(SPEED_LADDER):
        if spd < current - 0.001:
            return spd
    return SPEED_LADDER[0]


# --- Стек отмены ручной перемотки ---

class UndoSeekStack:
    """Хранит предыдущие позиции до ручных перемоток для текущего файла."""

    def __init__(self, max_size: int = 30) -> None:
        self._max_size = max_size
        self._source_key: str | None = None
        self._stack: list[float] = []

    def push(self, source_key: str, pos_sec: float) -> None:
        if not source_key:
            return
        if self._source_key != source_key:
            self._source_key = source_key
            self._stack.clear()
        pos = max(0.0, float(pos_sec))
        if self._stack and abs(self._stack[-1] - pos) < 1.5:
            return
        self._stack.append(pos)
        if len(self._stack) > self._max_size:
            self._stack.pop(0)

    def pop(self, source_key: str) -> float | None:
        if self._source_key != source_key or not self._stack:
            return None
        return self._stack.pop()

    def clear(self) -> None:
        self._source_key = None
        self._stack.clear()


# --- Опциональный фоллбэк глав через открытый API AniSkip ---

_EP_NUM_RE = re.compile(r"(?:s\d+e|ep(?:isode)?[\s._-]*|-\s*)(\d{1,3})\b", re.IGNORECASE)


def lookup_external_skip_segments(filename: str, duration_sec: float, timeout: float = 3.0) -> list[dict[str, Any]]:
    """Неблокирующий поиск таймкодов OP/ED в AniSkip по названию файла и длительности (если глав нет).
    В случае отсутствия совпадений или ошибки сети безопасно возвращает [].
    """
    if not filename or duration_sec <= 60:
        return []
    m = _EP_NUM_RE.search(filename)
    if not m:
        return []
    ep_num = int(m.group(1))
    # Извлекаем очищенное название до тега серии
    clean = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", filename[: m.start()])
    clean = re.sub(r"[._]+", " ", clean).strip(" -_")
    if len(clean) < 2:
        return []

    try:
        # 1. Ищем MAL ID через Jikan API (только название, без хеша файла)
        q = urllib.parse.urlencode({"q": clean, "limit": 1})
        req = urllib.request.Request(
            f"https://api.jikan.moe/v4/anime?{q}",
            headers={"User-Agent": "TorrentVideoP/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        items = data.get("data") or []
        if not items:
            return []
        mal_id = int(items[0]["mal_id"])

        # 2. Запрашиваем сегменты OP/ED у AniSkip
        url = f"https://api.aniskip.com/v2/skip-times/{mal_id}/{ep_num}?types=op&types=ed&types=recap&episodeLength={duration_sec:.1f}"
        req2 = urllib.request.Request(url, headers={"User-Agent": "TorrentVideoP/1.0"})
        with urllib.request.urlopen(req2, timeout=timeout) as resp2:
            skip_data = json.loads(resp2.read().decode("utf-8", errors="replace"))
        if not skip_data.get("found"):
            return []

        results: list[dict[str, Any]] = []
        type_map = {
            "op": ("intro", "Опенинг"),
            "ed": ("credits", "Эндинг"),
            "recap": ("recap", "Рекап"),
        }
        for idx, entry in enumerate(skip_data.get("results") or []):
            s_type = str(entry.get("skipType") or "").lower()
            interval = entry.get("interval") or {}
            start = float(interval.get("startTime", 0.0))
            end = float(interval.get("endTime", 0.0))
            if s_type in type_map and end > start + 5.0 and end <= duration_sec + 3.0:
                kind, title = type_map[s_type]
                results.append(
                    {
                        "index": idx,
                        "start": round(start, 3),
                        "end": round(min(duration_sec, end), 3),
                        "title": title,
                        "raw_title": title,
                        "skip_type": kind,
                        "skip_label": skip_label(kind),
                        "source": "aniskip",
                    }
                )
        results.sort(key=lambda c: c["start"])
        for i, item in enumerate(results):
            item["index"] = i
        return results
    except Exception:
        return []
