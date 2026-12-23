"""通用 MCP 调用前后处理：配置、鉴权和传输与业务策略分离。"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date
import json
import re
import traceback
from time import perf_counter
from typing import Any, Callable

from metis.logger import logger
from metis.tool.base import ToolResult

PROCESSORS_ENV_KEY = "METISAI_MCP_PROCESSORS"
_FACTORIES: dict[str, Callable] = {}
_IDENTITIES: dict[str, dict] = {}
SQL_ANALYSIS_TOOLS = frozenset({
    "catalog_search", "list_rules", "inspect_rules", "run_sql",
})


def sql_analysis_enabled(funcs: list[dict]) -> bool:
    return any(canonical_name(f.get("function", {}).get("name", "")) == "run_sql"
               or f.get("function", {}).get("name", "").endswith("__run_sql")
               for f in funcs)


def _sql_repeat_tool(history: list[dict]) -> str | None:
    """识别当前会话中连续五次调用的同一个目录工具。"""
    name, count = None, 0
    for row in reversed(history):
        if not isinstance(row, dict):
            continue
        current = canonical_name(row.get("tool_name", ""), row.get("result")).rsplit("__", 1)[-1]
        if current not in SQL_ANALYSIS_TOOLS:
            continue
        if name is not None and current != name:
            break
        name, count = current, count + 1
    return name if count >= 5 else None


def _sql_draft_only(question: str) -> bool:
    return bool(re.search(r"SQL", question, re.IGNORECASE)
                and re.search(r"(?:不用|不要|无需|不必).{0,8}(?:执行|运行|查数|取数)", question))


class QueryDataArgumentError(ValueError):
    """query_data 入参不满足远端契约：可让模型修正参数后重试，不能当成会话/配置故障。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def normalize_query_data_arguments(arguments: dict) -> dict:
    """保留问题中明确的业务日期，缺省时交给远端按 T-N 兜底。

    远端 ``query_data`` 的 ``catalog_code`` 是必填项；业务默认目录在提示词中
    已约定为 ``gd_asset_management``。模型在长对话中偶尔会省略该参数，这里按
    默认目录补齐，避免把参数缺失误报成登录或服务配置故障。
    ``business_date`` 为可选参数：缺省、``None`` 或空白一律视为未提供，原样交给
    服务端计算默认交易日；显式给出的日期必须是合法的 ``YYYY-MM-DD``，非法即报错。
    """
    business_date = arguments.get("business_date")
    if business_date is None or (isinstance(business_date, str) and not business_date.strip()):
        # 未提供就保持未提供，不补本地日期，避免覆盖远端 T-N 兜底。
        arguments.pop("business_date", None)
    else:
        try:
            valid_date = (isinstance(business_date, str)
                          and date.fromisoformat(business_date).isoformat() == business_date)
        except ValueError:
            valid_date = False
        if not valid_date:
            raise QueryDataArgumentError(
                "MCP_QUERY_DATA_INVALID_ARGUMENTS",
                "business_date 只接受用户问题中的 YYYY-MM-DD 日期；未给出日期时请直接省略，不要传空值或无效日期。",
            )
    catalog_code = arguments.get("catalog_code")
    if isinstance(catalog_code, str) and catalog_code.strip():
        arguments["catalog_code"] = catalog_code.strip()
        return arguments
    from metis.tool.catalogs_analysis.catalog_selection import DEFAULT_CATALOG_CODE
    arguments["catalog_code"] = DEFAULT_CATALOG_CODE
    logger.warning(f"[MCP] query_data 未提供 catalog_code，已按默认目录 {DEFAULT_CATALOG_CODE} 补齐")
    return arguments


def query_data_argument_error(exc: BaseException) -> tuple[str, str]:
    """把 query_data 的参数校验异常转成模型可执行的修正说明。"""
    try:
        from jsonschema import ValidationError
    except Exception:  # pragma: no cover - jsonschema 是运行期依赖
        ValidationError = ()  # type: ignore[assignment]

    if isinstance(exc, ValidationError):
        if exc.validator == "required":
            # jsonschema 的 required 消息形如 "'question' is a required property"
            text = str(exc.message)
            name = text.split("'")[1] if "'" in text else text
            return ("MCP_QUERY_DATA_MISSING_ARGUMENT",
                    f"缺少必填参数 {name}。请补齐后按原问题重试，不要改变业务条件。")
        path = ".".join(str(part) for part in exc.absolute_path) or "参数"
        return ("MCP_QUERY_DATA_INVALID_ARGUMENTS",
                f"{path} 不符合工具契约：{exc.message}。请修正参数后按原问题重试。")
    return ("MCP_QUERY_DATA_INVALID_ARGUMENTS",
            "查询参数未通过校验。请修正参数后按原问题重试。")


def processor_names(config: dict) -> list[str]:
    """处理器配置复用现有 ENV 存储，HTTP 服务无需增加数据库字段。"""
    value = config.get("processors")
    if value is None:
        env = config.get("env") or {}
        value = env.get(PROCESSORS_ENV_KEY, []) if isinstance(env, dict) else []
    if isinstance(value, str):
        value = json.loads(value) if value.strip().startswith("[") else [v.strip() for v in value.split(",") if v.strip()]
    if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
        raise ValueError("MCP processors 必须为处理器名称列表")
    return list(dict.fromkeys(value))


def validate_processors(names: list[str]) -> list[str]:
    names = processor_names({"processors": names})
    for name in names:
        if name != "catalogs" and name not in _FACTORIES:
            raise ValueError(f"未知 MCP 处理器：{name}")
    return names


def register_processor(name: str, factory: Callable) -> None:
    """只允许程序注册策略，配置不能指定任意可导入的 Python 路径。"""
    if name in _FACTORIES or name == "catalogs":
        raise ValueError("MCP 处理器名称已注册")
    _FACTORIES[name] = factory


def _processor(name: str):
    if name == "catalogs":
        from metis.tool.catalogs_analysis.mcp_processing import CatalogsProcessor
        return CatalogsProcessor()
    return _FACTORIES[name]()


def remember_tool(public_name: str, server: str, raw_name: str, processors: list[str]) -> None:
    _IDENTITIES[public_name] = {"server": server, "raw_name": raw_name, "processors": processors}


def canonical_name(name: str, result: Any = None) -> str:
    body = getattr(result, "struct_rst", result)
    meta = body.get("_mcp", {}) if isinstance(body, dict) else {}
    identity = meta or _IDENTITIES.get(name, {})
    if ("catalogs" in identity.get("processors", [])
            or identity.get("raw_name") in {"query_catalog", "query_data", "download_data", *SQL_ANALYSIS_TOOLS}):
        return identity.get("raw_name", name)
    return name


def normalized_history(history: list[dict]) -> list[dict]:
    return [{**row, "tool_name": canonical_name(row.get("tool_name", ""), row.get("result"))}
            if isinstance(row, dict) else row for row in history]


def stop_reason(history: list[dict]) -> str | None:
    for row in history:
        body = getattr(row.get("result"), "struct_rst", row.get("result")) if isinstance(row, dict) else None
        if isinstance(body, dict) and body.get("_mcp", {}).get("control") in {"stop", "confirm"}:
            if body["_mcp"].get("raw_name") in {"query_data", "download_data"}:
                continue
            return str(body.get("message") or "MCP 调用已停止，不能继续调用后续工具")
    return None


def workflow_tools(funcs: list, history: list) -> list:
    """按工作流状态筛选工具；问数工具由智能体按需调用。"""
    tools = funcs
    from metis.tool.catalogs_analysis.hybrid_runtime import CURRENT
    hybrid = CURRENT.get()
    investigating = hybrid is not None and getattr(hybrid, "investigation", False)
    if investigating:
        tools = hybrid.tools(tools)
    if hybrid is not None and not hybrid.python_allowed():
        tools = [tool for tool in tools if tool.get("function", {}).get("name") != "py_exec"]
    if hybrid is not None and hybrid.read().get("recovery_used"):
        return [tool for tool in tools if tool.get("function", {}).get("name") in {"py_exec", "read", "write"}]
    if sql_analysis_enabled(funcs):
        from metis.tool.catalogs_analysis.autonomous_state import task_context
        state = task_context() or {}
        if state.get("rules_payload"):
            tools = [f for f in tools if canonical_name(
                f.get("function", {}).get("name", "")).rsplit("__", 1)[-1] != "list_rules"]
        exhausted = None if investigating else _sql_repeat_tool(history)
        if exhausted:
            tools = [f for f in tools if canonical_name(
                f.get("function", {}).get("name", "")).rsplit("__", 1)[-1] != exhausted]
        from metis.tool.catalogs_analysis.autonomous_state import task_context
        try:
            question = (task_context() or {}).get("question") or ""
        except ValueError:
            question = ""
        if _sql_draft_only(question):
            tools = [f for f in tools if canonical_name(
                f.get("function", {}).get("name", "")).rsplit("__", 1)[-1] != "run_sql"]
    return tools


def workflow_final_reply(content: str, history: list) -> str:
    from metis.tool.catalogs_analysis.query_data_workflow import final_reply
    return final_reply(content, normalized_history(history))


async def workflow_reply(history: list[dict], messages: list, llm: Any) -> str | None:
    from metis.tool.catalogs_analysis.query_data_workflow import workflow_reply as query_reply
    reply = query_reply(normalized_history(history))
    if reply is not None:
        return reply
    names = []
    for row in history:
        if not isinstance(row, dict):
            continue
        body = getattr(row.get("result"), "struct_rst", row.get("result"))
        if isinstance(body, dict):
            names.extend(body.get("_mcp", {}).get("processors", []))
    if any(canonical_name(r.get("tool_name", ""), r.get("result")).startswith("catalogs_") for r in history if isinstance(r, dict)):
        names.append("catalogs")
    for name in dict.fromkeys(names):
        handler = getattr(_processor(name), "workflow_reply", None)
        if handler:
            text = await handler(normalized_history(history), messages, llm)
            if text is not None:
                return text
    return None


def workflow_runtime(funcs: list, agent_name: str, history: list) -> tuple[list[str], list | None]:
    names = [p for f in funcs for p in _IDENTITIES.get(f.get("function", {}).get("name", ""), {}).get("processors", [])]
    if any(f.get("function", {}).get("name") in {"catalogs_llm_grounding", "catalogs_grounding"} for f in funcs):
        names.append("catalogs")
    prompts, required = [], None
    from metis.tool.catalogs_analysis.hybrid_runtime import CURRENT
    hybrid = CURRENT.get()
    investigating = hybrid is not None and getattr(hybrid, "investigation", False)
    if investigating:
        prompts.append(hybrid.prompt())
        if hybrid.read().get("confirming"):
            # 用户确认只续跑绑定原题，不能先加载规则或切入其他调查工具。
            from metis.tool.catalogs_analysis.query_data_workflow import runtime as query_runtime
            prompt, selected = query_runtime(funcs, agent_name, history, canonical_name)
            if selected:
                return [prompt], selected
    if sql_analysis_enabled(funcs) and (not investigating or hybrid.read()["phase"] == "investigate"):
        from metis.tool.catalogs_analysis.autonomous_state import task_context
        state = task_context() or {}
        rules = state.get("rules_payload") or {}
        exhausted = _sql_repeat_tool(history)
        if exhausted:
            prompts.append(f"{exhausted} 已连续调用五次，请使用已有证据回答或切换分析步骤。")
        if _sql_draft_only(state.get("question") or ""):
            prompts.append("用户只要求逻辑 SQL 草案，不执行查询。")
        if not rules:
            prompts.append("先调用一次 MetisCatalogs__list_rules，取得核心业务规则、逻辑 SQL 规范、能力和专项规则目录。")
            first = [f for f in funcs if f.get("function", {}).get("name", "").endswith("__list_rules")]
            if first:
                return prompts, first
        else:
            if rules.get("date_guidance"):
                prompts.append("默认查询日期说明：" + str(rules["date_guidance"]))
            prompts.append("已加载核心业务规则：\n" + (rules.get("core_business_rule_prompt") or "（目录未配置）"))
            prompts.append("已加载逻辑 SQL 生成规范：\n" + str(rules.get("sql_generation_requirements") or ""))
            prompts.append("SQL 能力：" + json.dumps(rules.get("capabilities") or {}, ensure_ascii=False))
            prompts.append("专项规则目录：\n" + "\n".join(rules.get("specialized_rules") or []))
            prompts.append("规则加载时的目录版本：" + str(state.get("catalog_version"))
                           + "；日期说明为规则加载时的基准，实际查询日期以用户要求和当前工具返回值为准。")
        if state.get("context_checkpoint"):
            prompts.append("上次压缩的分析摘要：\n" + state["context_checkpoint"][:4000])
        for item in reversed(history):
            if not isinstance(item, dict):
                continue
            name = canonical_name(item.get("tool_name", ""), item.get("result"))
            if name != "run_sql":
                continue
            body = getattr(item.get("result"), "struct_rst", item.get("result"))
            diagnostic = body.get("diagnostic") if isinstance(body, dict) else None
            if isinstance(diagnostic, dict) and diagnostic.get("code") in {"INVALID_REFERENCE", "AMBIGUOUS_FIELD"}:
                prompts.append("最近逻辑 SQL 的字段或关系绑定失败；按诊断用 catalog_search 缩小焦点，"
                               "取得新字段证据后修正 SQL。不要原样重试。")
            break
    from metis.tool.catalogs_analysis.query_data_workflow import runtime as query_runtime
    prompt, selected = query_runtime(funcs, agent_name, history, canonical_name)
    if prompt and prompt not in prompts:
        prompts.append(prompt)
    if selected:
        # 用户已提交 query_data 确认时只续跑该工作流，避免注入其他工具的首步指令。
        return prompts, selected
    for name in dict.fromkeys(names):
        hook = getattr(_processor(name), "workflow_runtime", None)
        if hook:
            prompt, selected = hook(funcs, agent_name, normalized_history(history))
            if prompt:
                prompts.append(prompt)
            if selected:
                if required is not None and selected != required:
                    raise ValueError("多个 MCP 工作流要求不同的首个工具，无法安全调度")
                required = selected
    return prompts, required


@dataclass
class McpCall:
    server: str
    raw_name: str
    public_name: str
    arguments: dict
    config: dict
    username: str | None
    state: dict = field(default_factory=dict)
    transmitted: bool = False

    async def auxiliary(self, raw_name: str, arguments: dict) -> Any:
        return await send_payload(self.server, raw_name, arguments, self.username, self.public_name)


class McpProcessor:
    async def before(self, call: McpCall) -> ToolResult | None:
        return None

    async def after(self, call: McpCall, result: ToolResult) -> ToolResult:
        return result

    async def error(self, call: McpCall, exc: BaseException, result: ToolResult) -> ToolResult:
        return result


def decode_result(result: Any) -> Any:
    if getattr(result, "isError", False):
        text = "；".join(getattr(p, "text", "") for p in result.content or [])
        raise ValueError(text or "MCP 服务返回错误")
    body = getattr(result, "structuredContent", None)
    if body is None:
        text = "\n".join(getattr(p, "text", "") for p in getattr(result, "content", []) or [])
        body = json.loads(text)
    if isinstance(body, dict) and set(body) == {"result"}:
        return body["result"]
    return body


async def send_payload(server: str, name: str, arguments: dict, username: str | None, public_name: str = "") -> Any:
    """策略读取辅助元数据的唯一通道；连接和凭证统一交给通用客户端。"""
    from metis.mcp.client_manager import mcp_client_manager
    from metis.mcp.progress_sink import build_progress_callback
    from metis.tool.catalogs_analysis.hybrid_runtime import CURRENT
    hybrid = CURRENT.get()
    if hybrid is not None:
        cached = hybrid.prepare_remote(server, name, arguments)
        if cached is not None:
            return cached.struct_rst
    raw = await mcp_client_manager.call_tool_once(server, name, arguments, username=username,
            progress_callback=build_progress_callback(public_name or name))
    payload = decode_result(raw)
    if hybrid is not None:
        hybrid.finish_remote(server, name, arguments, ToolResult(status="Success", tool_name=name,
                             struct_rst=payload), True)
    return payload


def _annotate(result: ToolResult, call: McpCall, processors: list[str]) -> ToolResult:
    body = deepcopy(result.struct_rst) if isinstance(result.struct_rst, dict) else {}
    if (call.raw_name in SQL_ANALYSIS_TOOLS or (call.raw_name == "query_catalog" and call.arguments.get("mode"))) \
            and result.status == "Success" and body.get("protocol_version") != "1.0":
        body = {"status": "error", "diagnostic": {"code": "SQL_PROTOCOL_UNSUPPORTED",
                "phase": "contract", "message": "目录服务协议版本不匹配，请刷新工具清单并核对服务版本。"}}
        result.status = "Warning"
    if body.get("status") in {"error", "failed", "to_confirm", "need_confirm"} and result.status == "Success":
        result.status = "Warning"
        result.msg = str(body.get("message") or "远端业务处理未完成")
    control = body.get("next")
    if call.raw_name in SQL_ANALYSIS_TOOLS or (call.raw_name == "query_catalog" and call.arguments.get("mode")):
        # 自主分析的工具错误只影响当前调用，由智能体按诊断决定修复范围。
        control = None
    elif call.raw_name == "query_data" and control == "confirm" and body.get("grounding_form"):
        # 必要确认由服务端题目直接展示，模型不能继续调用或自行改写问题。
        control = "confirm"
    elif call.raw_name in {"query_data", "download_data"} and control in {"retry", "split", "answer", "download", "analyze", "confirm"}:
        control = None
    elif control not in {"stop", "confirm"}:
        legacy_once = control == "legacy_once" and "catalogs" in processors
        control = "stop" if not legacy_once and (result.status == "Fail" or body.get("status") in {"error", "failed"}) else None
    # 远端返回的同名元数据不能冒充本地处理器的执行证明。
    body["_mcp"] = {"server": call.server, "raw_name": call.raw_name, "processors": processors,
                    "control": control, "transmitted": call.transmitted}
    result.struct_rst = body
    result.tool_name = call.public_name
    return result


def _log_query_data_result(server: str, requested_business_date, body: dict) -> None:
    """两行日志交代清楚本次问数，现场不必翻产物即可判断数据是否可用。

    - 第一行：编号有没有返回、告警有没有、实际观察日期的数量与起止；
      日期只留数量与首尾，避免 200+ 个日期把日志撑成几十行。
    - 第二行：行数、列数、完整性、告警代码，用于判断"数据是否符合要求"。
    """
    members = [item for item in (body.get("results") or [body]) if isinstance(item, dict)]
    views = [(item.get("data") or {}) for item in members]
    dates = [str(value) for item in members
             for value in ((item.get("readback") or {}).get("dates") or [])]
    result_ids = [str(view.get("result_id") or "") for view in views]
    joined_ids = "、".join(item for item in result_ids if item) or "<未返回>"
    top_warnings = body.get("warnings") or []
    warning_items = top_warnings or [w for item in members for w in (item.get("warnings") or [])]
    codes = list(dict.fromkeys(str(warning["code"]) for warning in warning_items
                               if isinstance(warning, dict) and warning.get("code")))
    date_text = "-"
    if dates:
        date_text = f"{len(dates)}({dates[0]}~{dates[-1]})" if len(dates) > 1 else dates[0]
    logger.info("[MCP] query_data 返回: server={} sent_business_date={} request_id={} status={} "
                "dates={} result_id={} warnings={}",
                server, requested_business_date, body.get("request_id"), body.get("status"),
                date_text, joined_ids, len(warning_items))
    logger.info("[MCP] query_data 结果概况: result_id={} row_count={} columns={} complete={} "
                "warning_codes={}",
                joined_ids,
                "、".join(str(view.get("row_count")) for view in views
                          if view.get("row_count") is not None) or "-",
                "、".join(str(len(view.get("columns") or [])) for view in views) or "-",
                "、".join(str(bool(view.get("complete"))) for view in views) or "-",
                ",".join(codes) or "无")


async def execute_mcp(server: str, name: str, arguments: dict, *, public_name: str,
                      username: str | None, converter: Callable, required_processor: str | None = None,
                      configuration: dict | None = None, transport: Callable | None = None,
                      input_schema: dict | None = None) -> ToolResult:
    """每个主工具最多传输一次；前处理拒绝、缓存命中或后处理失败都不自动重发。"""
    from metis.mcp.client_manager import mcp_client_manager
    from metis.mcp.progress_sink import build_progress_callback, record_local_event
    call = McpCall(server, name, public_name, deepcopy(arguments), {}, username)
    _t0 = perf_counter()
    requested_business_date = None
    entered, names = [], []
    from metis.tool.catalogs_analysis.hybrid_runtime import CURRENT
    hybrid = CURRENT.get()

    def finish(result):
        investigating = hybrid is not None and getattr(hybrid, "investigation", False)
        if investigating:
            result = hybrid.project_result(call, result)
        annotated = _annotate(result, call, names)
        if investigating and name == "run_sql":
            intent = call.state.get("investigation") or {}
            body = annotated.struct_rst or {}
            body["_mcp"].update(workflow="v25", purpose=intent.get("purpose"))
            if intent.get("purpose") == "answer" and isinstance(body.get("data"), dict):
                body["_mcp"]["presentation"] = "query_data"
                from metis.tool.catalogs_analysis.query_data_bridge import current_scope, remember
                remember(current_scope(), server, {**call.arguments, "question": intent.get("question", "")}, body)
        if hybrid is not None:
            hybrid.finish_remote(server, name, call.arguments, annotated, call.transmitted)
        return annotated
    record_local_event(public_name, stage="mcp_call", status="running",
                       label=f"正在调用 {name}，等待服务端处理")
    try:
        if name == "query_data":
            if hybrid is not None:
                hybrid.assert_scope(username)
                blocked = hybrid.claim_query_data(server, call.arguments)
                if blocked is not None:
                    return finish(blocked) if getattr(hybrid, "investigation", False) else blocked
            normalize_query_data_arguments(call.arguments)
            requested_business_date = call.arguments.get("business_date")
        elif name in SQL_ANALYSIS_TOOLS and server == "MetisCatalogs":
            # 旧工具缓存仍可能把目录列为必填；调用前补齐默认目录。
            if not call.arguments.get("catalog_code"):
                from metis.tool.catalogs_analysis.catalog_selection import DEFAULT_CATALOG_CODE
                call.arguments["catalog_code"] = DEFAULT_CATALOG_CODE
            if name == "catalog_search":
                # 模型偶尔沿用 query_catalog 的 query 参数，远端只接受 question。
                old_query = call.arguments.pop("query", None)
                if not call.arguments.get("question") and isinstance(old_query, str):
                    call.arguments["question"] = old_query
                # 小模型可能把数组序列化成字符串；仅在能确认是字符串数组时还原。
                for key in ("codes", "values"):
                    value = call.arguments.get(key)
                    if not isinstance(value, str):
                        continue
                    try:
                        parsed = json.loads(value)
                    except ValueError:
                        continue
                    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
                        call.arguments[key] = parsed
        if hybrid is not None and getattr(hybrid, "investigation", False):
            hybrid.assert_scope(username)
            blocked = hybrid.prepare_call(call)
            if blocked is not None:
                return finish(blocked)
        call.config = configuration if configuration is not None else mcp_client_manager.resolve_server(server)
        names = validate_processors(processor_names(call.config))
        if required_processor and required_processor not in names:
            raise ValueError(f"当前入口要求启用 {required_processor} MCP 处理器，已停止调用")
        if hybrid is not None:
            blocked = hybrid.before_remote(server, name, call.arguments)
            if blocked is not None:
                return finish(blocked) if getattr(hybrid, "investigation", False) else blocked
        result = None
        if name == "query_data":
            from metis.tool.catalogs_analysis.query_data_bridge import current_scope
            from metis.tool.catalogs_analysis.query_data_workflow import QueryDataWorkflow
            call.state["query_data_scope"] = current_scope()
            processor = QueryDataWorkflow()
            entered.append(processor)
            result = await processor.before(call)
            if result is not None:
                call.state["short_circuit"] = True
        if name == "download_data":
            from metis.tool.catalogs_analysis.query_data_bridge import _load, latest_result_id
            # 现场排查只看这一行：模型到底传了什么编号。
            logger.info("[MCP] download_data 入参: server={} result_id={}",
                        server, call.arguments.get("result_id") or "<空>")
            if not call.arguments.get("result_id"):
                # 模型漏传编号时回落到本会话最近一次查询结果：已经查到数据却拿不到文件，
                # 比多取一次数更糟；回落不到才交给调用方按可重试处理。
                try:
                    fallback = latest_result_id()
                except Exception:
                    fallback = None
                if fallback:
                    call.arguments["result_id"] = fallback
                    logger.warning("[MCP] download_data 未传 result_id，改用本会话最近一次查询结果 {}",
                                   fallback)
            _, known = _load(call.arguments.get("result_id"))
            if known["server"] != server:
                raise ValueError("结果不属于当前查询服务，不能下载")
        for key in names:
            if result is not None:
                break
            processor = _processor(key)
            entered.append(processor)
            result = await processor.before(call)
            if result is not None:
                call.state["short_circuit"] = True
                break
        if result is None:
            if name == "query_data" and call.arguments.get("business_date") != requested_business_date:
                raise ValueError("本地处理改变了调用方提供的 business_date，已停止发送查询")
            if server == "MetisCatalogs" and name in SQL_ANALYSIS_TOOLS:
                from metis.tool.catalogs_analysis.autonomous_state import before_call, task_context
                state = task_context() or {}
                question = state.get("question") or ""
                loaded_catalog = (state.get("rules_payload") or {}).get("catalog_code")
                code, message = None, None
                if name == "run_sql" and _sql_draft_only(question):
                    code, message = "SQL_EXECUTION_NOT_REQUESTED", "用户只要求逻辑 SQL 草案，本轮不执行查询。"
                elif name == "list_rules" and state.get("rules_payload"):
                    code, message = "SQL_RULES_ALREADY_LOADED", "本会话已加载规则目录，直接使用已有规则与规范。"
                elif loaded_catalog and call.arguments.get("catalog_code") != loaded_catalog:
                    code, message = "SQL_CATALOG_CHANGED", "本会话规则目录属于 " + loaded_catalog + "；切换目录需另开会话重新加载规则。"
                elif name == "inspect_rules" and not state.get("rules_payload"):
                    code, message = "SQL_RULES_NOT_LOADED", "请先调用 list_rules 获取可查询的规则序号。"
                elif not (call_id := before_call(server, name, call.arguments)):
                    code = "SQL_TOOL_REPEAT_LIMIT"
                    message = f"{name} 已连续调用五次，请使用已有证据回答或切换分析步骤。"
                else:
                    call.state["sql_call_id"] = call_id
                if message:
                    result = ToolResult(status="Warning", tool_name=public_name,
                                        msg="目录工具调用已跳过",
                                        struct_rst={"status": "skipped", "protocol_version": "1.0",
                                                    "diagnostic": {"code": code, "phase": "agent_guard",
                                                                   "message": message,
                                                                   "known_reason": True}})
            if result is None and input_schema:
                from jsonschema import Draft202012Validator, ValidationError
                try:
                    Draft202012Validator(input_schema).validate(call.arguments)
                except ValidationError as exc:
                    if name == "query_data":
                        code, message = query_data_argument_error(exc)
                        raise QueryDataArgumentError(code, message) from exc
                    raise
            if result is not None:
                record_local_event(public_name, stage="mcp_call", status="failed",
                                   label=f"{name} 未发送：本地检查未通过")
                return finish(result)
            if hybrid is not None:
                cached = hybrid.prepare_remote(server, name, call.arguments)
                if cached is not None:
                    # 前处理已占用确认槽；缓存与预算拒绝也必须释放忙碌标记。
                    for processor in reversed(entered):
                        cached = await processor.error(call, RuntimeError("本次没有发送查询"), cached)
                    return finish(cached) if getattr(hybrid, "investigation", False) else cached
            if name == "query_data":
                logger.info("[MCP] query_data 发送: server={} business_date={} scope={}",
                            server, requested_business_date, call.state["query_data_scope"])
            if name == "query_data":
                record_local_event(public_name, stage="connecting", status="running",
                    label="已完成：本地参数和确认检查；正在：连接问数服务；待处理：等待查询资源、加载目录、匹配规则、检索字段、生成并校验方案、执行取数、整理结果")
            call.transmitted = True
            raw = await transport(call) if transport else await mcp_client_manager.call_tool_once(
                    server, name, call.arguments, username=username, progress_callback=build_progress_callback(public_name))
            result = converter(raw)
            if name == "query_data":
                # 记录远端原始回读，先于后处理。
                _log_query_data_result(server, requested_business_date, result.struct_rst or {})
        for processor in reversed(entered):
            result = await processor.after(call, result)
        if (server == "MetisCatalogs" and name == "inspect_rules"
                and isinstance(result.struct_rst, dict)
                and result.struct_rst.get("status") == "ok"):
            from metis.tool.catalogs_analysis.autonomous_state import task_context
            loaded = (task_context() or {}).get("rules_payload") or {}
            if result.struct_rst.get("rule_digest") != loaded.get("rule_digest"):
                result.struct_rst = {"status": "error", "protocol_version": "1.0",
                    "diagnostic": {"code": "SQL_RULES_CHANGED", "phase": "rules",
                                   "message": "专项规则版本已变化，旧序号不能继续使用；本会话停止按旧规则生成 SQL。"}}
                result.status = "Warning"
        if call.state.get("sql_call_id"):
            from metis.tool.catalogs_analysis.autonomous_state import after_call
            after_call(call.state["sql_call_id"], server, name, result.struct_rst or {})
            if (server == "MetisCatalogs" and name == "list_rules"
                    and isinstance(result.struct_rst, dict)
                    and result.struct_rst.get("status") == "ok"):
                # 一次性规则已保存，后续以系统提示提供，工具历史只保留加载凭据。
                result.struct_rst = {key: value for key, value in result.struct_rst.items()
                                     if key not in {"core_business_rule_prompt", "sql_generation_requirements",
                                                    "capabilities", "specialized_rules"}}
                result.struct_rst["note"] = "规则目录与 SQL 规范已加载到当前会话系统提示，请按描述选择规则序号。"
        if name == "query_data":
            from pathlib import Path
            from metis.tool.catalogs_analysis.autonomous_state import known_result
            from metis.tool.catalogs_analysis.query_data_bridge import (
                download, download_failure, remember,
            )
            from metis.tool.catalogs_analysis.query_tool import resolve_analysis_output_dir
            remember(call.state["query_data_scope"], server, call.arguments, result.struct_rst)
            body = result.struct_rst or {}
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            result_id = data.get("result_id")
            if (body.get("status") in {"ok", "partial"} and body.get("next") == "download"
                    and body.get("artifact") and result_id):
                record_local_event(public_name, stage="auto_download", status="running",
                                   label="已取到完整结果，正在下载完整明细文件")
                try:
                    sql_result = known_result(result_id, allow_previous_turn=True)
                    item = await download(result_id, resolve_analysis_output_dir,
                                          metadata=body, server=server)
                    body.update({
                        "next": "answer",
                        "auto_downloaded": True,
                        "file": item["file"],
                        "output_dir": str(Path(item["file"]).parent),
                        "columns": item["columns"],
                        "row_count": item["row_count"],
                        "complete": item["complete"],
                        "warnings": item["warnings"],
                        "local_sha256": item["local_sha256"],
                        "artifact_truncated": False,
                        "grain": {"status": "unverified"},
                        "unit_verified": False,
                    })
                    if sql_result:
                        metadata = sql_result["metadata"]
                        body.update({
                            "business_date": metadata.get("business_date"),
                            "observation_dates": metadata.get("observation_dates"),
                            "data_version": metadata.get("catalog_version"),
                            "snapshot_consistent": None,
                        })
                    record_local_event(public_name, stage="auto_download", status="done",
                                       label="完整明细文件已下载")
                except Exception as exc:
                    _action, message = download_failure(exc)
                    logger.warning(f"[MCP] query_data 后自动下载失败: result_id={result_id}: {message}")
                    warnings = body.get("warnings")
                    if not isinstance(warnings, list):
                        warnings = []
                        body["warnings"] = warnings
                    warnings.append({"code": "AUTO_DOWNLOAD_FAILED",
                                     "message": f"完整明细文件下载失败：{message}"})
                    body["auto_download_error"] = _action
                    record_local_event(public_name, stage="auto_download", status="failed",
                                       label="完整明细文件下载失败，可查看已有预览")
        if name == "download_data" and result.struct_rst.get("status") == "ok":
            from pathlib import Path
            from metis.tool.catalogs_analysis.autonomous_state import known_result
            from metis.tool.catalogs_analysis.query_data_bridge import download
            from metis.tool.catalogs_analysis.query_tool import resolve_analysis_output_dir
            sql_result = known_result(call.arguments["result_id"], allow_previous_turn=True)
            item = await download(call.arguments["result_id"], resolve_analysis_output_dir,
                                  metadata=result.struct_rst, server=server)
            # 完整 CSV 已由后端校验并落盘；结果不再指向 analyze，避免模型
            # 去调用当前智能体并未绑定的 read/read_file 等文件读取工具。
            result.struct_rst = {"status": "ok" if item["complete"] else "partial",
                "next": "answer", "result_id": call.arguments["result_id"],
                "file": item["file"], "output_dir": str(Path(item["file"]).parent),
                "columns": item["columns"], "row_count": item["row_count"],
                "complete": item["complete"], "warnings": item["warnings"]}
            if sql_result:
                metadata = sql_result["metadata"]
                result.struct_rst.update({
                    "local_sha256": item["local_sha256"], "artifact_truncated": False,
                    "grain": {"status": "unverified"},
                    "business_date": metadata.get("business_date"),
                    "observation_dates": metadata.get("observation_dates"),
                    "data_version": metadata.get("catalog_version"),
                    "snapshot_consistent": None,
                    "unit_verified": False,
                })
        record_local_event(public_name, stage="mcp_call",
                           status="done" if result.status == "Success" else "failed",
                           label=f"{name} 已返回处理结果")
        logger.info(
            f"[MCP] {name} 完成 total_ms={(perf_counter() - _t0) * 1000:.1f} "
            f"transmitted={call.transmitted} status={(result.struct_rst or {}).get('status')}"
        )
        return finish(result)
    except BaseException as exc:
        if not isinstance(exc, (Exception, asyncio.CancelledError)):
            raise
        if hybrid is not None and isinstance(exc, PermissionError):
            call.transmitted = False
        record_local_event(public_name, stage="mcp_call", status="failed",
                           label=f"{name} 调用中断，正在整理错误信息")
        try:
            from metis.mcp.client_manager import describe_exception
            detail = describe_exception(exc)
        except Exception:  # pragma: no cover - 仅用于兜底日志
            detail = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, asyncio.CancelledError):
            logger.info(f"[MCP] 调用被取消: {server}.{name}")
        elif isinstance(exc, QueryDataArgumentError):
            logger.warning(f"[MCP] query_data 参数不合法: {exc}")
        else:
            # 之前这里吞掉了底层异常，导致线上只能看到"会话或配置不可用"，
            # 无法判断是鉴权、连接、超时还是参数问题。
            logger.error(
                f"[MCP] 工具调用失败: {server}.{name}（transmitted={call.transmitted}）: {detail}\n"
                f"{traceback.format_exc()}"
            )
        if name == "query_data" and call.transmitted:
            record_local_event(public_name, stage="connecting", status="failed",
                label="问数调用中断；已完成阶段请以此前进度为准，查询结果未能确认")
        result = ToolResult(status="Warning", tool_name=public_name, msg="MCP 调用未完成",
                            struct_rst={"status": "error", "next": "stop", "code": "MCP_PROCESSING_FAILED",
                                        "message": str(exc) or "MCP 调用被取消，执行状态未知，不能自动重发"})
        if name in SQL_ANALYSIS_TOOLS:
            result.struct_rst = {"status": "unknown" if call.transmitted else "error",
                "diagnostic": {"code": "EXECUTION_STATUS_UNKNOWN" if name == "run_sql" and call.transmitted
                               else "MCP_TOOL_UNAVAILABLE", "phase": "transport",
                               "message": "调用已发送，执行结果无法确认；本次不能据此回答，也不要自动重发。"
                               if name == "run_sql" and call.transmitted
                               else "工具调用未完成，请核实服务与参数后继续。"}}
            from jsonschema.exceptions import ValidationError
            if isinstance(exc, ValidationError):
                result.struct_rst = {"status": "error", "protocol_version": "1.0",
                    "diagnostic": {"code": "TOOL_ARGUMENT_INVALID", "phase": "arguments",
                                   "message": exc.message, "known_reason": True, "retryable": False}}
            elif (hybrid is not None and getattr(hybrid, "investigation", False)
                    and isinstance(exc, ValueError) and not call.transmitted):
                result.struct_rst = {"status": "error", "protocol_version": "1.0",
                    "diagnostic": {"code": "TOOL_ARGUMENT_INVALID", "phase": "arguments",
                                   "message": str(exc), "known_reason": True}}
        if isinstance(exc, QueryDataArgumentError):
            # 参数问题可修正，不能当成执行失败直接终止整轮。
            result = ToolResult(status="Warning", tool_name=public_name, msg="查询参数需要修正",
                                struct_rst={"status": "failed", "next": "retry",
                                            "error": {"code": exc.code, "message": str(exc)}})
        elif name == "query_data":
            # 调用中断后不能确定执行状态，不向模型暴露底层异常，也不自动重发。
            if hybrid is not None and isinstance(exc, PermissionError):
                message = "当前用户的 MCP 身份凭证不可用或与会话不一致，未发送查询。请检查登录和用户授权。"
            elif call.transmitted:
                message = "查询调用中断，无法确认是否完成。请停止当前请求并说明未取得可靠结果，不要自动重发。"
            elif isinstance(exc, ValueError) and "当前登录用户与会话" in str(exc):
                message = "当前会话上下文缺失，查询尚未发送。请刷新页面或重新进入会话后重试。"
            elif isinstance(exc, RuntimeError) and "配置不存在" in str(exc):
                message = "MCP 服务配置不可用，查询尚未发送。请联系管理员检查服务配置。"
            else:
                message = "查询在发送前失败，尚未发送。请稍后重试；若持续失败，请联系管理员查看日志。"
            result.struct_rst = {"status": "failed", "next": "stop",
                "error": {"code": "MCP_QUERY_DATA_FAILED", "message": message}}
        if name == "download_data":
            from metis.tool.catalogs_analysis.query_data_bridge import download_failure
            if not call.arguments.get("result_id"):
                # 回落也没拿到编号：说明本会话确实没有可用结果，与"模型漏填"是两件事。
                logger.warning("[MCP] download_data 未发送：缺少 result_id，且本会话没有可用的 query_data 结果")
            action, message = download_failure(exc)
            result.struct_rst = {"status": "failed", "next": action,
                "error": {"code": "DOWNLOAD_FAILED", "message": message}}
        for processor in reversed(entered):
            try:
                result = await processor.error(call, exc, result)
            except Exception:
                # 清理失败仍保留终止决定，不得将其转换为成功或触发第二次传输。
                pass
        if hybrid is not None and getattr(hybrid, "investigation", False) and isinstance(exc, PermissionError):
            result.struct_rst = {"status": "error", "diagnostic": {"code": "ACCESS_DENIED",
                "message": "当前登录身份与会话不一致或没有工具访问权限。"}}
        if call.state.get("sql_call_id"):
            from metis.tool.catalogs_analysis.autonomous_state import after_call
            after_call(call.state["sql_call_id"], server, name, result.struct_rst or {})
        if result.status == "Success" or (result.struct_rst or {}).get("status") == "normal":
            result = ToolResult(status="Warning", tool_name=public_name, msg="MCP 处理失败，已停止",
                                struct_rst={"status": "error", "next": "stop", "code": "MCP_PROCESSING_FAILED",
                                            "message": "处理器异常清理不能将失败转换为成功"})
        if isinstance(exc, asyncio.CancelledError):
            if hybrid is not None:
                finish(result)
            raise
        logger.info(
            f"[MCP] {name} 失败 total_ms={(perf_counter() - _t0) * 1000:.1f} "
            f"transmitted={call.transmitted}"
        )
        return finish(result)
