from sqlalchemy import inspect, text


COLUMNS = {
    "checkpoint": "JSON",
    "progress": "JSON",
    "progress_index": "INTEGER",
    "attempt": "INTEGER NOT NULL DEFAULT 0",
    "fence_token": "INTEGER NOT NULL DEFAULT 0",
    "version": "INTEGER NOT NULL DEFAULT 0",
    "worker_id": "VARCHAR(80)",
    "locked_by": "VARCHAR(80)",
    "lease_expires_at": "BIGINT",
    "lease_until": "BIGINT",
    "heartbeat_at": "BIGINT",
}


def upgrade(connection):
    inspector = inspect(connection)
    if "runs" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("runs")}
    for name, definition in COLUMNS.items():
        if name not in existing:
            connection.execute(text(
                f"ALTER TABLE runs ADD COLUMN {name} {definition}"
            ))

    indexes = {index["name"] for index in inspector.get_indexes("runs")}
    if "ix_runs_status_lease" not in indexes:
        connection.execute(text(
            "CREATE INDEX ix_runs_status_lease "
            "ON runs (status, lease_expires_at)"
        ))
    if "ix_runs_status_heartbeat" not in indexes:
        connection.execute(text(
            "CREATE INDEX ix_runs_status_heartbeat "
            "ON runs (status, heartbeat_at)"
        ))
