from __future__ import annotations

import json
import hashlib
import hmac
import math
import os
import secrets
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


CURRENT_TABLE = "homey_observer_current"
HISTORY_TABLE = "homey_observer_history"
STATUS_TABLE = "homey_observer_status"


class ObservationError(Exception):
    """An observation could not be represented safely."""


class TokenStoreError(Exception):
    """Private token storage is unavailable or invalid."""


class IngestValidationError(ValueError):
    """An inbound observer event did not match the supported contract."""


class IngestConflictError(ValueError):
    """An event was replayed inconsistently or arrived out of sequence."""


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ObservationError("Homey returned a non-finite number.")
        return value
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: json_safe(item) for key, item in value.items()}
    raise ObservationError("Homey returned a value that is not JSON-safe.")


def observation_fields(
    attributes: dict[str, Any], capabilities: dict[str, Any]
) -> dict[str, Any]:
    fields = {key: json_safe(value) for key, value in attributes.items()}
    fields.update(
        {
            f"capability.{capability_id}": json_safe(value)
            for capability_id, value in capabilities.items()
        }
    )
    return fields


def json_values_equal(left: Any, right: Any) -> bool:
    left_json = json.dumps(left, sort_keys=True, separators=(",", ":"), allow_nan=False)
    right_json = json.dumps(right, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return left_json == right_json


def _validate_json_tree(
    value: Any, *, depth: int = 0, budget: list[int] | None = None
) -> None:
    if budget is None:
        budget = [20_000]
    budget[0] -= 1
    if budget[0] < 0 or depth > 32:
        raise IngestValidationError("event value is too complex.")
    if value is None or isinstance(value, (str, bool)):
        if isinstance(value, str) and len(value) > 8192:
            raise IngestValidationError("event value is too large.")
        return
    if isinstance(value, int):
        if abs(value) > 9_007_199_254_740_991:
            raise IngestValidationError("event integer is outside the supported range.")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise IngestValidationError("event number is not finite.")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_tree(item, depth=depth + 1, budget=budget)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                raise IngestValidationError("event object key is invalid.")
            _validate_json_tree(item, depth=depth + 1, budget=budget)
        return
    raise IngestValidationError("event contains an unsupported JSON value.")


def _validate_device_state(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or set(value) != {"id", "attributes", "capabilities"}
        or not isinstance(value.get("id"), str)
        or not value["id"]
        or len(value["id"]) > 256
        or not isinstance(value.get("attributes"), dict)
        or not isinstance(value.get("capabilities"), dict)
    ):
        raise IngestValidationError("device state is invalid.")
    _validate_json_tree(value["attributes"])
    _validate_json_tree(value["capabilities"])
    return value


def validate_ingest_events(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict) or set(value) != {"events"}:
        raise IngestValidationError("request must contain only an events array.")
    events = value.get("events")
    if not isinstance(events, list) or not 1 <= len(events) <= 100:
        raise IngestValidationError("events must contain between 1 and 100 items.")
    validated = []
    previous_source = None
    previous_homey = None
    previous_sequence = None
    for event in events:
        if not isinstance(event, dict) or set(event) != {
            "event_id",
            "source_id",
            "sequence",
            "homey_id",
            "occurred_at",
            "type",
            "data",
        }:
            raise IngestValidationError("event envelope is invalid.")
        event_id = event.get("event_id")
        try:
            uuid.UUID(event_id)
        except (ValueError, TypeError, AttributeError):
            raise IngestValidationError("event ID must be a UUID.") from None
        source_id = event.get("source_id")
        homey_id = event.get("homey_id")
        sequence = event.get("sequence")
        if (
            not isinstance(source_id, str)
            or not source_id
            or len(source_id) > 256
            or homey_id != source_id
            or isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or not 1 <= sequence <= 9_223_372_036_854_775_807
        ):
            raise IngestValidationError("event source or sequence is invalid.")
        if previous_source is not None and (
            source_id != previous_source
            or homey_id != previous_homey
            or sequence != previous_sequence + 1
        ):
            raise IngestValidationError("events must be ordered and contiguous.")
        occurred_at = event.get("occurred_at")
        if not isinstance(occurred_at, str) or len(occurred_at) > 64:
            raise IngestValidationError("event timestamp is invalid.")
        try:
            parsed_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        except ValueError:
            raise IngestValidationError("event timestamp is invalid.") from None
        if parsed_at.tzinfo is None:
            raise IngestValidationError("event timestamp must include a timezone.")
        kind = event.get("type")
        data = event.get("data")
        if kind == "snapshot":
            if (
                not isinstance(data, dict)
                or set(data) != {"kind", "devices"}
                or data.get("kind") not in {"startup", "reconnect", "capability"}
                or not isinstance(data.get("devices"), list)
                or len(data["devices"]) > 5000
            ):
                raise IngestValidationError("snapshot event is invalid.")
            for device in data["devices"]:
                _validate_device_state(device)
            ids = [device["id"] for device in data["devices"]]
            if len(ids) != len(set(ids)):
                raise IngestValidationError("snapshot contains duplicate device IDs.")
        elif kind == "device.upsert":
            _validate_device_state(data)
        elif kind == "device.remove":
            if (
                not isinstance(data, dict)
                or set(data) != {"id"}
                or not isinstance(data.get("id"), str)
                or not data["id"]
                or len(data["id"]) > 256
            ):
                raise IngestValidationError("device removal event is invalid.")
        elif kind == "gap":
            if (
                not isinstance(data, dict)
                or set(data) != {"reason"}
                or data.get("reason") not in {
                    "outbox_overflow",
                    "snapshot_exceeds_capacity",
                }
            ):
                raise IngestValidationError("gap event is invalid.")
        else:
            raise IngestValidationError("event type is not supported.")
        _validate_json_tree(data)
        normalized = dict(event)
        normalized["occurred_at"] = parsed_at.astimezone(timezone.utc).isoformat()
        validated.append(normalized)
        previous_source = source_id
        previous_homey = homey_id
        previous_sequence = sequence
    return validated


class PrivateTokenStore:
    """Atomically persist OAuth tokens in a private, service-owned directory."""

    def __init__(self, path: str):
        token_path = Path(path)
        if not token_path.is_absolute():
            raise TokenStoreError("HOMEY_TOKEN_FILE must be an absolute path.")
        parent = token_path.parent
        try:
            if parent.is_symlink() or parent.resolve(strict=True) != parent:
                raise TokenStoreError("HOMEY_TOKEN_FILE parent must not use symlinks.")
            parent_stat = parent.stat()
        except OSError:
            raise TokenStoreError("HOMEY_TOKEN_FILE parent directory is unavailable.") from None
        if not stat.S_ISDIR(parent_stat.st_mode) or parent_stat.st_uid != os.getuid():
            raise TokenStoreError(
                "HOMEY_TOKEN_FILE parent must be owned by the service user."
            )
        if stat.S_IMODE(parent_stat.st_mode) & 0o077:
            raise TokenStoreError("HOMEY_TOKEN_FILE parent must have owner-only permissions.")
        self.path = token_path

    def load(self) -> dict[str, Any] | None:
        try:
            if self.path.is_symlink():
                raise TokenStoreError("HOMEY_TOKEN_FILE must not be a symbolic link.")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(self.path, flags)
            except FileNotFoundError:
                return None
            file_stat = os.fstat(descriptor)
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_uid != os.getuid()
                or stat.S_IMODE(file_stat.st_mode) & 0o077
            ):
                os.close(descriptor)
                raise TokenStoreError(
                    "HOMEY_TOKEN_FILE must be a private service-owned file."
                )
            with os.fdopen(descriptor, "r", encoding="utf-8") as token_file:
                value = json.load(token_file)
        except TokenStoreError:
            raise
        except (OSError, ValueError):
            raise TokenStoreError("HOMEY_TOKEN_FILE could not be read safely.") from None
        expires_at = value.get("expires_at") if isinstance(value, dict) else None
        try:
            valid_expiry = (
                isinstance(expires_at, (int, float))
                and not isinstance(expires_at, bool)
                and math.isfinite(float(expires_at))
            )
        except (OverflowError, TypeError, ValueError):
            valid_expiry = False
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("access_token"), str)
            or not value["access_token"]
            or not isinstance(value.get("refresh_token"), str)
            or not value["refresh_token"]
            or not valid_expiry
            or not isinstance(value.get("account_id"), str)
            or not value["account_id"]
            or (
                value.get("selected_homey_id") is not None
                and not isinstance(value.get("selected_homey_id"), str)
            )
        ):
            raise TokenStoreError("HOMEY_TOKEN_FILE has an invalid format.")
        return value

    def save(self, value: dict[str, Any]) -> None:
        try:
            payload = json.dumps(
                value, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError):
            raise TokenStoreError("HOMEY_TOKEN_FILE could not be written safely.") from None
        temp_path = self.path.with_name(f".{self.path.name}.{secrets.token_hex(12)}.tmp")
        descriptor = None
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(temp_path, flags, 0o600)
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as token_file:
                descriptor = None
                token_file.write(payload)
                token_file.flush()
                os.fsync(token_file.fileno())
            os.replace(temp_path, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except (OSError, TypeError, ValueError):
            if descriptor is not None:
                os.close(descriptor)
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise TokenStoreError("HOMEY_TOKEN_FILE could not be written safely.") from None


class PostgresRepository:
    """Read/write only the application-owned observer tables."""

    def __init__(self, dsn: str):
        self.dsn = dsn

    @staticmethod
    def _connect(dsn: str):
        import psycopg

        return psycopg.connect(dsn, connect_timeout=5)

    def verify(self) -> None:
        required = [
            CURRENT_TABLE,
            HISTORY_TABLE,
            STATUS_TABLE,
            "homey_observer_streams",
            "homey_observer_events",
            "homey_observer_gaps",
        ]
        with self._connect(self.dsn) as connection:
            rows = connection.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name = ANY(%s)
                """,
                [required],
            ).fetchall()
            found = {row[0] for row in rows}
        missing = set(required) - found
        if missing:
            raise RuntimeError("Observer schema is missing; apply schema.sql first.")

    def controller_layout(self) -> dict[str, Any]:
        with self._connect(self.dsn) as connection:
            row = connection.execute(
                "SELECT layout FROM home_controller_layout WHERE singleton_id = 1"
            ).fetchone()
        return row[0] if row else None

    def controller_database_metrics(self) -> dict[str, Any]:
        with self._connect(self.dsn) as connection:
            row = connection.execute(
                """
                SELECT pg_database_size(current_database()),
                       current_setting('server_version'),
                       (SELECT COALESCE(SUM(n_live_tup), 0)
                        FROM pg_stat_user_tables
                        WHERE schemaname = current_schema()
                          AND relname IN ('homey_observer_current', 'homey_observer_history',
                                          'homey_observer_events'))
                """
            ).fetchone()
        return {"size_bytes": row[0], "version": row[1], "estimated_rows": int(row[2])}

    def save_controller_layout(self, layout: dict[str, Any]) -> None:
        with self._connect(self.dsn) as connection:
            connection.execute(
                """
                INSERT INTO home_controller_layout (singleton_id, layout, updated_at)
                VALUES (1, %s, now())
                ON CONFLICT (singleton_id) DO UPDATE
                SET layout = EXCLUDED.layout, updated_at = EXCLUDED.updated_at
                """,
                (json.dumps(layout),),
            )

    def ingest_events(
        self,
        events: list[dict[str, Any]],
        *,
        retention_days: int,
        received_at: datetime | None = None,
    ) -> list[str]:
        if not events:
            raise IngestValidationError("events cannot be empty.")
        instant = (received_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        first = events[0]
        source_id = first["source_id"]
        homey_id = first["homey_id"]
        acknowledged = []
        with self._connect(self.dsn) as connection:
            connection.execute(
                f"""
                INSERT INTO homey_observer_streams
                    (homey_id, source_id, last_sequence, gap_count)
                VALUES (%s, %s, 0, 0)
                ON CONFLICT DO NOTHING
                """,
                (homey_id, source_id),
            )
            stream = connection.execute(
                """
                SELECT source_id, last_sequence, gap_count
                FROM homey_observer_streams
                WHERE homey_id = %s
                FOR UPDATE
                """,
                (homey_id,),
            ).fetchone()
            if stream is None or stream[0] != source_id:
                raise IngestConflictError("Homey event source does not match the stored stream.")
            last_sequence = stream[1]
            gap_count = stream[2]

            for event in events:
                canonical = json.dumps(
                    event, sort_keys=True, separators=(",", ":"), allow_nan=False
                )
                digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                duplicate = connection.execute(
                    """
                    SELECT event_id::text, source_id, source_sequence, event_hash
                    FROM homey_observer_events
                    WHERE event_id = %s OR (source_id = %s AND source_sequence = %s)
                    FOR UPDATE
                    """,
                    (event["event_id"], source_id, event["sequence"]),
                ).fetchone()
                if duplicate:
                    same = (
                        duplicate[0] == event["event_id"]
                        and duplicate[1] == source_id
                        and duplicate[2] == event["sequence"]
                        and hmac.compare_digest(duplicate[3], digest)
                    )
                    if not same:
                        raise IngestConflictError(
                            "Event ID or sequence was previously used for different content."
                        )
                    acknowledged.append(event["event_id"])
                    continue
                if event["sequence"] != last_sequence + 1:
                    raise IngestConflictError("Event sequence is not the next expected value.")

                occurred_at = datetime.fromisoformat(
                    event["occurred_at"].replace("Z", "+00:00")
                ).astimezone(timezone.utc)
                connection.execute(
                    """
                    INSERT INTO homey_observer_events
                        (event_id, source_id, source_sequence, homey_id,
                         event_hash, received_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        event["event_id"],
                        source_id,
                        event["sequence"],
                        homey_id,
                        digest,
                        instant,
                    ),
                )
                is_gap = self._apply_ingest_event(
                    connection,
                    event,
                    occurred_at=occurred_at,
                    received_at=instant,
                    baseline=(event["type"] == "snapshot" and last_sequence == 0),
                )
                if is_gap:
                    gap_count += 1
                    connection.execute(
                        """
                        INSERT INTO homey_observer_gaps
                            (homey_id, source_id, source_sequence, gap_at, reason)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (
                            homey_id,
                            source_id,
                            event["sequence"],
                            instant,
                            is_gap,
                        ),
                    )
                last_sequence = event["sequence"]
                connection.execute(
                    """
                    UPDATE homey_observer_streams
                    SET last_sequence = %s,
                        last_event_at = %s,
                        last_received_at = %s,
                        gap_count = %s,
                        last_gap_at = CASE WHEN %s THEN %s ELSE last_gap_at END
                    WHERE homey_id = %s
                    """,
                    (
                        last_sequence,
                        occurred_at,
                        instant,
                        gap_count,
                        bool(is_gap),
                        instant,
                        homey_id,
                    ),
                )
                acknowledged.append(event["event_id"])

            connection.execute(
                f"""
                DELETE FROM {HISTORY_TABLE}
                WHERE observed_at < %s
                """,
                (instant - timedelta(days=retention_days),),
            )
            connection.execute(
                f"""
                INSERT INTO {STATUS_TABLE}
                    (singleton_id, state, selected_homey_id, last_success_at, last_error, updated_at)
                VALUES (1, 'ok', %s, %s, NULL, %s)
                ON CONFLICT (singleton_id) DO UPDATE SET
                    state = 'ok',
                    selected_homey_id = EXCLUDED.selected_homey_id,
                    last_success_at = EXCLUDED.last_success_at,
                    last_error = NULL,
                    updated_at = EXCLUDED.updated_at
                """,
                (homey_id, instant, instant),
            )
        return acknowledged

    def _apply_ingest_event(
        self,
        connection,
        event: dict[str, Any],
        *,
        occurred_at: datetime,
        received_at: datetime,
        baseline: bool,
    ) -> str | None:
        homey_id = event["homey_id"]
        sequence = event["sequence"]
        source_id = event["source_id"]
        kind = event["type"]
        data = event["data"]
        if kind == "snapshot":
            prior_rows = connection.execute(
                f"""
                SELECT device_id, present, attributes, capabilities
                FROM {CURRENT_TABLE}
                WHERE homey_id = %s
                FOR UPDATE
                """,
                (homey_id,),
            ).fetchall()
            prior_ids = {row[0] for row in prior_rows}
            has_history = connection.execute(
                f"SELECT EXISTS (SELECT 1 FROM {HISTORY_TABLE} WHERE homey_id = %s)",
                (homey_id,),
            ).fetchone()[0]
            reason = None
            if data["kind"] == "reconnect":
                reason = "source_reconnected; transitions while disconnected are unknown"
            elif data["kind"] == "capability":
                reason = "capability_snapshot; intermediate changes may be unavailable"
            elif prior_ids or has_history:
                reason = "startup_reconciliation; prior state already existed"

            observed = {device["id"]: device for device in data["devices"]}
            for device in observed.values():
                self._apply_device_state(
                    connection,
                    homey_id,
                    device,
                    occurred_at=occurred_at,
                    received_at=received_at,
                    source_id=source_id,
                    sequence=sequence,
                    record_history=baseline and not prior_ids and not has_history,
                )
            for row in prior_rows:
                device_id, present = row[0], row[1]
                if present and device_id not in observed:
                    connection.execute(
                        f"""
                        UPDATE {CURRENT_TABLE}
                        SET observed_at = %s, present = FALSE,
                            source_id = %s, source_sequence = %s
                        WHERE homey_id = %s AND device_id = %s
                        """,
                        (received_at, source_id, sequence, homey_id, device_id),
                    )
            return reason
        if kind == "gap":
            if data["reason"] == "snapshot_exceeds_capacity":
                return "snapshot exceeded the durable outbox capacity"
            return "outbox_overflow; one or more source changes were not queued"
        if kind == "device.upsert":
            self._apply_device_state(
                connection,
                homey_id,
                data,
                occurred_at=occurred_at,
                received_at=received_at,
                source_id=source_id,
                sequence=sequence,
                record_history=True,
            )
            return None

        device_id = data["id"]
        prior = connection.execute(
            f"""
            SELECT present FROM {CURRENT_TABLE}
            WHERE homey_id = %s AND device_id = %s
            FOR UPDATE
            """,
            (homey_id, device_id),
        ).fetchone()
        if prior and prior[0]:
            self._insert_change(
                connection,
                occurred_at,
                homey_id,
                device_id,
                "presence",
                True,
                True,
                True,
                False,
                "changed",
            )
            connection.execute(
                f"""
                UPDATE {CURRENT_TABLE}
                SET observed_at = %s, present = FALSE,
                    source_id = %s, source_sequence = %s
                WHERE homey_id = %s AND device_id = %s
                """,
                (received_at, source_id, sequence, homey_id, device_id),
            )
        return None

    def _apply_device_state(
        self,
        connection,
        homey_id: str,
        device: dict[str, Any],
        *,
        occurred_at: datetime,
        received_at: datetime,
        source_id: str,
        sequence: int,
        record_history: bool,
    ) -> None:
        device_id = device["id"]
        attributes = device["attributes"]
        capabilities = device["capabilities"]
        prior = connection.execute(
            f"""
            SELECT present, attributes, capabilities
            FROM {CURRENT_TABLE}
            WHERE homey_id = %s AND device_id = %s
            FOR UPDATE
            """,
            (homey_id, device_id),
        ).fetchone()
        prior_fields = {}
        prior_present = False
        if prior:
            prior_present, prior_attributes, prior_capabilities = prior
            prior_fields = observation_fields(prior_attributes, prior_capabilities)
            if record_history and not prior_present:
                self._insert_change(
                    connection,
                    occurred_at,
                    homey_id,
                    device_id,
                    "presence",
                    True,
                    False,
                    True,
                    True,
                    "changed",
                )
        elif record_history:
            self._insert_change(
                connection,
                occurred_at,
                homey_id,
                device_id,
                "presence",
                False,
                None,
                True,
                True,
                "initial",
            )

        current_fields = observation_fields(attributes, capabilities)
        if record_history:
            for field in sorted(prior_fields.keys() | current_fields.keys()):
                old_present = field in prior_fields
                new_present = field in current_fields
                old_value = prior_fields.get(field)
                new_value = current_fields.get(field)
                if (
                    not prior
                    or old_present != new_present
                    or (
                        old_present
                        and new_present
                        and not json_values_equal(old_value, new_value)
                    )
                ):
                    self._insert_change(
                        connection,
                        occurred_at,
                        homey_id,
                        device_id,
                        field,
                        old_present,
                        old_value,
                        new_present,
                        new_value,
                        "initial" if not prior else "changed",
                    )

        connection.execute(
            f"""
            INSERT INTO {CURRENT_TABLE}
                (homey_id, device_id, observed_at, present, attributes, capabilities,
                 source_id, source_sequence)
            VALUES (%s, %s, %s, TRUE, %s, %s, %s, %s)
            ON CONFLICT (homey_id, device_id) DO UPDATE SET
                observed_at = EXCLUDED.observed_at,
                present = TRUE,
                attributes = EXCLUDED.attributes,
                capabilities = EXCLUDED.capabilities,
                source_id = EXCLUDED.source_id,
                source_sequence = EXCLUDED.source_sequence
            """,
            (
                homey_id,
                device_id,
                received_at,
                json.dumps(attributes),
                json.dumps(capabilities),
                source_id,
                sequence,
            ),
        )

    def record_failure(
        self, *, state: str, selected_homey_id: str | None, error: str, at: datetime
    ) -> None:
        timestamp = at.astimezone(timezone.utc)
        with self._connect(self.dsn) as connection:
            connection.execute(
                f"""
                INSERT INTO {STATUS_TABLE}
                    (singleton_id, state, selected_homey_id, last_success_at, last_error, updated_at)
                VALUES (
                    1, %s, %s,
                    (SELECT last_success_at FROM {STATUS_TABLE} WHERE singleton_id = 1),
                    %s, %s
                )
                ON CONFLICT (singleton_id) DO UPDATE SET
                    state = EXCLUDED.state,
                    selected_homey_id = EXCLUDED.selected_homey_id,
                    last_error = EXCLUDED.last_error,
                    updated_at = EXCLUDED.updated_at
                """,
                (state, selected_homey_id, error, timestamp),
            )

    def prune_history(self, *, at: datetime, retention_days: int) -> None:
        cutoff = at.astimezone(timezone.utc) - timedelta(days=retention_days)
        with self._connect(self.dsn) as connection:
            connection.execute(
                f"DELETE FROM {HISTORY_TABLE} WHERE observed_at < %s",
                (cutoff,),
            )

    def status(self) -> dict[str, Any] | None:
        with self._connect(self.dsn) as connection:
            row = connection.execute(
                f"""
                SELECT s.state, s.selected_homey_id, s.last_success_at, s.last_error,
                       s.updated_at, stream.source_id, stream.last_sequence,
                       stream.last_event_at, stream.last_received_at,
                       stream.gap_count, stream.last_gap_at
                FROM {STATUS_TABLE} AS s
                LEFT JOIN homey_observer_streams AS stream
                  ON stream.homey_id = s.selected_homey_id
                WHERE s.singleton_id = 1
                """
            ).fetchone()
        if row is None:
            return None
        return {
            "state": row[0],
            "selected_homey_id": row[1],
            "last_success_at": (
                row[2].astimezone(timezone.utc).isoformat() if row[2] else None
            ),
            "last_error": row[3],
            "updated_at": row[4].astimezone(timezone.utc).isoformat(),
            "source_id": row[5],
            "last_sequence": row[6],
            "last_event_at": row[7].astimezone(timezone.utc).isoformat() if row[7] else None,
            "last_received_at": (
                row[8].astimezone(timezone.utc).isoformat() if row[8] else None
            ),
            "gap_count": row[9] or 0,
            "last_gap_at": row[10].astimezone(timezone.utc).isoformat() if row[10] else None,
        }

    @staticmethod
    def _insert_change(
        connection,
        timestamp: datetime,
        homey_id: str,
        device_id: str,
        field: str,
        old_present: bool,
        old_value: Any,
        new_present: bool,
        new_value: Any,
        event_type: str,
    ) -> None:
        connection.execute(
            f"""
            INSERT INTO {HISTORY_TABLE}
                (observed_at, homey_id, device_id, field, old_present, old_value,
                 new_present, new_value, event_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                timestamp,
                homey_id,
                device_id,
                field,
                old_present,
                json.dumps(old_value) if old_present else None,
                new_present,
                json.dumps(new_value) if new_present else None,
                event_type,
            ),
        )

    def current(
        self, *, homey_id: str | None, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        with self._connect(self.dsn) as connection:
            total = connection.execute(
                f"""
                SELECT count(*) FROM {CURRENT_TABLE}
                WHERE (%s::text IS NULL OR homey_id = %s)
                """,
                (homey_id, homey_id),
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT homey_id, device_id, observed_at, present, attributes, capabilities
                FROM {CURRENT_TABLE}
                WHERE (%s::text IS NULL OR homey_id = %s)
                ORDER BY homey_id, device_id
                LIMIT %s OFFSET %s
                """,
                (homey_id, homey_id, limit, offset),
            ).fetchall()
        return [
            {
                "homey_id": row[0],
                "device_id": row[1],
                "observed_at": row[2].astimezone(timezone.utc).isoformat(),
                "present": row[3],
                "attributes": row[4],
                "capabilities": row[5],
            }
            for row in rows
        ], total

    def history(
        self,
        *,
        homey_id: str | None,
        device_id: str | None,
        field: str | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        filters = """
            (%s::text IS NULL OR homey_id = %s)
            AND (%s::text IS NULL OR device_id = %s)
            AND (%s::text IS NULL OR field = %s)
            AND (%s::timestamptz IS NULL OR observed_at >= %s)
            AND (%s::timestamptz IS NULL OR observed_at <= %s)
        """
        parameters = (
            homey_id, homey_id, device_id, device_id, field, field,
            since, since, until, until,
        )
        with self._connect(self.dsn) as connection:
            total = connection.execute(
                f"SELECT count(*) FROM {HISTORY_TABLE} WHERE {filters}", parameters
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT id, observed_at, homey_id, device_id, field, old_present,
                       old_value, new_present, new_value, event_type
                FROM {HISTORY_TABLE}
                WHERE {filters}
                ORDER BY observed_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                (*parameters, limit, offset),
            ).fetchall()
        return [
            {
                "id": row[0],
                "observed_at": row[1].astimezone(timezone.utc).isoformat(),
                "homey_id": row[2],
                "device_id": row[3],
                "field": row[4],
                "old_present": row[5],
                "old_value": row[6],
                "new_present": row[7],
                "new_value": row[8],
                "event_type": row[9],
            }
            for row in rows
        ], total
