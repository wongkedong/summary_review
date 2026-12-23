"""单步问数绑定服务端确认问题，用户回答原文进入续跑。"""
from copy import deepcopy
from datetime import datetime, timezone
import ast
import json
import re
import time
from uuid import uuid4

from metis.tool.base import ToolResult
from . import two_stage as shared


def presentation_only_python(arguments, question):
    """识别空程序和仅打印常量金额换算的程序，不拦截用户明确要求的换算。"""
    if not isinstance(arguments, dict) or str(arguments.get("file") or "").strip():
        return False
    code = arguments.get("codes")
    if code is None or isinstance(code, str) and not code.strip():
        return True
    if not isinstance(code, str) or re.search(
            r"换算|折合|转换|转成|转为|除以|/|(?:万|亿)元|(?:单位|以|按|用|多少|几).{0,8}(?:万|亿)", question):
        return False
    try:
        program = ast.parse(code)
        if len(program.body) != 1 or not isinstance(program.body[0], ast.Expr):
            return False
        call = program.body[0].value
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "print"
                or len(call.args) != 1 or call.keywords):
            return False
        value = call.args[0]
        if not isinstance(value, ast.BinOp) or not isinstance(value.op, ast.Div):
            return False
        numerator, divisor = ast.literal_eval(value.left), ast.literal_eval(value.right)
        return type(numerator) in {int, float} and divisor in {10000, 100000000}
    except (SyntaxError, ValueError, TypeError):
        return False


def presentation_tool(history, *, finalizing=False):
    """为习惯只返回工具调用的模型提供声明式答复出口，不执行代码或查询。"""
    from .query_data_presentation import query_entries
    entries = query_entries(history)
    if (not entries or not any(body.get("status") in {"ok", "partial"} for body in entries)
            or not finalizing and (entries[-1].get("status") not in {"ok", "partial"}
                                   or entries[-1].get("next") != "answer")):
        return None
    return {"type": "function", "function": {
        "name": "query_data_present", "description": "提交最终答复。正文填body，程序展示真实数据。"
            "存在待译英文字段或需要标记已恢复失败时填写blocks；正文只呈现有用结果和业务判断。本工具不查询或计算。",
        "parameters": {"type": "object", "properties": {
            "body": {"type": "string", "description": "自然语言正文。需要展示数据时，原样复制本轮工具的data_block_token，独占一行。"
                "严禁输出任何表格及Markdown表头、分隔行、数据行，包括计算分析表和代码块或引用中的表格；"
                "分析使用自然语言。禁止自行输出实际观察日期提示、筛选条件、筛选规则、记录数或重复的数值答案。"},
            "blocks": {"type": "array", "description": "按需提交字段中文译名或已恢复失败的替代关系，不填写数据行。",
                "items": {"type": "object", "properties": {
                    "block_id": {"type": "string", "description": "本轮工具返回的真实数据块编号，不自行编造"},
                    "column_labels": {"type": "object", "additionalProperties": {"type": "string"},
                        "description": "必须覆盖全部待译英文字段，键为原字段编码，值为结合对应查询问题翻译的中文业务名称；不得只在正文解释，不新增单位或统计口径"},
                    "replaces": {"type": "array", "items": {"type": "string"},
                        "description": "可省略。仅列出已被本完整成功结果解决的先前失败块编号；必须是相同对象、日期、指标和范围的同一需求，不得隐藏其他子问题的失败、未完成范围或待确认事项"},
                    "column_order": {"type": "object", "additionalProperties": {"type": "integer", "minimum": 1},
                        "description": "可省略，程序自动排列；确需指定时填写原字段编码到序号的建议"}},
                    "required": ["block_id"], "additionalProperties": False}}},
            "required": ["body"], "additionalProperties": False}}}


def _result(call, body):
    return ToolResult(status="Success" if body.get("status") in {"ok", "partial"} else "Warning",
                      tool_name=call.public_name, msg=body.get("message") or "问数处理完成", struct_rst=body)


def _visible(state):
    body = deepcopy(state.get("response") or {})
    if not body.get("to_confirm") or body.get("next") != "confirm":
        return body
    if state.get("exhausted"):
        body.update(next="stop", message="连续三次仍有必要信息未确定，已停止；已返回的数据仍可使用。")
        body.pop("to_confirm", None)
        return body
    issue = body["to_confirm"]
    body["grounding_form"] = {"type": "catalogs_grounding", "protocol_version": 1, "tool": "query_data",
        "id": state["id"], "server": state["scope"][3], "original_question": state["question"],
        "analysis_id": state["id"], "revision": state["revision"],
        "attempts": state["attempts"], "max_attempts": shared.MAX_ATTEMPTS,
        "questions": [{"id": issue["code"], "question": issue["question"], "input": {"type": "text"}}]}
    return body


def _date_mismatch(call, body):
    """服务端回读日期与显式 business_date 不一致时给出说明。

    只依赖服务端一直返回的 readback.dates；若将来提供
    business_date / business_date_source，则优先用后者判断，更精确。
    """
    sent = str(call.arguments.get("business_date") or "").strip()
    if not sent:
        return None
    readback = body.get("readback") if isinstance(body.get("readback"), dict) else {}
    if readback.get("business_date_source") == "default":
        return f"已传业务日期 {sent}，但服务端按默认交易日取数"
    actual = str(readback.get("business_date") or "").strip()
    if actual:
        return None if actual == sent else f"已传业务日期 {sent}，服务端实际使用 {actual}"
    dates = {str(value) for value in (readback.get("dates") or []) if isinstance(value, str)}
    if dates and sent not in dates:
        return f"已传业务日期 {sent}，服务端回读的观察日期是 {'、'.join(sorted(dates))}"
    return None


class QueryDataWorkflow:
    async def before(self, call):
        if set(call.arguments) - {"catalog_code", "question", "business_date", "confirmation"}:
            raise shared.ConfirmationError("query_data只接受目录、原问题、业务日期和用户确认")
        scope = (*call.state["query_data_scope"], call.server)
        call.state["query_confirmation_scope"] = scope
        context = shared._REQUEST.get() or {}
        if context.get("prefix") != list(scope[:3]):
            context = {}
        if context.get("id") and (context.get("tool") != "query_data" or context.get("server") != call.server):
            raise shared.ConfirmationError("不能将其他工具或服务的确认提交到当前查询")
        confirmation = context.get("confirmation")
        if call.arguments.get("confirmation") is not None and call.arguments["confirmation"] != confirmation:
            raise shared.ConfirmationError("确认答案必须来自用户本次提交，模型不能自行选择")
        question = context["question"] if context.get("id") else call.arguments.get("question")
        if not isinstance(question, str) or not question.strip():
            # 二次兜底：ReAct 层通常已回填；若其他入口绕过，则从本轮任务状态补用户原话。
            # 确认续跑的原话只能来自确认单，不能从任务状态猜测，因此这里只处理首次查询。
            if not context.get("id"):
                try:
                    from metis.tool.catalogs_analysis.autonomous_state import task_context
                    fallback_question = str((task_context() or {}).get("question") or "")
                except Exception:
                    fallback_question = ""
                if fallback_question.strip():
                    question = fallback_question[:2000]
                    call.arguments["question"] = question
        if not isinstance(question, str) or not question.strip():
            # 模型漏传必填参数属于可修正的入参问题，按 retry 让模型补齐；
            # 不能归为确认失效，否则一次空参数就会终止整轮。
            from metis.mcp.processing import QueryDataArgumentError

            raise QueryDataArgumentError(
                "MCP_QUERY_DATA_MISSING_ARGUMENT",
                "缺少必填参数 question。请补齐后按原问题重试，不要改变业务条件。",
            )
        with shared._locked(scope) as slot:
            state = slot["value"]
            if (not context.get("id") and context.get("request_id") and state
                    and state.get("tool") == "query_data"
                    and state.get("request_id") == context["request_id"]
                    and (state.get("response") or {}).get("next") == "confirm"):
                # 同轮改写问题或批量追加查询不能绕过确认，复用原表单等待用户提交。
                call.state["query_confirmation_cached"] = True
                return _result(call, _visible(state))
            if context.get("id"):
                if not state or state["id"] != context["id"] or state.get("tool") != "query_data":
                    raise shared.ConfirmationError("确认单已失效，请重新提交原问题")
                if call.arguments.get("catalog_code") not in {None, state["catalog"]}:
                    raise shared.ConfirmationError("确认期间不能更换目录")
                if call.arguments.get("business_date") not in {None, state.get("business_date")}:
                    raise shared.ConfirmationError("确认期间不能修改业务日期")
            elif (not state or state.get("tool") != "query_data" or state["question"] != question
                  or state.get("request_id") != context.get("request_id") or state.get("response") is not None):
                state = {"scope": list(scope), "id": uuid4().hex, "tool": "query_data", "created": time.time(),
                    "question": question, "catalog": call.arguments.get("catalog_code"),
                    "business_date": call.arguments.get("business_date"), "request_id": context.get("request_id"),
                    "attempts": 0, "items": {}, "submissions": {}, "actions": [], "response": None}
                slot["value"] = state
            if state.get("busy"):
                raise shared.ConfirmationError("查询正在处理，请勿重复提交")
            submission_id = context.get("submission_id") if confirmation else None
            previous = state["submissions"].get(submission_id) if submission_id else None
            if previous is not None and previous != confirmation:
                raise shared.ConfirmationError("相同submission_id不能携带不同答案")
            if state.get("exhausted") or previous is not None:
                call.state["query_confirmation_cached"] = True
                return _result(call, _visible(state))
            state["busy"] = True
            call.state["query_started_at"] = datetime.now(timezone.utc)
            call.state.update(query_confirmation_id=state["id"], query_confirmation=confirmation,
                              query_submission_id=submission_id)
            call.arguments = {"catalog_code": state["catalog"], "question": state["question"]}
            if state.get("business_date"):
                call.arguments["business_date"] = state["business_date"]
            if confirmation:
                call.arguments["confirmation"] = confirmation

    async def after(self, call, result):
        if call.state.get("query_confirmation_cached"):
            return result
        body = deepcopy(result.struct_rst)
        if not isinstance(body, dict):
            raise ValueError("query_data未返回结构化结果")
        from .query_data_errors import explain_failures
        body = await explain_failures(call, body)
        from .query_data_policy import coverage_notice
        body["_metisai_question"] = call.arguments["question"]
        notice = coverage_notice(call.arguments["question"], body)
        if notice:
            body["coverage_notice"] = notice
        if body.get("next") == "confirm":
            # 当前问数协议只接受一个服务端文本问题，确认原文由后端绑定并回传。
            issue = body.get("to_confirm")
            if (body.get("status") != "to_confirm" or not isinstance(issue, dict)
                    or issue.get("reply_field") != "confirmation"
                    or not isinstance(issue.get("code"), str) or not issue["code"]
                    or not isinstance(issue.get("question"), str) or not issue["question"].strip()):
                raise ValueError("query_data 确认问题不符合当前服务端契约")
        from .hybrid_runtime import CURRENT
        # V2.5 保留实际日期供核对，不用单个基准日期拦截区间查询；其他智能体沿用原校验。
        mismatch = None if CURRENT.get() is not None else _date_mismatch(call, body)
        with shared._locked(call.state["query_confirmation_scope"]) as slot:
            state = slot["value"]
            if not state or state["id"] != call.state.get("query_confirmation_id"):
                raise shared.ConfirmationError("查询期间确认状态已被替换")
            if mismatch:
                retried = state.get("date_retry", 0)
                state["date_retry"] = retried + 1
                if retried < 1:
                    # 本次结果日期不符：不缓存、不当作可交付结果，按原日期重试一次
                    state.update(busy=False, response=None)
                    return _result(call, {"status": "failed", "next": "retry", "error": {
                        "code": "METISAI_DATE_NOT_APPLIED",
                        "message": f"{mismatch}；请保持原问题与业务日期不变，按原日期重试一次。",
                    }})
                body["coverage_notice"] = ((body.get("coverage_notice") + "；") if body.get("coverage_notice")
                                           else "") + mismatch + "，请勿把该结果当作指定日期快照的数据"
            state.update(busy=False, response=body)
            if body.get("next") == "confirm":
                issue = body["to_confirm"]
                state["revision"] = state.get("revision", 0) + 1
                state["items"] = {issue["code"]: {"id": issue["code"], "question": issue["question"],
                                                     "input": {"type": "text"}}}
                state["attempts"] += 1
                state["exhausted"] = state["attempts"] >= shared.MAX_ATTEMPTS
            submission_id = call.state.get("query_submission_id")
            if submission_id:
                state["submissions"][submission_id] = call.state["query_confirmation"]
            return _result(call, _visible(state))

    async def error(self, call, exc, result):
        scope = call.state.get("query_confirmation_scope")
        if scope and call.state.get("query_confirmation_id"):
            with shared._locked(scope) as slot:
                if slot["value"] and slot["value"]["id"] == call.state["query_confirmation_id"]:
                    slot["value"]["busy"] = False
        if isinstance(exc, shared.ConfirmationError):
            result.struct_rst = {"status": "failed", "next": "stop", "error": {
                "code": "INVALID_USER_CONFIRMATION", "message": str(exc)}}
        return result


def runtime(funcs, agent_name, history, canonical_name):
    tools = [f for f in funcs if canonical_name(f.get("function", {}).get("name", "")) == "query_data"]
    if not tools:
        return "", None
    context = shared._REQUEST.get() or {}
    required = bool(context.get("id") and context.get("tool") == "query_data"
                    and context["prefix"][1] == agent_name and not history)
    from .query_data_presentation import query_entries
    entries = query_entries(history)
    from .hybrid_runtime import CURRENT, runtime_prompt
    hybrid = CURRENT.get()
    if hybrid is not None:
        if getattr(hybrid, "investigation", False):
            state = hybrid.read()
            failed = ((state.get("active") or {}).get("body") or {}).get("status") in {"failed", "error"}
            if (not required and failed and not state.get("terminal_reason")
                    and state.get("sql_generations", 0) == 0):
                # 失败后仍须真实补救，但依据是否充足由模型结合上下文判断，不强制先查目录。
                investigate = [f for f in funcs if f.get("function", {}).get("name", "").endswith(
                    ("__catalog_search", "__inspect_rules", "__run_sql"))]
                return runtime_prompt(), investigate or None
            return runtime_prompt(), tools if required else None
        if not required and hybrid.repair_pending():
            repair = [f for f in funcs if f.get("function", {}).get("name") == "query_data_repair"]
            return runtime_prompt(), repair or None
        return runtime_prompt(), tools if required else None
    prompt = (
        "取数：调用前结合本轮要求、相关上下文和已核实结果，主动将question补全或改写为可独立理解的完整问题，"
        "解析指代并补齐必要的对象及标识、指标、范围、日期、筛选、分组、排序和统计口径；保持业务意图，"
        "不要求逐字照抄。工具不能代替你理解完整会话。本轮明确条件优先，只依据用户内容和已核实结果继承条件，"
        "不增加无依据的条件，不把模型猜测当作事实。多次查询串行执行并保留共有条件。\n"
        "指代与省略：它、这个产品、该债券、这位经理、前者/后者等须按讨论焦点和明确顺序替换成具体对象，"
        "保留已知代码，不能机械选择最近名称或混淆产品、资产、人员。这些产品、其中、其余、刚才排名前三的等"
        "须恢复对应集合及其筛选、排序、TopN和排除关系，不扩成全部对象，不把截断预览当作完整集合；"
        "列举成员须有完整结果依据，否则保留集合的查询定义。它的规模呢、按部门分呢、换成净资产、同样口径查另一个产品等"
        "追问，应保留相关对象、日期、范围和未被替换的条件，只改本轮指定部分；换对象或新主题不继承无关限制。"
        "能唯一确定所指就直接补全，多个候选且无法唯一确定时才简短澄清。"
        "例如已唯一定位YGJ06001后问它持有哪些债券，应把该产品代码和具体分析日期写入question；"
        "问刚才前三只的情况，应保留原排名定义及条件，不改为查询全公司。\n"
        "日期：连续追问沿用当前分析日期或完整区间，不因未重复日期、换指标或从产品转查资产就改用默认日期。"
        "优先本轮明确要求，其次相关上下文最近一次用户指定或确认的日期，最后才由服务端兜底；"
        "用户改用其他日期、今天、最新等时间要求或明确开始无关新主题时重新确定，不能继承工具误用的默认日期。"
        "补全后的日期或完整区间须写入question；确定单日时同时传一致的business_date，格式YYYY-MM-DD。"
        "区间和未确定的相对日期保留在question中，不取其中一天替代整个区间，不自行推算交易日。"
        "只有本轮和相关上下文都无可用日期时才省略日期。\n"
        "追问示例：已按2026年10月23日分析公司规模，接着问某产品发行日或债券持仓明细，"
        "应补全2026年10月23日的取数快照并传business_date=2026-10-23，不把快照日期当发行日筛选条件。"
        "用户说还是用10月23日的，应承接上一问对象和指标，并在上下文明确时补全年份后重新查询。\n"
        "核对：按补全后的完整问题检查readback中的对象、所指集合及其他承接条件，再按next行动。answer交付；download由后端自动下载CSV，"
        "auto_downloaded=true不重复下载；confirm只展示服务端问题并等待用户回答；split按提示拆分；"
        "retry按原因修正，临时故障最多原参数重试一次；stop停止。零条不是失败，不为成功改条件。"
        "partial或complete=false只支持已取得部分，缺失不等于零；complete=true也须核对实际覆盖范围。"
        "下载失败按auto_download_error和warnings说明，计划不算执行结果。\n"
        "答复：你组织自然语言，程序展示数据。简单取数直接放数据块，有必要时再补简短口径和有依据的分析，"
        "不套固定栏目，不逐表重复总结。将本轮data_block_token原样复制到正文独立一行，每个数据块只放一次，"
        "不猜编号，不放入代码块或引用段落。严禁自行输出任何表格，包括查询表、计算分析表、代码块或引用中的表格；"
        "不得输出Markdown管道表格的表头、分隔行或数据行，不抄写工具表格，展示数据只能插入data_block_token。"
        "分析使用自然语言段落。禁止自行输出实际观察日期提示、记录数、预览范围、下载状态或重复数值答案；"
        "这些及格式、单位、空列由程序处理，不重写标记之外的文字。\n"
        "收尾：提供query_data_present时必须调用一次，body填写正文和数据块标记；"
        "存在尚无中文名称的英文字段时必须同时填写blocks，不得只提交body。"
        "未提供时，有待译字段则返回包含body和blocks的JSON对象，无待译字段则直接返回Markdown正文。"
        "中文表头是最终交付的必要要求，"
        "全部待译英文字段必须逐列翻译，不得遗漏、照抄英文字段或只在正文解释。译名项填写block_id和column_labels，恢复关系填写replaces。"
        "block_id复制工具编号，column_labels为原字段编码到中文名称的对照；字典列取code、key、name中首个非空值，"
        "结合对应查询问题采用准确的中文业务名称，不新增单位或统计口径，不改变编码和数据，已有中文名保持原样。"
        "无需填写column_order，程序自动排列。\n"
        "分析：可围绕多份数据自然串联证据和结论，有必要时引用本次工具支持的数值；不心算新增指标。"
        "完整结果直接分析，部分数据说明限制，完整CSV计算按实际计算范围说明；推测标明可能，不断言因果。"
        "只呈现支撑最终答案的有效数据、必要业务推导和判断，不复盘调用顺序、次数、重复调用、改写尝试或报错。"
        "已被后续成功结果解决且不影响结论的失败不用展示；仍影响答案的缺失、未完成范围或待确认事项才用业务语言简短说明。"
        "若同一需求先失败后成功，在成功数据块的blocks项中用replaces列出已解决的失败block_id，供程序省略这些失败块；"
        "必须核实对象、日期、指标和范围一致，不能用无关成功结果掩盖另一子问题失败。此类blocks可只填block_id和replaces；"
        "英文字段译名仍通过column_labels提交。失败过程保留在工具记录，不写入最终业务答复。\n"
        "程序：仅当复杂问题确需跨多个独立业务数据源联合分析，且query_data无法完成必要关联或计算时，"
        "才允许调用py_exec。同一来源的多次查询、分页或拆分不算多个数据源。单源计算、换算、翻译、展示、"
        "常规分析、图表或报告制作不能单独构成理由。无法完成就说明缺口，不绕过条件，不提交空代码。"
        "只用已核验数据和工具返回的文件路径，不把截断预览当全量；代码实际输出结果，不自动追加合计，"
        "报错最多修正一次。文件已下载且可复用时不重复下载。"
    )
    if entries:
        from .query_data_narrative import block_context
        prompt += "\n本轮可用数据块（只能引用此列表及本轮工具消息中的有效标记）：" + json.dumps(
            block_context(history), ensure_ascii=False)

    return prompt, tools if required else None


def _render_reply(body):
    from .query_data_presentation import render_result
    return render_result(body)


def workflow_reply(history):
    from .query_data_presentation import assemble_reply, query_entries
    entries = query_entries(history)
    if not entries:
        return None
    last = entries[-1]
    from .hybrid_runtime import CURRENT
    hybrid = CURRENT.get()
    if hybrid is not None and last.get("status") in {"failed", "error"} and last.get("next") != "confirm":
        # V2.5 失败交给补救及模型收尾；补救失败也不能直接套固定失败说明结束。
        return None
    if (last.get("grounding_form") or last.get("next") == "stop"
            or last.get("status") == "to_confirm"):
        return assemble_reply("", history)
    return None


def final_reply(content, history):
    """最终正文和会话存储共用组装结果，模型不能改写固定展示内容。"""
    from .query_data_presentation import assemble_reply
    return assemble_reply(content, history)
