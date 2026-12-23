"""核对查询结果的日期覆盖范围，并保留本轮可交付结果。"""
from datetime import date
import re

_DATE = re.compile(r"(?<!\d)(\d{4})\s*(?:年|[-/])\s*(\d{1,2})\s*(?:月|[-/])\s*(\d{1,2})\s*日?(?!\d)")


def coverage_notice(question, body):
    """只识别已返回结果未覆盖逐日请求，不推断服务端缺少数据镜像。"""
    if (not isinstance(question, str) or not isinstance(body, dict)
            or body.get("status") != "ok" or body.get("next") != "answer"
            or not any(term in question for term in ("每日", "每天", "逐日", "按日期"))):
        return None
    data = body.get("data")
    if not isinstance(data, dict) or data.get("preview_truncated") is not False:
        return None
    requested = []
    for match in _DATE.finditer(question):
        try:
            requested.append(date(*(int(part) for part in match.groups())).isoformat())
        except ValueError:
            return None
    requested = sorted(set(requested))
    if len(requested) < 2:
        return None
    readback = body.get("readback") or {}
    observed = {value for value in readback.get("dates", []) if isinstance(value, str)}
    if len(observed) >= 2:
        return None
    columns = data.get("columns") or []
    date_indexes = [index for index, column in enumerate(columns)
                    if isinstance(column, str) and ("date" in column.lower() or "日期" in column)]
    row_dates = set()
    for row in data.get("rows") or []:
        if isinstance(row, list):
            row_dates.update(row[index] for index in date_indexes
                             if index < len(row) and isinstance(row[index], str) and _DATE.fullmatch(row[index]))
    if len(row_dates) >= 2:
        return None
    actual = "、".join(sorted(observed or row_dates)) or "未明确给出"
    return (f"你要求 {requested[0]} 至 {requested[-1]} 的每日数据，但这次结果只回读了 {actual} 的观察日期。"
            "其他日期是否有数据镜像尚未核实，不能把当前结果当作完整的每日序列。")


def _body(row):
    result = row.get("result")
    return getattr(result, "struct_rst", result)


def complete_answer(body):
    """查询完整成功即可计数，预览截断时仍可下载完整结果。"""
    if not isinstance(body, dict) or body.get("status") != "ok" or body.get("next") not in {"answer", "download", "analyze"}:
        return False
    if body.get("missing") or body.get("errors") or body.get("to_confirm"):
        return False
    results = body.get("results") or [body]
    return bool(results) and all(
        isinstance(item, dict) and isinstance(item.get("data"), dict)
        and item["data"].get("complete") is True
        and isinstance(item["data"].get("preview_truncated"), bool)
        and isinstance(item["data"].get("rows"), list)
        and isinstance(item["data"].get("row_count"), int)
        for item in results
    )


def deliverable_answer(body):
    """完整成功或已说明缺失快照的部分结果都应直接交付。"""
    if complete_answer(body):
        return True
    if not isinstance(body, dict) or body.get("status") != "partial" or body.get("next") not in {"answer", "download"}:
        return False
    data = body.get("data")
    return (isinstance(data, dict) and data.get("complete") is False
            and type(data.get("row_count")) is int and isinstance(data.get("rows"), list)
            and isinstance(body.get("warnings"), list) and bool(body["warnings"]))


def completed_answers(history):
    """保留本轮每次查询的可交付结果，供中断后的答复使用。"""
    return [_body(row) for row in history if isinstance(row, dict) and row.get("tool_name") == "query_data"
            and deliverable_answer(_body(row))]
