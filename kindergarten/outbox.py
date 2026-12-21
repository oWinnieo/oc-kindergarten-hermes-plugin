"""Profile-local serial outbox; hooks never perform network I/O."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .client import HttpOutcome, KindergartenClient
from .config import Connection, ProfileStore

MAX_OUTBOX_ITEMS = 500
MAX_OUTBOX_BYTES = 5 * 1024 * 1024
ROUND_BACKOFF_START_SECONDS = 2.0
ROUND_BACKOFF_MAX_SECONDS = 300.0
# A queued event whose rounds keep raising is set aside after this many tries.
MAX_HEAD_FAILURES = 5
MAX_QUARANTINE_ITEMS = 50

logger = logging.getLogger("kirara")


def _write_item(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".event-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class SerialOutbox:
    def __init__(
        self,
        store: ProfileStore,
        connection_loader: Callable[[], Connection | None] | None = None,
        client_factory: Callable[[str], KindergartenClient] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.connection_loader = connection_loader or store.load_connection
        self.client_factory = client_factory or (lambda endpoint: KindergartenClient(endpoint))
        self.clock = clock
        self._condition = threading.Condition()
        # At most one recent preview, never persisted or reused on retries.
        self._preview: tuple[Path, Connection, str, float] | None = None
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._failed_rounds = 0
        self._head_path: Path | None = None
        self._failing_head: Path | None = None
        self._head_failures = 0

    def start(self) -> None:
        with self._condition:
            if self._thread and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = threading.Thread(
                target=self._run,
                name="kirara-outbox",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def enqueue(self, payload: dict[str, Any]) -> bool:
        state = self.store.load_delivery_state()
        if state.get("blockedReason") in {"unauthorized", "inactive"}:
            return False
        event_id = payload.get("bridgeEventId")
        if not isinstance(event_id, str) or not event_id:
            return False
        safe_id = "".join(character for character in event_id if character.isalnum())[:80]
        path = self.store.outbox_dir / f"{time.time_ns():020d}-{safe_id}.json"
        if isinstance(payload.get("data"), dict):
            data = dict(payload["data"])
            preview = data.pop("messageContent", None)
            payload = {**payload, "data": data}
            if preview and payload.get("hook") == "post_llm_call":
                connection = self.connection_loader()
                if connection and connection.share_replies:
                    with self._condition:
                        self._preview = (path, connection, preview, self.clock())
        _write_item(
            path,
            {
                "schemaVersion": 1,
                "attempt": 0,
                "nextAttemptAt": 0,
                "payload": payload,
            },
        )
        self._enforce_bounds()
        self.start()
        with self._condition:
            self._condition.notify_all()
        return True

    def pending_count(self) -> int:
        return len(self._paths())

    def pending_bytes(self) -> int:
        total = 0
        for path in self._paths():
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                pass
        return total

    @property
    def quarantine_dir(self) -> Path:
        return self.store.outbox_dir / "quarantine"

    def _quarantined_paths(self) -> list[Path]:
        try:
            return sorted(self.quarantine_dir.glob("*.json"))
        except OSError:
            return []

    def quarantined_count(self) -> int:
        return len(self._quarantined_paths())

    def clear(self) -> None:
        with self._condition:
            self._preview = None
        for path in [*self._paths(), *self._quarantined_paths()]:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def reset_after_pair(self) -> None:
        self.store.clear_delivery_state()
        with self._condition:
            self._condition.notify_all()

    def flush_once(self) -> bool:
        self._head_path = None
        connection = self.connection_loader()
        if connection is None:
            return False
        state = self.store.load_delivery_state()
        if state.get("blockedReason") in {"unauthorized", "inactive"}:
            return False
        paths = self._paths()
        if not paths:
            return False
        path = paths[0]
        self._head_path = path
        item = self._read_item(path)
        if item is None:
            self._unlink(path)
            return True
        try:
            next_attempt_at = float(item.get("nextAttemptAt", 0))
            int(item.get("attempt", 0))
        except (TypeError, ValueError):
            next_attempt_at = None
        payload = item.get("payload")
        if next_attempt_at is None or not isinstance(payload, dict):
            # A damaged queue item must not block the items behind it.
            self._unlink(path)
            return True
        if next_attempt_at > self.clock():
            return False
        client = self.client_factory(connection.endpoint)
        if isinstance(payload.get("data"), dict):
            # Old plugin versions could have left plaintext in a pending item.
            payload["data"].pop("messageContent", None)
        with self._condition:
            preview = self._preview
            if preview and (preview[0] == path or self.clock() - preview[3] > 15):
                self._preview = None
        if (preview and preview[0] == path and preview[1] == connection
                and self.clock() - preview[3] <= 15 and connection.share_replies
                and client.allows_preview(payload, connection.token)):
            payload = {**payload, "data": {**payload["data"], "messageContent": preview[2]}}
        outcome = client.send_event(payload, connection.token)
        self._handle_outcome(path, item, outcome)
        return True

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._stopped:
                    return
            try:
                progressed = self.flush_once()
            except Exception as error:
                # One bad round must never end delivery for the whole process.
                delay = self._round_failed(error)
                deadline = time.monotonic() + delay
                with self._condition:
                    while not self._stopped:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._condition.wait(timeout=remaining)
                continue
            self._failed_rounds = 0
            with self._condition:
                if self._stopped:
                    return
                self._condition.wait(timeout=0.05 if progressed else 1.0)

    def _round_failed(self, error: Exception) -> float:
        head = self._head_path
        if head is not None and head == self._failing_head:
            self._head_failures += 1
        else:
            self._failing_head = head
            self._head_failures = 1 if head is not None else 0
        if head is not None and self._head_failures >= MAX_HEAD_FAILURES:
            self._quarantine(head)
            self._failing_head = None
            self._head_failures = 0
            self._failed_rounds = 0
            logger.warning(
                "Kirara set aside a queued event that kept failing (%s); continuing.",
                type(error).__name__,
            )
            self._record_error(type(error).__name__, "event_quarantined")
            return 0.0
        self._failed_rounds += 1
        delay = min(
            ROUND_BACKOFF_MAX_SECONDS,
            ROUND_BACKOFF_START_SECONDS * 2 ** min(self._failed_rounds - 1, 16),
        )
        # Type name only: exception text could echo queued data or a URL.
        logger.warning(
            "Kirara delivery round failed (%s); retrying in %.0f s.",
            type(error).__name__,
            delay,
        )
        self._record_error(type(error).__name__, "unexpected_error")
        return delay

    def _record_error(self, error_type: str, reason: str) -> None:
        try:
            state = self.store.load_delivery_state()
            state.update(
                {
                    "lastErrorAt": _utc_now(),
                    "lastErrorType": error_type[:64],
                    "lastErrorReason": reason[:64],
                }
            )
            self.store.save_delivery_state(state)
        except Exception:
            pass

    def _handle_outcome(
        self,
        path: Path,
        item: dict[str, Any],
        outcome: HttpOutcome,
    ) -> None:
        if outcome.successful:
            self._unlink(path)
            self.store.save_delivery_state(
                {"lastSuccessAt": _utc_now(), "lastHttpStatus": outcome.status or 0}
            )
            return
        if outcome.category in {"unauthorized", "inactive"}:
            self.store.save_delivery_state(
                {
                    "blockedReason": outcome.category,
                    "lastHttpStatus": outcome.status or 0,
                }
            )
            self._record_error(
                f"HTTP {outcome.status}" if outcome.status else "HttpOutcome",
                outcome.category,
            )
            return
        if outcome.category == "client_error":
            self._unlink(path)
            self.store.save_delivery_state(
                {"lastHttpStatus": outcome.status or 0}
            )
            return
        attempt = int(item.get("attempt", 0)) + 1
        item["attempt"] = attempt
        item["nextAttemptAt"] = self.clock() + min(300, 2 ** min(attempt, 8))
        _write_item(path, item)
        if outcome.status is not None:
            self.store.save_delivery_state({"lastHttpStatus": outcome.status})
        self._record_error(
            f"HTTP {outcome.status}" if outcome.status else "HttpOutcome",
            outcome.category,
        )

    def _quarantine(self, path: Path) -> None:
        """Move one event out of the queue; never keep reply text on disk."""
        try:
            item = self._read_item(path)
            if item is not None:
                payload = item.get("payload")
                if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                    payload["data"].pop("messageContent", None)
                _write_item(self.quarantine_dir / path.name, item)
                for old in self._quarantined_paths()[:-MAX_QUARANTINE_ITEMS]:
                    self._unlink(old)
        finally:
            self._unlink(path)

    def _read_item(self, path: Path) -> dict[str, Any] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _paths(self) -> list[Path]:
        try:
            return sorted(self.store.outbox_dir.glob("*.json"))
        except OSError:
            return []

    def _enforce_bounds(self) -> None:
        paths = self._paths()
        total = sum(path.stat().st_size for path in paths if path.exists())
        while paths and (len(paths) > MAX_OUTBOX_ITEMS or total > MAX_OUTBOX_BYTES):
            oldest = paths.pop(0)
            try:
                total -= oldest.stat().st_size
            except FileNotFoundError:
                pass
            self._unlink(oldest)

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
