"""
Централизованный реестр тем расписания (Single Source of Truth).
Все доступные темы, их категории, локализационные ключи и свойства определяются здесь.
"""

from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True, slots=True)
class ThemeCategoryMeta:
    id: str
    name_key: str


@dataclass(frozen=True, slots=True)
class ThemeMeta:
    id: str
    name_key: str
    desc_key: str
    is_procedural: bool = False
    bg_image_key: Optional[str] = None  # Для растровых тем: white, dark, coffee, official, ...
    category: str = "base"
    is_new: bool = False


DEFAULT_THEME: str = "standard"
DEFAULT_THEME_CATEGORY: str = "new"

THEME_CATEGORIES: tuple[ThemeCategoryMeta, ...] = (
    ThemeCategoryMeta(id="new", name_key="theme_cat_new"),
    ThemeCategoryMeta(id="art", name_key="theme_cat_art"),
    ThemeCategoryMeta(id="tech", name_key="theme_cat_tech"),
    ThemeCategoryMeta(id="base", name_key="theme_cat_base"),
    ThemeCategoryMeta(id="cozy", name_key="theme_cat_cozy"),
)

THEME_CATEGORY_BY_ID: Dict[str, ThemeCategoryMeta] = {c.id: c for c in THEME_CATEGORIES}

THEMES: tuple[ThemeMeta, ...] = (
    ThemeMeta(
        id="standard",
        name_key="theme_standard_name",
        desc_key="theme_standard_desc",
        is_procedural=False,
        category="base",
    ),
    ThemeMeta(
        id="light",
        name_key="theme_light_name",
        desc_key="theme_light_desc",
        is_procedural=False,
        bg_image_key="light",
        category="base",
    ),
    ThemeMeta(
        id="dark",
        name_key="theme_dark_name",
        desc_key="theme_dark_desc",
        is_procedural=False,
        bg_image_key="dark",
        category="base",
    ),
    ThemeMeta(
        id="classic",
        name_key="theme_classic_name",
        desc_key="theme_classic_desc",
        is_procedural=False,
        bg_image_key="official",
        category="base",
    ),
    ThemeMeta(
        id="coffee",
        name_key="theme_coffee_name",
        desc_key="theme_coffee_desc",
        is_procedural=False,
        bg_image_key="coffee",
        category="cozy",
    ),
    ThemeMeta(
        id="blueprint",
        name_key="theme_blueprint_name",
        desc_key="theme_blueprint_desc",
        is_procedural=False,
        bg_image_key="blueprint",
        category="tech",
    ),
    ThemeMeta(
        id="space",
        name_key="theme_space_name",
        desc_key="theme_space_desc",
        is_procedural=False,
        bg_image_key="space",
        category="tech",
    ),
    ThemeMeta(
        id="nord",
        name_key="theme_nord_name",
        desc_key="theme_nord_desc",
        is_procedural=False,
        bg_image_key="nord",
        category="tech",
    ),
    ThemeMeta(
        id="cyberpunk",
        name_key="theme_cyberpunk_name",
        desc_key="theme_cyberpunk_desc",
        is_procedural=False,
        bg_image_key="cyberpunk",
        category="tech",
    ),
    ThemeMeta(
        id="matrix",
        name_key="theme_matrix_name",
        desc_key="theme_matrix_desc",
        is_procedural=False,
        bg_image_key="matrix",
        category="tech",
    ),
    ThemeMeta(
        id="matcha",
        name_key="theme_matcha_name",
        desc_key="theme_matcha_desc",
        is_procedural=False,
        bg_image_key="matcha",
        category="cozy",
    ),
    ThemeMeta(
        id="sunset",
        name_key="theme_sunset_name",
        desc_key="theme_sunset_desc",
        is_procedural=False,
        bg_image_key="sunset",
        category="cozy",
    ),
    ThemeMeta(
        id="lavender",
        name_key="theme_lavender_name",
        desc_key="theme_lavender_desc",
        is_procedural=False,
        bg_image_key="lavender",
        category="cozy",
    ),
    ThemeMeta(
        id="oled",
        name_key="theme_oled_name",
        desc_key="theme_oled_desc",
        is_procedural=False,
        bg_image_key="oled",
        category="base",
    ),
    ThemeMeta(
        id="paper",
        name_key="theme_paper_name",
        desc_key="theme_paper_desc",
        is_procedural=False,
        bg_image_key="paper",
        category="cozy",
    ),
    ThemeMeta(
        id="rain",
        name_key="theme_rain_name",
        desc_key="theme_rain_desc",
        is_procedural=False,
        bg_image_key="rain",
        category="art",
    ),
    ThemeMeta(
        id="vice",
        name_key="theme_vice_name",
        desc_key="theme_vice_desc",
        is_procedural=False,
        bg_image_key="vice",
        category="art",
    ),
    # --- Новая коллекция (10 тем) ---
    ThemeMeta(
        id="winter",
        name_key="theme_winter_name",
        desc_key="theme_winter_desc",
        is_procedural=False,
        bg_image_key="winter",
        category="art",
        is_new=True,
    ),
    ThemeMeta(
        id="dune",
        name_key="theme_dune_name",
        desc_key="theme_dune_desc",
        is_procedural=False,
        bg_image_key="dune",
        category="art",
        is_new=True,
    ),
    ThemeMeta(
        id="sakura",
        name_key="theme_sakura_name",
        desc_key="theme_sakura_desc",
        is_procedural=False,
        bg_image_key="sakura",
        category="art",
        is_new=True,
    ),
    ThemeMeta(
        id="cherry",
        name_key="theme_cherry_name",
        desc_key="theme_cherry_desc",
        is_procedural=False,
        bg_image_key="cherry",
        category="art",
        is_new=True,
    ),
    ThemeMeta(
        id="orbit",
        name_key="theme_orbit_name",
        desc_key="theme_orbit_desc",
        is_procedural=False,
        bg_image_key="orbit",
        category="tech",
        is_new=True,
    ),
    ThemeMeta(
        id="amber",
        name_key="theme_amber_name",
        desc_key="theme_amber_desc",
        is_procedural=False,
        bg_image_key="amber",
        category="tech",
        is_new=True,
    ),
    ThemeMeta(
        id="hud",
        name_key="theme_hud_name",
        desc_key="theme_hud_desc",
        is_procedural=False,
        bg_image_key="hud",
        category="tech",
        is_new=True,
    ),
    ThemeMeta(
        id="frost",
        name_key="theme_frost_name",
        desc_key="theme_frost_desc",
        is_procedural=False,
        bg_image_key="frost",
        category="base",
        is_new=True,
    ),
    ThemeMeta(
        id="ghost",
        name_key="theme_ghost_name",
        desc_key="theme_ghost_desc",
        is_procedural=False,
        bg_image_key="ghost",
        category="base",
        is_new=True,
    ),
    ThemeMeta(
        id="notebook",
        name_key="theme_notebook_name",
        desc_key="theme_notebook_desc",
        is_procedural=False,
        bg_image_key="notebook",
        category="cozy",
        is_new=True,
    ),
)

THEME_BY_ID: Dict[str, ThemeMeta] = {t.id: t for t in THEMES}

# Порядок популярности на проде (users.theme): новинки идут первыми,
# далее существующие темы по убыванию реального использования.
THEME_POPULARITY_ORDER: tuple[str, ...] = (
    # Новинки (приоритет витрины)
    "winter",
    "dune",
    "sakura",
    "cherry",
    "orbit",
    "frost",
    "ghost",
    "amber",
    "hud",
    "notebook",
    # Существующие темы по популярности на проде
    "standard",
    "dark",
    "coffee",
    "vice",
    "classic",
    "light",
    "oled",
    "nord",
    "cyberpunk",
    "matrix",
    "sunset",
    "blueprint",
    "rain",
    "lavender",
    "matcha",
    "space",
    "paper",
)
THEME_POPULARITY_RANK: Dict[str, int] = {theme_id: idx for idx, theme_id in enumerate(THEME_POPULARITY_ORDER)}


def _theme_sort_key(meta: ThemeMeta) -> tuple[bool, int]:
    """Сортировка: новинки первыми, далее по популярности на проде."""
    return (not meta.is_new, THEME_POPULARITY_RANK.get(meta.id, len(THEME_POPULARITY_ORDER)))


def is_valid_theme(theme_id: Optional[str]) -> bool:
    """Проверяет, существует ли тема с таким идентификатором."""
    if not theme_id or not isinstance(theme_id, str):
        return False
    return theme_id.lower() in THEME_BY_ID


def get_theme_meta(theme_id: Optional[str]) -> ThemeMeta:
    """Возвращает метаданные темы по ID (с fallback на DEFAULT_THEME)."""
    if theme_id and isinstance(theme_id, str):
        normalized = theme_id.lower()
        if normalized in THEME_BY_ID:
            return THEME_BY_ID[normalized]
    return THEME_BY_ID[DEFAULT_THEME]


def get_all_theme_ids() -> List[str]:
    """Возвращает список всех доступных ID тем."""
    return [t.id for t in THEMES]


def normalize_theme_category(category_id: Optional[str]) -> str:
    """Нормализует ID категории тем (с fallback на DEFAULT_THEME_CATEGORY)."""
    if category_id and isinstance(category_id, str):
        normalized = category_id.lower()
        if normalized in THEME_CATEGORY_BY_ID:
            return normalized
    return DEFAULT_THEME_CATEGORY


def get_themes_by_category(category_id: Optional[str]) -> tuple[ThemeMeta, ...]:
    """Возвращает темы указанной категории (новинки первыми, затем по популярности)."""
    normalized = normalize_theme_category(category_id)
    if normalized == "new":
        items = [t for t in THEMES if t.is_new]
    else:
        items = [t for t in THEMES if t.category == normalized]
    return tuple(sorted(items, key=_theme_sort_key))


def get_themes_sorted() -> tuple[ThemeMeta, ...]:
    """Возвращает все темы (новинки первыми, затем по популярности)."""
    return tuple(sorted(THEMES, key=_theme_sort_key))
