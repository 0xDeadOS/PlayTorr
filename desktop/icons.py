"""Векторные SVG-иконки для TorrentVideoP (рендеринг через QtSvg с HiDPI-масштабированием)."""

from __future__ import annotations

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

# Все иконки используют единый viewBox 24x24 и шаблон {c} для подстановки цвета.
ICONS: dict[str, str] = {
    "play": (
        '<svg viewBox="0 0 24 24" fill="none">'
        '<path d="M7.5 5.2c0-.9.98-1.45 1.75-.98l10.2 6.8a1.15 1.15 0 0 1 0 1.96l-10.2 6.8'
        'c-.77.47-1.75-.08-1.75-.98V5.2z" fill="{c}"/>'
        "</svg>"
    ),
    "pause": (
        '<svg viewBox="0 0 24 24" fill="none">'
        '<rect x="6" y="4.5" width="4.4" height="15" rx="1.6" fill="{c}"/>'
        '<rect x="13.6" y="4.5" width="4.4" height="15" rx="1.6" fill="{c}"/>'
        "</svg>"
    ),
    "skip_prev": (
        '<svg viewBox="0 0 24 24" fill="none">'
        '<rect x="5" y="5" width="2.4" height="14" rx="1.2" fill="{c}"/>'
        '<path d="M18.5 6.1c0-.86-.94-1.38-1.68-.93L9.4 10.97a1.2 1.2 0 0 0 0 2.06l7.42 5.8'
        'c.74.45 1.68-.07 1.68-.93V6.1z" fill="{c}"/>'
        "</svg>"
    ),
    "skip_next": (
        '<svg viewBox="0 0 24 24" fill="none">'
        '<path d="M5.5 6.1c0-.86.94-1.38 1.68-.93l7.42 5.8a1.2 1.2 0 0 1 0 2.06l-7.42 5.8'
        'c-.74.45-1.68-.07-1.68-.93V6.1z" fill="{c}"/>'
        '<rect x="16.6" y="5" width="2.4" height="14" rx="1.2" fill="{c}"/>'
        "</svg>"
    ),
    "rewind_10": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/>'
        '<path d="M3 3v5h5"/>'
        "</svg>"
    ),
    "forward_10": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M21 12a9 9 0 1 1-3-6.7L21 8"/>'
        '<path d="M21 3v5h-5"/>'
        "</svg>"
    ),
    "volume_high": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M11 5L6.5 9H3.5a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h3L11 19V5z" fill="{c}" fill-opacity="0.18"/>'
        '<path d="M15.4 8.6a4.8 4.8 0 0 1 0 6.8"/>'
        '<path d="M18.3 5.8a8.8 8.8 0 0 1 0 12.4"/>'
        "</svg>"
    ),
    "volume_low": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M11 5L6.5 9H3.5a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h3L11 19V5z" fill="{c}" fill-opacity="0.18"/>'
        '<path d="M15.4 8.6a4.8 4.8 0 0 1 0 6.8"/>'
        "</svg>"
    ),
    "volume_mute": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M11 5L6.5 9H3.5a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h3L11 19V5z" fill="{c}" fill-opacity="0.12"/>'
        '<path d="M21 9l-6 6"/>'
        '<path d="M15 9l6 6"/>'
        "</svg>"
    ),
    "audio": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M4 13a8 8 0 0 1 16 0"/>'
        '<rect x="3" y="13" width="4" height="6.5" rx="2"/>'
        '<rect x="17" y="13" width="4" height="6.5" rx="2"/>'
        "</svg>"
    ),
    "subtitles": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="2.5" y="5" width="19" height="14" rx="3"/>'
        '<path d="M7 12h4"/>'
        '<path d="M14 12h3"/>'
        '<path d="M7 15.5h6"/>'
        '<path d="M16 15.5h1"/>'
        "</svg>"
    ),
    "chapters": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M8 6h12"/>'
        '<path d="M8 12h12"/>'
        '<path d="M8 18h12"/>'
        '<circle cx="4" cy="6" r="1.2" fill="{c}" stroke="none"/>'
        '<circle cx="4" cy="12" r="1.2" fill="{c}" stroke="none"/>'
        '<circle cx="4" cy="18" r="1.2" fill="{c}" stroke="none"/>'
        "</svg>"
    ),
    "episodes": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="3" y="4.5" width="18" height="4.2" rx="1.5"/>'
        '<rect x="3" y="10.8" width="18" height="4.2" rx="1.5"/>'
        '<rect x="3" y="17.1" width="12" height="3.2" rx="1.4"/>'
        "</svg>"
    ),
    "fullscreen": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M4 9V5a1 1 0 0 1 1-1h4"/>'
        '<path d="M15 4h4a1 1 0 0 1 1 1v4"/>'
        '<path d="M20 15v4a1 1 0 0 1-1 1h-4"/>'
        '<path d="M9 20H5a1 1 0 0 1-1-1v-4"/>'
        "</svg>"
    ),
    "fullscreen_exit": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9 4v4a1 1 0 0 1-1 1H4"/>'
        '<path d="M20 9h-4a1 1 0 0 1-1-1V4"/>'
        '<path d="M15 20v-4a1 1 0 0 1 1-1h4"/>'
        '<path d="M4 15h4a1 1 0 0 1 1 1v4"/>'
        "</svg>"
    ),
    "settings": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        'a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09'
        'a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06'
        'a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09'
        'a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06'
        'a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09'
        'a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06'
        'a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09'
        'a1.65 1.65 0 0 0-1.51 1z"/>'
        "</svg>"
    ),
    "back": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M15 18l-6-6 6-6"/>'
        "</svg>"
    ),
    "close": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M18 6L6 18"/>'
        '<path d="M6 6l12 12"/>'
        "</svg>"
    ),
    "fast_forward": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2.2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M5 7l5 5-5 5"/>'
        '<path d="M13 7l5 5-5 5"/>'
        "</svg>"
    ),
    "file_torrent": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M14 2.5H7a2 2 0 0 0-2 2v15a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7.5L14 2.5z"/>'
        '<path d="M14 2.5v5h5"/>'
        '<path d="M12 11v6"/>'
        '<path d="M9.5 14.5L12 17l2.5-2.5"/>'
        "</svg>"
    ),
    "folder_video": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="2.5" y="5" width="19" height="14" rx="2.5"/>'
        '<path d="M10 9.5l5 2.5-5 2.5v-5z" fill="{c}" stroke="none"/>'
        "</svg>"
    ),
    "brand_play": (
        '<svg viewBox="0 0 24 24" fill="none">'
        '<rect x="1.5" y="1.5" width="21" height="21" rx="6" fill="{c}" fill-opacity="0.16" '
        'stroke="{c}" stroke-width="1.6"/>'
        '<path d="M9.4 7.8c0-.7.78-1.14 1.38-.77l6.2 4.2a.9.9 0 0 1 0 1.54l-6.2 4.2'
        'c-.6.37-1.38-.07-1.38-.77V7.8z" fill="{c}"/>'
        "</svg>"
    ),
    "trash": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 6h18"/>'
        '<path d="M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2"/>'
        '<path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>'
        '<path d="M10 11v6"/>'
        '<path d="M14 11v6"/>'
        "</svg>"
    ),
    "check": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2.4" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M20 6L9 17l-5-5"/>'
        "</svg>"
    ),
    "speed": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 14l4-4"/>'
        '<path d="M3.34 19a10 10 0 1 1 17.32 0"/>'
        '<circle cx="12" cy="14" r="1.4" fill="{c}" stroke="none"/>'
        "</svg>"
    ),
    "magnet": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M6 15V9a6 6 0 0 1 12 0v6"/>'
        '<path d="M10 15V9a2 2 0 0 1 4 0v6"/>'
        '<path d="M6 15h4v4H6z"/>'
        '<path d="M14 15h4v4h-4z"/>'
        "</svg>"
    ),
    "folder_open": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v1"/>'
        '<path d="M3 10h18l-1.6 7.5a2 2 0 0 1-2 1.5H6.6a2 2 0 0 1-2-1.5L3 10z"/>'
        "</svg>"
    ),
    "restart": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/>'
        '<path d="M3 3v5h5"/>'
        "</svg>"
    ),
    "clipboard": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="5" y="4.5" width="14" height="16.5" rx="2.2"/>'
        '<path d="M9 4.5V3.5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1"/>'
        '<path d="M9 11h6"/>'
        '<path d="M9 15h4"/>'
        "</svg>"
    ),
    "camera": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M4 8.5A2 2 0 0 1 6 6.5h2.2l1.4-2h4.8l1.4 2H18a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2z"/>'
        '<circle cx="12" cy="13" r="3.4"/>'
        "</svg>"
    ),
    "info": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="9"/>'
        '<path d="M12 11v5"/>'
        '<circle cx="12" cy="7.8" r="0.8" fill="{c}" stroke="none"/>'
        "</svg>"
    ),
    "pin": (
        '<svg viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 17v4"/>'
        '<path d="M8 4h8l-1.2 5.5L17 12v1.5H7V12l2.2-2.5L8 4z"/>'
        "</svg>"
    ),
    "more": (
        '<svg viewBox="0 0 24 24" fill="none">'
        '<circle cx="5.5" cy="12" r="1.7" fill="{c}"/>'
        '<circle cx="12" cy="12" r="1.7" fill="{c}"/>'
        '<circle cx="18.5" cy="12" r="1.7" fill="{c}"/>'
        "</svg>"
    ),
}

_PIXMAP_CACHE: dict[tuple[str, int, str, float], QPixmap] = {}
_ICON_CACHE: dict[tuple[str, int, str, str, str], QIcon] = {}


def svg_pixmap(name: str, size: int = 18, color: str = "#eef2f7", dpr: float = 2.0) -> QPixmap:
    """Рендерит SVG-иконку в HiDPI QPixmap с кэшированием."""
    key = (name, size, color, dpr)
    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached

    template = ICONS[name]
    svg_bytes = QByteArray(template.format(c=color).encode("utf-8"))
    renderer = QSvgRenderer(svg_bytes)

    px_size = max(1, int(round(size * dpr)))
    pixmap = QPixmap(px_size, px_size)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter)
    painter.end()

    pixmap.setDevicePixelRatio(dpr)
    _PIXMAP_CACHE[key] = pixmap
    return pixmap


def svg_icon(
    name: str,
    size: int = 18,
    color: str = "#e2e8f0",
    active_color: str = "#ffffff",
    disabled_color: str = "#475569",
) -> QIcon:
    """Создаёт QIcon для состояний Normal, Active и Disabled с кэшированием."""
    key = (name, size, color, active_color, disabled_color)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    icon = QIcon()
    normal_pm = svg_pixmap(name, size=size, color=color)
    active_pm = svg_pixmap(name, size=size, color=active_color)
    disabled_pm = svg_pixmap(name, size=size, color=disabled_color)

    icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(active_pm, QIcon.Mode.Active, QIcon.State.Off)
    icon.addPixmap(active_pm, QIcon.Mode.Selected, QIcon.State.Off)
    icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.Off)

    _ICON_CACHE[key] = icon
    return icon
