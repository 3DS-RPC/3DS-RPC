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

def private_int(name: str, default: int, minimum: int | None = 0) -> int:
    """Reads an optional timing override from api/private.py with a fallback."""
    value = getattr(_private, name, default) if _private is not None else default
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = default
    return max(minimum, value) if minimum is not None else value


def private_float(name: str, default: float, minimum: float | None = 0.0) -> float:
    value = getattr(_private, name, default) if _private is not None else default
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = default
    return max(minimum, value) if minimum is not None else value


# All tunable queue/cooldown durations live here (and can be overridden from
# api/private.py or matching environment variables). Keeping the defaults in
# one place avoids editing server.py, scheduler.py, and worker modules in sync.
SCHEDULER_LOOP_DELAY = env_float("SCHEDULER_LOOP_DELAY", private_float("SCHEDULER_LOOP_DELAY", 2.0), 0.2)
SCHEDULER_STARTUP_DELAY = env_float("SCHEDULER_STARTUP_DELAY", private_float("SCHEDULER_STARTUP_DELAY", 2.0), 0.0)
SCHEDULER_FAST_INTERVAL = env_int("SCHEDULER_FAST_INTERVAL", private_int("SCHEDULER_FAST_INTERVAL", 2 * 60), 0)
SCHEDULER_SLOW_INTERVAL = env_int("SCHEDULER_SLOW_INTERVAL", private_int("SCHEDULER_SLOW_INTERVAL", 30 * 60), 0)
SCHEDULER_SLOW_DORMANT_INTERVAL = env_int("SCHEDULER_SLOW_DORMANT_INTERVAL", private_int("SCHEDULER_SLOW_DORMANT_INTERVAL", 3 * 60 * 60), 0)
SCHEDULER_NEW_WINDOW = env_int("SCHEDULER_NEW_WINDOW", private_int("SCHEDULER_NEW_WINDOW", 30 * 60), 0)
SCHEDULER_ONLINE_WINDOW = env_int("SCHEDULER_ONLINE_WINDOW", private_int("SCHEDULER_ONLINE_WINDOW", 30 * 60), 0)
SCHEDULER_WARM_WINDOW = env_int("SCHEDULER_WARM_WINDOW", private_int("SCHEDULER_WARM_WINDOW", 3 * 24 * 60 * 60), 0)
SCHEDULER_SLOW_STARVATION_LIMIT = env_int("SCHEDULER_SLOW_STARVATION_LIMIT", private_int("SCHEDULER_SLOW_STARVATION_LIMIT", 24 * 60 * 60), 0)

# How long a console must wait between manual Mii/profile refreshes.
REFRESH_COOLDOWN_SECONDS = env_int(
    "REFRESH_COOLDOWN_SECONDS",
    private_int("REFRESH_COOLDOWN_SECONDS", 4 * 60 * 60),
    0,
)

# How long a console must wait between manual "Request Priority Check"
# requests that force an immediate presence poll (even in the dormant tier).
PRIORITY_CHECK_COOLDOWN_SECONDS = env_int(
    "PRIORITY_CHECK_COOLDOWN_SECONDS",
    private_int("PRIORITY_CHECK_COOLDOWN_SECONDS", 24 * 60 * 60),
    0,
)

# Retry delay after a failed profile scrape and after a failed Pretendo
# friend add/remove for one console.
PROFILE_RETRY_COOLDOWN_SECONDS = env_int(
    "PROFILE_RETRY_COOLDOWN_SECONDS",
    private_int("PROFILE_RETRY_COOLDOWN_SECONDS", 30 * 60),
    0,
)
FRIEND_OP_RETRY_COOLDOWN = env_float(
    "FRIEND_OP_RETRY_COOLDOWN",
    private_float("FRIEND_OP_RETRY_COOLDOWN", 10 * 60),
    0.0,
)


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
