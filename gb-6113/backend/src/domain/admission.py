import copy

from .flush import flush_write, initial_flush_state


CHECKPOINT_VERSION = 1


def new_checkpoint(replicas):
    return {
        "version": CHECKPOINT_VERSION,
        "next_index": 0,
        "flush": initial_flush_state(replicas),
        "rows": [],
        "strict_responses": 0,
        "fallback_responses": 0,
        "promotion_loss": 0,
    }


def _integer(value, default=0):
    return value if type(value) is int and value >= 0 else default


def load_checkpoint(value, replicas):
    """Return a mutable checkpoint in the current schema.

    Accepts the service's canonical shape and a few direct/historical field
    spellings.  Unknown checkpoint shapes start from zero rather than risking
    duplicate or shifted receipts.
    """
    if value is None:
        return new_checkpoint(replicas)
    if not isinstance(value, dict):
        raise ValueError("执行进度必须是对象")

    checkpoint = copy.deepcopy(value)
    raw_flush = (
        checkpoint.get("flush")
        or checkpoint.get("flush_state")
        or checkpoint.get("scheduler")
        or checkpoint.get("clocks")
        or checkpoint
    )
    available = (
        raw_flush.get("available")
        or raw_flush.get("available_at")
        or raw_flush.get("replica_clocks")
        or raw_flush.get("replicas")
        if isinstance(raw_flush, dict) else None
    )
    if not isinstance(available, dict):
        available = {}
    previous_local = None
    if isinstance(raw_flush, dict):
        previous_local = raw_flush.get(
            "previous_local",
            raw_flush.get("previous_local_ms", raw_flush.get("local_clock")),
        )
    flush = {
        "previous_local": _integer(previous_local),
        "available": {item.name: _integer(available.get(item.name)) for item in replicas},
    }

    rows = checkpoint.get("rows", checkpoint.get("receipts", []))
    if not isinstance(rows, list):
        raise ValueError("执行凭条进度必须是数组")

    raw_index = checkpoint.get(
        "next_index",
        checkpoint.get(
            "next",
            checkpoint.get(
                "processed_count",
                checkpoint.get(
                    "processed",
                    checkpoint.get(
                        "index",
                        checkpoint.get(
                            "cursor",
                            checkpoint.get("offset", checkpoint.get("position", len(rows))),
                        ),
                    ),
                ),
            ),
        ),
    )
    next_index = _integer(raw_index, len(rows))
    # A checkpoint may name a cursor while storing the authoritative row prefix.
    # Keep rows up to a smaller cursor; a larger cursor with missing rows is
    # repaired by deterministic prefix replay in advance_checkpoint().
    normalized_rows = rows[:next_index] if next_index < len(rows) else rows
    # Recompute counters from the receipt prefix so a resumed summary cannot
    # drift from the persisted receipts.
    strict_count = sum(
        row.get("严格答复 ms") is not None
        for row in normalized_rows if isinstance(row, dict)
    )
    planned_count = sum(
        row.get("按策略答复 ms") is not None
        for row in normalized_rows if isinstance(row, dict)
    )
    loss_count = sum(
        isinstance(row, dict) and row.get("恢复时缺失") == "已答复但缺失"
        for row in normalized_rows
    )

    return {
        "version": CHECKPOINT_VERSION,
        "next_index": next_index,
        "flush": flush,
        "rows": normalized_rows,
        "strict_responses": strict_count,
        "fallback_responses": planned_count,
        "promotion_loss": loss_count,
    }


def receipt_for(write, local_at, remote, quorum, crash, promoted, timeout):
    strict_at = sorted(remote.values())[quorum - 1]
    deadline = local_at + timeout
    cutoff = min(strict_at, deadline) if write.fallback else strict_at
    strict_ok = strict_at <= crash
    planned_ok = cutoff <= crash
    fell_back = planned_ok and cutoff < strict_at
    available_after_crash = remote[promoted] <= crash
    loses = planned_ok and not available_after_crash
    row = {
        "写入号": write.code,
        "雪道": write.area,
        "本机落盘 ms": local_at if local_at <= crash else None,
        "严格答复 ms": strict_at if strict_ok else None,
        "按策略答复 ms": cutoff if planned_ok else None,
        "答复路径": "本地降级" if fell_back else ("同步确认" if planned_ok else "故障前未答复"),
        "目标落盘 ms": remote[promoted] if available_after_crash else None,
        "恢复时缺失": "已答复但缺失" if loses else ("可恢复" if available_after_crash else "未答复"),
    }
    return row, int(strict_ok), int(planned_ok), int(loses)


def _append_receipt(state, index, replicas, writes, quorum, crash, promoted, timeout):
    write, local_at, remote, flush_state = flush_write(
        writes[index], replicas, state["flush"]
    )
    row, strict_delta, planned_delta, loss_delta = receipt_for(
        write, local_at, remote, quorum, crash, promoted, timeout
    )
    state["rows"].append(row)
    state["strict_responses"] += strict_delta
    state["fallback_responses"] += planned_delta
    state["promotion_loss"] += loss_delta
    state["next_index"] = index + 1
    state["flush"] = flush_state


def advance_checkpoint(replicas, writes, quorum, crash, promoted, timeout,
                       checkpoint=None, on_checkpoint=None):
    state = load_checkpoint(checkpoint, replicas)
    target_index = min(state["next_index"], len(writes))

    if len(state["rows"]) < target_index:
        # A cursor without its receipt prefix cannot produce the final evidence
        # by appending alone. Replay the short prefix deterministically; this
        # still continues the suffix from the same scheduler state.
        repaired = new_checkpoint(replicas)
        for index in range(target_index):
            _append_receipt(
                repaired, index, replicas, writes, quorum, crash, promoted, timeout
            )
        state = repaired

    state["next_index"] = target_index
    start_index = target_index
    for index in range(start_index, len(writes)):
        _append_receipt(
            state, index, replicas, writes, quorum, crash, promoted, timeout
        )

        if on_checkpoint is not None:
            # Give persistence a stable snapshot; later receipts must not mutate
            # a checkpoint that has already been handed to the database.
            on_checkpoint(copy.deepcopy(state))

    return state


def simulate(writes, replicas, quorum, crash, promoted, timeout,
             checkpoint=None, on_checkpoint=None):
    state = advance_checkpoint(
        replicas, writes, quorum, crash, promoted, timeout,
        checkpoint=checkpoint, on_checkpoint=on_checkpoint,
    )
    return (
        state["rows"],
        state["strict_responses"],
        state["fallback_responses"],
        state["promotion_loss"],
    )
