import time

from mautrix.util.async_db import UpgradeTable, Scheme, Connection

upgrade_table = UpgradeTable()

@upgrade_table.register(description="Table initialization")
async def upgrade_v1(conn: Connection) -> None:
    # Create room_expiry_times table with compatible types
    await conn.execute(
            """CREATE TABLE room_expiry_times (
                room_id TEXT PRIMARY KEY,
                expiry_msec INTEGER NOT NULL
            )
            """
            )
    
    # Create events table with compatible types and foreign key
    await conn.execute(
            """CREATE TABLE events (
                event_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL,
                FOREIGN KEY(room_id) REFERENCES room_expiry_times(room_id) ON DELETE CASCADE
            )"""
            )
    
    # Create index on room_id for faster lookups
    await conn.execute(
            """CREATE INDEX idx_events_room_id ON events(room_id)"""
            )

@upgrade_table.register(description="Add index for faster room lookups")
async def upgrade_v2(conn: Connection) -> None:
    # v1 already creates this index. IF NOT EXISTS (supported by SQLite and Postgres) keeps this a
    # no-op; swallowing the error instead would leave Postgres' transaction aborted.
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_events_room_id ON events(room_id)")


@upgrade_table.register(description="Store event timestamps and retry counts; widen expiry to BIGINT")
async def upgrade_v3(conn: Connection, scheme: Scheme) -> None:
    # Track the event's origin_server_ts at ingest time so the expirer never has to fetch the
    # event (and therefore its content) back from the homeserver.
    await conn.execute("ALTER TABLE events ADD COLUMN ts BIGINT")
    await conn.execute("ALTER TABLE events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    # Rows tracked before this upgrade have no known timestamp. Rather than fetching each event
    # to find out, treat them as sent now: they expire at most one expiry period late.
    await conn.execute(
        "UPDATE events SET ts = $1 WHERE ts IS NULL", int(time.time() * 1000)
    )
    await conn.execute("CREATE INDEX idx_events_ts ON events(ts)")
    if scheme != Scheme.SQLITE:
        # INTEGER is int4 on Postgres, which overflows for expiry times over ~24.8 days.
        await conn.execute("ALTER TABLE room_expiry_times ALTER COLUMN expiry_msec TYPE BIGINT")
