"""Worker configuration assembled from the environment."""

from __future__ import annotations

from dataclasses import dataclass, field

from api import private, scheduler
from api.settings import env_float, env_int
from worker.failures import Backoff
from worker.pace import PaceConfig


def _configured_batch_size() -> int:
    """Reads the Pretendo batch size from api/private.py."""
    value = getattr(private, "PRETENDO_FRIEND_BATCH_SIZE", 1)
    try:
        return max(1, int(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("PRETENDO_FRIEND_BATCH_SIZE in api/private.py must be an integer") from exc


@dataclass
class WorkerConfig:
    loop_delay: float = 2.0
    startup_delay: float = 2.0
    friend_batch_size: int = 1
    scheduler_config: scheduler.Config = field(default_factory=scheduler.Config)
    pace_config: PaceConfig = field(default_factory=PaceConfig)
    backoff_config: Backoff = field(default_factory=Backoff)

    @classmethod
    def from_env(cls) -> WorkerConfig:
        return cls(
            loop_delay=env_float("SCHEDULER_LOOP_DELAY", 2.0, 0.2),
            startup_delay=env_float("SCHEDULER_STARTUP_DELAY", 2.0, 0.0),
            # Pretendo friend add/remove operations per paced batch. Configured
            # in api/private.py, with optional environment overrides.
            friend_batch_size=env_int(
                "PRETENDO_FRIEND_BATCH_SIZE",
                env_int("FRIEND_OP_BATCH_SIZE", _configured_batch_size(), 1),
                1,
            ),
            scheduler_config=scheduler.Config.from_env(),
            pace_config=PaceConfig.from_env(),
            backoff_config=Backoff.from_env(),
        )
