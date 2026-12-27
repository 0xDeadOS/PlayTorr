"""Очистка названий релизов и форматирование меток серий."""

from __future__ import annotations

import re

from backend.torrent_manager import VIDEO_EXTENSIONS, extract_episode_key

_STRIP_EXTS = VIDEO_EXTENSIONS | {".torrent"}

_SQUARE_BRACKETS_RE = re.compile(r"\[[^\]]*\]")

_QUALITY_TOKEN = (
    r"(?:2160p|1440p|1080p|1080i|720p|576p|480p|360p|4k|8k|uhd"
    r"|web-?dl|web-?rip|web|blu-?ray|bd-?rip|bd-?remux|br-?rip"
    r"|dvd-?rip|dvd|hd-?rip|hdtv|pdtv|sat-?rip|tv-?rip|remux"
    r"|x264|x265|h\.?264|h\.?265|hevc|avc|av1|xvid|divx|vp9|mpeg-?[24]"
    r"|hdr10\+?|hdr|dv|dolby[\s._-]*vision|sdr|10-?bit|8-?bit"
    r"|aac|ac-?3|e-?ac-?3|eac3|ddp(?:5\.1|2\.0|7\.1)?|dd(?:5\.1|2\.0)?|dts(?:-hd)?|truehd|atmos|flac|opus|mp3|vorbis|pcm"
    r"|proper|repack|internal|extended|unrated|remastered|imax|multi|rus|eng|sub)"
)

_PAREN_RE = re.compile(r"\(([^)]*)\)")
_TECH_ONLY_RE = re.compile(
    rf"^(?:[\s._\-/,+&]|{_QUALITY_TOKEN}|\d+(?:\.\d+)?ch?|[257]\.[01])+$",
    re.IGNORECASE,
)

# Поиск маркеров серии (согласован с extract_episode_key)
_EP_CUT_RE = re.compile(
    r"(?:"
    r"(?:s\d{1,2}[\s._-]*e\d{1,3}|(?<!\d)\d{1,2}x\d{1,3}(?!\d))"
    r"|(?:(?<=^)|(?<=[\s._\-]))(?:ep(?:isode)?|серия|e)[\s._-]*\d{1,3}(?!\d)"
    r"|(?:^|[\s._])-\s*\d{1,3}(?:v\d+)?(?=$|[\s._\-])"
    r"|#\d{1,3}(?!\d)"
    r")",
    re.IGNORECASE,
)

# Первая метка качества/источника/кодека/аудио как отдельное слово/токен
_QUALITY_CUT_RE = re.compile(
    rf"(?:(?<=^)|(?<=[\s._\-,;:|])){_QUALITY_TOKEN}(?=$|[\s._\-,;:|])",
    re.IGNORECASE,
)

_EDGE_TRIM_CHARS = " \t\r\n-–—|:;,._"


def _strip_known_extension(text: str) -> str:
    dot_idx = text.rfind(".")
    if dot_idx > 0:
        ext = text[dot_idx:].lower()
        if ext in _STRIP_EXTS:
            return text[:dot_idx]
    return text


def _drop_tech_parens(match: re.Match[str]) -> str:
    inner = match.group(1).strip()
    if not inner:
        return " "
    if _TECH_ONLY_RE.match(inner):
        return " "
    return match.group(0)


def pretty_title(raw: str) -> tuple[str, int | None, int | None]:
    """Превращает сырое имя файла или раздачи в (название, сезон, серия).

    Если очистить название не удалось, возвращает исходное имя без расширения.
    """
    text = str(raw or "").strip()
    if not text:
        return ("", None, None)

    base = _strip_known_extension(text)
    fallback = base.strip() or text

    ep_key = extract_episode_key(base)
    season: int | None = ep_key[0] if ep_key is not None else None
    episode: int | None = ep_key[1] if ep_key is not None else None

    # Убираем релиз-группы и теги в квадратных скобках, а также технические (...)
    cleaned = _SQUARE_BRACKETS_RE.sub(" ", base)
    cleaned = _PAREN_RE.sub(_drop_tech_parens, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # Если найдена серия, обрезаем начиная с маркера серии
    if ep_key is not None:
        m_ep = _EP_CUT_RE.search(cleaned)
        if m_ep is not None:
            cleaned = cleaned[: m_ep.start()]

    # Обрезаем начиная с первой метки качества/кодека/аудио
    m_q = _QUALITY_CUT_RE.search(cleaned)
    if m_q is not None:
        cleaned = cleaned[: m_q.start()]

    # Заменяем точки и подчёркивания на пробелы, убираем мусор по краям
    cleaned = cleaned.replace(".", " ").replace("_", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(_EDGE_TRIM_CHARS)

    if not cleaned:
        return (fallback, season, episode)
    return (cleaned, season, episode)


def format_episode_label(season: int | None, episode: int | None) -> str:
    """Форматирует подпись серии в виде «Сезон N · серия M» или «Серия M»."""
    if season is not None and episode is not None:
        return f"Сезон {season} · серия {episode}"
    if episode is not None:
        return f"Серия {episode}"
    return ""
