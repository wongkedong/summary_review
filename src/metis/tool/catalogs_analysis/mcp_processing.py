"""Catalogs 的服务级前后处理策略；远端工具定义和传输由通用 MCP 层负责。"""
from copy import deepcopy
import asyncio

from metis.mcp.processing import McpProcessor, canonical_name
from metis.tool.base import ToolResult
from . import mcp_exploration as m


def _reference(scope, stage, value):
    if isinstance(value, dict) and set(value) == {"$metis_ref"}:
        ref = value["$metis_ref"]
        return ref, m._load(ref, scope, stage)
    if stage == "grounding" and isinstance(value, dict) and value.get("grounding_ref"):
        ref = value["grounding_ref"]
        state = m._load(ref, scope, stage)
        original = state["payload"]
        if all(k in value and value[k] == v for k, v in original.items()):
            return ref, state
        raise ValueError("审核返回对象已被修改，不能编译")
    # 原生调用可以提交完整对象，但必须逐字对应当前会话中已核验的服务端对象。
    with m._LOCK:
        candidates = list(m._STATES)
    for ref in reversed(candidates):
        try:
            state = m._load(ref, scope, stage)
        except ValueError:
            continue
        expected = state["payload"] if stage == "grounding" else state["payload"]["queryspec"]
        if value == expected:
            return ref, state
    raise ValueError("没有匹配的已核验对象，请使用当前会话返回的 $metis_ref，不得重建或改写绑定")


class CatalogsProcessor(McpProcessor):
    async def before(self, call):
        from .two_stage import TOOLS, TwoStageWorkflow
        if call.raw_name in TOOLS:
            return await TwoStageWorkflow().before(call)
        if call.raw_name not in m.MCP_EXPLORATION_TOOLS:
            return None
        scope = (*m._scope()[:3], call.server)
        call.state["scope"] = scope
        args = call.arguments
        if call.raw_name in m.MCP_EXPLORATION_TOOLS[:2]:
            await m._ensure_available(scope)
            key = "query" if call.raw_name == "catalogs_search_catalogs" else "question"
            intent = m.request_intent(scope) if key == "question" else None
            question = intent["effective_question"] if intent else args.get(key)
            if not isinstance(question, str) or not question.strip():
                raise ValueError(f"{key} 不能为空")
            call.state.update(question=question, intent=intent)
            catalog = await m._choose(scope, question, intent["catalog_code"] if intent else args.get("catalog_code"))
            call.state["catalog"] = catalog
            call.arguments = {key: question, "catalog_code": catalog}
            if key == "query":
                limit = args.get("limit", 5)
                if type(limit) is not int or not 1 <= limit <= 20:
                    raise ValueError("limit 必须在 1 到 20 之间")
                call.arguments["limit"] = limit
            elif args.get("business_date"):
                call.arguments["business_date"] = args["business_date"]
            return None
        stage = "grounding" if call.raw_name == "catalogs_gen_queryspec" else "queryspec"
        key = "grounding" if stage == "grounding" else "queryspec"
        value = args.get(key)
        if value is None and call.public_name == call.raw_name:
            value = {"$metis_ref": args.get("grounding_ref" if stage == "grounding" else "queryspec_ref", "")}
        ref, state = _reference(scope, stage, value)
        m._require_confirmed_ref(state, scope)
        call.state.update(ref=ref, approved=state)
        if stage == "grounding":
            m.require_receipt(state.get("semantic_guard"), "grounding", state["payload"])
            call.arguments = {"grounding": deepcopy(state["payload"])}
            return None
        m.require_receipt(state.get("semantic_guard"), "compile", state["payload"]["queryspec"])
        context = state["context"]
        if args.get("catalog_code") not in {None, context["catalog_code"]}:
            raise ValueError("执行目录必须与已审核契约一致")
        limit, page = args.get("max_rows", 5000), args.get("page", 1)
        if type(limit) is not int or not 1 <= limit <= 5000:
            raise ValueError("max_rows 必须在 1 到 5000 之间")
        if type(page) is not int or page < 1:
            raise ValueError("页码必须是正整数")
        call.state.update(limit=limit, page=page)
        with m._LOCK:
            current = m._STATES.get(ref, state)
            execution = deepcopy(current.get("execution"))
            if execution is None:
                if page != 1:
                    raise ValueError("首次执行请从第 1 页开始")
                current["execution"] = {"body": {"status": "error", "message": "该契约正在执行，请勿重复调用"}, "max_rows": limit}
                call.state["reserved"] = True
        if execution is not None:
            if limit != execution["max_rows"]:
                raise ValueError("不能通过修改上限重复执行已有契约")
            call.state["cached"] = True
            return self._execution_result(call, execution)
        catalogs = await m._remote(scope, "list_catalogs", {"status": "active"})
        rows = catalogs.get("items") if isinstance(catalogs, dict) else catalogs
        if not isinstance(rows, list) or not any(r.get("code") == context["catalog_code"] and r.get("catalog_version") == context["catalog_version"] for r in rows):
            execution = {"body": {"status": "error", "code": "CATALOG_VERSION_CHANGED",
                                   "message": "目录版本已变化，本次未执行查询，请重新审核原问题"}, "max_rows": limit}
            with m._LOCK:
                if ref in m._STATES:
                    m._STATES[ref]["execution"] = deepcopy(execution)
            call.state["cached"] = True
            return self._execution_result(call, execution)
        call.arguments = {"queryspec": deepcopy(state["payload"]["queryspec"]), "catalog_code": context["catalog_code"], "max_rows": limit}
        return None

    async def after(self, call, result):
        from .two_stage import TOOLS, TwoStageWorkflow
        if call.raw_name in TOOLS:
            return await TwoStageWorkflow().after(call, result)
        if call.raw_name not in m.MCP_EXPLORATION_TOOLS or call.state.get("cached"):
            return result
        if result.status == "Fail":
            raise ValueError(result.error_msg or result.msg)
        body = deepcopy(result.struct_rst)
        if not isinstance(body, dict):
            raise ValueError("MCP 返回值不是对象")
        scope, name = call.state["scope"], call.raw_name
        if name == "catalogs_run_queryspec":
            execution = {"body": body, "max_rows": call.state["limit"]}
            with m._LOCK:
                if call.state["ref"] in m._STATES:
                    m._STATES[call.state["ref"]]["execution"] = deepcopy(execution)
            return self._execution_result(call, execution)
        if name == "catalogs_search_catalogs":
            return m._result(name, body)
        if name == "catalogs_llm_grounding":
            question, intent = call.state["question"], call.state["intent"]
            if body.get("question") not in {None, question}:
                return m._result(name, m._stop(body, "METISAI_BINDING_INVALID", "审核没有保留本次提交的问题，已停止"))
            if intent and body.get("status") in {"normal", "to_confirm"} and (
                body.get("catalog_code") != intent["catalog_code"] or body.get("catalog_version") != intent["catalog_version"]):
                return m._result(name, m._stop(body, "CATALOG_VERSION_CHANGED", "确认期间目录版本发生变化，请重新审核原问题"))
            if intent and body.get("status") == "to_split":
                return m._result(name, m._stop(body, "METISAI_CONFIRMATION_MERGE_FAILED", "确认后的单个问题仍被要求拆分，本次审核失败并停止"))
            if body.get("status") != "normal":
                body["next"] = {"to_confirm": "confirm", "to_split": "split"}.get(body.get("status"), "stop")
                if body.get("status") == "to_confirm":
                    body = await m.register_pending(scope, body, question, m._remote)
                return m._result(name, body)
            if (body.get("question") != question or body.get("catalog_code") != call.state["catalog"]
                    or not isinstance(body.get("grounding_patch"), dict) or not body.get("catalog_version") or not body.get("business_date")):
                raise ValueError("审核返回缺少原问题、目录或绑定上下文")
            try:
                evidence = await asyncio.wait_for(m.collect_grounding_evidence(scope, body, m._remote), timeout=60)
            except TimeoutError:
                evidence = {"available": False, "failure_kind": "timeout", "reason": "审核实体定义读取超时，请稍后重试原问题"}
            if intent and m.confirmed_binding_errors(intent, body):
                return m._result(name, m._stop(body, "METISAI_CONFIRMED_BINDING_MISMATCH", "审核未兑现用户已确认的字段或取值，审核失败并已停止"))
            review = await m.check_grounding(body, catalog_evidence=evidence, **({"clarification_intent": intent} if intent else {}))
            if review["decision"] != "pass":
                blocked = m.blocked_response(body, review)
                if blocked.get("status") == "to_confirm":
                    blocked = await m.register_pending(scope, blocked, question, m._remote)
                return m._result(name, blocked)
            ref = m._save(scope, "grounding", body, semantic_guard=review,
                          clarification={"id": intent["id"], "revision": intent["revision"]} if intent else None)
            return m._result(name, {**body, "grounding_ref": ref, "next": "compile", "semantic_guard": review})
        state, ref = call.state["approved"], call.state["ref"]
        grounding = state["payload"]
        if body.get("status") != "normal":
            return m._result(name, {**body, "next": "stop"})
        if not isinstance(body.get("queryspec"), dict) or not body["queryspec"]:
            raise ValueError("编译未返回有效 QuerySpec，禁止执行")
        try:
            evidence = await asyncio.wait_for(m.collect_catalog_evidence(scope, grounding, body["queryspec"], m._remote), timeout=60)
        except TimeoutError:
            evidence = {"available": False, "failure_kind": "timeout", "reason": "目录定义核对超时，请稍后重试原问题"}
        review = await m.check_queryspec(grounding, body["queryspec"], catalog_evidence=evidence)
        if review["decision"] != "pass":
            with m._LOCK:
                m._STATES.pop(ref, None)
            blocked = m.blocked_response(body, review)
            if blocked.get("status") == "to_confirm":
                blocked = await m.register_pending(scope, {**blocked, **{k: grounding[k] for k in ("question", "catalog_code", "catalog_version", "grounding_patch")}}, grounding["question"], m._remote)
            return m._result(name, blocked)
        original = body["queryspec"]
        effective, adaptations = m.normalize_identity_scope(original, evidence, grounding["catalog_version"])
        if adaptations:
            if m.contract_differences(grounding, effective, evidence):
                raise ValueError("业务标识等价转换未通过契约核对，禁止执行")
            review = {**review, "provider_fingerprint": m.fingerprint(original), "fingerprint": m.fingerprint(effective), "protocol_adaptations": adaptations}
            body = {**body, "provider_queryspec": deepcopy(original), "queryspec": effective, "protocol_adaptations": adaptations}
        ref = m._save(scope, "queryspec", body, semantic_guard=review, clarification=state.get("clarification"),
                      context={**{k: grounding[k] for k in ("catalog_code", "catalog_version", "question")},
                               "business_date": (body["queryspec"].get("date") or {}).get("asof"),
                               "query_date": deepcopy(body["queryspec"].get("date") or {}),
                               "reference_business_date": grounding["business_date"],
                               "auxiliary_columns": review.get("output_evidence", {}).get("auxiliary_computations", []) + review.get("output_evidence", {}).get("auxiliary_fields", [])})
        return m._result(name, {**body, "queryspec_ref": ref, "next": "execute", "semantic_guard": review})

    def _execution_result(self, call, execution):
        from metis.mcp.results import cache_table, table_page
        body, state = execution["body"], call.state["approved"]
        if body.get("status") != "normal":
            error = body.get("error") or {}
            if isinstance(error, dict) and error.get("code"):
                classification = m.classify_errors([error])
                body = {**body, "failure_category": classification["category"], "execution_classification": classification}
                if error["code"] == "SQL_EXECUTION_FAILED" and classification["category"] == "execution_unknown":
                    body["message"] = "SQL 执行失败，当前响应未提供可验证的具体原因；已停止查询，不能据此判断为临时连接故障"
            return m._result(call.raw_name, {**body, "next": "stop"})
        artifact = execution.get("artifact")
        if artifact is None:
            artifact = m._execution_file(body, state["context"])
            columns = [c for c in artifact["columns"] if c.get("role") != "auxiliary"]
            artifact["display_columns"] = columns
            artifact["result_ref"] = cache_table(call.state["scope"], artifact, body["data"], {c["code"] for c in columns})
            with m._LOCK:
                if call.state["ref"] in m._STATES:
                    m._STATES[call.state["ref"]]["execution"]["artifact"] = deepcopy(artifact)
        item = table_page(call.state["scope"][:3], artifact["result_ref"], call.state["page"])
        return m._result(call.raw_name, {"status": "normal", "next": "answer", "queryspec_ref": call.state["ref"],
                        "message": "完整数据已保存；当前仅展示一页，分页不会重复查询。null 不等同于零。", "data": [item]},
                         responses=[{"type": "table", "file_path": artifact["file"], "rows": artifact["row_count"],
                                     "cols": [c["name"] for c in item["display_columns"]]}])

    async def error(self, call, exc, result):
        from .two_stage import TOOLS, TwoStageWorkflow
        if call.raw_name in TOOLS:
            return await TwoStageWorkflow().error(call, exc, result)
        scope = call.state.get("scope")
        if call.state.get("reserved"):
            with m._LOCK:
                if call.state["ref"] in m._STATES:
                    m._STATES[call.state["ref"]]["execution"] = {"body": {"status": "error", "message": str(exc) or "查询已取消，执行状态未知，禁止自动重发"}, "max_rows": call.state["limit"]}
        if isinstance(exc, m.ExplorationUnavailable):
            return m._result(call.raw_name, {"status": "error", "message": str(exc), "code": "MCP_EXPLORATION_UNAVAILABLE", "next": "legacy_once"})
        if isinstance(exc, m.CatalogSelectionError):
            body = {"status": "to_confirm" if exc.catalogs else "error", "message": str(exc), "code": exc.code,
                    "catalogs": exc.catalogs, "next": "confirm" if exc.catalogs else "stop"}
            if exc.catalogs and call.raw_name == "catalogs_llm_grounding":
                active = await m._remote(scope, "list_catalogs", {"status": "active"})
                rows = active.get("items") if isinstance(active, dict) else active
                codes = {c["code"] for c in exc.catalogs}
                body["catalogs"] = [r for r in rows if isinstance(r, dict) and r.get("code") in codes and r.get("status", "active") == "active"]
                body = await m.register_pending(scope, body, call.state["question"], m._remote)
            return m._result(call.raw_name, body)
        if call.raw_name in m.MCP_EXPLORATION_TOOLS:
            return m._result(call.raw_name, {"status": "error", "message": str(exc) or "执行状态未知，禁止自动重发", "next": "stop"})
        return result

    async def workflow_reply(self, history, messages, llm):
        from .two_stage import workflow_reply
        reply = workflow_reply(history)
        if reply is not None:
            return reply
        from .clarification_state import terminal_confirmation_failure
        from .clarification import pending_clarification, clarification_response
        terminal = terminal_confirmation_failure(history)
        if terminal:
            return terminal
        pending = pending_clarification(history)
        if pending:
            return await clarification_response(llm, messages, pending)
        for row in reversed(history):
            if row.get("tool_name") not in m.MCP_EXPLORATION_TOOLS:
                continue
            body = getattr(row.get("result"), "struct_rst", row.get("result"))
            if not isinstance(body, dict) or body.get("status") != "error" or body.get("next") != "stop":
                continue
            stage = {"search": "目录检索", "grounding": "问题审核", "compile": "查询编译", "execute": "查询执行"}.get(body.get("stage"), "问数处理")
            # 错误响应可能只有业务回读，不能交给模型推断为口径未确认并再次邀请选择。
            code = "错误码：" + str(body["code"]) + "。" if body.get("code") else "服务未提供明确错误码。"
            progress = "本次尚未编译或执行数据查询。" if body.get("stage") in {"search", "grounding"} else "本次没有可交付的完整查询结果。"
            return f"本次{stage}失败，已停止后续调用。{progress}\n\n{code}\n\n返回说明：{body.get('message') or '未提供错误详情'}"
        return None

    def workflow_runtime(self, funcs, agent_name, history):
        new_grounding = [f for f in funcs if canonical_name(f.get("function", {}).get("name", "")) == "catalogs_grounding"]
        if new_grounding:
            from .two_stage import requires_grounding
            prompt = ("当前使用两段式问数，先catalogs_grounding再catalogs_run，不单独生成或执行QuerySpec。"
                      "原问题始终不变，用户确认由后端原样传递，不改写问题、不自行选择答案。"
                      "调用catalogs_grounding时不传confirmation；analysis_id、revision、submission_id和answers均由后端从用户提交注入，模型不得生成。"
                      "complete直接执行最新grounding_patches或grounding_ref；to_confirm由界面展示原题型。"
                      "三次仍未完成时必须停止，不换旧工具继续询问。技术错误按next_action说明，不能变成业务确认。"
                      "执行结果data只是十行预览，完整文件与翻页引用在results；部分成功也要说明失败成员。")
            return prompt, new_grounding if requires_grounding(agent_name) and not history else None
        from .clarification_state import requires_grounding
        grounding = [f for f in funcs if canonical_name(f.get("function", {}).get("name", "")) == "catalogs_llm_grounding"]
        if not grounding:
            return "", None
        prompt = ("问数澄清必须先调用当前工具列表中的问题审核工具，即使用户说先让我选也一样。"
                  "需要确认时由工具返回确认单，禁止自行输出手动回复列表。用户已提交确认时使用当前有效问题。"
                  "编译 grounding 与执行 queryspec 可传 {\"$metis_ref\":\"对应引用\"}，禁止编辑已审核对象；"
                  "翻页调用 mcp_result_page(result_ref,page)，不重新查询；空值 null 不能表述为零。")
        return prompt, grounding if requires_grounding(agent_name) and not history else None
