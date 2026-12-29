"""Environment parsing, worker settings, and network timeouts."""

from __future__ import annotations

import os

try:
    from api import private as _private
except Exception:
    _private = None


def env_float(name: str, default: float, minimum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    return max(minimum, value) if minimum is not None else value


def env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    return max(minimum, value) if minimum is not None else value


# NASC authentication request.
NASC_LOGIN_SECONDS = 30

# Non-critical startup banner update.
COMMENT_SECONDS = 10

# Full remote friend-list read.
FRIEND_LIST_SECONDS = 60

# One friend add/remove.
FRIEND_OP_SECONDS = 30

# One presence batch.
PRESENCE_SECONDS = 60

# One persistent-info or Mii batch.
PROFILE_BATCH_SECONDS = 60

def _resolve_setting(name: str, default, cast, minimum):
    """Resolve one tunable: environment > api/private.py > default."""
    raw_env = os.environ.get(name)
    if raw_env is not None and raw_env.strip():
        value = raw_env
    elif _private is not None and hasattr(_private, name):
        value = getattr(_private, name)
    else:
        return default if minimum is None else max(minimum, default)
    try:
        value = cast(value)
    except (TypeError, ValueError) as exc:
        label = 'integer' if cast is int else 'number'
        raise ValueError(f'{name} must be a {label}, got {value!r}') from exc
    return value if minimum is None else max(minimum, value)


def setting_int(name: str, default: int, minimum: int | None = 0) -> int:
    """Integer setting overridable by env or api/private.py."""
    return _resolve_setting(name, default, int, minimum)


def setting_float(name: str, default: float, minimum: float | None = 0.0) -> float:
    """Float setting overridable by env or api/private.py."""
    return _resolve_setting(name, default, float, minimum)


# Queue sizing, worker cadence, and polling windows. Each value can be set in
# api/private.py or the environment under the same name; env wins.
SCHEDULER_WINDOW = setting_int("SCHEDULER_WINDOW", 100, minimum=1)
SCHEDULER_FAST_SLOTS = setting_int("SCHEDULER_FAST_SLOTS", 90)
SCHEDULER_LOOP_DELAY = setting_float("SCHEDULER_LOOP_DELAY", 2.0, minimum=0.2)
SCHEDULER_STARTUP_DELAY = setting_float("SCHEDULER_STARTUP_DELAY", 2.0, minimum=0.0)
SCHEDULER_FAST_INTERVAL = setting_int("SCHEDULER_FAST_INTERVAL", 2 * 60)
SCHEDULER_SLOW_INTERVAL = setting_int("SCHEDULER_SLOW_INTERVAL", 30 * 60)
SCHEDULER_SLOW_DORMANT_INTERVAL = setting_int("SCHEDULER_SLOW_DORMANT_INTERVAL", 3 * 60 * 60)
SCHEDULER_NEW_WINDOW = setting_int("SCHEDULER_NEW_WINDOW", 30 * 60)
SCHEDULER_ONLINE_WINDOW = setting_int("SCHEDULER_ONLINE_WINDOW", 30 * 60)
SCHEDULER_WARM_WINDOW = setting_int("SCHEDULER_WARM_WINDOW", 3 * 24 * 60 * 60)
SCHEDULER_SLOW_STARVATION_LIMIT = setting_int("SCHEDULER_SLOW_STARVATION_LIMIT", 24 * 60 * 60)

# Duration a displayed Discord status is trusted without a fresh online
# confirmation from the worker (queue starvation, backend outage, etc.).
PRESENCE_STALE_SECONDS = setting_int("PRESENCE_STALE_SECONDS", 10 * 60)

# User-facing cooldowns and retry delays.
REFRESH_COOLDOWN_SECONDS = setting_int("REFRESH_COOLDOWN_SECONDS", 4 * 60 * 60)
PRIORITY_CHECK_COOLDOWN_SECONDS = setting_int("PRIORITY_CHECK_COOLDOWN_SECONDS", 24 * 60 * 60)
# How long a requested priority check keeps a dormant console in the fast lane
# while it is still offline. Polling follows the fast interval during this
# window; the flag is consumed early once the console is seen online.
PRIORITY_CHECK_WINDOW_SECONDS = setting_int("PRIORITY_CHECK_WINDOW_SECONDS", 12 * 60 * 60)
# After the fast-lane window times out, keep the console in the slow tier
# before it returns to dormant (12h slow grace + 12h fast = 24h cooldown).
PRIORITY_CHECK_SLOW_GRACE_SECONDS = setting_int("PRIORITY_CHECK_SLOW_GRACE_SECONDS", 12 * 60 * 60)
PROFILE_RETRY_COOLDOWN_SECONDS = setting_int("PROFILE_RETRY_COOLDOWN_SECONDS", 30 * 60)
FRIEND_OP_RETRY_COOLDOWN = setting_float("FRIEND_OP_RETRY_COOLDOWN", 10 * 60)


def refresh_available(last_refresh: int, refresh_requested: bool, now: float) -> bool:
    return not refresh_requested and now >= (last_refresh or 0) + REFRESH_COOLDOWN_SECONDS


def refresh_remaining(last_refresh: int, now: float) -> int:
    return max(0, int((last_refresh or 0) + REFRESH_COOLDOWN_SECONDS - now))


def priority_check_available(priority_check_requested: bool, last_priority_check: int, now: float) -> bool:
    """True when the owner may request another priority presence check."""
    return not priority_check_requested and now >= (last_priority_check or 0) + PRIORITY_CHECK_COOLDOWN_SECONDS


def priority_check_remaining(last_priority_check: int, now: float) -> int:
    """Seconds until the 24-hour priority-check cooldown expires."""
    return max(0, int((last_priority_check or 0) + PRIORITY_CHECK_COOLDOWN_SECONDS - now))
