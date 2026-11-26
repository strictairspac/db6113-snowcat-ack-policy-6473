def finish_at(start, service_ms, outages):
    """Transfer only in available windows, carrying partial progress across breaks."""
    time = start
    remaining = service_ms
    for outage_start, outage_end in outages:
        if outage_end <= time:
            continue
        if time < outage_start:
            available = outage_start - time
            if available >= remaining:
                return time + remaining
            remaining -= available
        time = outage_end
    return time + remaining


def initial_flush_state(replicas):
    """Serializable ordered-flush clock before the first receipt."""
    return {
        "previous_local": 0,
        "available": {item.name: 0 for item in replicas},
    }


def flush_write(write, replicas, state):
    """Advance the ordered flush scheduler by exactly one receipt."""
    previous_local = state["previous_local"]
    local_at = max(previous_local, write.arrival) + write.local_ms
    adjusted = {}
    available = state.get("available", {})
    for item in replicas:
        earliest = max(local_at, available.get(item.name, 0))
        adjusted[item.name] = finish_at(earliest, item.flush_ms, item.outages)
    next_state = {
        "previous_local": local_at,
        "available": {**available, **adjusted},
    }
    return write, local_at, adjusted, next_state


def flush_timeline(writes, replicas):
    state = initial_flush_state(replicas)
    for write in writes:
        write, local_at, adjusted, state = flush_write(write, replicas, state)
        yield write, local_at, adjusted
