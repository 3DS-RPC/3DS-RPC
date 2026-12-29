"""Sliding-window queue scheduler."""

from dataclasses import dataclass, field, replace

from sqlalchemy import and_, delete, insert, update
from sqlalchemy import select as sqlalchemy_select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from api.love import FriendCodeValidityError, friend_code_to_principal_id
from api.settings import (
    PRIORITY_CHECK_SLOW_GRACE_SECONDS,
    PRIORITY_CHECK_WINDOW_SECONDS,
    SCHEDULER_FAST_INTERVAL,
    SCHEDULER_FAST_SLOTS,
    SCHEDULER_NEW_WINDOW,
    SCHEDULER_ONLINE_WINDOW,
    SCHEDULER_SLOW_DORMANT_INTERVAL,
    SCHEDULER_SLOW_INTERVAL,
    SCHEDULER_SLOW_STARVATION_LIMIT,
    SCHEDULER_WARM_WINDOW,
    SCHEDULER_WINDOW,
)
from database import DiscordFriends, Friend, FriendSchedule, RemoteWindow

DEFAULT_MISS_LIMIT = 10


@dataclass
class Config:
    window: int = SCHEDULER_WINDOW
    fast_slots: int = SCHEDULER_FAST_SLOTS
    fast_interval: int = SCHEDULER_FAST_INTERVAL
    slow_interval: int = SCHEDULER_SLOW_INTERVAL
    # Offline consoles with no recent presence/access are polled less often.
    # Pretendo tracks thousands of mostly dormant users and every slow poll
    # rotates that user through the 100-friend window (remove + add), so giving
    # dormant rows a longer interval cuts friend-list churn without hurting
    # recently active users who still use slow_interval. Three hours is still
    # cheap: even if all 2,793 Pretendo consoles were dormant, 2,793 polls per
    # three hours times two friend ops is ~0.52 ops/s average, well below the
    # 4 ops/s pacer, while cutting worst-case online-redetection from 6h to 3h.
    slow_dormant_interval: int = SCHEDULER_SLOW_DORMANT_INTERVAL
    new_window: int = SCHEDULER_NEW_WINDOW
    online_window: int = SCHEDULER_ONLINE_WINDOW
    # Three days is enough to keep recently active offline users on the 30-minute
    # slow interval; treating week-old activity as "warm" kept too many dormant
    # consoles in that tier and drove unnecessary Pretendo friend-window churn.
    warm_window: int = SCHEDULER_WARM_WINDOW
    slow_starvation_limit: int = SCHEDULER_SLOW_STARVATION_LIMIT
    priority_window: int = PRIORITY_CHECK_WINDOW_SECONDS
    priority_slow_grace: int = PRIORITY_CHECK_SLOW_GRACE_SECONDS

    @classmethod
    def from_env(cls) -> "Config":
        """Returns the loaded config with the slow-interval clamps applied.

        Environment/private.py overrides are resolved once in api.settings so
        this class does not re-read the same variables field by field.
        """
        config = cls()
        config.slow_interval = max(config.slow_interval, config.fast_interval)
        config.slow_dormant_interval = max(config.slow_dormant_interval, config.slow_interval)
        return config


@dataclass
class Entry:
    friend_code: str
    pid: int
    online: bool
    last_online: int
    account_creation: int
    refresh_requested: bool
    last_polled_at: int = 0
    consecutive_misses: int = 0
    last_accessed: int = 0
    last_refresh: int = 0
    profile_retry_at: int = 0
    username: str | None = None
    priority_check_requested: bool = False
    last_priority_check: int = 0


@dataclass
class Plan:
    window: list[Entry] = field(default_factory=list)
    poll: list[Entry] = field(default_factory=list)
    fast: list[Entry] = field(default_factory=list)
    slow: list[Entry] = field(default_factory=list)
    add: list[int] = field(default_factory=list)
    remove: list[int] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.poll or self.add or self.remove)


def _base_lane(entry: Entry, now: int, config: Config) -> str:
    online = entry.online and now - entry.last_online <= config.online_window
    new = now - entry.account_creation <= config.new_window
    return "fast" if (online or new) else "slow"


def _is_quiet_dormant(entry: Entry, now: int, config: Config) -> bool:
    """True for offline consoles quiet beyond warm_window (not fast-lane)."""
    if _base_lane(entry, now, config) != "slow":
        return False
    activity = max(entry.last_online, entry.last_accessed)
    return activity > 0 and now - activity > config.warm_window


def _priority_check_grace_active(entry: Entry, now: int, config: Config) -> bool:
    """True while a recently requested priority check is still in its grace.

    The grace spans both the fast-lane window and the following slow-lane
    recovery period, so timing out lands in slow instead of straight in dormant.
    """
    if entry.last_priority_check <= 0:
        return False
    grace_end = entry.last_priority_check + config.priority_window + config.priority_slow_grace
    return now < grace_end


def _is_dormant_slow(entry: Entry, now: int, config: Config) -> bool:
    """True for quiet consoles that are not in a post-priority slow grace."""
    if not _is_quiet_dormant(entry, now, config):
        return False
    return not _priority_check_grace_active(entry, now, config)


def _priority_check_expired(entry: Entry, now: int, config: Config) -> bool:
    """True once a priority check's fast-lane window has elapsed."""
    return (
        entry.priority_check_requested
        and entry.last_priority_check > 0
        and now >= entry.last_priority_check + config.priority_window
    )


def _priority_check_active(entry: Entry, now: int, config: Config) -> bool:
    """Priority check only promotes dormant consoles, never ordinary slow ones.

    Slow consoles are already checked every slow_interval, so a priority check
    is reserved for consoles that would otherwise wait out the dormant tier.
    Offline results keep the promotion in place until the window expires, so a
    console that was briefly offline does not waste the whole request.
    """
    return (
        entry.priority_check_requested
        and not _priority_check_expired(entry, now, config)
        and _is_quiet_dormant(entry, now, config)
    )


def lane(entry: Entry, now: int, config: Config) -> str:
    # A pending priority check promotes only a dormant console to the fast lane
    # so its owner gets an immediate presence check instead of waiting hours.
    if _priority_check_active(entry, now, config):
        return "fast"
    return _base_lane(entry, now, config)


def tier(entry: Entry, now: int, config: Config) -> str:
    """User-facing queue tier: fast, slow (recent), or dormant (long quiet)."""
    if lane(entry, now, config) == "fast":
        return "fast"
    if _is_dormant_slow(entry, now, config):
        return "dormant"
    return "slow"


def interval_for(entry: Entry, lane_name: str, now: int, config: Config) -> int:
    """Returns the poll interval that applies to this entry's current lane."""
    if lane_name == "fast":
        return config.fast_interval
    # Unknown activity (zero) is treated as warm so a newly tracked empty row is
    # observed promptly; only entries quiet for warm_window use the long tier.
    if tier(entry, now, config) == "dormant":
        return config.slow_dormant_interval
    return config.slow_interval


def is_due(entry: Entry, lane_name: str, now: int, config: Config) -> bool:
    # A newly requested priority check is due immediately; subsequent polls
    # follow the fast interval because the entry is already in the fast lane.
    if _priority_check_active(entry, now, config) and (
        entry.last_priority_check <= 0
        or entry.last_polled_at < entry.last_priority_check
    ):
        return True
    interval = interval_for(entry, lane_name, now, config)
    return now - entry.last_polled_at >= interval


def _sort_key(entry: Entry, lane_name: str, index: int, now: int, config: Config):
    if lane_name == "fast":
        # Eligible priority-check requests jump ahead of other fast users.
        priority_check_priority = 0 if _priority_check_active(entry, now, config) else 1
        priority = 0 if now - entry.account_creation <= config.new_window else 1
        return (priority_check_priority, priority, entry.last_polled_at, entry.friend_code, index)

    # Overdue slow users first, then recently active ones, oldest poll first.
    overdue = entry.last_polled_at == 0 or now - entry.last_polled_at >= config.slow_starvation_limit
    activity = max(entry.last_online, entry.last_accessed)
    warm = activity > 0 and now - activity <= config.warm_window
    return (
        0 if overdue else 1,
        0 if warm else 1,
        entry.last_polled_at,
        entry.friend_code,
        index,
    )


def select(entries: list[Entry], remote: dict[str, int], now: int, config: Config | None = None) -> Plan:
    """Chooses the remote window and the due subset to poll."""
    config = config or Config()
    plan = Plan()

    tracked = {entry.friend_code for entry in entries}
    fast = []
    slow = []
    for index, entry in enumerate(entries):
        (fast if lane(entry, now, config) == "fast" else slow).append(index)

    fast.sort(key=lambda index: _sort_key(entries[index], "fast", index, now, config))
    slow.sort(key=lambda index: _sort_key(entries[index], "slow", index, now, config))

    fast_capacity = min(config.fast_slots, config.window)
    selected: list[int] = []
    selected_codes: set[str] = set()

    for index in fast[:fast_capacity]:
        if len(selected) < config.window:
            selected.append(index)
            selected_codes.add(entries[index].friend_code)

    slow_slots = config.window - len(selected)
    for index in slow:
        if slow_slots == 0:
            break
        if is_due(entries[index], "slow", now, config):
            selected.append(index)
            selected_codes.add(entries[index].friend_code)
            slow_slots -= 1

    # Sticky: keep already-remote slow users while there are free slots.
    if slow_slots > 0:
        keep = [
            index
            for index in slow
            if entries[index].friend_code in remote
            and entries[index].friend_code not in selected_codes
        ]
        keep.sort(key=lambda index: entries[index].last_polled_at)
        for index in keep[:slow_slots]:
            selected.append(index)
            selected_codes.add(entries[index].friend_code)
            slow_slots -= 1

    selected.sort()
    for index in selected:
        entry = entries[index]
        plan.window.append(entry)
        lane_name = lane(entry, now, config)
        if is_due(entry, lane_name, now, config):
            plan.poll.append(entry)
            (plan.fast if lane_name == "fast" else plan.slow).append(entry)

    for entry in plan.window:
        if entry.friend_code not in remote:
            plan.add.append(entry.pid)
    for code, pid in remote.items():
        if code not in tracked or code not in selected_codes:
            plan.remove.append(pid)

    plan.add.sort()
    plan.remove.sort()
    return plan


def load_entries(session, network) -> tuple[list[Entry], list[str]]:
    """Loads tracked friends with their schedule state."""
    rows = session.execute(
        sqlalchemy_select(Friend, FriendSchedule)
        .outerjoin(
            FriendSchedule,
            and_(
                FriendSchedule.network == Friend.network,
                FriendSchedule.friend_code == Friend.friend_code,
            ),
        )
        .where(Friend.network == network)
        .order_by(Friend.friend_code)
    ).all()

    entries = []
    invalid = []
    for friend, schedule in rows:
        try:
            pid = friend_code_to_principal_id(friend.friend_code)
        except FriendCodeValidityError:
            invalid.append(friend.friend_code)
            continue

        # Seed from the old loop's last_updated so the first run doesn't re-poll everyone.
        last_polled = max(
            int(schedule.last_polled_at if schedule else 0),
            int(friend.last_updated or 0),
        )
        entries.append(
            Entry(
                friend_code=friend.friend_code,
                pid=pid,
                online=bool(friend.online),
                last_online=int(friend.last_online or 0),
                account_creation=int(friend.account_creation or 0),
                refresh_requested=bool(friend.refresh_requested),
                last_polled_at=last_polled,
                consecutive_misses=int(schedule.consecutive_misses if schedule else 0),
                last_accessed=int(friend.last_accessed or 0),
                last_refresh=int(friend.last_refresh or 0),
                profile_retry_at=int(friend.profile_retry_at or 0),
                username=friend.username,
                priority_check_requested=bool(friend.priority_check_requested),
                last_priority_check=int(friend.last_priority_check or 0),
            )
        )
    return entries, invalid


def load_remote(session, network) -> dict[str, int]:
    rows = session.execute(
        sqlalchemy_select(RemoteWindow.friend_code, RemoteWindow.pid).where(
            RemoteWindow.network == network
        )
    ).all()
    return {friend_code: int(pid) for friend_code, pid in rows}


def save_remote(session, network, remote: dict[str, int], now: int) -> None:
    session.execute(delete(RemoteWindow).where(RemoteWindow.network == network))
    if remote:
        session.execute(
            insert(RemoteWindow),
            [
                {
                    "network": network,
                    "friend_code": code,
                    "pid": pid,
                    "added_at": now,
                }
                for code, pid in remote.items()
            ],
        )


def _schedule_insert(session):
    if session.get_bind().dialect.name == "postgresql":
        return postgresql_insert(FriendSchedule)
    return sqlite_insert(FriendSchedule)


def save_polled(session, network, rows: list[tuple[str, int, int, int]], now: int) -> None:
    """rows: (friend_code, last_polled_at, next_due_at, consecutive_misses)."""
    if not rows:
        return

    # Skip codes purged earlier in the same cycle so the FK does not reject the batch.
    codes = [code for code, *_ in rows]
    existing = set(
        session.scalars(
            sqlalchemy_select(Friend.friend_code)
            .where(Friend.friend_code.in_(codes))
            .where(Friend.network == network)
        ).all()
    )
    rows = [row for row in rows if row[0] in existing]
    if not rows:
        return

    statement = _schedule_insert(session)
    statement = statement.on_conflict_do_update(
        index_elements=[FriendSchedule.network, FriendSchedule.friend_code],
        set_={
            "last_polled_at": statement.excluded.last_polled_at,
            "next_due_at": statement.excluded.next_due_at,
            "consecutive_misses": statement.excluded.consecutive_misses,
            "updated_at": statement.excluded.updated_at,
        },
    )
    session.execute(
        statement,
        [
            {
                "network": network,
                "friend_code": code,
                "last_polled_at": polled,
                "next_due_at": due,
                "consecutive_misses": misses,
                "updated_at": now,
            }
            for code, polled, due, misses in rows
        ],
    )


def expire_priority_checks(session, network, now: int, config: Config | None = None) -> int:
    """Clears priority-check flags whose fast-lane window has elapsed.

    Timed-out entries are not due for the immediate fast-lane poll, so the
    worker clears the flag explicitly instead of waiting for the next poll.
    They remain in the slow tier until the post-window grace expires.
    """
    config = config or Config()
    cutoff = now - max(0, config.priority_window)
    result = session.execute(
        update(Friend)
        .where(Friend.network == network)
        .where(Friend.priority_check_requested.is_(True))
        .where(Friend.last_priority_check > 0)
        .where(Friend.last_priority_check <= cutoff)
        .values(priority_check_requested=False)
    )
    return int(result.rowcount or 0)


def forget_friend(session, network, friend_code: str) -> None:
    """Deletes a friend and its schedule/window rows (SQLite has no FK cascade)."""
    session.execute(
        delete(FriendSchedule)
        .where(FriendSchedule.network == network)
        .where(FriendSchedule.friend_code == friend_code)
    )
    session.execute(
        delete(RemoteWindow)
        .where(RemoteWindow.network == network)
        .where(RemoteWindow.friend_code == friend_code)
    )
    session.execute(
        delete(Friend)
        .where(Friend.friend_code == friend_code)
        .where(Friend.network == network)
    )


def _entry_after_poll(entry: Entry, present_pids: set[int], online_pids: set[int] | None, poll_time: int, config: Config | None = None) -> Entry:
    """Returns the entry state reflected by this poll's presence result.

    The scheduler selected the entry using its pre-poll online flag. A slow
    offline user discovered online (or a fast user discovered offline) changes
    lane after the poll; computing the next due interval from the pre-poll
    state would store a 30-minute ETA for a fast-lane user (or vice versa).
    A priority check is only consumed when the console is seen online or its
    promotion window expires; an offline poll keeps the fast-lane promotion so
    the request is not wasted by a console that was offline at poll time.
    """
    config = config or Config()
    keep_priority = entry.priority_check_requested and not _priority_check_expired(entry, poll_time, config)
    if online_pids is None or entry.pid not in present_pids:
        if keep_priority == entry.priority_check_requested:
            return entry
        return replace(entry, priority_check_requested=keep_priority)
    online = entry.pid in online_pids
    return replace(
        entry,
        online=online,
        last_online=poll_time if online else entry.last_online,
        priority_check_requested=keep_priority and not online,
    )


def record_poll_results(session, network, polled: list[Entry], present_pids: set[int], failed_add_pids: set[int], selection_time: int, poll_time: int, config: Config, remote_read_complete: bool = True, online_pids: set[int] | None = None) -> None:
    """Persists poll times, next due times, and purge decisions for one cycle."""
    rows = []
    purged = []
    priority_cleared_codes = []

    if not remote_read_complete:
        # Empty/partial read: treat as unconfirmed; preserve due times and misses.
        for entry in polled:
            updated = _entry_after_poll(entry, present_pids, online_pids, poll_time, config)
            lane_name = lane(updated, poll_time, config)
            interval = interval_for(updated, lane_name, poll_time, config)
            rows.append((entry.friend_code, entry.last_polled_at, entry.last_polled_at + interval, entry.consecutive_misses))
        save_polled(session, network, rows, poll_time)
        return

    for entry in polled:
        updated = _entry_after_poll(entry, present_pids, online_pids, poll_time, config)
        lane_name = lane(updated, poll_time, config)
        add_failed = entry.pid in failed_add_pids
        misses, should_purge = next_misses(
            entry.consecutive_misses,
            present=entry.pid in present_pids,
            counted=lane_name == 'slow',
            add_failed=add_failed,
        )
        interval = interval_for(updated, lane_name, poll_time, config)
        if add_failed:
            # Not polled: keep the old due time so it retries next cycle.
            rows.append((entry.friend_code, entry.last_polled_at, entry.last_polled_at + interval, misses))
            continue
        rows.append((entry.friend_code, poll_time, poll_time + interval, misses))
        if entry.priority_check_requested and not updated.priority_check_requested:
            priority_cleared_codes.append(entry.friend_code)
        if should_purge:
            purged.append(entry.friend_code)
            print(f'Stopped tracking {entry.friend_code}: absent from the remote friendlist for {misses} slow sweeps')

    # Purge first so save_polled skips deleted rows.
    for friend_code in purged:
        forget_friend(session, network, friend_code)
        session.execute(update(DiscordFriends).where(
            DiscordFriends.friend_code == friend_code,
            DiscordFriends.network == network)
            .values(active=False)
        )

    # Keep the UI's "last updated" in sync with the schedule for every user we
    # actually reached, including confirmed-absent ones. A priority check is
    # only cleared once the console is seen online or its window has expired;
    # failed adds and still-offline consoles keep the flag for the next poll.
    polled_codes = [entry.friend_code for entry in polled if entry.pid not in failed_add_pids]
    if polled_codes:
        session.execute(
            update(Friend)
            .where(Friend.friend_code.in_(polled_codes))
            .where(Friend.network == network)
            .values(last_updated=poll_time)
        )
    if priority_cleared_codes:
        session.execute(
            update(Friend)
            .where(Friend.friend_code.in_(priority_cleared_codes))
            .where(Friend.network == network)
            .values(priority_check_requested=False)
        )

    save_polled(session, network, rows, poll_time)


def next_misses(previous: int, present: bool, counted: bool, add_failed: bool, limit: int = DEFAULT_MISS_LIMIT) -> tuple[int, bool]:
    """Only confirmed slow polls increment; fast polls keep the count and add failures reset it."""
    if present or add_failed:
        return 0, False
    if not counted:
        return previous, False
    value = previous + 1
    return value, value >= limit
