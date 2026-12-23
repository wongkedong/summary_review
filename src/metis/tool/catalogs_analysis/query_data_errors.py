"""用当前请求的真实失败记录解释问数错误，不把未知失败归为服务不可用。"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from .execution_adapter import classify_errors


_GENERIC_CODES = frozenset({"UPSTREAM_FAILED", "QUERY_DATA_FAILED", "INTERNAL_ERROR",
                            "SQL_EXECUTION_FAILED", "API_EXECUTION_FAILED", "EXECUTION_FAILED"})


def _explanation(error):
    code = error.get("code") or error.get("error_code")
    message = str(error.get("message") or error.get("error_message") or "")
    if code in {"INVALID_SCOPE", "INVALID_SELECTION", "CATALOG_VALUE_NOT_FOUND"}:
        if any(term in message for term in ("枚举", "标准值", "canonical enum")):
            return "stop", "系统生成的筛选取值未能匹配到唯一的标准分类，查询在执行前校验失败。请联系目录管理员核对取值映射，本次未取得结果。"
        return "stop", "系统生成的筛选条件未通过校验，本次未取得结果。请联系管理员核对查询条件和目录配置。"
    if code in {"UNKNOWN_FIELD", "UNKNOWN_TAG", "UNKNOWN_ENTITY", "UNKNOWN_RELATION"}:
        return "stop", "查询引用了当前目录中不可用的字段或数据关系，本次未取得结果。请联系目录管理员核对配置。"
    if code in {"MISSING_EXEC_METADATA", "MISSING_RESPONSE_COLUMN", "DATASOURCE_CONFIG_INVALID"}:
        return "stop", "查询所需的数据映射或返回字段配置不完整，本次未取得结果。请联系数据管理员补齐配置。"
    if code == "COMPUTE_EXECUTION_FAILED":
        return "stop", "所需指标计算失败，本次未取得结果。请联系数据管理员核对计算配置。"
    if code == "FORBIDDEN":
        return "stop", "当前账号没有查询这些数据的权限，本次未取得结果。请联系管理员核对权限。"
    if code in {"UNAUTHORIZED", "INVALID_TOKEN_TYPE", "JWT_REQUIRED"}:
        return "stop", "当前登录凭证未通过检查，本次未取得结果。请重新登录后再查询。"
    category = classify_errors([error])["category"]
    if category == "catalog_access_denied":
        return "stop", "当前账号的查询权限或登录凭证未通过检查，本次未取得结果。请重新登录或联系管理员核对权限。"
    if category == "datasource_auth_failed":
        return "stop", "查询使用的数据源账号未通过身份验证，本次未取得结果。请联系数据管理员检查数据源凭证。"
    if category == "datasource_permission_denied":
        return "stop", "查询使用的数据源账号没有访问所需数据的权限，本次未取得结果。请联系数据管理员授权。"
    if category == "invalid_execution":
        return "stop", "生成的查询或数据连接配置不符合数据源要求，本次未取得结果。请联系数据管理员核对字段、关联和查询配置。"
    if category == "transient_execution":
        return "retry", "本次查询连接失败或超过等待时间，尚未取得结果。可以按原条件重试一次；仍失败时保留请求编号交由管理员排查。"
    return None


def _same_failure(row, call, request_id):
    if (not isinstance(row, dict) or row.get("request_id") != request_id
            or row.get("catalog_code") != call.arguments.get("catalog_code")
            or row.get("question") != call.arguments.get("question")
            or row.get("entry") not in {"ask", "execute"} or row.get("status") != "error"):
        return False
    started = call.state.get("query_started_at")
    if not isinstance(started, datetime):
        return False
    try:
        timestamp = datetime.fromisoformat(str(row.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return started - timedelta(seconds=15) <= timestamp <= datetime.now(timezone.utc) + timedelta(seconds=15)


async def explain_failures(call, body):
    """只读核对同一请求的失败原因；没有唯一证据时明确说明原因尚不清楚。"""
    if body.get("status") not in {"failed", "partial", "error"}:
        return body
    members = [item for item in body.get("errors", []) if isinstance(item, dict)]
    errors = [item["error"] for item in members if isinstance(item.get("error"), dict)]
    if isinstance(body.get("error"), dict):
        errors.append(body["error"])
    if not errors:
        return body
    body = deepcopy(body)
    # 通用错误可能已经丢失底层错误码，只在当前凭证可见的历史中按请求精确核对。
    cause = None
    if (len(members) <= 1 and any(error.get("code") in _GENERIC_CODES for error in errors)
            and body.get("request_id")):
        try:
            payload = await asyncio.wait_for(call.auxiliary("list_query_logs", {
                "catalog_code": call.arguments["catalog_code"], "status": "error", "limit": 100,
            }), timeout=5)
            rows = payload.get("items") if isinstance(payload, dict) else None
            matches = [row for row in rows if _same_failure(row, call, body["request_id"])] if isinstance(rows, list) else []
            if len(matches) == 1:
                row = matches[0]
                cause = {"code": row.get("error_code"), "message": row.get("error_message")}
        except Exception:
            # 诊断读取失败不能覆盖原查询状态，也不能触发重新取数。
            pass

    def explain(error):
        generic = error.get("code") in _GENERIC_CODES
        if not generic and error.get("code") not in {
                "INVALID_SCOPE", "INVALID_SELECTION", "UNKNOWN_FIELD", "UNKNOWN_TAG", "UNKNOWN_ENTITY", "UNKNOWN_RELATION"}:
            return error, None
        source = cause if generic and cause else error
        explanation = _explanation(source)
        if explanation is None and not generic:
            return error, None
        action, message = explanation or ("stop", "查询失败，服务端未提供可核实的具体原因。本次未取得结果，请联系管理员按本次请求编号排查。")
        return {**error, "code": source.get("code") or error.get("code"), "message": message}, action

    actions = []
    for member in body.get("errors", []):
        if isinstance(member, dict) and isinstance(member.get("error"), dict):
            member["error"], action = explain(member["error"])
            if action:
                member["next"] = action
            actions.append(action or member.get("next") or body.get("next") or "stop")
    if isinstance(body.get("error"), dict):
        body["error"], action = explain(body["error"])
        actions.append(action or body.get("next") or "stop")
    if actions and body.get("status") in {"failed", "error"}:
        body["next"] = actions[0] if len(set(actions)) == 1 and actions[0] in {"retry", "split"} else "stop"
    return body
