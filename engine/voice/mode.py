"""Shared, fail-closed policy for optional cloud assistance."""

import os


def current_mode() -> str:
    # A saved API key is not consent to upload transcripts or screen text.
    return "auto" if os.getenv("PEKKA_LLM_MODE", "offline").strip().lower() == "auto" else "offline"


def select_mode(value: str) -> str:
    mode = str(value).strip().lower()
    if mode not in {"offline", "auto"}:
        raise ValueError("mode must be 'offline' or 'auto'")
    os.environ["PEKKA_LLM_MODE"] = mode
    return mode
