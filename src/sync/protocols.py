"""Protocol types for SyncEngine dependencies.

Defines the interfaces that SyncEngine requires from its collaborators,
enabling easier testing and looser coupling.
"""

from datetime import datetime
from typing import Optional, Protocol, runtime_checkable

try:
    from .aw_client import AWBucket, AWEvent
    from .bf_client import SyncResult
except ImportError:
    from sync.aw_client import AWBucket, AWEvent
    from sync.bf_client import SyncResult


@runtime_checkable
class AWClientProtocol(Protocol):
    """Interface for reading events from ActivityWatch."""

    def is_running(self) -> bool: ...

    def get_window_buckets(self) -> list[AWBucket]: ...

    def get_web_buckets(self) -> list[AWBucket]: ...

    def get_afk_buckets(self) -> list[AWBucket]: ...

    def get_latest_afk_event(self) -> Optional[AWEvent]: ...

    def get_input_buckets(self) -> list[AWBucket]: ...

    def get_events_since(
        self, bucket_id: str, since: datetime, limit: int = 1000
    ) -> list[AWEvent]: ...

    def get_events(
        self,
        bucket_id: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        limit: int = 1000,
    ) -> list[AWEvent]: ...


@runtime_checkable
class BFClientProtocol(Protocol):
    """Interface for sending data to BetterFlow API."""

    def is_reachable(self) -> bool: ...

    def get_config(self) -> dict: ...

    def start_session(self) -> dict: ...

    def end_session(self, reason: str = "app_quit") -> dict: ...

    def send_events(self, events: list[dict]) -> SyncResult: ...

    def heartbeat(self, agent_version: str = ...) -> dict: ...

    def get_trends(self) -> dict: ...


@runtime_checkable
class OfflineQueueProtocol(Protocol):
    """Interface for offline event storage and checkpoint tracking."""

    def get_checkpoint(self, bucket_id: str) -> Optional[datetime]: ...

    def set_checkpoint(
        self, bucket_id: str, timestamp: datetime, event_id: Optional[int] = None
    ) -> None: ...

    def get_all_checkpoints(self) -> dict[str, datetime]: ...

    def is_empty(self) -> bool: ...

    def enqueue(self, events: list[dict]) -> int: ...

    def dequeue(self, batch_size: int = 100, max_retries: int = 5) -> list: ...

    def remove(self, event_ids: list[int]) -> int: ...

    def remove_failed(self, max_retries: int = 5) -> int: ...

    def failed_event_summary(self, max_retries: int = 5) -> dict: ...

    def backfill_status_bucket_ids(self, hostname: str) -> int: ...

    def increment_retry(self, event_ids: list[int]) -> None: ...

    def size(self) -> int: ...

    def get_category(self, app_name: str) -> Optional[str]: ...

    def get_all_categories(self) -> dict[str, str]: ...

    def set_category(
        self, app_name: str, category: str, source: str = "server"
    ) -> None: ...

    def expire_old(self, max_age_days: int = 30) -> int: ...

    # Restart-safe per-event counted-time dedup. SyncEngine relies on these to
    # avoid re-counting an event's active seconds across restarts/reconciles.
    # (SyncEngine still guards the calls defensively so plain Mock queues in
    # tests stay tolerant, but the contract belongs on the protocol.)
    def get_counted_times(self, day: str) -> dict[tuple[str, str], float]: ...

    def set_counted_time(
        self, bucket_id: str, event_id: str, counted_seconds: float, day: str
    ) -> None: ...

    def prune_counted_time(self, before_day: str) -> int: ...

    # Clock-skew handling (#336): the persisted clock ledger, and the durable
    # hold for events recorded under a wrong clock whose true time is unknown.
    def get_meta(self, key: str) -> Optional[str]: ...

    def set_meta(self, key: str, value: str) -> None: ...

    def hold_queued(self, reasons: dict[int, str]) -> int: ...
