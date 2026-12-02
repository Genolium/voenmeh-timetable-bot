"""
Модуль интернационализации (i18n).

Отвечает за загрузку файлов переводов и предоставление локализованных текстов.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)


_DEFAULT_LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"


class I18n:
    def __init__(self, locales_dir: str | Path | None = None, default_lang: str = "ru"):
        self.locales_dir = Path(locales_dir) if locales_dir is not None else _DEFAULT_LOCALES_DIR
        self.default_lang = default_lang
        self.translations: Dict[str, Dict[str, Any]] = {}
        self.available_locales = ["ru", "en", "zh"]

        self.reload()

    def reload(self):
        """Загружает (или перезагружает) файлы переводов."""
        if not self.locales_dir.exists():
            logger.warning(f"Locales directory not found: {self.locales_dir}")
            os.makedirs(self.locales_dir, exist_ok=True)
            return

        for lang in self.available_locales:
            file_path = self.locales_dir / f"{lang}.json"
            if file_path.exists():
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.translations[lang] = loaded
                        logger.info(f"Loaded locale: {lang}")
                    else:
                        logger.error(f"Locale {lang} JSON root must be a dict")
                except Exception as e:
                    logger.error(f"Failed to load locale {lang}: {e}")
            else:
                logger.warning(f"Locale file missing: {file_path}")
                self.translations[lang] = {}

    # Возвращает str, но в локалях встречаются списки и словари (советы, приветствия),
    # поэтому тип честно Any: вызывающий код проверяет isinstance.
    def get(self: Any, key: str, lang: str = "ru", **kwargs: Any) -> Any:
        """
        Возвращает перевод по ключу.
        Поддерживает форматирование строк через kwargs.
        Если ключ не найден, возвращает сам ключ (или дефолт).
        """
        # Если язык не поддерживается, используем дефолтный
        if lang not in self.translations:
            lang = self.default_lang

        # Получаем перевод
        text = self.translations.get(lang, {}).get(key)

        # Фолбэк на дефолтный язык
        if text is None and lang != self.default_lang:
            text = self.translations.get(self.default_lang, {}).get(key)

        # Если все еще None, возвращаем ключ
        if text is None:
            return key

        # Форматирование
        if kwargs and isinstance(text, str):
            try:
                return text.format(**kwargs)
            except Exception as e:
                logger.warning(f"Formatting error for key '{key}' in '{lang}': {e}")
                return text

        return text


# Глобальный экземпляр
i18n = I18n()
