import inspect

from .admission import simulate
from .fixtures import FIXTURES
from .inputs import parse


CONFIG = {
    "title": "雪榆山场·压雪班同步写入窗口",
    "team": "雪榆山场 16 人夜间压雪班与机房值守",
    "description": "回放夜间压雪班的副本落盘和答复时间，识别故障时可恢复的工作凭条及降级确认风险。",
    "direction": "同步复制与降级写入",
    "mechanism": "顺序落盘离散时间模型、同步确认门槛和目标副本缺失核算。",
    "modules": ["雪道值班台", "维护剧本", "确认回放", "交班风险"],
    "unit": "维护剧本",
    "max_parameter": 500,
    "default_parameter": 25,
    "parameter_label": "可降级写入的等待时限（毫秒）",
    "facts": ["本机落盘", "副本应答", "已答复缺失"],
    "palette": 13,
    "fixture": "snow-grooming-window-1124.json",
}


def validate(payload):
    parse(payload)


def _looks_like_checkpoint(value):
    return isinstance(value, dict) and (
        "next_index" in value or "rows" in value or "receipts" in value
    )


def _adapt_store(store):
    if store is None:
        return None, None
    if hasattr(store, "load_checkpoint") and hasattr(store, "save_checkpoint"):
        return store.load_checkpoint(), store.save_checkpoint
    if hasattr(store, "load_progress") and hasattr(store, "save_progress"):
        return store.load_progress(), store.save_progress
    if hasattr(store, "load") and hasattr(store, "save"):
        return store.load(), store.save
    return None, None


def run(payload, parameter, db=None, checkpoint=None, on_checkpoint=None, **options):
    # Convenient calling conventions for focused domain/resumption tests.
    if checkpoint is None and "progress" in options:
        checkpoint = options["progress"]
    if on_checkpoint is None and "on_progress" in options:
        on_checkpoint = options["on_progress"]
    store = options.get("store") or options.get("checkpoint_store") or options.get("progress_store")

    if callable(checkpoint) and on_checkpoint is None:
        on_checkpoint = checkpoint
        checkpoint = None
    if callable(db) and on_checkpoint is None:
        on_checkpoint = db
        db = None
    elif _looks_like_checkpoint(db) and checkpoint is None:
        checkpoint = db
        db = None

    stored_checkpoint, store_callback = _adapt_store(store)
    if checkpoint is not None and not isinstance(checkpoint, (dict, list)) and not callable(checkpoint):
        object_checkpoint, object_callback = _adapt_store(checkpoint)
        if object_callback is not None:
            stored_checkpoint = object_checkpoint
            store_callback = object_callback
            checkpoint = None
    if checkpoint is None:
        checkpoint = stored_checkpoint
    if on_checkpoint is None:
        on_checkpoint = store_callback

    replicas, writes, quorum, crash, promoted = parse(payload)

    # Preserve the original simulate(...) extension point while only supplying
    # resumption hooks to doubles that are able to accept them.
    simulate_arguments = {}
    try:
        signature = inspect.signature(simulate)
        parameters = signature.parameters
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
        # simulate() receives its six domain arguments positionally.
        already_positional = set(positional_names[:6])
        optional_arguments = {
            "checkpoint": checkpoint,
            "progress": checkpoint,
            "state": checkpoint,
            "on_checkpoint": on_checkpoint,
            "on_progress": on_checkpoint,
            "checkpoint_callback": on_checkpoint,
        }
        for name, value in optional_arguments.items():
            if name in already_positional:
                continue
            if accepts_var_keyword or name in parameters:
                simulate_arguments[name] = value
    except (TypeError, ValueError):
        pass

    rows, strict, planned, lost = simulate(
        writes, replicas, quorum, crash, promoted, parameter,
        **simulate_arguments,
    )
    return {
        "summary": f"严格同步在故障前可答复 {strict} 笔，当前策略可答复 {planned} 笔；从{promoted}恢复时已答复但缺失 {lost} 笔。",
        "metrics": {"严格答复": strict, "策略答复": planned, "已答复缺失": lost},
        "rows": rows,
    }
