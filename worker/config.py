"""Worker configuration assembled from the environment."""

from __future__ import annotations

from dataclasses import dataclass, field

from api import private, scheduler
from api.settings import (
    FRIEND_OP_RETRY_COOLDOWN,
    SCHEDULER_LOOP_DELAY,
    SCHEDULER_STARTUP_DELAY,
    env_float,
    env_int,
)
from worker.failures import Backoff
from worker.pace import PaceConfig


def _configured_batch_size() -> int:
    """Reads the Pretendo batch size from api/private.py.

    Five is the safe default: Pretendo's add/remove path is slow per RPC, so
    sending five in parallel cuts round-trip stalls without hammering the
    service; Nintendo still uses its single sync call.
    """
    value = getattr(private, "PRETENDO_FRIEND_BATCH_SIZE", 5)
    try:
        return max(1, int(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("PRETENDO_FRIEND_BATCH_SIZE in api/private.py must be an integer") from exc


@dataclass
class WorkerConfig:
    loop_delay: float = SCHEDULER_LOOP_DELAY
    startup_delay: float = SCHEDULER_STARTUP_DELAY
    friend_batch_size: int = 5
    # A failed friend add/remove is usually specific to that console (bad code,
    # already-friended, full list). Retry it after a cooldown instead of letting
    # it fail every cycle and repeatedly halve the global Pretendo pacer rate.
    friend_op_retry_cooldown: float = FRIEND_OP_RETRY_COOLDOWN
    # Cap friend mutations per cycle so a large Pretendo window rotation yields
    # to presence polling instead of blocking fast-queue checks for minutes.
    # Zero disables the cap; five-op batches stay intact within the budget.
    friend_ops_per_cycle: int = 20
    scheduler_config: scheduler.Config = field(default_factory=scheduler.Config)
    pace_config: PaceConfig = field(default_factory=PaceConfig)
    backoff_config: Backoff = field(default_factory=Backoff)

    @classmethod
    def from_env(cls) -> WorkerConfig:
        return cls(
            loop_delay=env_float("SCHEDULER_LOOP_DELAY", SCHEDULER_LOOP_DELAY, 0.2),
            startup_delay=env_float("SCHEDULER_STARTUP_DELAY", SCHEDULER_STARTUP_DELAY, 0.0),
            # Pretendo friend add/remove operations are batched separately from
            # Nintendo's sync RPC; this is the batch width sent concurrently.
            friend_batch_size=env_int(
                "PRETENDO_FRIEND_BATCH_SIZE",
                env_int("FRIEND_OP_BATCH_SIZE", _configured_batch_size(), 1),
                1,
            ),
            friend_op_retry_cooldown=env_float("FRIEND_OP_RETRY_COOLDOWN", FRIEND_OP_RETRY_COOLDOWN, 0.0),
            friend_ops_per_cycle=env_int("FRIEND_OP_MAX_PER_CYCLE", 20, 0),
            scheduler_config=scheduler.Config.from_env(),
            pace_config=PaceConfig.from_env(),
            backoff_config=Backoff.from_env(),
        )
