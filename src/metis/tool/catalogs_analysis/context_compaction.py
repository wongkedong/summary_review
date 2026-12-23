"""目录分析的证据压缩：归档长上下文，保留可继续查证的短检查点。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

from metis.config import APP_DATA_DIR
from metis.context.token import estimate_messages_tokens
from metis.logger import logger
from metis.schema import Message

from .autonomous_state import save_context_checkpoint, task_context


def _value(message, key: str, default=None):
    return message.get(key, default) if isinstance(message, dict) else getattr(message, key, default)


def _result_body(result):
    body = getattr(result, "struct_rst", result)
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, TypeError):
            return {"text": body[:500]}
    return body if isinstance(body, dict) else {"text": str(body)[:500]}


def _tool_evidence(item: dict) -> dict:
    """只提取可核对的调用参数、诊断和结果标识，不把预览伪装成完整结果。"""
    arguments = item.get("arguments") or {}
    body = _result_body(item.get("result"))
    request_keys = ("catalog_code", "business_date", "logical_sql", "codes", "values",
                    "focus", "question", "result_id")
    response_keys = ("status", "request_id", "result_id", "row_count",
                     "total_rows", "complete", "preview_truncated", "catalog_version")
    entry = {"tool": item.get("tool_name"),
             "arguments": {key: (arguments[key][:2000] if key == "logical_sql"
                                 and isinstance(arguments[key], str) else arguments[key])
                           for key in request_keys if key in arguments},
             "response": {key: body[key] for key in response_keys if key in body}}
    if isinstance(body.get("diagnostic"), dict):
        diagnostic = body["diagnostic"]
        entry["response"]["diagnostic"] = {key: (diagnostic[key][:700] if key == "message"
                                               and isinstance(diagnostic[key], str) else diagnostic[key])
                                               for key in ("code", "phase", "message", "retryable",
                                                           "suggested_action", "context") if key in diagnostic}
    if isinstance(body.get("readback"), dict):
        entry["response"]["readback"] = body["readback"]
    for kind in ("fields", "relations"):
        rows = body.get(kind)
        if isinstance(rows, list):
            entry["response"][kind] = [
                {key: row[key] for key in ("code", "name", "entity", "sql_ref", "source", "target")
                 if key in row} for row in rows[:5] if isinstance(row, dict)]
    if not entry["response"] and "text" in body:
        entry["response"]["text"] = body["text"]
    return entry


async def _archive(messages: list, summary: str, context_manager, task_id: str) -> str | None:
    """优先使用既有会话归档；没有归档器时写入任务私有目录。"""
    storage = getattr(getattr(context_manager, "pruner", None), "storage", None)
    if storage:
        try:
            archive_id = storage.generate_data_id()
            await storage.save_conversation_archive(
                data_id=archive_id, messages=messages, summary_content=summary,
                original_tokens=estimate_messages_tokens(messages), kept_turns=0,
            )
            return archive_id
        except Exception:
            logger.exception("目录分析会话归档失败，尝试本地任务归档")
    try:
        directory = Path(APP_DATA_DIR) / "sql_analysis" / "archives" / task_id
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        archive_id = uuid4().hex
        path = directory / f"{archive_id}.json"
        payload = {"messages": [message.to_dict() if hasattr(message, "to_dict") else message
                                for message in messages], "summary": summary}
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, default=str)
        return archive_id
    except Exception:
        logger.exception("目录分析本地任务归档失败")
        return None


async def compact_sql_analysis_context(
    messages: list, history: list, context_manager, max_context_tokens: int,
) -> list[Message] | None:
    """单轮工具过多时形成可恢复检查点，不依赖已有压缩器的轮数阈值。"""
    state = task_context() or {}
    user_messages = [str(_value(message, "content") or "") for message in messages
                     if _value(message, "role") == "user"]
    question = str(state.get("question") or (user_messages[0] if user_messages else "")).strip()
    latest = user_messages[-1].strip() if user_messages else question
    if not question or max_context_tokens <= 0:
        return None
    all_evidence = [_tool_evidence(item) for item in history if isinstance(item, dict)]
    evidence = all_evidence[-10:]
    latest_error = next((entry for entry in reversed(all_evidence)
                         if isinstance(entry.get("response", {}).get("diagnostic"), dict)), None)
    if not evidence and state.get("context_checkpoint"):
        prior = state["context_checkpoint"][:3500]
    else:
        prior = ""
    task_id = str(state.get("task_id") or uuid4().hex)

    def candidate() -> tuple[list[Message], str]:
        checkpoint = {"task_id": task_id, "question": question,
                      "recent_user_constraints": [value[:1000] for value in user_messages[-3:-1]],
                      "latest_diagnostic": latest_error,
                      "prior_checkpoint": prior, "recent_tool_evidence": evidence}
        content = ("以下是从当前会话提取的证据检查点；未列出的事实需重新查证。"
                   "完整数据以结果引用为准；未知执行状态先查原请求编号。\n"
                   + json.dumps(checkpoint, ensure_ascii=False, default=str))
        compacted = [Message.user_message(question), Message(role="assistant", content=content)]
        if latest and latest != question:
            compacted.append(Message.user_message(latest))
        return compacted, content

    compacted, summary = candidate()
    fit_budget = max_context_tokens - 100
    while evidence and estimate_messages_tokens(compacted) > fit_budget:
        evidence.pop(0)
        compacted, summary = candidate()
    if estimate_messages_tokens(compacted) > fit_budget and prior:
        prior = ""
        compacted, summary = candidate()
    if estimate_messages_tokens(compacted) > fit_budget:
        return None
    archive_id = await _archive(messages, summary, context_manager, task_id)
    if not archive_id:
        return None
    summary += f"\n原始会话归档编号：{archive_id}。"
    compacted[1].content = summary
    if estimate_messages_tokens(compacted) > max_context_tokens:
        return None
    try:
        save_context_checkpoint(compacted[1].content)
    except Exception:
        logger.exception("目录分析检查点写入失败，当前轮仍使用压缩后的证据继续")
    return compacted
