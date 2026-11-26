import inspect
import logging
import os
import socket
import time
from uuid import uuid4

from sqlalchemy import and_, or_, select, update

from src.config.resources import engine
from src.constants.job_state import JobState
from src.domain import scenario
from src.models.cases import cases
from src.models.runs import runs
from src.services.audit import record
from src.utils.serial import content_digest

logger = logging.getLogger(__name__)

# A checkpoint renews the lease.  A live but stalled worker may miss this
# window; another worker can then claim the run and bump the fence token.
LEASE_SECONDS = int(os.environ.get("WORKER_LEASE_SECONDS", "5"))
WORKER_ID = os.environ.get(
    "WORKER_ID",
    f"{socket.gethostname()[:32]}:{os.getpid()}:{uuid4().hex[:12]}",
)


class LeaseLost(RuntimeError):
    def __init__(self, run_id, fence_token=None):
        super().__init__(f"execution lease for run {run_id} is no longer owned")
        self.run_id = run_id
        self.fence_token = fence_token


class JobFailure(Exception):
    def __init__(self, run_id, cause, fence_token=None):
        super().__init__(str(cause))
        self.run_id = run_id
        self.cause = cause
        self.fence_token = fence_token


def _now():
    return int(time.time())


def _lock_candidate(db, statement):
    # SQLite ignores FOR UPDATE; the fenced UPDATE remains the correctness
    # guard there. PostgreSQL/MySQL use SKIP LOCKED for concurrent workers.
    return db.execute(statement.with_for_update(skip_locked=True)).mappings().first()


class CheckpointStore:
    """Small adapter for domain doubles that prefer a store/object protocol."""

    def __init__(self, initial, persist):
        self._initial = initial
        self._persist = persist

    def load_checkpoint(self, *args, **kwargs):
        return self._initial

    def load_progress(self, *args, **kwargs):
        return self._initial

    def load(self, *args, **kwargs):
        return self._initial

    def _save_value(self, args, kwargs):
        for key in ("checkpoint", "progress", "state", "data"):
            if isinstance(kwargs.get(key), dict):
                return kwargs[key]
        for value in reversed(args):
            if isinstance(value, dict):
                return value
        raise TypeError("checkpoint state is required")

    def save_checkpoint(self, *args, **kwargs):
        self._persist(self._save_value(args, kwargs))

    def save_progress(self, *args, **kwargs):
        self.save_checkpoint(*args, **kwargs)

    def save(self, *args, **kwargs):
        self.save_checkpoint(*args, **kwargs)


def claim_next(db=None, worker_id=WORKER_ID, lease_seconds=None):
    if db is None:
        with engine.begin() as session:
            return _claim_next(session, worker_id, lease_seconds)
    return _claim_next(db, worker_id, lease_seconds)


def _claim_next(db, worker_id=WORKER_ID, lease_seconds=None):
    """Claim a queued run first, otherwise take over an expired running run.

    Queued work is always ahead of recovery so a stuck long batch cannot block
    short batches waiting in the queue.
    """
    if lease_seconds is None:
        lease_seconds = LEASE_SECONDS
    lease_seconds = max(0, int(lease_seconds))
    now = _now()
    expires_at = now + lease_seconds

    queued_statement = (
        select(runs)
        .where(runs.c.status == JobState.QUEUED)
        .order_by(runs.c.id)
        .limit(1)
    )
    candidate = _lock_candidate(db, queued_statement)
    previous_status = JobState.QUEUED

    if candidate is None:
        heartbeat_cutoff = now - lease_seconds
        stale_running = and_(
            runs.c.status == JobState.RUNNING,
            or_(
                and_(
                    runs.c.lease_expires_at.is_not(None),
                    runs.c.lease_expires_at <= now,
                ),
                and_(
                    runs.c.heartbeat_at.is_not(None),
                    runs.c.heartbeat_at <= heartbeat_cutoff,
                ),
                and_(
                    runs.c.lease_expires_at.is_(None),
                    runs.c.heartbeat_at.is_(None),
                ),
            ),
        )
        stale_statement = (
            select(runs)
            .where(or_(runs.c.status == JobState.INTERRUPTED, stale_running))
            .order_by(runs.c.id)
            .limit(1)
        )
        candidate = _lock_candidate(db, stale_statement)

    if candidate is None:
        return None

    previous_status = candidate["status"]
    run_id = candidate["id"]
    old_fence = int(candidate["fence_token"] or 0)
    claimed = db.execute(
        update(runs)
        .where(
            runs.c.id == run_id,
            runs.c.status == previous_status,
            runs.c.fence_token == old_fence,
        )
        .values(
            status=JobState.RUNNING,
            worker_id=worker_id,
            locked_by=worker_id,
            lease_expires_at=expires_at,
            lease_until=expires_at,
            heartbeat_at=now,
            attempt=runs.c.attempt + 1,
            fence_token=runs.c.fence_token + 1,
            version=runs.c.fence_token + 1,
        )
    )
    if claimed.rowcount != 1:
        # Another worker won the race; the next poll can look for other work.
        return None

    task = db.execute(select(runs).where(runs.c.id == run_id)).mappings().one()
    return dict(task)


def save_checkpoint(run_id, fence_token=None, checkpoint=None,
                    worker_id=WORKER_ID, lease_seconds=None, **aliases):
    """Persist one receipt prefix unless this worker generation is stale."""
    if fence_token is None:
        fence_token = aliases.get("version")
    if checkpoint is None:
        checkpoint = (
            aliases.get("progress")
            or aliases.get("state")
            or aliases.get("data")
        )
    if lease_seconds is None:
        lease_seconds = LEASE_SECONDS
    now = _now()
    expires_at = now + max(0, int(lease_seconds))
    progress_index = None
    if isinstance(checkpoint, dict):
        index = checkpoint.get("next_index", checkpoint.get("index"))
        if type(index) is int:
            progress_index = index

    with engine.begin() as db:
        result = db.execute(
            update(runs)
            .where(
                runs.c.id == run_id,
                runs.c.status == JobState.RUNNING,
                runs.c.fence_token == fence_token,
            )
            .values(
                checkpoint=checkpoint,
                progress=checkpoint,
                progress_index=progress_index,
                worker_id=worker_id,
                locked_by=worker_id,
                heartbeat_at=now,
                lease_expires_at=expires_at,
                lease_until=expires_at,
            )
        )
        if result.rowcount != 1:
            raise LeaseLost(run_id, fence_token)


def complete_run(run_id, fence_token, result, digest=None):
    """Publish result and digest in the same fenced transaction."""
    if digest is None:
        digest = content_digest(result)
    with engine.begin() as db:
        published = db.execute(
            update(runs)
            .where(
                runs.c.id == run_id,
                runs.c.status == JobState.RUNNING,
                runs.c.fence_token == fence_token,
            )
            .values(
                status=JobState.DONE,
                result=result,
                digest=digest,
                failure=None,
                finished_at=_now(),
                lease_expires_at=None,
                lease_until=None,
            )
        )
        if published.rowcount == 1:
            record(db, str(JobState.DONE), "worker", "run", run_id)
            return True

        existing = db.execute(
            select(
                runs.c.status,
                runs.c.fence_token,
                runs.c.result,
                runs.c.digest,
            ).where(runs.c.id == run_id)
        ).mappings().first()
        if (
            existing is not None
            and existing["status"] == JobState.DONE
            and int(existing["fence_token"] or 0) == int(fence_token)
            and existing["digest"] == digest
            and existing["result"] == result
        ):
            # The commit succeeded previously but its acknowledgement was lost.
            # Do not append another audit/result publication.
            return False
        raise LeaseLost(run_id, fence_token)


def requeue(run_id, fence_token):
    """Make a cleanly interrupted generation immediately resumable."""
    with engine.begin() as db:
        db.execute(
            update(runs)
            .where(
                runs.c.id == run_id,
                runs.c.status == JobState.RUNNING,
                runs.c.fence_token == fence_token,
            )
            .values(
                status=JobState.QUEUED,
                worker_id=None,
                locked_by=None,
                lease_expires_at=None,
                lease_until=None,
            )
        )


def _process(task, worker_id, lease_seconds):
    run_id = task["id"]
    fence_token = int(task["fence_token"])

    with engine.connect() as db:
        payload = db.scalar(
            select(cases.c.payload).where(cases.c.id == task["case_id"])
        )
    if payload is None:
        raise ValueError("执行批次对应的业务资料不存在")

    def persist(checkpoint):
        save_checkpoint(
            run_id,
            fence_token,
            checkpoint,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )

    # A connection is retained for compatibility with domain entry points that
    # accept the workbench database handle. Checkpoints use their own short
    # transactions so computation never holds the queue row lock.
    checkpoint = task.get("checkpoint")
    if checkpoint is None:
        checkpoint = task.get("progress")
    checkpoint_store = CheckpointStore(checkpoint, persist)
    run_arguments = {}
    try:
        parameters = inspect.signature(scenario.run).parameters
        accepts_var_keyword = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        positional_names = [
            parameter.name
            for parameter in parameters.values()
            if parameter.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        # The first three values are always passed positionally.
        already_positional = set(positional_names[:3])
        optional_values = {
            "checkpoint": checkpoint,
            "progress": checkpoint,
            "state": checkpoint,
            "on_checkpoint": persist,
            "on_progress": persist,
            "checkpoint_callback": persist,
            "progress_callback": persist,
            "save_checkpoint": persist,
            "callback": persist,
            "save": persist,
            "store": checkpoint_store,
            "checkpoint_store": checkpoint_store,
            "progress_store": checkpoint_store,
        }
        if accepts_var_keyword:
            run_arguments = {
                name: value for name, value in optional_values.items()
                if name not in already_positional
            }
        else:
            for name, value in optional_values.items():
                if name in already_positional:
                    continue
                if name in parameters:
                    run_arguments[name] = value
    except (TypeError, ValueError):
        pass

    with engine.connect() as domain_db:
        result = scenario.run(
            payload,
            task["parameter"],
            domain_db,
            **run_arguments,
        )
    complete_run(run_id, fence_token, result)
    return result


def service_one(worker_id=WORKER_ID, lease_seconds=None):
    if lease_seconds is None:
        lease_seconds = LEASE_SECONDS
    lease_seconds = max(0, int(lease_seconds))

    with engine.begin() as db:
        task = claim_next(db, worker_id=worker_id, lease_seconds=lease_seconds)
    if task is None:
        return False

    try:
        _process(task, worker_id, lease_seconds)
    except LeaseLost as exc:
        logger.warning("Worker generation lost run %s", exc.run_id)
        return False
    except (KeyboardInterrupt, SystemExit):
        # SIGINT/normal shutdown can release immediately. Hard kills rely on
        # lease expiry and the fence token.
        try:
            requeue(task["id"], int(task["fence_token"]))
        except Exception:
            logger.exception("Could not requeue interrupted run %s", task["id"])
        raise
    except Exception as exc:
        raise JobFailure(
            task["id"], exc, fence_token=int(task["fence_token"])
        ) from exc
    return True


def fail(job_failure):
    with engine.begin() as db:
        run_id = job_failure.run_id
        statement = select(
            runs.c.status, runs.c.fence_token
        ).where(runs.c.id == run_id).with_for_update()
        row = db.execute(statement).mappings().first()
        if row is None or row["status"] == JobState.DONE:
            return
        if row["status"] == JobState.FAILED:
            return

        fence_token = getattr(job_failure, "fence_token", None)
        if fence_token is None:
            # Legacy direct callers retain the original queued-only contract.
            if row["status"] != JobState.QUEUED:
                return
        elif int(row["fence_token"] or 0) != int(fence_token):
            # A newer generation owns progress; a stale failure must not land.
            return

        cause = job_failure.cause
        if isinstance(cause, (ValueError, TypeError, KeyError, OverflowError)):
            reason = str(cause) or "输入资料或批次参数不符合要求"
        else:
            reason = "处理失败，请检查 worker 日志"

        update_statement = update(runs).where(
            runs.c.id == run_id, runs.c.status != JobState.DONE
        )
        if fence_token is not None:
            update_statement = update_statement.where(
                runs.c.fence_token == fence_token
            )
        result = db.execute(
            update_statement.values(
                status=JobState.FAILED,
                failure=reason[:320],
                finished_at=_now(),
                lease_expires_at=None,
                lease_until=None,
            )
        )
        if result.rowcount == 1:
            record(db, str(JobState.FAILED), "worker", "run", run_id)


def finish(db, run_id, output, fence_token=None):
    """Backwards-compatible direct finisher used by older call sites/tests."""
    values = {**output, "finished_at": _now()}
    if fence_token is not None:
        result = db.execute(
            update(runs)
            .where(runs.c.id == run_id, runs.c.fence_token == fence_token)
            .values(**values)
        )
        if result.rowcount != 1:
            raise LeaseLost(run_id, fence_token)
    else:
        db.execute(update(runs).where(runs.c.id == run_id).values(**values))
    record(db, str(output["status"]), "worker", "run", run_id)


# Descriptive aliases for callers/tests using queue-oriented vocabulary.
claim_job = claim_next
acquire_next = claim_next
persist_progress = save_checkpoint
complete_job = complete_run
StaleWorkerError = LeaseLost
FenceConflict = LeaseLost
