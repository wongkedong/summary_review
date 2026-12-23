"""将 V2.5 的技术诊断转换为业务影响，原始工具记录保持完整。"""
from __future__ import annotations

from copy import deepcopy
import re


_TECHNICAL = re.compile(
    r"\b[A-Za-z][\w]*(?:\.[A-Za-z][\w]*)+\b|\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b|"
    r"\b[A-Z][A-Z0-9]{2,}\b|(?i:\b(?:SELECT|WHERE|JOIN|Traceback|readback|QuerySpec)\b)|"
    r"(?:实体|字段|表|关系)\s*[`'\"]?[A-Za-z]")


def enabled(body):
    if (body.get("_mcp") or {}).get("workflow") == "v25":
        return True
    from .hybrid_runtime import CURRENT
    return CURRENT.get() is not None


def _text(value, fallback):
    return fallback if not isinstance(value, str) or not value.strip() or _TECHNICAL.search(value) else value


def _diagnostic(item, *, failed=False):
    if not isinstance(item, dict):
        return _text(item, "部分数据仍需核实，相关结论暂不能确认。")
    if isinstance(item.get("error"), dict):
        return {**item, "error": _diagnostic(item["error"], failed=True)}
    code = str(item.get("code") or "").upper()
    message = None
    if code in {"FORBIDDEN", "ACCESS_DENIED", "PERMISSION_DENIED", "CATALOGS_ACCESS_DENIED"}:
        message = "当前账号没有查询这部分数据的权限。"
    elif code in {"UNAUTHORIZED", "JWT_REQUIRED", "INVALID_TOKEN_TYPE", "INVALID_TOKEN"}:
        message = "当前登录状态未通过验证，尚未取得这部分数据。"
    elif code == "EXECUTION_STATUS_UNKNOWN":
        message = "本次查询中断，尚无法确认是否完成，不能据此给出结论。"
    elif code in {"MISSING_EXEC_METADATA", "MISSING_RESPONSE_COLUMN", "DATASOURCE_CONFIG_INVALID"}:
        message = "所需数据目前无法取得，这部分需求尚未完成。"
    elif code == "DUPLICATE_FIELD_SHORT_NAME":
        message = "统计条件尚未通过一致性核对，相关结果需进一步确认。"
    elif code in {"UNKNOWN_FIELD", "UNKNOWN_ENTITY", "UNKNOWN_RELATION", "UNKNOWN_TAG"}:
        message = "所需指标、对象或关联关系尚无法核实，这部分查询未完成。"
    fallback = "这部分查询未完成，具体业务原因尚未核实。" if failed else "部分数据仍需核实，相关结论暂不能确认。"
    # 模型和页面只接收业务影响；字段候选、绑定和错误码仍在原始记录中。
    return {**{key: item[key] for key in ("missing_dates", "affects_completeness", "severity") if key in item},
            "message": message or _text(item.get("message") or item.get("reason"), fallback)}


def present(body):
    """仅投影展示字段，不修改状态、完整性、原始证据或数据块身份。"""
    if not enabled(body):
        return body
    result = deepcopy(body)
    warnings = []
    for item in result.get("warnings") or []:
        if (isinstance(item, dict) and item.get("code") == "DUPLICATE_FIELD_SHORT_NAME"
                and item.get("selection_reason") in {None, "same_binding", "primary", "base"}
                and item.get("affects_completeness") is not True):
            # 问数公开协议剥离绑定和完整性标志；此码按服务端契约只表示已消解的选列提醒。
            # 真正未消解的绑定歧义使用 AMBIGUOUS_FIELD，不能据此隐藏。
            continue
        warnings.append(_diagnostic(item))
    result["warnings"] = warnings
    for key in ("missing", "errors"):
        if key in result:
            result[key] = [_diagnostic(item, failed=True) for item in result[key]]
    if result.get("error"):
        result["error"] = _diagnostic(result["error"], failed=True)
    for key in ("failure_explanation", "coverage_notice", "message"):
        if result.get(key):
            result[key] = _text(result[key], "这部分需求尚未完成，具体业务原因尚未核实。")
    return result


def model_view(body):
    """主模型不读取警告，只保留确实影响结果的业务限制。"""
    result = present(body)
    if not enabled(body):
        return result
    warnings = result.pop("warnings", [])
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    partial = result.get("status") == "partial" or data.get("complete") is False or result.get("complete") is False
    limitations = [str(result["coverage_notice"])] if result.get("coverage_notice") else []
    for item in warnings:
        if not isinstance(item, dict) or item.get("affects_completeness") is False:
            continue
        if not partial and item.get("affects_completeness") is not True:
            continue
        dates = item.get("missing_dates")
        limitations.append(("、".join(map(str, dates)) + " 缺少数据，缺失部分不能当作零。")
                           if isinstance(dates, list) and dates else item["message"])
    if limitations:
        result["coverage_notice"] = "；".join(dict.fromkeys(limitations))
    return result
