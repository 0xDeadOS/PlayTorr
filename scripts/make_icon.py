"""Генерация мультиразмерной иконки assets/icon.ico для TorrentVideoP."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = PROJECT_ROOT / "assets" / "icon.ico"


def generate_icon(out_path: Path = OUT_PATH) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Тёмно-индиговый скруглённый квадрат
    margin = 12
    draw.rounded_rectangle(
        [margin, margin, size - margin, size - margin],
        radius=54,
        fill=(15, 23, 42, 255),
        outline=(56, 189, 248, 230),
        width=8,
    )

    # Внутреннее градиентное кольцо (имитация несколькими дугами)
    draw.rounded_rectangle(
        [margin + 18, margin + 18, size - margin - 18, size - margin - 18],
        radius=42,
        fill=(22, 33, 58, 255),
    )

    # Голубой треугольник Play
    cx, cy = size // 2 + 8, size // 2
    tri = [
        (cx - 52, cy - 60),
        (cx + 62, cy),
        (cx - 52, cy + 60),
    ]
    draw.polygon(tri, fill=(14, 165, 233, 255))

    # Светлая грань Play
    tri_inner = [
        (cx - 42, cy - 46),
        (cx + 46, cy),
        (cx - 42, cy + 46),
    ]
    draw.polygon(tri_inner, fill=(56, 189, 248, 255))

    # Нижняя полоска-индикатор «прогрузки»
    bar_y = size - 54
    draw.rounded_rectangle([58, bar_y, size - 58, bar_y + 10], radius=5, fill=(51, 65, 85, 255))
    draw.rounded_rectangle([58, bar_y, 152, bar_y + 10], radius=5, fill=(34, 211, 238, 255))

    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    img.save(out_path, format="ICO", sizes=sizes)
    return out_path


if __name__ == "__main__":
    p = generate_icon()
    print(f"Иконка создана: {p}")
