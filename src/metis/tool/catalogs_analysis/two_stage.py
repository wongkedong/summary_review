"""两段式问数适配：原问不变、服务端确认、三次上限和完整结果落盘。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import csv
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from metis.tool.base import ToolResult

TOOLS = ("catalogs_grounding", "catalogs_run")
MAX_ATTEMPTS = 3
TTL = 24 * 3600
_REQUEST: ContextVar[dict | None] = ContextVar("catalogs_two_stage_request", default=None)


class ConfirmationError(ValueError):
    """确认内容与当前用户、会话或服务端题目不一致。"""


def _database() -> Path:
    from metis.config import WORKSPACE_ROOT
    return Path(WORKSPACE_ROOT) / ".catalogs_two_stage" / "state.sqlite3"


@contextmanager
def _locked(scope):
    """本地事务跨进程串行更新次数，模型重试与重复提交不能绕过上限。"""
    path = _database()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()
    connection = sqlite3.connect(path, timeout=15)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS workflow (scope TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT payload FROM workflow WHERE scope=?", (key,)).fetchone()
        value = json.loads(row[0]) if row else None
        if value and (value.get("scope") != list(scope) or time.time() - value["created"] > TTL):
            value = None
        slot = {"value": value}
        yield slot
        if slot["value"] is not None:
            connection.execute("INSERT OR REPLACE INTO workflow VALUES (?,?)",
                               (key, json.dumps(slot["value"], ensure_ascii=False)))
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def clear_request():
    _REQUEST.set(None)


def requires_grounding(agent_name):
    """确认按钮回调必须进分析接口，普通分析、绘图与报告请求仍可自行选工具。"""
    value = _REQUEST.get()
    return bool(value and value.get("id") and value.get("tool") != "query_data" and value["prefix"][1] == agent_name)


def _valid_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def validate_answers(items, answers):
    """按服务端题目校验类型，只接收编号和值，不接收字段编码或语义补丁。"""
    if not isinstance(answers, list) or not 1 <= len(answers) <= 64:
        raise ConfirmationError("请至少回答一项，单次最多提交64项")
    definitions = {item["id"]: item for item in items}
    seen = set()
    for answer in answers:
        if not isinstance(answer, dict) or answer.get("item_id") not in definitions or answer["item_id"] in seen:
            raise ConfirmationError("确认项不存在或重复")
        seen.add(answer["item_id"])
        item = definitions[answer["item_id"]]
        kind = item["input"]["type"]
        if kind == "single_select" and item["input"].get("allow_custom") and "value" in answer:
            kind = "text"
        field = {"single_select": "option_id", "multi_select": "option_ids"}.get(kind, "value")
        if set(answer) != {"item_id", field}:
            raise ConfirmationError("答案字段与题型不一致，不能混传选项和值")
        value = answer[field]
        options = {o["id"] for o in item.get("options", [])}
        valid = False
        if kind == "single_select":
            valid = isinstance(value, str) and value in options
        elif kind == "multi_select":
            valid = (isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value)
                     and len(value) == len(set(value)) and set(value) <= options)
        elif kind == "text":
            valid = isinstance(value, str) and bool(value.strip()) and len(value) <= 6000
        elif kind == "number":
            valid = type(value) in (int, float) and math.isfinite(value)
        elif kind == "date":
            valid = _valid_date(value)
        elif kind == "date_range":
            valid = (isinstance(value, dict) and set(value) == {"start", "end"}
                     and _valid_date(value["start"]) and _valid_date(value["end"]) and value["start"] <= value["end"])
        if not valid:
            raise ConfirmationError("请按题目要求选择有效选项或填写正确格式")


def prepare_request(scope, question, metadata):
    """请求入口保留原问，确认回调只在工具调用时原样交给远端。"""
    clear_request()
    submitted = (metadata or {}).get("catalogs_grounding_confirmation")
    if submitted is None:
        _REQUEST.set({"prefix": list(scope[:3]), "question": question, "request_id": uuid4().hex})
        return question
    if not isinstance(submitted, dict):
        raise ConfirmationError("确认提交格式无效")
    if submitted.get("server") not in {None, scope[3]}:
        raise ConfirmationError("确认提交的服务与当前分析不一致")
    submitted = {key: value for key, value in submitted.items() if key != "server"}
    tool = submitted.pop("tool", "catalogs_grounding")
    if tool not in {"catalogs_grounding", "query_data"}:
        raise ConfirmationError("确认工具名称无效")
    with _locked(scope) as slot:
        state = slot["value"]
        if not state or state["id"] != submitted.get("id"):
            raise ConfirmationError("确认记录不存在或已过期，请重新提交原问题")
        if state.get("tool", "catalogs_grounding") != tool:
            raise ConfirmationError("确认提交的工具与当前分析不一致")
        if state.get("exhausted"):
            raise ConfirmationError("已经三次未能完成分析，本次已停止，不再继续确认")
        action = submitted.get("action")
        confirmation = None
        if action:
            if set(submitted) != {"id", "action"} or action not in state.get("actions", []):
                raise ConfirmationError("该重试或重新分析操作已经失效")
        else:
            if set(submitted) != {"id", "analysis_id", "revision", "submission_id", "answers"}:
                raise ConfirmationError("确认提交包含无效字段")
            patch = ({"analysis_id": state.get("id"), "revision": state.get("revision")} if tool == "query_data" else
                     (state.get("response") or {}).get("grounding_patches")) or {}
            if (submitted.get("analysis_id") != patch.get("analysis_id")
                    or type(submitted.get("revision")) is not int or submitted["revision"] != patch.get("revision")
                    or not isinstance(submitted.get("submission_id"), str)
                    or not 1 <= len(submitted["submission_id"]) <= 100):
                raise ConfirmationError("分析编号、修订号或提交编号无效")
            validate_answers(list(state.get("items", {}).values()), submitted.get("answers"))
            if tool == "query_data":
                answers = submitted["answers"]
                if len(answers) != 1 or len(state.get("items", {})) != 1:
                    raise ConfirmationError("请只回答当前查询的一个确认问题")
                confirmation = answers[0]["value"].strip()
                if len(confirmation) > 4000:
                    raise ConfirmationError("确认说明不能超过4000字")
            else:
                confirmation = {k: deepcopy(submitted[k]) for k in ("analysis_id", "revision", "submission_id", "answers")}
        _REQUEST.set({"prefix": list(scope[:3]), "server": scope[3], "question": state["question"], "id": state["id"],
                      "request_id": uuid4().hex, "confirmation": confirmation, "submission_id": submitted.get("submission_id"),
                      "action": action, "tool": tool})
        return state["question"]


def _grounding_body(body):
    if not isinstance(body, dict) or body.get("status") not in {"complete", "to_confirm"}:
        raise ValueError("分析接口未返回complete或to_confirm")
    patch = body.get("grounding_patches")
    if (not isinstance(patch, dict) or set(patch) != {"analysis_id", "revision", "catalog_version", "blocks", "references"}
            or not isinstance(patch["analysis_id"], str) or not patch["analysis_id"]
            or type(patch["revision"]) is not int or patch["revision"] < 1
            or not isinstance(patch["catalog_version"], str) or not patch["catalog_version"]
            or not isinstance(patch["blocks"], list) or not isinstance(patch["references"], list)
            or not isinstance(body.get("summary"), str) or not isinstance(body.get("to_confirm"), list)):
        raise ValueError("分析交接对象或修订号格式不完整")
    items = body["to_confirm"]
    if (body["status"] == "complete" and (items or not patch["blocks"])) or (body["status"] == "to_confirm" and not items):
        raise ValueError("分析状态与确认项不一致")
    seen = set()
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] or item["id"] in seen
                or not isinstance(item.get("question"), str) or not item["question"].strip()
                or not isinstance(item.get("input"), dict)
                or item["input"].get("type") not in {"single_select", "multi_select", "text", "number", "date", "date_range"}):
            raise ValueError("服务端确认项格式无效")
        seen.add(item["id"])
        if item["input"]["type"] in {"single_select", "multi_select"}:
            options = item.get("options")
            if (not isinstance(options, list) or not options or any(not isinstance(o, dict)
                    or not isinstance(o.get("id"), str) or not o["id"] or not isinstance(o.get("label"), str)
                    or not o["label"].strip() for o in options)
                    or len({o["id"] for o in options}) != len(options)):
                raise ValueError("服务端确认选项格式无效")
    return deepcopy(body)


def _result(call, body, responses=None):
    return ToolResult(status="Success" if body.get("status") in {"complete", "success"} else "Warning",
                      tool_name=call.public_name, msg=body.get("summary") or body.get("message") or "两段式问数结果",
                      struct_rst=body, responses=responses or [])


def _limit():
    return {"status": "error", "next": "stop", "code": "GROUNDING_ATTEMPT_LIMIT",
            "summary": "连续3次未能生成完整的Grounding，本次分析已停止，不再继续询问。请核对问题或联系目录管理员。",
            "attempts": MAX_ATTEMPTS, "max_attempts": MAX_ATTEMPTS}


def _visible(state):
    if state.get("exhausted"):
        return _limit()
    response = deepcopy(state.get("response") or {})
    response.update(attempts=state["attempts"], max_attempts=MAX_ATTEMPTS)
    if response.get("status") == "complete":
        response.update(next="run", grounding_ref=state["execution_ref"])
    elif response.get("status") == "to_confirm" or state.get("actions"):
        response["next"] = "confirm"
        patch = response.get("grounding_patches") or {}
        response["grounding_form"] = {"type": "catalogs_grounding", "protocol_version": 1,
            "id": state["id"], "server": state["scope"][3], "original_question": state["question"], "analysis_id": patch.get("analysis_id"),
            "revision": patch.get("revision"), "attempts": state["attempts"], "max_attempts": MAX_ATTEMPTS,
            "questions": deepcopy(response.get("to_confirm") or []), "actions": deepcopy(state.get("actions") or [])}
    else:
        response["next"] = "stop"
    return response


class TwoStageWorkflow:
    async def before(self, call):
        from .mcp_exploration import _scope, _choose
        scope = (*_scope()[:3], call.server)
        call.state["two_stage_scope"] = scope
        context = _REQUEST.get()
        context = context if context and context["prefix"] == list(scope[:3]) else {}
        if context.get("server") not in {None, call.server}:
            raise ConfirmationError("不能将确认答案提交给其他服务")
        if call.raw_name == "catalogs_run":
            with _locked(scope) as slot:
                state = slot["value"]
                if not state or state.get("exhausted") or (state.get("response") or {}).get("status") != "complete":
                    raise ValueError("当前会话没有最新complete分析，不能执行")
                patch = state["response"]["grounding_patches"]
                value = call.arguments.get("grounding_patches")
                if value != patch and value != {"$metis_ref": state.get("execution_ref")}:
                    raise ValueError("交接内容已改变或不属于当前分析，请使用最新原始对象")
                if set(call.arguments) - {"grounding_patches", "catalog_code"}:
                    raise ValueError("两段式执行不接受QuerySpec、max_rows或其他附加参数")
                if call.arguments.get("catalog_code") not in {None, state["catalog"]}:
                    raise ValueError("执行目录与分析目录不一致")
                if state.get("run_result"):
                    call.state["two_stage_cached"] = True
                    return _result(call, state["run_result"], state.get("run_responses"))
                if state.get("busy"):
                    raise ValueError("该分析正在处理，不能重复执行")
                state["busy"] = "run"
                call.state["two_stage_reserved"] = True
                call.arguments = {"grounding_patches": deepcopy(patch), "catalog_code": state["catalog"]}
                call.state["two_stage_id"] = state["id"]
            return None
        question = context.get("question", call.arguments.get("question"))
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question不能为空")
        if set(call.arguments) - {"question", "catalog_code", "confirmation"}:
            raise ValueError("分析接口只接受原问题、目录及确认回调，没有business_date参数")
        confirmation = context.get("confirmation")
        if call.arguments.get("confirmation") is not None and call.arguments["confirmation"] != confirmation:
            raise ValueError("确认答案必须来自用户本次提交，不能由模型自行选择")
        request_id = context.get("request_id")
        with _locked(scope) as slot:
            state = slot["value"]
            new = not state or state["question"] != question or (request_id and not context.get("id")
                   and request_id != state.get("request_id"))
            if new:
                if confirmation or context.get("id"):
                    raise ConfirmationError("当前分析已被其他问题替换")
                state = {"scope": list(scope), "id": uuid4().hex, "created": time.time(), "question": question,
                         "attempts": 0, "request_id": request_id, "catalog": call.arguments.get("catalog_code"),
                         "items": {}, "submissions": {}, "response": None, "actions": []}
                slot["value"] = state
            elif context.get("id") and state["id"] != context["id"]:
                raise ConfirmationError("确认单已失效")
            if state.get("catalog_resolved") and call.arguments.get("catalog_code") not in {None, state["catalog"]}:
                raise ConfirmationError("确认期间不能更换分析目录")
            if state.get("exhausted") or (state["attempts"] >= MAX_ATTEMPTS and (state.get("response") or {}).get("status") != "complete"):
                call.state["two_stage_cached"] = True
                return _result(call, _limit())
            if state.get("busy"):
                raise ValueError("分析正在处理，请勿重复提交")
            if context.get("action") and state.get("handled_request") == request_id:
                call.state["two_stage_cached"] = True
                return _result(call, _visible(state))
            if confirmation:
                previous = state["submissions"].get(confirmation["submission_id"])
                if previous is not None:
                    if previous != confirmation:
                        raise ConfirmationError("相同submission_id不能携带不同答案")
                    call.state["two_stage_cached"] = True
                    return _result(call, _visible(state))
            elif state.get("response") and not context.get("action"):
                call.state["two_stage_cached"] = True
                return _result(call, _visible(state))
            state["busy"] = "grounding"
            call.state.update(two_stage_reserved=True, two_stage_id=state["id"], two_stage_confirmation=confirmation,
                              two_stage_request=request_id)
            catalog = state["catalog"]
            catalog_resolved = state.get("catalog_resolved")
        if not catalog_resolved:
            # 明确目录也经过授权列表解析，避免模型把显示名称直接当作目录代码。
            catalog = await _choose(scope, question, call.arguments.get("catalog_code"))
        with _locked(scope) as slot:
            if not slot["value"] or slot["value"]["id"] != call.state["two_stage_id"]:
                raise ValueError("分析已变化")
            slot["value"]["catalog"] = catalog
            slot["value"]["catalog_resolved"] = True
        call.arguments = {"question": question, "catalog_code": catalog}
        if confirmation:
            call.arguments["confirmation"] = deepcopy(confirmation)
        return None

    async def after(self, call, result):
        if call.state.get("two_stage_cached"):
            return result
        scope = call.state["two_stage_scope"]
        body = deepcopy(result.struct_rst)
        if not isinstance(body, dict):
            raise ValueError("MCP返回不是结构化对象")
        if call.raw_name == "catalogs_grounding" and (isinstance(body.get("error"), dict) or result.status == "Fail"):
            return self._remote_error(call, body, result.error_msg or result.msg)
        if call.raw_name == "catalogs_run":
            if not isinstance(body.get("data"), dict) or not isinstance(body.get("data_description"), list):
                return self._remote_error(call, body, result.error_msg or result.msg)
            output, responses = _run_result(scope, body)
            with _locked(scope) as slot:
                state = slot["value"]
                if not state or state["id"] != call.state["two_stage_id"]:
                    raise ValueError("执行期间分析已被替换，结果不交给新问题")
                state.update(busy=None, run_result=output, run_responses=responses)
            return _result(call, output, responses)
        body = _grounding_body(body)
        with _locked(scope) as slot:
            state = slot["value"]
            if not state or state["id"] != call.state["two_stage_id"]:
                raise ValueError("分析已被替换")
            confirmation = call.state.get("two_stage_confirmation")
            if confirmation and body["grounding_patches"]["analysis_id"] != confirmation["analysis_id"]:
                raise ValueError("确认回调改变了服务端analysis_id")
            state["attempts"] += 1
            if (state.get("response") or {}).get("grounding_patches", {}).get("analysis_id") != body["grounding_patches"]["analysis_id"]:
                state.update(items={}, submissions={})
            state.update(response=body, busy=None, actions=[], handled_request=call.state.get("two_stage_request"))
            state["items"].update({item["id"]: item for item in body["to_confirm"]})
            if confirmation:
                state["submissions"][confirmation["submission_id"]] = confirmation
            state["execution_ref"] = uuid4().hex
            state["exhausted"] = state["attempts"] >= MAX_ATTEMPTS and body["status"] != "complete"
            return _result(call, _visible(state))

    def _remote_error(self, call, body, fallback):
        error = body.get("error") if isinstance(body.get("error"), dict) else {"message": fallback, "next_action": "stop"}
        scope = call.state["two_stage_scope"]
        with _locked(scope) as slot:
            state = slot["value"]
            if not state or state["id"] != call.state.get("two_stage_id"):
                raise ValueError("错误响应不属于当前分析")
            state["busy"] = None
            state["handled_request"] = call.state.get("two_stage_request")
            current = error.get("current")
            if call.raw_name == "catalogs_grounding" and isinstance(current, dict):
                # 修订过期只刷新远端现状，不重新召回或调用模型，也不消耗语义尝试次数。
                state.update(response=_grounding_body(current), actions=[], execution_ref=uuid4().hex)
                state["items"].update({item["id"]: item for item in current["to_confirm"]})
                return _result(call, _visible(state))
            output = {"status": "error" if call.raw_name == "catalogs_grounding" else "fail", "next": "stop",
                      "summary": str(error.get("message") or fallback or "目录服务处理失败"), "error": error,
                      "code": error.get("code"), "attempts": state["attempts"], "max_attempts": MAX_ATTEMPTS}
            if call.raw_name == "catalogs_grounding":
                if error.get("code") not in {"INVALID_ANSWER", "INVALID_OPTION", "STALE_REVISION", "SUBMISSION_CONFLICT"}:
                    state["attempts"] += 1
                action = error.get("next_action")
                state["actions"] = [action] if action in {"retry", "reanalyze"} else []
                if action in {"correct_answer", "refresh"} and (state.get("response") or {}).get("status") == "to_confirm":
                    output = _visible(state)
                    output["summary"] = str(error.get("message") or fallback)
                else:
                    state["response"] = output
                    output = _visible(state)
                if state["attempts"] >= MAX_ATTEMPTS:
                    state.update(exhausted=True, actions=[])
                    output = _limit()
            else:
                state.update(run_result=output, run_responses=[])
            return _result(call, output)

    async def error(self, call, exc, result):
        if call.state.get("two_stage_reserved"):
            return self._remote_error(call, {"error": {"code": "MCP_TRANSPORT_OR_PROTOCOL_ERROR",
                "message": str(exc) or "调用取消，执行状态未知", "next_action": "stop"}}, str(exc))
        return _result(call, {"status": "error", "next": "stop", "code": "METISAI_TWO_STAGE_REJECTED", "summary": str(exc)})


def _run_result(scope, body):
    """逐查询保存完整数据；失败成员不混入成功CSV，模型只接收十行预览。"""
    from metis.mcp.results import cache_table, table_page
    from .query_tool import resolve_analysis_output_dir
    if body.get("status") not in {"success", "fail"} or not isinstance(body.get("data"), dict) or not isinstance(body.get("data_description"), list):
        raise ValueError("执行接口返回结构无效")
    descriptions, data = body["data_description"], body["data"]
    if body.get("truncated") or body.get("artifact_truncated"):
        raise ValueError("执行返回已截断，不能作为完整数据交付")
    ids = [item.get("query_id") for item in descriptions if isinstance(item, dict)]
    if len(ids) != len(descriptions) or any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError("独立查询编号无效或重复")
    if any(d.get("status") not in {"success", "fail"} for d in descriptions):
        raise ValueError("独立查询状态无效")
    successful = [d for d in descriptions if d["status"] == "success"]
    if set(data) != {d["query_id"] for d in successful}:
        raise ValueError("查询描述与成功数据编号不一致")
    prepared = []
    for desc in successful:
        rows, columns = data[desc["query_id"]], desc.get("columns")
        if (not isinstance(rows, list) or type(desc.get("row_count")) is not int
                or len(rows) != desc["row_count"] or len(rows) > 1000 or not isinstance(columns, list)):
            raise ValueError("成功查询行数、列定义或完整性不一致")
        names = [c.get("name") for c in columns if isinstance(c, dict)]
        if (len(names) != len(columns) or any(not isinstance(n, str) or not n for n in names)
                or len(names) != len(set(names)) or (rows and not names)
                or any(not isinstance(row, dict) or set(row) != set(names) for row in rows)):
            raise ValueError("查询返回列与数据不一致")
        prepared.append((desc, rows, names))
    with _locked(scope) as slot:
        state = deepcopy(slot["value"])
    results, responses, previews = [], [], {}
    for desc, rows, names in prepared:
        file = resolve_analysis_output_dir() / f"mcp_catalogs_{uuid4().hex}.csv"
        with file.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=names); writer.writeheader()
            writer.writerows({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for k, v in row.items()} for row in rows)
        columns = [{"code": c["name"], "name": c.get("label") or c["name"], "type": c.get("data_type"),
                    "unit": None, "role": "business"} for c in desc["columns"]]
        artifact = {"query_id": desc["query_id"], "file": str(file), "local_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                    "row_count": len(rows), "complete": True, "artifact_truncated": False, "columns": columns,
                    "display_columns": columns, "catalog_code": state["catalog"],
                    "catalog_version": state["response"]["grounding_patches"]["catalog_version"],
                    "grain": {"status": "unverified"}, "snapshot_consistent": False}
        ref = cache_table(scope, artifact, rows, set(names))
        item = table_page(scope[:3], ref, 1)
        results.append(item); previews[desc["query_id"]] = item["sample"]
        responses.append({"type": "table", "file_path": str(file), "rows": len(rows), "cols": [c["name"] for c in columns]})
    failed = [d for d in descriptions if d["status"] == "fail"]
    status = "fail" if failed or body["status"] == "fail" else "success"
    output = {"status": status, "summary": body.get("summary") or "查询处理完成", "data_description": descriptions,
              "data": previews, "data_is_preview": True, "results": results, "next": "stop" if status == "fail" else "answer"}
    if isinstance(body.get("error"), dict):
        output["error"] = deepcopy(body["error"])
    return output, responses


def workflow_reply(history):
    """确认表单与终止答复由协议生成，模型不能擅自再问或延长次数。"""
    for row in reversed(history):
        if row.get("tool_name") not in TOOLS:
            continue
        body = getattr(row.get("result"), "struct_rst", row.get("result"))
        if not isinstance(body, dict):
            continue
        if body.get("grounding_form"):
            return (body.get("summary") or "请补充以下必要信息") + "\n\n```form\n" + json.dumps([body["grounding_form"]], ensure_ascii=False) + "\n```"
        if body.get("next") == "stop":
            text = str(body.get("summary") or "本次处理已停止")
            error = body.get("error") or {}
            if body.get("code") or error.get("code"):
                text += "\n\n错误码：" + str(body.get("code") or error["code"])
            for desc in body.get("data_description") or []:
                if desc.get("status") == "fail":
                    detail = desc.get("error") or {}
                    text += f"\n\n{desc['query_id']}：{detail.get('message') or '查询失败'}（{detail.get('code') or '未提供错误码'}）"
            for item in body.get("results") or []:
                text += f"\n\n{item['query_id']}已成功，共{item['row_count']}行；完整结果：[下载CSV]({item['file']})。"
            return text
        return None
    return None
