"""Cached Telegram bot username from get_me(), plus Telegram-safe group deep-link helpers."""

from __future__ import annotations

import base64
from collections.abc import Iterable
from urllib.parse import urlencode

from core.i18n import i18n
from core.text_utils import normalize_group_name

_BOT_USERNAME: str | None = None
_FALLBACK_USERNAME = "bstu_timetable_bot"
GROUP_DEEPLINK_PREFIX = "grp_"
REFERRAL_DEEPLINK_PREFIX = "ref_"
WRAPPED_DEEPLINK_PREFIX = "wrap_"


def set_bot_username(username: str | None) -> None:
    """Store the live bot username without a leading @."""
    global _BOT_USERNAME
    if not username:
        _BOT_USERNAME = None
        return
    _BOT_USERNAME = str(username).lstrip("@").strip() or None


def has_cached_bot_username() -> bool:
    """Return True when live bot username has already been fetched via get_me()."""
    return _BOT_USERNAME is not None


def get_bot_username() -> str:
    """Return the cached username or a stable fallback."""
    return _BOT_USERNAME or _FALLBACK_USERNAME


def bot_mention() -> str:
    """Return @username for copy-paste into Telegram."""
    return f"@{get_bot_username()}"


def is_shareable_group(target: str | None) -> bool:
    """Return True for student group codes (e.g. О735Б, КВ52), False for teachers or N/A."""
    clean = str(target or "").strip()
    return bool(clean and " " not in clean and any(ch.isdigit() for ch in clean))


def encode_group_deeplink_payload(group: str) -> str:
    """Encode a group code into a Telegram-safe ASCII start payload (`grp_<base64url>`)."""
    clean = str(group or "").strip().upper()
    if not clean:
        return ""
    encoded = base64.urlsafe_b64encode(clean.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{GROUP_DEEPLINK_PREFIX}{encoded}"


def decode_group_deeplink_payload(raw_args: str | None, available_groups: Iterable[str]) -> str | None:
    """Decode `grp_<payload>` (base64url or direct/Latin group code) against known schedules."""
    raw = str(raw_args or "").strip()
    if not raw.startswith(GROUP_DEEPLINK_PREFIX):
        return None
    token = raw[len(GROUP_DEEPLINK_PREFIX) :].strip()
    if not token:
        return None

    available_map = {str(g).upper(): str(g) for g in available_groups if not str(g).startswith("__")}
    direct = normalize_group_name(token)
    if direct and direct in available_map:
        return available_map[direct]

    padded = token + ("=" * (-len(token) % 4))
    try:
        decoded_str = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        return None

    normalized = normalize_group_name(decoded_str)
    if normalized and normalized in available_map:
        return available_map[normalized]
    return None


def build_group_deeplink(group: str, username: str | None = None) -> str:
    """Build `https://t.me/<bot>?start=grp_<payload>` deep-link for a student group."""
    bot_user = (username or get_bot_username()).lstrip("@").strip()
    payload = encode_group_deeplink_payload(group)
    if not payload:
        return f"https://t.me/{bot_user}"
    return f"https://t.me/{bot_user}?start={payload}"


def build_group_share_url(group: str, *, lang: str = "ru", username: str | None = None) -> str:
    """Build a native Telegram share URL (`https://t.me/share/url?...`) for a group."""
    deep_link = build_group_deeplink(group, username=username)
    share_text = i18n.get("share_group_invite_text", lang=lang, group=group)
    query = urlencode({"url": deep_link, "text": share_text})
    return f"https://t.me/share/url?{query}"


def build_startgroup_url(group: str, username: str | None = None) -> str:
    """Build `https://t.me/<bot>?startgroup=grp_<payload>` URL for 1-click group chat addition."""
    bot_user = (username or get_bot_username()).lstrip("@").strip()
    payload = encode_group_deeplink_payload(group) or "start"
    return f"https://t.me/{bot_user}?startgroup={payload}"


def build_teacher_share_url(
    teacher_name: str,
    summary_line: str = "",
    *,
    lang: str = "ru",
    username: str | None = None,
) -> str:
    """Build a native Telegram share URL (`https://t.me/share/url?...`) for a teacher card."""
    bot_user = (username or get_bot_username()).lstrip("@").strip()
    bot_url = f"https://t.me/{bot_user}"
    share_text = str(i18n.get("share_teacher_text", lang=lang, teacher=teacher_name, summary=summary_line) or "").strip()
    query = urlencode({"url": bot_url, "text": share_text})
    return f"https://t.me/share/url?{query}"


def encode_referral_deeplink_payload(inviter_id: int, group: str | None = None) -> str:
    """Encode referral payload `ref_<uid>[_<b64group>]` within Telegram's 64-char limit."""
    if inviter_id <= 0:
        return ""
    base = f"{REFERRAL_DEEPLINK_PREFIX}{inviter_id}"
    if group and is_shareable_group(group):
        encoded = base64.urlsafe_b64encode(str(group).strip().upper().encode("utf-8")).decode("ascii").rstrip("=")
        candidate = f"{base}_{encoded}"
        if len(candidate) <= 64:
            return candidate
    return base


def decode_referral_deeplink_payload(
    raw_args: str | None, available_groups: Iterable[str] = ()
) -> tuple[int, str | None] | None:
    """Decode `ref_<uid>` or `ref_<uid>_<b64group>` into `(inviter_id, group_or_none)`."""
    raw = str(raw_args or "").strip()
    if not raw.startswith(REFERRAL_DEEPLINK_PREFIX):
        return None
    rest = raw[len(REFERRAL_DEEPLINK_PREFIX) :].strip()
    if not rest:
        return None
    parts = rest.split("_", 1)
    if not parts[0].isdigit():
        return None
    inviter_id = int(parts[0])
    if inviter_id <= 0:
        return None
    group: str | None = None
    if len(parts) == 2 and parts[1].strip():
        group = decode_group_deeplink_payload(f"{GROUP_DEEPLINK_PREFIX}{parts[1].strip()}", available_groups)
    return inviter_id, group


def build_referral_deeplink(inviter_id: int, group: str | None = None, username: str | None = None) -> str:
    """Build `https://t.me/<bot>?start=ref_<uid>...` personal referral link."""
    bot_user = (username or get_bot_username()).lstrip("@").strip()
    payload = encode_referral_deeplink_payload(inviter_id, group=group)
    if not payload:
        return f"https://t.me/{bot_user}"
    return f"https://t.me/{bot_user}?start={payload}"


def build_referral_share_url(
    inviter_id: int,
    group: str | None = None,
    *,
    lang: str = "ru",
    username: str | None = None,
) -> str:
    """Build `https://t.me/share/url?...` invite URL carrying the user's personal referral link."""
    deep_link = build_referral_deeplink(inviter_id, group=group, username=username)
    share_text = i18n.get("share_referral_invite_text", lang=lang, group=group or "ВОЕНМЕХ")
    query = urlencode({"url": deep_link, "text": share_text})
    return f"https://t.me/share/url?{query}"


def encode_wrapped_deeplink_payload(group: str) -> str:
    """Encode a group code into a `wrap_<base64url>` start payload."""
    base_payload = encode_group_deeplink_payload(group)
    if not base_payload:
        return ""
    return f"{WRAPPED_DEEPLINK_PREFIX}{base_payload[len(GROUP_DEEPLINK_PREFIX) :]}"


def decode_wrapped_deeplink_payload(raw_args: str | None, available_groups: Iterable[str]) -> str | None:
    """Decode `wrap_<payload>` against known schedules."""
    raw = str(raw_args or "").strip()
    if not raw.startswith(WRAPPED_DEEPLINK_PREFIX):
        return None
    token = raw[len(WRAPPED_DEEPLINK_PREFIX) :].strip()
    return decode_group_deeplink_payload(f"{GROUP_DEEPLINK_PREFIX}{token}", available_groups)


def build_wrapped_deeplink(group: str, username: str | None = None) -> str:
    """Build `https://t.me/<bot>?start=wrap_<payload>` deep-link for Wrapped 2026."""
    bot_user = (username or get_bot_username()).lstrip("@").strip()
    payload = encode_wrapped_deeplink_payload(group)
    if not payload:
        return f"https://t.me/{bot_user}"
    return f"https://t.me/{bot_user}?start={payload}"


def build_wrapped_share_url(group: str, *, lang: str = "ru", username: str | None = None) -> str:
    """Build `https://t.me/share/url?...` share link for Voenmeh Wrapped 2026."""
    deep_link = build_wrapped_deeplink(group, username=username)
    share_text = i18n.get("share_wrapped_text", lang=lang, group=group)
    query = urlencode({"url": deep_link, "text": share_text})
    return f"https://t.me/share/url?{query}"
