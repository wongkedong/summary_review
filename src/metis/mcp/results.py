"""MCP 表格结果缓存与固定十行预览，翻页不会触发远端调用。"""
from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from time import monotonic
from uuid import uuid4

PAGE_SIZE = 10
_LOCK = RLock()
_TABLES = OrderedDict()
_TTL = 3600


def page_metadata(row_count: int, page: int = 1) -> dict:
    pages = max(1, (row_count + PAGE_SIZE - 1) // PAGE_SIZE)
    if type(page) is not int or not 1 <= page <= pages:
        raise ValueError(f"页码必须在 1 到 {pages} 之间")
    start = (page - 1) * PAGE_SIZE
    return {"page": page, "page_size": PAGE_SIZE, "total_pages": pages, "has_previous": page > 1,
            "has_next": page < pages, "row_start": start + 1 if row_count else 0,
            "row_end": min(row_count, start + PAGE_SIZE)}


def cache_table(scope: tuple, artifact: dict, rows: list[dict], visible: set[str]) -> str:
    if len(rows) != artifact["row_count"] or not artifact.get("complete") or artifact.get("artifact_truncated"):
        raise ValueError("不能缓存为完整结果：行数或完整性证明不一致")
    ref = uuid4().hex
    with _LOCK:
        _TABLES[ref] = {"scope": tuple(scope), "artifact": deepcopy(artifact), "rows": deepcopy(rows),
                        "visible": set(visible), "created": monotonic()}
        while len(_TABLES) > 256:
            _TABLES.popitem(last=False)
    return ref


def table_page(scope: tuple, ref: str, page: int = 1) -> dict:
    with _LOCK:
        saved = _TABLES.get(ref)
        if not saved or tuple(scope) != saved["scope"][:3] or monotonic() - saved["created"] > _TTL:
            raise ValueError("结果引用无效或已过期，请使用当前用户、智能体和会话内的结果")
        _TABLES.move_to_end(ref)
        value = deepcopy(saved)
    artifact = value["artifact"]
    pagination = page_metadata(artifact["row_count"], page)
    start = (page - 1) * PAGE_SIZE
    return {**artifact, **pagination, "result_ref": ref,
            "sample": [{k: v for k, v in row.items() if k in value["visible"]} for row in value["rows"][start:start + PAGE_SIZE]],
            "sample_truncated": artifact["row_count"] > PAGE_SIZE}
