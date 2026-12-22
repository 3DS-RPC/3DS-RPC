"""Formatting helpers for console next-due times."""

from __future__ import annotations

import time


def format_next_due(due: float | None, now: float | None = None) -> str:
    if not due:
        return ''
    remaining = max(0, due - (time.time() if now is None else now))
    if remaining < 60:
        return 'Next due: now'
    minutes = round(remaining / 60)
    if minutes < 60:
        return f'Next due in ~{minutes} min'
    return f'Next due in ~{round(minutes / 60, 1):g} h'
