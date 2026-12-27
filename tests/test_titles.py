"""Тесты очистки названий релизов и сборки модели истории."""

from __future__ import annotations

from pathlib import Path

from backend.titles import format_episode_label, pretty_title
from desktop.history_panel import build_history_entries


def test_pretty_title_standard_episode() -> None:
    assert pretty_title("Show.S01E03.1080p.WEB-DL.mkv") == ("Show", 1, 3)


def test_pretty_title_anime_group_and_brackets() -> None:
    assert pretty_title("[Group] Title - 05 [1080p].mkv") == ("Title", None, 5)


def test_pretty_title_movie_with_year() -> None:
    assert pretty_title("The.Matrix.1999.1080p.BluRay.x265.mkv") == ("The Matrix 1999", None, None)
    assert pretty_title("Interstellar (2014) 2160p WEB-DL.mkv") == ("Interstellar (2014)", None, None)


def test_pretty_title_russian_names() -> None:
    assert pretty_title("Слово.пацана.S01E04.1080p.WEB-DL.mkv") == ("Слово пацана", 1, 4)
    assert pretty_title("Брат.1997.1080p.WEB-DL.mkv") == ("Брат 1997", None, None)
    assert pretty_title("[LostFilm] Во все тяжкие - Серия 03 [720p].mkv") == ("Во все тяжкие", None, 3)


def test_pretty_title_empty_and_whitespace() -> None:
    assert pretty_title("") == ("", None, None)
    assert pretty_title("   ") == ("", None, None)


def test_pretty_title_fallback_when_unrecognized() -> None:
    assert pretty_title("[Group] [1080p].mkv") == ("[Group] [1080p]", None, None)
    assert pretty_title("1080p.WEB-DL.x265.mkv") == ("1080p.WEB-DL.x265", None, None)
    assert pretty_title("S01E03.mkv") == ("S01E03", 1, 3)


def test_format_episode_label() -> None:
    assert format_episode_label(1, 3) == "Сезон 1 · серия 3"
    assert format_episode_label(None, 5) == "Серия 5"
    assert format_episode_label(None, None) == ""


def test_build_history_entries_clean_titles_and_legacy_kind(tmp_path: Path) -> None:
    movie_file = tmp_path / "The.Matrix.1999.1080p.BluRay.x265.mkv"
    movie_file.write_bytes(b"\x00" * 16)

    items = [
        {
            "info_hash": "local:old_movie",
            "name": movie_file.name,
            "magnet_or_source": str(movie_file),
            "position_sec": 120.0,
            "duration_sec": 600.0,
            "updated_at": 100.0,
            # source_kind отсутствует — проверка совместимости со старым state.json
        },
        {
            "info_hash": "a" * 40,
            "name": "Show.2024.1080p.WEB-DL",
            "episode_name": "Show.S02E05.1080p.WEB-DL.mkv",
            "magnet_or_source": "magnet:?xt=urn:btih:" + "a" * 40,
            "source_kind": "magnet",
            "position_sec": 300.0,
            "duration_sec": 1800.0,
            "updated_at": 200.0,
        },
        {
            "info_hash": "b" * 40,
            "name": "Done.Movie.2020.1080p.mkv",
            "magnet_or_source": "magnet:?xt=urn:btih:" + "b" * 40,
            "source_kind": "magnet",
            "position_sec": 990.0,
            "duration_sec": 1000.0,
            "completed": True,
            "updated_at": 999.0,
        },
    ]

    entries = build_history_entries(items, resolve_torrent_copy=lambda _item: None)
    assert len(entries) == 3

    # Незавершённые выше просмотренных, внутри — по updated_at убыванию
    assert entries[0]["item"]["info_hash"] == "a" * 40
    assert entries[0]["display_title"] == "Show 2024"
    assert entries[0]["season"] == 2
    assert entries[0]["episode"] == 5
    assert "Сезон 2 · серия 5" in entries[0]["subtitle"]
    assert entries[0]["raw_title"] == "Show.2024.1080p.WEB-DL"
    assert "Show.S02E05.1080p.WEB-DL.mkv" in entries[0]["tooltip_title"]

    assert entries[1]["kind"] == "local"
    assert entries[1]["display_title"] == "The Matrix 1999"
    assert entries[1]["tooltip_title"] == movie_file.name

    assert entries[2]["item"]["info_hash"] == "b" * 40
    assert entries[2]["is_done"] is True
    assert entries[2]["display_title"] == "Done Movie 2020"


def test_build_history_entries_groups_local_series(tmp_path: Path) -> None:
    show_dir = tmp_path / "My.Show.1080p"
    show_dir.mkdir()
    ep1 = show_dir / "My.Show.S01E01.1080p.mkv"
    ep2 = show_dir / "My.Show.S01E02.1080p.mkv"
    ep1.write_bytes(b"\x00" * 16)
    ep2.write_bytes(b"\x00" * 16)

    items = [
        {
            "info_hash": "local:ep1",
            "name": ep1.name,
            "magnet_or_source": str(ep1),
            "source_kind": "local",
            "position_sec": 60.0,
            "duration_sec": 1200.0,
            "updated_at": 100.0,
        },
        {
            "info_hash": "local:ep2",
            "name": ep2.name,
            "magnet_or_source": str(ep2),
            "source_kind": "local",
            "position_sec": 90.0,
            "duration_sec": 1200.0,
            "updated_at": 200.0,
        },
    ]

    entries = build_history_entries(items, resolve_torrent_copy=lambda _item: None)
    assert len(entries) == 1
    ent = entries[0]
    assert ent["display_title"] == "My Show"
    assert "Сезон 1 · серия 2" in ent["subtitle"]
    assert "2 сер." in ent["subtitle"]
    assert set(ent["grouped_local_keys"]) == {"local:ep1", "local:ep2"}
    assert ent["tooltip_title"] == str(show_dir.resolve())
