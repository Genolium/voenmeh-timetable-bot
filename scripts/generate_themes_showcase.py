"""Генерирует общую и пораздельные превью-витрины тем расписания.

Создаёт:
- bot/media/themes_showcase.jpg (общая витрина всех 27 тем для гейта подписки)
- bot/media/themes_showcase_new.jpg (раздел «Новинки»)
- bot/media/themes_showcase_art.jpg (раздел «Арт и сезоны»)
- bot/media/themes_showcase_tech.jpg (раздел «Инженерия и IT»)
- bot/media/themes_showcase_base.jpg (раздел «База и стиль»)
- bot/media/themes_showcase_cozy.jpg (раздел «Уют и учёба»)

Внутри каждой витрины: новинки идут первыми, далее существующие темы по убыванию популярности.
"""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import re
import sys
from pathlib import Path

from PIL import Image
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.i18n import i18n  # noqa: E402
from core.image_generator import generate_schedule_image, shutdown_image_generator  # noqa: E402
from core.themes import THEME_CATEGORIES, THEMES, ThemeMeta, get_themes_by_category, get_themes_sorted  # noqa: E402

FEATURED_META: dict[str, tuple[str, str, str]] = {
    "winter": (
        "рождественские огни, снег и морозное утро на Неве",
        "Нечётная неделя · Рождественский вечер",
        "Чётная неделя · Морозное утро",
    ),
    "dune": (
        "закат и звёздная ночь Арракиса с неоново-синим акцентом",
        "Нечётная неделя · Закат Арракиса",
        "Чётная неделя · Ночь Арракиса",
    ),
    "ghost": (
        "строгий швейцарский постер в стиле Ghost Engine 404",
        "Нечётная неделя · Editorial Paper",
        "Чётная неделя · Editorial Noir",
    ),
}

# Спецификации раскладок: (featured_ids, columns, canvas_width)
CATEGORY_LAYOUTS: dict[str, tuple[tuple[str, ...], int, int]] = {
    "all": (("winter", "dune"), 5, 2400),
    "new": (("winter", "dune"), 4, 2160),
    "art": ((), 3, 2048),
    "tech": ((), 4, 2160),
    "base": (("ghost",), 3, 2048),
    "cozy": ((), 3, 2048),
}

SAMPLE_SCHEDULE = {
    "Понедельник": [
        {
            "subject": "ФИЗИКА (лаб)",
            "time": "9:00 - 10:30",
            "start_time_raw": "09:00",
            "end_time_raw": "10:30",
            "room": "322",
            "teachers": "Иванов И.И.",
        },
        {
            "subject": "СИСТЕМНОЕ ПРОГРАММНОЕ ОБЕСПЕЧЕНИЕ",
            "time": "10:50 - 12:20",
            "start_time_raw": "10:50",
            "end_time_raw": "12:20",
            "room": "325*",
            "teachers": "Сидорова А.В.",
        },
        {
            "subject": "ОСНОВЫ СИСТЕМНОГО АНАЛИЗА (пр)",
            "time": "12:40 - 14:10",
            "start_time_raw": "12:40",
            "end_time_raw": "14:10",
            "room": "259",
            "teachers": "Кузнецов Д.С.",
        },
        {
            "subject": "ТЕОРЕТИЧЕСКАЯ ЭЛЕКТРОТЕХНИКА",
            "time": "14:55 - 16:25",
            "start_time_raw": "14:55",
            "end_time_raw": "16:25",
            "room": "429",
            "teachers": "",
        },
    ],
    "Вторник": [
        {
            "subject": "МАТЕМАТИКА (лек)",
            "time": "9:00 - 10:30",
            "start_time_raw": "09:00",
            "end_time_raw": "10:30",
            "room": "101",
            "teachers": "Смирнов В.Г.",
        },
    ],
    "Среда": [
        {
            "subject": "ХИМИЯ (лаб)",
            "time": "10:50 - 12:20",
            "start_time_raw": "10:50",
            "end_time_raw": "12:20",
            "room": "201",
            "teachers": "Орлова Е.Н.",
        },
    ],
    "Четверг": [],
    "Пятница": [
        {
            "subject": "АЛГОРИТМЫ И СТРУКТУРЫ ДАННЫХ (лаб)",
            "time": "12:40 - 14:10",
            "start_time_raw": "12:40",
            "end_time_raw": "14:10",
            "room": "301",
            "teachers": "Волков А.А.",
        },
    ],
    "Суббота": [],
}


def _strip_leading_emoji(title: str) -> str:
    return re.sub(r"^[^\wА-Яа-яЁё]+", "", title).strip()


def _build_showcase_html(
    *,
    title: str,
    subtitle: str,
    themes: tuple[ThemeMeta, ...],
    odd_uris: dict[str, str],
    even_uris: dict[str, str],
    labels: dict[str, str],
    featured_ids: tuple[str, ...],
    columns: int,
    width: int,
) -> str:
    featured_set = set(featured_ids)
    featured_blocks = []
    for feat_id in featured_ids:
        if feat_id not in odd_uris or feat_id not in even_uris:
            continue
        desc, odd_sub, even_sub = FEATURED_META[feat_id]
        safe_label = html_lib.escape(labels[feat_id], quote=True)
        featured_blocks.append(
            f"""
  <section class="featured featured-{feat_id}">
    <div class="featured-head">
      <div class="featured-title-wrap">
        <span class="badge-new">NEW</span>
        <span class="featured-title">{safe_label}</span>
        <span class="featured-desc">{html_lib.escape(desc)}</span>
      </div>
    </div>
    <div class="featured-grid">
      <div class="featured-card">
        <div class="featured-thumb"><img src="{odd_uris[feat_id]}" alt="{safe_label} Odd"></div>
        <div class="featured-sub">{html_lib.escape(odd_sub)}</div>
      </div>
      <div class="featured-card">
        <div class="featured-thumb"><img src="{even_uris[feat_id]}" alt="{safe_label} Even"></div>
        <div class="featured-sub">{html_lib.escape(even_sub)}</div>
      </div>
    </div>
  </section>"""
        )

    grid_themes = [t for t in themes if t.id not in featured_set]
    cards_html = "\n".join(
        f"""
        <div class="tile{' tile-new' if meta.is_new else ''}">
          <div class="thumb"><img src="{odd_uris[meta.id]}" alt="{html_lib.escape(labels[meta.id], quote=True)}"></div>
          <div class="caption">
            <span class="idx">{idx:02d}</span>
            <span class="name">{html_lib.escape(labels[meta.id])}</span>
            {'<span class="pill-new">NEW</span>' if meta.is_new else ''}
          </div>
        </div>"""
        for idx, meta in enumerate(grid_themes, start=1)
    )

    name_size = 24 if columns <= 3 else (21 if columns == 4 else 19)
    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: {width}px;
    background: radial-gradient(circle at 18% 0%, #1c2440 0%, #0f1320 48%, #080a10 100%);
    color: #f4f6fb;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Inter', sans-serif;
    padding: 44px 52px 52px;
  }}
  header {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin-bottom: 28px;
  }}
  h1 {{ font-size: 48px; font-weight: 700; letter-spacing: -0.02em; color: #ffffff; }}
  .sub {{ font-size: 22px; color: #9aa8c4; font-weight: 500; }}
  .featured {{
    background: linear-gradient(135deg, rgba(24, 58, 102, 0.34) 0%, rgba(16, 36, 66, 0.24) 55%, rgba(245, 180, 48, 0.14) 100%);
    border: 1.5px solid rgba(186, 220, 255, 0.30);
    border-radius: 26px;
    padding: 20px 22px 22px;
    margin-bottom: 24px;
    box-shadow: 0 24px 48px rgba(0, 0, 0, 0.45);
  }}
  .featured-dune {{
    background: linear-gradient(135deg, rgba(120, 66, 28, 0.30) 0%, rgba(28, 18, 12, 0.32) 55%, rgba(14, 165, 233, 0.18) 100%);
    border-color: rgba(246, 202, 141, 0.30);
  }}
  .featured-ghost {{
    background: linear-gradient(
      135deg,
      rgba(225, 29, 46, 0.20) 0%,
      rgba(20, 20, 24, 0.46) 55%,
      rgba(245, 242, 235, 0.10) 100%
    );
    border-color: rgba(255, 59, 71, 0.36);
  }}
  .featured-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 14px;
    padding: 0 4px;
  }}
  .featured-title-wrap {{ display: flex; align-items: center; gap: 14px; }}
  .badge-new {{
    background: linear-gradient(135deg, #0284c7 0%, #38bdf8 55%, #f59e0b 100%);
    color: #ffffff;
    font-size: 15px;
    font-weight: 800;
    letter-spacing: 0.08em;
    padding: 5px 13px;
    border-radius: 999px;
  }}
  .featured-title {{ font-size: 29px; font-weight: 700; color: #ffffff; letter-spacing: -0.01em; }}
  .featured-desc {{ font-size: 20px; color: #cbd5e1; }}
  .featured-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 22px; }}
  .featured-card {{
    background: rgba(10, 14, 24, 0.48);
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 18px;
    padding: 10px 10px 12px;
  }}
  .featured-thumb {{ border-radius: 12px; overflow: hidden; aspect-ratio: 4 / 3; background: #141824; }}
  .featured-thumb img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .featured-sub {{ margin-top: 10px; padding: 0 6px; font-size: 18px; font-weight: 600; color: #e2e8f0; }}
  .grid {{
    display: grid;
    grid-template-columns: repeat({columns}, 1fr);
    gap: 24px;
    margin-top: 4px;
  }}
  .tile {{
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.09);
    border-radius: 18px;
    padding: 12px 12px 14px;
    box-shadow: 0 16px 30px rgba(0, 0, 0, 0.40);
  }}
  .tile-new {{
    border-color: rgba(56, 189, 248, 0.32);
    background: rgba(56, 189, 248, 0.055);
  }}
  .thumb {{ border-radius: 11px; overflow: hidden; aspect-ratio: 4 / 3; background: #141824; }}
  .thumb img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .caption {{ display: flex; align-items: center; gap: 9px; margin-top: 11px; padding: 0 4px; }}
  .idx {{ font-family: ui-monospace, 'SFMono-Regular', Menlo, monospace; font-size: 16px; font-weight: 600; color: #7c8aa8; }}
  .name {{
    font-size: {name_size}px;
    font-weight: 600;
    color: #f1f5f9;
    letter-spacing: -0.01em;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .pill-new {{
    margin-left: auto;
    font-size: 12px;
    font-weight: 800;
    letter-spacing: 0.06em;
    color: #0b192c;
    background: #38bdf8;
    padding: 3px 8px;
    border-radius: 999px;
    flex-shrink: 0;
  }}
</style>
</head>
<body>
  <header>
    <h1>{html_lib.escape(title)}</h1>
    <div class="sub">{html_lib.escape(subtitle)}</div>
  </header>
  {"".join(featured_blocks)}
  <main class="grid">
    {cards_html}
  </main>
</body>
</html>"""


def _save_showcase_jpeg(tmp_png: Path, output_jpg: Path, max_width: int = 1800, max_bytes: int = 480 * 1024) -> None:
    """Сохраняет JPEG-витрину с адаптивным качеством/шириной строго ниже лимита pre-commit (500 KB)."""
    with Image.open(tmp_png) as raw:
        img = raw.convert("RGB")
        if img.width > max_width:
            img = img.resize((max_width, int(img.height * max_width / img.width)), Image.Resampling.LANCZOS)
        for scale in (1.0, 0.88):
            candidate = (
                img
                if scale == 1.0
                else img.resize((int(img.width * scale), int(img.height * scale)), Image.Resampling.LANCZOS)
            )
            for quality in (84, 78, 72, 66):
                candidate.save(output_jpg, "JPEG", quality=quality, optimize=True, progressive=True)
                if output_jpg.stat().st_size < max_bytes:
                    return
    raise RuntimeError(f"Showcase image {output_jpg.name} exceeds {max_bytes} bytes")


async def build_all_showcases(renders_dir: Path, media_dir: Path) -> None:
    renders_dir.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)

    odd_uris: dict[str, str] = {}
    even_uris: dict[str, str] = {}
    labels: dict[str, str] = {}

    needed_even = set(FEATURED_META.keys())
    public_themes = tuple(meta for meta in THEMES if not meta.is_secret)

    # 1. Рендерим каждую публичную тему 1 раз (плюс чётную неделю для spotlight-тем)
    for meta in public_themes:
        out_png = renders_dir / f"{meta.id}_odd.png"
        ok = await generate_schedule_image(
            schedule_data=SAMPLE_SCHEDULE,
            week_type="Нечётная неделя",
            group="О735Б",
            output_path=str(out_png),
            user_theme=meta.id,
            lang="ru",
            week_key="odd",
        )
        if not ok:
            raise RuntimeError(f"Failed to render theme {meta.id}")
        labels[meta.id] = _strip_leading_emoji(i18n.get(meta.name_key, lang="ru"))
        odd_uris[meta.id] = f"data:image/png;base64,{base64.b64encode(out_png.read_bytes()).decode('ascii')}"

        if meta.id in needed_even:
            even_png = renders_dir / f"{meta.id}_even.png"
            ok_even = await generate_schedule_image(
                schedule_data=SAMPLE_SCHEDULE,
                week_type="Чётная неделя",
                group="О735Б",
                output_path=str(even_png),
                user_theme=meta.id,
                lang="ru",
                week_key="even",
            )
            if not ok_even:
                raise RuntimeError(f"Failed to render even theme {meta.id}")
            even_uris[meta.id] = f"data:image/png;base64,{base64.b64encode(even_png.read_bytes()).decode('ascii')}"

    # 2. Собираем общую витрину + 5 пораздельных витрин (без секретных тем)
    jobs: list[tuple[str, str, str, tuple[ThemeMeta, ...], Path]] = [
        (
            "all",
            "Темы расписания",
            f"{len(public_themes)} стилей · сначала новинки, затем по популярности",
            tuple(t for t in get_themes_sorted() if not t.is_secret),
            media_dir / "themes_showcase.jpg",
        )
    ]
    for cat in THEME_CATEGORIES:
        if cat.id not in CATEGORY_LAYOUTS:
            continue
        cat_themes = tuple(t for t in get_themes_by_category(cat.id) if not t.is_secret)
        cat_label = _strip_leading_emoji(i18n.get(cat.name_key, lang="ru"))
        subtitle = f"{len(cat_themes)} стилей · новинки и популярные · чётная и нечётная недели"
        jobs.append(
            (
                cat.id,
                f"Темы: {cat_label}",
                subtitle,
                cat_themes,
                media_dir / f"themes_showcase_{cat.id}.jpg",
            )
        )

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            for layout_key, title, subtitle, themes_tuple, output_jpg in jobs:
                featured_ids, columns, width = CATEGORY_LAYOUTS[layout_key]
                html = _build_showcase_html(
                    title=title,
                    subtitle=subtitle,
                    themes=themes_tuple,
                    odd_uris=odd_uris,
                    even_uris=even_uris,
                    labels=labels,
                    featured_ids=featured_ids,
                    columns=columns,
                    width=width,
                )
                page = await browser.new_page(viewport={"width": width, "height": 200})
                try:
                    await page.set_content(html, wait_until="load")
                    content_h = await page.evaluate("() => Math.ceil(document.body.getBoundingClientRect().height)")
                    await page.set_viewport_size({"width": width, "height": max(200, int(content_h))})
                    tmp_png = renders_dir / f"showcase_{layout_key}_raw.png"
                    await page.screenshot(path=str(tmp_png), full_page=False)
                finally:
                    await page.close()
                _save_showcase_jpeg(tmp_png, output_jpg)
                print(f"Saved {output_jpg.name} ({output_jpg.stat().st_size // 1024} KB)")
        finally:
            await browser.close()


async def build_showcase(renders_dir: Path, output_jpg: Path) -> None:
    """Обратная совместимость: генерирует все витрины в директорию output_jpg.parent."""
    await build_all_showcases(renders_dir, output_jpg.parent)


if __name__ == "__main__":
    import tempfile

    async def _run() -> None:
        try:
            with tempfile.TemporaryDirectory(prefix="voenmeh_showcase_") as tmp_dir:
                await build_all_showcases(Path(tmp_dir), ROOT / "bot/media")
        finally:
            await shutdown_image_generator()

    asyncio.run(_run())
