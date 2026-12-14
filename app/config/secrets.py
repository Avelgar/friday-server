# -*- coding: utf-8 -*-
"""API-key pools, loaded from environment variables.

GEMINI_KEYS is retained as a backwards-compatible fallback for installations
that have not yet migrated to the role-specific variables.
"""
import os
from typing import List


def _parse_key_list(raw: str | None) -> List[str]:
    if not raw:
        return []
    # Commas and newlines are both convenient in systemd/Docker environment files.
    return [key.strip() for key in raw.replace("\n", ",").split(",") if key.strip()]


_LEGACY_KEYS = _parse_key_list(os.environ.get("GEMINI_KEYS"))

# Direct Gemini requests use exactly one key. When migrating from GEMINI_KEYS,
# retain its first key for Direct while the other legacy pools retain the list.
_direct_key = (os.environ.get("GEMINI4_KEY") or "").strip()
DIRECT_GEMINI_KEYS = [_direct_key] if _direct_key else _LEGACY_KEYS[:1]

# Separate pools for the router/planner and Antigravity. Presence of a variable
# (even if empty) is explicit; otherwise legacy GEMINI_KEYS remains a fallback.
ROUTER_KEYS = (
    _parse_key_list(os.environ.get("ROUTER_KEYS"))
    if "ROUTER_KEYS" in os.environ
    else list(_LEGACY_KEYS)
)
ANTIGRAVITY_KEYS = (
    _parse_key_list(os.environ.get("ANTIGRAVITY_KEYS"))
    if "ANTIGRAVITY_KEYS" in os.environ
    else list(_LEGACY_KEYS)
)

# Compatibility for existing imports. New code should use the role-specific names.
GEMINI_KEYS = DIRECT_GEMINI_KEYS
