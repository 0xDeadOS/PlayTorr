"""Тесты декодирования кодировок субтитров и числового сопоставления серий."""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.torrent_manager import (
    decode_subtitle_bytes,
    extract_episode_key,
    match_subtitles_for_video,
)


def test_decode_subtitle_utf16_le_with_bom() -> None:
    sample = "1\n00:00:01,000 --> 00:00:03,000\nПривет, мир!\n"
    raw = sample.encode("utf-16")  # UTF-16 LE BOM на Windows / Python
    assert decode_subtitle_bytes(raw) == sample


def test_decode_subtitle_utf16_be_with_bom() -> None:
    sample = "1\n00:00:01,000 --> 00:00:03,000\nТестовые субтитры\n"
    raw = b"\xfe\xff" + sample.encode("utf-16-be")
    assert decode_subtitle_bytes(raw) == sample


def test_decode_subtitle_utf8_bom_and_plain() -> None:
    sample = "Привет UTF-8!"
    assert decode_subtitle_bytes(sample.encode("utf-8-sig")) == sample
    assert decode_subtitle_bytes(sample.encode("utf-8")) == sample


def test_decode_subtitle_cp1251() -> None:
    sample = "Проверка кодировки CP1251"
    assert decode_subtitle_bytes(sample.encode("cp1251")) == sample


def test_extract_episode_key_formats() -> None:
    assert extract_episode_key("show.s01e02.1080p") == (1, 2)
    assert extract_episode_key("show s01 e02") == (1, 2)
    assert extract_episode_key("Show.S1.E2.WEB-DL") == (1, 2)
    assert extract_episode_key("Show 1x02") == (1, 2)
    assert extract_episode_key("Show Ep 05") == (None, 5)
    assert extract_episode_key("Сериал Серия 7") == (None, 7)
    assert extract_episode_key("[SubGroup] Anime Title - 05 [1080p]") == (None, 5)
    assert extract_episode_key("[SubGroup] Anime Title - 05v2 (10bit)") == (None, 5)
    assert extract_episode_key("Movie.2024.1080p.x265.10bit.5.1") is None


def test_match_subtitles_for_video_numeric_and_anime() -> None:
    subs = [
        {"stem": "show s01 e02.ru", "name": "show s01 e02.ru.srt"},
        {"stem": "show s01 e03.ru", "name": "show s01 e03.ru.srt"},
        {"stem": "Anime Title - 05", "name": "Anime Title - 05.ass"},
        {"stem": "Anime Title - 06", "name": "Anime Title - 06.ass"},
    ]

    m1 = match_subtitles_for_video("show.s01e02.1080p", subs, total_videos=12)
    assert [x["name"] for x in m1] == ["show s01 e02.ru.srt"]

    m2 = match_subtitles_for_video("[SubGroup] Anime Title - 05 [1080p]", subs, total_videos=12)
    assert [x["name"] for x in m2] == ["Anime Title - 05.ass"]
