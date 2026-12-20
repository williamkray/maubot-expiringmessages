## Expirebot
## A plugin for Matrix that allows users to set message expiration times for rooms.
##
## Privacy note: this plugin only ever stores event IDs, room IDs and origin_server_ts values.
## It never fetches, stores or logs message content.

import asyncio
import re
import time
from typing import Optional

from aiohttp import ClientError
from maubot import Plugin
from maubot.handlers import command, event
from mautrix.errors import (
    MatrixConnectionError,
    MatrixRequestError,
    MForbidden,
    MLimitExceeded,
    MNotFound,
)
from mautrix.types import Event, EventType, Membership, MessageEvent, StateEvent

from .db import upgrade_table

DEFAULT_EXPIRY_MS = 7 * 24 * 60 * 60 * 1000
LOOP_INTERVAL_S = 60
BATCH_SIZE = 100
# Give up on an event after this many passes that failed with an unexpected client error.
# Outages, rate limits and missing permissions do not count towards this.
MAX_ATTEMPTS = 60
MIN_REDACTION_INTERVAL_S = 0.1
MAX_BACKOFF_S = 32


def _now_ms() -> int:
    return int(time.time() * 1000)


# Extra event types (polls, live location) that mautrix has no constants for.
_EXTRA_TRACKED_TYPES = [
    EventType.find(t, EventType.Class.MESSAGE)
    for t in (
        "m.poll.start",
        "m.poll.response",
        "m.poll.end",
        "org.matrix.msc3381.poll.start",
        "org.matrix.msc3381.poll.response",
        "org.matrix.msc3381.poll.end",
        "org.matrix.msc3672.beacon",
    )
]

_DURATION_RE = re.compile(
    r"^((?P<days>\d+)d)?\s*((?P<hours>\d+)h)?\s*((?P<minutes>\d+)m)?\s*((?P<seconds>\d+)s)?$"
)
# Keep well inside BIGINT and inside sane bounds (~100 years).
_MAX_DURATION_MS = 100 * 365 * 24 * 60 * 60 * 1000


def parse_duration(duration_str: str) -> int:
    """
    Parse a string such as "24h", "3d", "15m", or composite durations like "1d2h" into
    milliseconds. Raises ValueError if the format is invalid or the duration is out of range.
    """
    match = _DURATION_RE.fullmatch(duration_str.strip())
    if not match or not any(match.group(g) for g in ("days", "hours", "minutes", "seconds")):
        raise ValueError(f"Invalid duration format: {duration_str}")

    parts = {name: int(val) for name, val in match.groupdict(default="0").items()}
    ms = (
        ((parts["days"] * 24 + parts["hours"]) * 60 + parts["minutes"]) * 60 + parts["seconds"]
    ) * 1000
    if ms <= 0:
        raise ValueError("Duration must be greater than zero")
    if ms > _MAX_DURATION_MS:
        raise ValueError("Duration is too long")
    return ms


def format_duration(msec: int) -> str:
    days, msec = divmod(msec, 24 * 60 * 60 * 1000)
    hours, msec = divmod(msec, 60 * 60 * 1000)
    minutes, msec = divmod(msec, 60 * 1000)
    seconds = msec // 1000
    parts = [f"{v}{u}" for v, u in ((days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s")) if v]
    return "".join(parts) or "0s"


class _HomeserverUnavailable(Exception):
    """Raised to abort an expiry pass when the homeserver can't be reached."""


class ExpiringMessages(Plugin):

    _expirer_task: Optional[asyncio.Task] = None
    _last_redaction_time: float = 0

    @classmethod
    def get_db_upgrade_table(cls):
        return upgrade_table

    async def start(self) -> None:
        await super().start()
        self._last_redaction_time = 0
        self._expirer_task = asyncio.create_task(self._expirer_loop())
        self.log.info("ExpirePlugin started")

    async def stop(self) -> None:
        if self._expirer_task:
            self._expirer_task.cancel()
            try:
                await self._expirer_task
            except asyncio.CancelledError:
                pass
            self._expirer_task = None
        await super().stop()

    # ------------------------------------------------------------------ permissions

    async def _get_create_event(self, room_id: str) -> Optional[StateEvent]:
        """Fetch the m.room.create state event (needed for v12+ creator power)."""
        try:
            evt = await self.client.get_state_event(room_id, EventType.ROOM_CREATE, format="event")
            if isinstance(evt, StateEvent):
                return evt
        except Exception as e:
            self.log.debug(f"format=event create lookup failed in {room_id}: {e}")
        # Not every homeserver supports ?format=event; fall back to the full state.
        try:
            for evt in await self.client.get_state(room_id):
                if evt.type == EventType.ROOM_CREATE:
                    return evt
        except Exception as e:
            self.log.warning(f"Failed to fetch create event for {room_id}: {e}")
        return None

    async def _get_permissions(self, room_id: str, user_id: str) -> tuple[bool, bool, int, int, int]:
        """
        Return (user_can_redact, bot_can_redact, user_level, bot_level, redact_level).
        In room version 12+, room creators have unlimited power (handled by mautrix when given
        the create event).
        """
        levels = await self.client.get_state_event(room_id, EventType.ROOM_POWER_LEVELS)
        create = await self._get_create_event(room_id)
        user_level = levels.get_user_level(user_id, create=create)
        bot_level = levels.get_user_level(self.client.mxid, create=create)
        redact_level = getattr(levels, "redact", 50)
        return (
            user_level >= redact_level,
            bot_level >= redact_level,
            user_level,
            bot_level,
            redact_level,
        )

    async def can_use_command(self, evt: MessageEvent) -> tuple[bool, str]:
        """Check that both the user and the bot can redact messages in this room."""
        try:
            user_ok, bot_ok, _, _, redact_level = await self._get_permissions(
                evt.room_id, evt.sender
            )
        except Exception as e:
            self.log.error(f"Error checking command permissions in {evt.room_id}: {e}")
            return False, "Failed to check permissions. Please try again later."
        if not user_ok:
            return False, f"You need a power level of {redact_level} or higher to set message expiration."
        if not bot_ok:
            return False, f"I need a power level of {redact_level} or higher to redact messages."
        return True, ""

    # ------------------------------------------------------------------ expiry loop

    async def _expirer_loop(self) -> None:
        while True:
            try:
                await self._process_expirations()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("Error in expiration loop")
            await asyncio.sleep(LOOP_INTERVAL_S)

    async def _process_expirations(self) -> None:
        """Redact every tracked event whose age exceeds its room's expiry time."""
        now = _now_ms()
        # Keyset pagination so rows that fail and stay in the table aren't re-fetched in the
        # same pass.
        after_ts, after_id = -1, ""
        skip_rooms: set[str] = set()
        while True:
            rows = await self.database.fetch(
                """
                SELECT e.event_id, e.room_id, e.ts, e.attempts
                FROM events e
                INNER JOIN room_expiry_times r ON r.room_id = e.room_id
                WHERE e.ts + r.expiry_msec <= $1
                  AND (e.ts > $2 OR (e.ts = $2 AND e.event_id > $3))
                ORDER BY e.ts, e.event_id
                LIMIT $4
                """,
                now,
                after_ts,
                after_id,
                BATCH_SIZE,
            )
            if not rows:
                return
            try:
                for row in rows:
                    if row["room_id"] not in skip_rooms:
                        await self._expire_event(
                            row["room_id"], row["event_id"], row["attempts"], skip_rooms
                        )
            except _HomeserverUnavailable as e:
                self.log.warning(f"Homeserver unreachable, pausing expiry until next pass: {e}")
                return
            if len(rows) < BATCH_SIZE:
                return
            after_ts, after_id = rows[-1]["ts"], rows[-1]["event_id"]

    async def _expire_event(
        self, room_id: str, event_id: str, attempts: int, skip_rooms: set[str]
    ) -> None:
        try:
            await self._redact_with_backoff(room_id, event_id)
        except MNotFound as e:
            # Event (or room) is gone; nothing left to redact.
            self.log.info(f"Dropping {event_id} in {room_id}: {e.errcode}")
            await self._forget_event(event_id)
            return
        except MForbidden as e:
            # Most likely the bot lacks redact power here. Keep the rows so they're redacted once
            # permission is restored, and don't hammer the room for the rest of this pass.
            self.log.warning(f"Not allowed to redact in {room_id}, skipping room this pass: {e}")
            skip_rooms.add(room_id)
            return
        except (
            MLimitExceeded,
            MatrixConnectionError,
            ClientError,
            asyncio.TimeoutError,
            ConnectionError,
        ) as e:
            raise _HomeserverUnavailable(f"{type(e).__name__}: {e}") from e
        except MatrixRequestError as e:
            if e.http_status == 0 or e.http_status >= 500:
                raise _HomeserverUnavailable(f"HTTP {e.http_status}: {e}") from e
            await self._record_failure(room_id, event_id, attempts, e)
            return
        except Exception as e:
            await self._record_failure(room_id, event_id, attempts, e)
            return
        await self._forget_event(event_id)
        self.log.debug(f"Redacted expired event {event_id} in {room_id}")

    async def _record_failure(
        self, room_id: str, event_id: str, attempts: int, e: Exception
    ) -> None:
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            self.log.error(
                f"Giving up on {event_id} in {room_id} after {attempts} attempts: {e}"
            )
            await self._forget_event(event_id)
        else:
            self.log.warning(
                f"Failed to redact {event_id} in {room_id} (attempt {attempts}): {e}"
            )
            await self.database.execute(
                "UPDATE events SET attempts = $1 WHERE event_id = $2", attempts, event_id
            )

    async def _forget_event(self, event_id: str) -> None:
        await self.database.execute("DELETE FROM events WHERE event_id = $1", event_id)

    async def _redact_with_backoff(self, room_id: str, event_id: str, max_retries: int = 5) -> None:
        """Redact an event, backing off on rate limits. Other errors propagate to the caller."""
        loop = asyncio.get_running_loop()
        for attempt in range(max_retries):
            wait = MIN_REDACTION_INTERVAL_S - (loop.time() - self._last_redaction_time)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                await self.client.redact(room_id, event_id, reason="Message expired")
                return
            except MLimitExceeded as e:
                if attempt == max_retries - 1:
                    raise
                retry_after_ms = getattr(e, "retry_after_ms", None)
                if isinstance(retry_after_ms, (int, float)) and retry_after_ms > 0:
                    delay = min(retry_after_ms / 1000, MAX_BACKOFF_S)
                else:
                    delay = min(2 ** attempt, MAX_BACKOFF_S)
                self.log.warning(f"Rate limited redacting {event_id}, retrying in {delay}s")
                await asyncio.sleep(delay)
            finally:
                self._last_redaction_time = loop.time()

    # ------------------------------------------------------------------ tracking

    async def _room_has_expiry(self, room_id: str) -> bool:
        row = await self.database.fetchrow(
            "SELECT 1 FROM room_expiry_times WHERE room_id = $1", room_id
        )
        return row is not None

    # Event types we track for expiry. Only IDs and timestamps are stored, never content.
    @event.on(EventType.ROOM_MESSAGE)
    @event.on(EventType.STICKER)
    @event.on(EventType.REACTION)
    @event.on(EventType.ROOM_ENCRYPTED)
    @event.on(_EXTRA_TRACKED_TYPES[0])
    @event.on(_EXTRA_TRACKED_TYPES[1])
    @event.on(_EXTRA_TRACKED_TYPES[2])
    @event.on(_EXTRA_TRACKED_TYPES[3])
    @event.on(_EXTRA_TRACKED_TYPES[4])
    @event.on(_EXTRA_TRACKED_TYPES[5])
    @event.on(_EXTRA_TRACKED_TYPES[6])
    async def track_expiring_event(self, evt: Event) -> None:
        """Record the ID and timestamp of each event in rooms with expiry enabled."""
        if not getattr(evt, "event_id", None) or not getattr(evt, "room_id", None):
            return
        try:
            if not await self._room_has_expiry(evt.room_id):
                return
            # Clamp to now: a remote server with a future-dated origin_server_ts could
            # otherwise postpone expiry indefinitely.
            now = _now_ms()
            ts = min(evt.timestamp or now, now)
            await self.database.execute(
                """
                INSERT INTO events(event_id, room_id, ts) VALUES ($1, $2, $3)
                ON CONFLICT(event_id) DO NOTHING
                """,
                evt.event_id,
                evt.room_id,
                ts,
            )
        except Exception as e:
            self.log.error(f"Database error tracking {evt.event_id} in {evt.room_id}: {e}")

    # ------------------------------------------------------------------ commands

    async def _set_room_expiry(self, room_id: str, expiry_ms: int) -> None:
        await self.database.execute(
            """
            INSERT INTO room_expiry_times(room_id, expiry_msec) VALUES ($1, $2)
            ON CONFLICT(room_id) DO UPDATE SET expiry_msec = excluded.expiry_msec
            """,
            room_id,
            expiry_ms,
        )

    async def _clear_room(self, room_id: str) -> None:
        # Delete tracked events explicitly rather than relying solely on ON DELETE CASCADE.
        await self.database.execute("DELETE FROM events WHERE room_id = $1", room_id)
        await self.database.execute("DELETE FROM room_expiry_times WHERE room_id = $1", room_id)

    @command.new("expire", help="Configure message expiration for rooms")
    async def cmd_expire(self, evt: MessageEvent) -> None:
        await evt.respond(
            "Available subcommands:\n"
            "  !expire set <time> - Set expiration time (e.g. !expire set 24h)\n"
            "  !expire unset - Disable message expiration\n"
            "  !expire show - Show current expiration settings"
        )

    @cmd_expire.subcommand("set", help="Set message expiration for this room")
    @command.argument("time_arg", "expiry time, e.g. 24h or 1d2h30m")
    async def cmd_expire_set(self, evt: MessageEvent, time_arg: str) -> None:
        has_permission, error_msg = await self.can_use_command(evt)
        if not has_permission:
            await evt.respond(error_msg)
            return
        try:
            mseconds = parse_duration(time_arg)
        except ValueError as e:
            await evt.respond(f"Error parsing duration: {e}")
            return
        try:
            await self._set_room_expiry(evt.room_id, mseconds)
        except Exception as e:
            self.log.error(f"Database error in cmd_expire_set: {e}")
            await evt.respond("Failed to update room expiration settings. Please try again later.")
            return
        await evt.respond(f"Message expiration for this room set to {format_duration(mseconds)}")

    @cmd_expire.subcommand("unset", help="Disable message expiration for this room")
    async def cmd_expire_unset(self, evt: MessageEvent) -> None:
        has_permission, error_msg = await self.can_use_command(evt)
        if not has_permission:
            await evt.respond(error_msg)
            return
        try:
            await self._clear_room(evt.room_id)
        except Exception as e:
            self.log.error(f"Database error in cmd_expire_unset: {e}")
            await evt.respond("Failed to disable room expiration. Please try again later.")
            return
        await evt.respond(
            "Message expiration for this room has been disabled. All tracked messages will be preserved."
        )

    @cmd_expire.subcommand("show", help="Show current message expiration settings for this room")
    async def cmd_expire_show(self, evt: MessageEvent) -> None:
        room_id = evt.room_id
        try:
            result = await self.database.fetchrow(
                "SELECT expiry_msec FROM room_expiry_times WHERE room_id = $1", room_id
            )
        except Exception as e:
            self.log.error(f"Database error in cmd_expire_show: {e}")
            await evt.respond("Failed to fetch room expiration settings. Please try again later.")
            return

        if result:
            response_parts = [f"📅 **Message Expiration:** {format_duration(result['expiry_msec'])}"]
        else:
            response_parts = ["📅 **Message Expiration:** Not configured"]

        try:
            user_ok, bot_ok, user_level, bot_level, redact_level = await self._get_permissions(
                room_id, evt.sender
            )
            if bot_ok:
                response_parts.append("✅ **Bot Permissions:** Sufficient permissions to redact messages")
            else:
                response_parts.append(
                    f"⚠️ **Bot Permissions:** Insufficient permissions (current: {bot_level}, required: {redact_level}+)"
                )
            if user_ok:
                response_parts.append("✅ **Your Permissions:** You can configure message expiration")
            else:
                response_parts.append(
                    f"⚠️ **Your Permissions:** You need power level {redact_level}+ to configure expiration (current: {user_level})"
                )
        except Exception as e:
            self.log.error(f"Failed to check permissions in room {room_id}: {e}")
            response_parts.append("⚠️ **Bot Permissions:** Unable to verify permissions")

        await evt.respond("\n\n".join(response_parts))

    # ------------------------------------------------------------------ membership

    @event.on(EventType.ROOM_MEMBER)
    async def handle_membership_change(self, evt: StateEvent) -> None:
        """
        When the bot leaves a room, clean up its settings. When it joins a new room, set a
        default expiry and post a greeting.
        """
        if evt.state_key != self.client.mxid:
            return
        room_id = evt.room_id
        membership = evt.content.membership

        if membership in (Membership.LEAVE, Membership.BAN):
            try:
                if await self._room_has_expiry(room_id):
                    await self._clear_room(room_id)
                    self.log.info(f"Left room {room_id}, cleaned up expiration settings")
            except Exception as e:
                self.log.error(f"Failed to clean up expiration settings for room {room_id}: {e}")
            return

        if membership != Membership.JOIN:
            return
        prev = evt.prev_content or (evt.unsigned.prev_content if evt.unsigned else None)
        if prev and getattr(prev, "membership", None) == Membership.JOIN:
            # Profile change (displayname/avatar), not a new join. Don't re-enable expiry in
            # rooms where it was unset.
            return

        try:
            if await self._room_has_expiry(room_id):
                self.log.debug(f"Joined room {room_id} that already has expiration configured")
                return
        except Exception as e:
            self.log.error(f"Failed to read expiration settings for room {room_id}: {e}")
            return

        greeting_lines = [
            "🤖 Hi, I'm a message expiration bot!",
            "",
            "📅 Default Configuration: Messages will automatically expire after 7 days",
            "",
            "💡 Commands:",
            "• !expire set <time> - Change expiration time (e.g., !expire set 24h)",
            "• !expire unset - Disable message expiration",
            "• !expire show - Show current settings",
            "",
        ]

        try:
            await self._set_room_expiry(room_id, DEFAULT_EXPIRY_MS)
            self.log.info(f"Joined new room {room_id}, set default 7-day expiration")
        except Exception as e:
            self.log.error(f"Failed to set default expiration for room {room_id}: {e}")
            greeting_lines.append(
                "⚠️ Warning: Something unexpected happened, and I was unable to configure default "
                "message expiration. Please use !expire set 7d to manually configure it."
            )
        else:
            try:
                _, bot_ok, _, bot_level, redact_level = await self._get_permissions(
                    room_id, self.client.mxid
                )
                if bot_ok:
                    greeting_lines.append("✅ Status: Bot has necessary permissions to redact messages")
                else:
                    greeting_lines.append(
                        f"⚠️ Warning: Bot needs power level {redact_level} or higher to redact messages. "
                        f"Current level: {bot_level}. Please grant appropriate permissions."
                    )
            except Exception as e:
                self.log.error(f"Failed to check permissions in room {room_id}: {e}")
                greeting_lines.append(
                    "⚠️ Warning: Unable to verify bot permissions. Please ensure the bot has "
                    "power level 50+ to redact messages."
                )

        try:
            await self.client.send_notice(room_id, "\n".join(greeting_lines))
        except Exception as e:
            self.log.error(f"Failed to send greeting to room {room_id}: {e}")
