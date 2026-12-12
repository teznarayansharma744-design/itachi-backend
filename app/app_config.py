"""Server-driven live app configuration (Remote Config).

Stored as a single JSON blob in the `settings` table under key `"app_config"`.
Everything merges cleanly over DEFAULT_APP_CONFIG so older/partial configs never break
and newly added keys automatically get safe defaults.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from .db import SessionLocal, Setting

APP_CONFIG_KEY = "app_config"

DEFAULT_TEXTS: dict[str, str] = {
    "app_name": "Itachi Universe",
    "home_greeting": "Welcome back",
    "home_search_hint": "Search lectures",
    "home_batches_title": "Your batches",
    "home_demo_title": "You are in Demo Mode",
    "home_demo_subtitle": "Only free lectures are unlocked. Tap to enter your premium key.",
    "home_demo_login_btn": "Log in with your password",
    "tab_home": "Home",
    "tab_library": "Library",
    "tab_downloader": "Downloader",
    "tab_settings": "Settings",
    "tab_about": "About",
    "tab_admin": "Admin",
    "library_title": "Library",
    "settings_title": "Settings",
    "downloader_title": "Downloader",
    "downloader_subtitle": "Paste any link or import a .txt list to stream, save, or download",
    "downloader_hint": "Paste video link or share text...",
    "downloader_check_btn": "Check Link",
    "player1_name": "Player 1 • Standard",
    "player1_sub": "Default built-in player (fast startup)",
    "player2_name": "Player 2 • HD Stream Player",
    "player2_sub": "All qualities (144p–4K), up to 4x speed & auto-refresh",
    "play_btn": "Play",
    "open_pdf_btn": "Open PDF",
    "badge_demo": "DEMO",
    "badge_premium": "PREMIUM",
}

DEFAULT_APP_CONFIG: dict[str, Any] = {
    # Security & Screenshot Control
    "block_screenshots_global": False,
    "block_player_screenshots": True,
    "show_player_watermark": True,
    "watermark_text": "",
    # Video Player Control
    "enable_player2": True,
    "default_player_mode": "ask",   # "ask" | "default" | "stream"
    "force_player_mode": False,
    # Downloads & Feature Toggles
    "enable_downloader": True,
    "enable_lecture_downloads": True,
    "enable_gallery_export": True,
    "enable_txt_import": True,
    "enable_saved_tab": True,
    "enable_copy_stream_url": True,
    "enable_demo_mode": True,
    "web_block_course_download": True,
    "single_device_policy": "strict",
    # App Lifecycle, Maintenance & Force Update
    "maintenance_mode": False,
    "maintenance_title": "App Under Maintenance",
    "maintenance_message": "We are upgrading servers. Please check back shortly.",
    "min_version_code": 0,
    "update_title": "Update Available",
    "update_message": "A new version of the app is required to continue.",
    "update_url": "",
    # Links & Branding
    "admin_telegram_url": "https://t.me/Use_r_tg",
    "shop_bot": "Key_GenAi_Bot",
    # UI Texts
    "texts": dict(DEFAULT_TEXTS),
}

_BOOL_KEYS = {
    "block_screenshots_global",
    "block_player_screenshots",
    "show_player_watermark",
    "enable_player2",
    "force_player_mode",
    "enable_downloader",
    "enable_lecture_downloads",
    "enable_gallery_export",
    "enable_txt_import",
    "enable_saved_tab",
    "enable_copy_stream_url",
    "enable_demo_mode",
    "web_block_course_download",
    "maintenance_mode",
}

_STR_KEYS = {
    "watermark_text",
    "default_player_mode",
    "maintenance_title",
    "maintenance_message",
    "update_title",
    "update_message",
    "update_url",
    "admin_telegram_url",
    "shop_bot",
    "single_device_policy",
}


def _merge_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(DEFAULT_APP_CONFIG)
    if not isinstance(raw, dict):
        return out
    for k in _BOOL_KEYS:
        if k in raw:
            out[k] = bool(raw[k])
    for k in _STR_KEYS:
        if k in raw and raw[k] is not None:
            val = str(raw[k]).strip()
            if k == "default_player_mode" and val not in ("ask", "default", "stream"):
                val = "ask"
            out[k] = val[:500]
    if "min_version_code" in raw:
        try:
            out["min_version_code"] = max(0, int(raw["min_version_code"]))
        except (TypeError, ValueError):
            pass
    raw_texts = raw.get("texts")
    if isinstance(raw_texts, dict):
        merged_texts = dict(DEFAULT_TEXTS)
        for tk, tv in raw_texts.items():
            key = str(tk).strip()[:80]
            if not key:
                continue
            if tv is None:
                continue
            merged_texts[key] = str(tv)[:500]
        out["texts"] = merged_texts
    return out


def get_app_config() -> dict[str, Any]:
    with SessionLocal() as db:
        row = db.get(Setting, APP_CONFIG_KEY)
        if not row or not row.value:
            return copy.deepcopy(DEFAULT_APP_CONFIG)
        try:
            data = json.loads(row.value)
        except Exception:
            data = {}
    return _merge_config(data)


def save_app_config(payload: dict[str, Any]) -> dict[str, Any]:
    current = get_app_config()
    if isinstance(payload, dict):
        # Merge incoming partial or full payload on top of current config
        merged = dict(current)
        for k, v in payload.items():
            if k == "texts" and isinstance(v, dict):
                t = dict(current.get("texts") or DEFAULT_TEXTS)
                for tk, tv in v.items():
                    key = str(tk).strip()[:80]
                    if key and tv is not None:
                        t[key] = str(tv)[:500]
                merged["texts"] = t
            else:
                merged[k] = v
        clean = _merge_config(merged)
    else:
        clean = current
    encoded = json.dumps(clean, ensure_ascii=False)
    with SessionLocal() as db:
        row = db.get(Setting, APP_CONFIG_KEY)
        if row:
            row.value = encoded
        else:
            db.add(Setting(key=APP_CONFIG_KEY, value=encoded))
        db.commit()
    return clean


def reset_app_config() -> dict[str, Any]:
    clean = copy.deepcopy(DEFAULT_APP_CONFIG)
    encoded = json.dumps(clean, ensure_ascii=False)
    with SessionLocal() as db:
        row = db.get(Setting, APP_CONFIG_KEY)
        if row:
            row.value = encoded
        else:
            db.add(Setting(key=APP_CONFIG_KEY, value=encoded))
        db.commit()
    return clean
