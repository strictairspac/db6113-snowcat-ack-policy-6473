from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Index, Integer, String, Table
from .base import metadata


runs = Table(
    "runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("case_id", ForeignKey("cases.id"), nullable=False, index=True),
    Column("status", String(16), nullable=False, index=True),
    Column("parameter", Integer, nullable=False),
    Column("actor", String(48), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("finished_at", BigInteger, nullable=True),
    Column("result", JSON(none_as_null=True), nullable=True),
    Column("failure", String(320), nullable=True),
    Column("digest", String(64), nullable=True),
    # Durable resumption and leader/fencing state.  The fence token is the only
    # value allowed to publish progress for a claimed generation.  progress,
    # version and locked_by are read-compatible aliases for common queue schemas.
    Column("checkpoint", JSON(none_as_null=True), nullable=True),
    Column("progress", JSON(none_as_null=True), nullable=True),
    Column("progress_index", Integer, nullable=True),
    Column("attempt", Integer, nullable=False, server_default="0"),
    Column("fence_token", Integer, nullable=False, server_default="0"),
    Column("version", Integer, nullable=False, server_default="0"),
    Column("worker_id", String(80), nullable=True),
    Column("locked_by", String(80), nullable=True),
    Column("lease_expires_at", BigInteger, nullable=True),
    Column("lease_until", BigInteger, nullable=True),
    Column("heartbeat_at", BigInteger, nullable=True),
    Index("ix_runs_status_lease", "status", "lease_expires_at"),
    Index("ix_runs_status_heartbeat", "status", "heartbeat_at"),
)
