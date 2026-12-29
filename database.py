import datetime

from sqlalchemy import ForeignKeyConstraint, Index, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.types import BigInteger, DateTime, Integer, String, TypeDecorator

from api.networks import NetworkType
from api.private import DB_URL


class Base(DeclarativeBase):
    pass


class Config(Base):
    __tablename__ = "config"

    network: Mapped[NetworkType] = mapped_column("network", Integer(), primary_key=True)
    backend_uptime: Mapped[datetime.datetime | None] = mapped_column("backend_uptime", DateTime())


class NetworkTypeValue(TypeDecorator):
    impl = Integer

    cache_ok = True
    
    def process_bind_param(self, value, dialect):
        if isinstance(value, NetworkType):
            return value.value
        return value

    def process_result_value(self, value, dialect):
        if value is not None:
            return NetworkType(value)
        return value


class Friend(Base):
    __tablename__ = "friends"

    # A friend code is only unique within a network: Pretendo and Nintendo
    # codes share the same format and can collide.
    friend_code: Mapped[str] = mapped_column("friend_code", String(12), primary_key=True, nullable=False)
    network: Mapped[NetworkType] = mapped_column("network", NetworkTypeValue(), primary_key=True, index=True)
    online: Mapped[bool]
    title_id: Mapped[str]
    upd_id: Mapped[str]
    last_accessed: Mapped[int] = mapped_column("last_accessed", BigInteger(), nullable=False)
    account_creation: Mapped[int] = mapped_column("account_creation", BigInteger(), nullable=False)
    username: Mapped[str | None]
    message: Mapped[str | None]
    mii: Mapped[str | None]
    joinable: Mapped[bool | None]
    game_description: Mapped[str | None]
    last_online: Mapped[int] = mapped_column("last_online", BigInteger(), nullable=False)
    favorite_game: Mapped[int] = mapped_column("favorite_game", BigInteger(), nullable=False)
    refresh_requested: Mapped[bool] = mapped_column("refresh_requested", nullable=False, default=False)
    last_refresh: Mapped[int] = mapped_column("last_refresh", BigInteger(), nullable=False, default=0)
    # User-requested priority bump, limited to once per 24h. The flag stays set
    # while the console is offline during its fast-lane window and clears once
    # it is seen online or the window expires. last_priority_check records the
    # request time for the cooldown and the post-window slow-lane grace.
    priority_check_requested: Mapped[bool] = mapped_column("priority_check_requested", nullable=False, default=False)
    last_priority_check: Mapped[int] = mapped_column("last_priority_check", BigInteger(), nullable=False, default=0)
    # Last presence poll time, advanced every loop.
    last_updated: Mapped[int] = mapped_column("last_updated", BigInteger(), nullable=False, default=0)
    # Do not attempt another profile scrape before this time after a failure.
    profile_retry_at: Mapped[int] = mapped_column("profile_retry_at", BigInteger(), nullable=False, default=0)


class FriendSchedule(Base):
    __tablename__ = "friend_schedule"
    __table_args__ = (
        Index("friend_schedule_due", "network", "next_due_at"),
        ForeignKeyConstraint(
            ["network", "friend_code"],
            ["friends.network", "friends.friend_code"],
            ondelete="CASCADE",
        ),
    )

    network: Mapped[NetworkType] = mapped_column("network", NetworkTypeValue(), primary_key=True)
    friend_code: Mapped[str] = mapped_column("friend_code", String(12), primary_key=True)
    last_polled_at: Mapped[int] = mapped_column("last_polled_at", BigInteger(), nullable=False, default=0)
    next_due_at: Mapped[int] = mapped_column("next_due_at", BigInteger(), nullable=False, default=0)
    consecutive_misses: Mapped[int] = mapped_column("consecutive_misses", Integer(), nullable=False, default=0)
    updated_at: Mapped[int] = mapped_column("updated_at", BigInteger(), nullable=False, default=0)


class RemoteWindow(Base):
    __tablename__ = "remote_window"
    __table_args__ = (Index("remote_window_added", "network", "added_at"),)

    network: Mapped[NetworkType] = mapped_column("network", NetworkTypeValue(), primary_key=True)
    friend_code: Mapped[str] = mapped_column("friend_code", String(12), primary_key=True)
    pid: Mapped[int] = mapped_column("pid", BigInteger(), nullable=False)
    added_at: Mapped[int] = mapped_column("added_at", BigInteger(), nullable=False, default=0)


class BackendMetrics(Base):
    __tablename__ = "backend_metrics"

    network: Mapped[NetworkType] = mapped_column("network", NetworkTypeValue(), primary_key=True)
    loop_counter: Mapped[int] = mapped_column("loop_counter", Integer(), nullable=False, default=0)
    total_users_processed: Mapped[int] = mapped_column("total_users_processed", Integer(), nullable=False, default=0)
    total_loop_time: Mapped[float] = mapped_column("total_loop_time", nullable=False, default=0.0)
    last_loop_start_time: Mapped[float] = mapped_column("last_loop_start_time", nullable=False, default=0.0)
    last_loop_end_time: Mapped[float] = mapped_column("last_loop_end_time", nullable=False, default=0.0)
    last_loop_duration: Mapped[float] = mapped_column("last_loop_duration", nullable=False, default=0.0)
    current_loop_queue: Mapped[int] = mapped_column("current_loop_queue", Integer(), nullable=False, default=0)
    last_loop_queue: Mapped[int] = mapped_column("last_loop_queue", Integer(), nullable=False, default=0)
    fast_loop_current: Mapped[int] = mapped_column("fast_loop_current", Integer(), nullable=False, default=0)
    fast_loop_total: Mapped[int] = mapped_column("fast_loop_total", Integer(), nullable=False, default=0)
    fast_loop_skipped: Mapped[int] = mapped_column("fast_loop_skipped", Integer(), nullable=False, default=0)
    fast_loop_failed: Mapped[int] = mapped_column("fast_loop_failed", Integer(), nullable=False, default=0)
    fast_loop_last_update: Mapped[float] = mapped_column("fast_loop_last_update", nullable=False, default=0.0)
    slow_loop_current: Mapped[int] = mapped_column("slow_loop_current", Integer(), nullable=False, default=0)
    slow_loop_total: Mapped[int] = mapped_column("slow_loop_total", Integer(), nullable=False, default=0)
    slow_loop_skipped: Mapped[int] = mapped_column("slow_loop_skipped", Integer(), nullable=False, default=0)
    slow_loop_failed: Mapped[int] = mapped_column("slow_loop_failed", Integer(), nullable=False, default=0)
    slow_loop_last_update: Mapped[float] = mapped_column("slow_loop_last_update", nullable=False, default=0.0)
    backend_start_time: Mapped[float] = mapped_column("backend_start_time", nullable=False, default=0.0)
    network_status: Mapped[str] = mapped_column("network_status", String(16), nullable=False, default='up')
    loop_mode: Mapped[str] = mapped_column("loop_mode", String(8), nullable=False, default='')


class DiscordFriends(Base):
    __tablename__ = "discord_friends"

    id: Mapped[int] = mapped_column(BigInteger(), primary_key=True)
    friend_code: Mapped[str] = mapped_column("friend_code", primary_key=True, nullable=False)
    network: Mapped[NetworkType] = mapped_column("network", NetworkTypeValue(), primary_key=True)
    active: Mapped[bool]
    # Console health code; health_reason maps via api.health.HEALTH_REASONS.
    health: Mapped[str] = mapped_column("health", String(16), nullable=False, default='ok')
    health_reason: Mapped[str | None] = mapped_column("health_reason", String(32))
    health_updated: Mapped[int] = mapped_column("health_updated", BigInteger(), nullable=False, default=0)


class Discord(Base):
    __tablename__ = "discord"

    id: Mapped[int] = mapped_column("id", BigInteger(), primary_key=True, nullable=False, unique=True)
    refresh_token: Mapped[str]
    bearer_token: Mapped[str]
    rpc_session_token: Mapped[str | None]
    site_session_token: Mapped[str | None] = mapped_column("site_session_token", unique=True)
    last_accessed: Mapped[int] = mapped_column("last_accessed", BigInteger(), nullable=False)
    generation_date: Mapped[int] = mapped_column("generation_date", BigInteger(), nullable=False)
    show_profile_button: Mapped[bool] = mapped_column("show_profile_button", nullable=False, default=True)
    show_small_image: Mapped[bool] = mapped_column("show_small_image", nullable=False, default=True)
    rpc_enabled: Mapped[bool] = mapped_column("rpc_enabled", nullable=False, default=True)
    api_key: Mapped[str] = mapped_column("api_key", String(32), nullable=False)


def start_db_time(uptime: datetime.datetime | None, network_type: NetworkType):
    """Updates the database to track the starting time for the specific backend.

    Only the worker owns this value; callers must not use it to mark a network
    offline just because a process restarted.
    """
    engine = create_engine(get_db_url())
    try:
        with Session(engine) as session:
            config = session.get(Config, network_type)
            if config is None:
                config = Config(network=network_type, backend_uptime=uptime)
                session.add(config)
            else:
                config.backend_uptime = uptime
            session.commit()
    finally:
        engine.dispose()


def get_db_url() -> str:
    return DB_URL
