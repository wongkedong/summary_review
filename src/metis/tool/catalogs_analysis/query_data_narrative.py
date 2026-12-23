"""保留模型业务正文，用本轮原始结果填充数据块并消除边界重复提示。"""
from __future__ import annotations

import hashlib
import json
import re

from metis.logger import logger


_REFERENCE = re.compile(r"[ \t]{0,3}\{\{数据块:([^{}\s]+)\}\}[ \t]*")
_FENCE = re.compile(r"[ \t]{0,3}(`{3,}|~{3,})(.*)")


def data_block_id(body):
    """编号绑定实际结果，不随查询排序、字段翻译或重试次数改变。"""
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    # 工具消息会剥离本地 _mcp 元数据，编号只能依赖模型消息与历史共有的业务字段。
    identity = [body.get("request_id"), data.get("result_id")]
    if not isinstance(data.get("result_id"), str) or not data["result_id"]:
        identity = [body.get("request_id"), body.get("_metisai_question"),
                    body.get("readback"), body.get("status"), data]
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
    return "Q" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def block_token(block_id):
    return "{{数据块:" + block_id + "}}"


def _document(content):
    """接纳自由 Markdown 或正文信封；旧字段协议继续走原有兼容路径。"""
    text = content if isinstance(content, str) else ""
    match = re.fullmatch(r"\s*```(?:json)?\s*([\s\S]*?)\s*```\s*", text)
    try:
        payload = json.loads(match.group(1) if match else text)
    except (TypeError, ValueError):
        # 损坏的 JSON 不作为面向用户的正文展示。
        if text.lstrip().startswith("{") and not text.lstrip().startswith("{{"):
            return "", {}
        return text, {}
    if not isinstance(payload, dict) or "body" not in payload:
        return None, {}
    body = payload["body"] if isinstance(payload["body"], str) else ""
    annotations = {}
    for item in payload.get("blocks", []) if isinstance(payload.get("blocks"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("block_id"), str):
            continue
        annotations[item["block_id"]] = {
            key: item[key] for key in ("column_labels", "column_order") if isinstance(item.get(key), dict)}
        if isinstance(item.get("replaces"), list):
            annotations[item["block_id"]]["replaces"] = [key for key in item["replaces"] if isinstance(key, str)]
    return body, annotations


def _references(body):
    """只解释独占一行的声明；代码块、引用段落及行内示例保持原样。"""
    offset, fence_char, fence_size = 0, "", 0
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        fence = _FENCE.fullmatch(text)
        if fence_char:
            if fence and fence[1][0] == fence_char and len(fence[1]) >= fence_size and not fence[2].strip():
                fence_char = ""
        elif fence:
            fence_char, fence_size = fence[1][0], len(fence[1])
        else:
            match = _REFERENCE.fullmatch(text)
            if match:
                yield offset, offset + len(text), match[1]
        offset += len(line)


def _registry(history):
    from .query_data_presentation import query_entries
    return {data_block_id(body): body for body in query_entries(history)}



def _resolved_failures(registry, annotations, selected):
    """模型声明同一需求已恢复；程序仅接纳后续完整成功结果对历史失败的替代。"""
    order = {key: index for index, key in enumerate(registry)}
    resolved = set()

    def dates(source):
        readback = source.get("readback") if isinstance(source.get("readback"), dict) else {}
        planned = source.get("planned_query") if isinstance(source.get("planned_query"), dict) else {}
        values = readback.get("dates")
        if isinstance(values, list) and values:
            return {value for value in values if isinstance(value, str)}
        day = readback.get("business_date") or planned.get("business_date")
        return {day} if isinstance(day, str) and day else set()

    for key in selected:
        source = registry.get(key, {})
        data = source.get("data") if isinstance(source.get("data"), dict) else {}
        if (source.get("status") != "ok" or data.get("complete") is not True
                or data.get("truncated") is True or any(source.get(field) for field in (
                    "warnings", "coverage_notice", "missing", "errors", "grounding_form"))):
            continue
        for previous in annotations.get(key, {}).get("replaces", []):
            failed = registry.get(previous, {})
            if (failed.get("status") not in {"failed", "error"}
                    or failed.get("next") in {"confirm", "stop"}
                    or order.get(previous, len(order)) >= order[key]):
                continue
            requested, covered = dates(failed), dates(source)
            if requested and (not covered or not requested <= covered):
                continue
            resolved.add(previous)
    return resolved


def _repair_references(body, annotations, history, registry):
    """旧引用只恢复到同一查询的最新结果，唯一结果可直接原位补齐。"""
    from .query_data_presentation import query_entries, _query_key

    latest, aliases = {}, {}
    for row in reversed(history):
        if not isinstance(row, dict):
            continue
        entries = query_entries([row])
        if not entries:
            continue
        source = entries[0]
        key, identity = data_block_id(source), _query_key(source, row.get("arguments"))
        if identity is None:
            continue
        if key in registry:
            latest.setdefault(identity, key)
        elif identity in latest:
            aliases.setdefault(key, set()).add(latest[identity])

    pieces, end, supplements = [], 0, dict(annotations)
    for start, stop, key in _references(body):
        if key in registry:
            continue
        matches = aliases.get(key, set())
        target = next(iter(matches)) if len(matches) == 1 else None
        reason = "同一查询的最新结果" if target else "无法明确对应查询"
        if target is None and len(registry) == 1:
            target, reason = next(iter(registry)), "本轮唯一查询结果"
        logger.warning("问数展示引用未匹配：原编号={}，替换编号={}，处理={}，本轮有效编号={}",
                       key, target, reason, list(registry))
        if target is None:
            continue
        pieces.extend((body[end:start], block_token(target)))
        end = stop
        if key in annotations:
            supplements[target] = {**annotations[key], **supplements.get(target, {})}
    pieces.append(body[end:])
    return "".join(pieces), supplements


def block_context(history):
    """只发布当前有效结果的引用，旧结果和重试前结果不得重新进入展示。"""
    return [{"block_id": key, "data_block_token": block_token(key), "status": body.get("status"),
             "question": body.get("_metisai_question") or body.get("question"),
             "readback": body.get("readback"),
             "columns": (body.get("data") or {}).get("columns") if isinstance(body.get("data"), dict) else None}
            for key, body in _registry(history).items()]


def narrative_issues(content, history, *, include_translations=True):
    """只检查数据引用及必要译名，不按日期、数字或固定篇幅过滤模型叙述。"""
    from .query_data_presentation import _preview_data, _table_headers, _CHINESE

    body, annotations = _document(content)
    if body is None:
        return None
    registry, issues = _registry(history), []
    references = list(_references(body))
    selected = {key for _, _, key in references if key in registry}
    if not selected:
        issues.append("正文缺少本轮有效的数据块引用。")
    for _, _, key in references:
        if key not in registry:
            issues.append("正文引用了本轮不存在或已被重试替换的数据块。")
    if not include_translations:
        return list(dict.fromkeys(issues))
    for key in selected:
        preview = _preview_data(registry[key])
        if not preview or not preview[1]:
            continue
        headers = _table_headers(preview[0], annotations.get(key, {}).get("column_labels"))
        if any(re.search(r"[a-zA-Z]", header) and not _CHINESE.search(header) for header in headers):
            issues.append("所选数据块仍有可补充的英文字段译名。")
    return list(dict.fromkeys(issues))


def _downloads(history):
    downloads = {}
    for row in history:
        if not isinstance(row, dict):
            continue
        result = row.get("result")
        body = getattr(result, "struct_rst", result)
        if not isinstance(body, dict):
            continue
        name = (body.get("_mcp") or {}).get("raw_name") or row.get("tool_name", "").rsplit("__", 1)[-1]
        if name != "download_data":
            continue
        arguments = row.get("arguments")
        key = body.get("result_id") or (arguments.get("result_id") if isinstance(arguments, dict) else None)
        if isinstance(key, str):
            downloads[key] = body
    return downloads


def _without_repeated_metadata(body, render, block_ids):
    """按实际展示内容清理重复统计、下载提示和日期，保留业务说明及代码示例。"""
    def normalized(text):
        return re.sub(r"[\s，,。.:：；;！？!?]+", "", text.replace("**", "").replace("__", ""))

    metadata = set()
    for key in block_ids:
        rendered = render(key)
        if rendered is None:
            continue
        for paragraph in rendered.split("\n\n"):
            if "\n" in paragraph:
                continue
            count = re.match(r"(?:总数据量\d+条，)?(?:本次结果|已取得部分)共\d+条记录", paragraph)
            if count:
                # 只接受与真实结果一致的完整提示或提示片段，不按数字泛化删除业务判断。
                metadata.update(normalized(text) for text in (
                    paragraph, count[0], *re.split(r"[，。]", paragraph)) if normalized(text))
            elif paragraph.startswith(("实际观察日期：", "计划观察日期：", "业务日期：", "计划业务日期：")):
                metadata.add(normalized(paragraph))
    if not metadata:
        return body

    pieces, fence_char, fence_size = [], "", 0
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        fence = _FENCE.fullmatch(text)
        if fence_char:
            if fence and fence[1][0] == fence_char and len(fence[1]) >= fence_size and not fence[2].strip():
                fence_char = ""
            pieces.append(line)
            continue
        if fence:
            fence_char, fence_size = fence[1][0], len(fence[1])
            pieces.append(line)
            continue
        # 引用、缩进代码、行内代码与保留的分析表格不参与提示清理。
        if line.startswith(("    ", "\t")) or text.lstrip().startswith(">") or "`" in text or "|" in text:
            pieces.append(line)
            continue
        if normalized(text) in metadata:
            continue
        fragments = re.split(r"(?<=[，,。；;！？!?])", text)
        cleaned = "".join(part for part in fragments if normalized(part) not in metadata)
        # 清理句子时不能截断跨句的强调标记，遇到这种排版保留原行。
        if any((text.count(marker) - cleaned.count(marker)) % 2 for marker in ("**", "__")):
            cleaned = text
        if cleaned.strip() or not text.strip():
            pieces.append(cleaned + line[len(text):])
    return "".join(pieces)


def assemble_narrative(content, history):
    """清理手写查询表、替换数据引用并去重提示，保留业务正文和段落顺序。"""
    from .query_data_presentation import filter_rule_block, render_result, _message
    from .query_data_table_guard import replace_model_tables

    body, annotations = _document(content)
    if body is None:
        return None
    registry, downloads = _registry(history), _downloads(history)
    shown, pieces, end, rendered = set(), [], 0, {}
    filter_blocks = []

    def render(key):
        if key not in registry:
            return None
        if key in rendered:
            return rendered[key]
        source = registry[key]
        data = source.get("data") if isinstance(source.get("data"), dict) else {}
        download = downloads.get(data.get("result_id"), {})
        if download.get("status") == "ok" and download.get("complete") is True and download.get("file"):
            source = {**source, "auto_downloaded": True, "file": download["file"]}
        supplements = {name: value for name, value in annotations.get(key, {}).items()
                       if name in {"column_labels", "column_order"}}
        block = filter_rule_block(source)
        if block and block not in filter_blocks:
            filter_blocks.append(block)
        rendered[key] = render_result(source, **supplements, data_only=True, show_filter_rules=False)
        return rendered[key]

    # 模型写出的实际观察日期/筛选条件/筛选规则一律删除，即使内容错误、缺失或位于代码及引用中。
    # 此时尚未填充程序数据块，不会删除工具回读生成的真实口径。
    body = "".join(line for line in body.splitlines(keepends=True)
                   if not any(word in line for word in ("实际观察日期", "筛选条件", "筛选规则")))
    body, annotations = _repair_references(body, annotations, history, registry)
    body, required = replace_model_tables(body, registry, annotations, history)
    references = list(_references(body))
    selected = {key for _, _, key in references if key in registry}
    resolved = _resolved_failures(registry, annotations, selected)
    selected -= resolved
    unresolved = any(key not in registry for _, _, key in references)
    fallback_all = not selected or unresolved
    fallback = []
    # 先选定所有兜底结果，使无引用或引用失效的答复也经过同一次提示清理。
    for key, source in registry.items():
        if key in selected or key in resolved:
            continue
        data = source.get("data") if isinstance(source.get("data"), dict) else {}
        material = (source.get("status") != "ok" or data.get("complete") is False
                    or any(source.get(field) for field in ("warnings", "coverage_notice", "missing", "errors", "grounding_form")))
        if fallback_all or material or key in required:
            fallback.append(key)

    body = _without_repeated_metadata(body, render, selected | set(fallback))
    references = list(_references(body))
    for start, stop, key in references:
        pieces.append(body[end:start])
        if key not in registry:
            replacement = ""
        elif key in shown or key in resolved:
            replacement = ""
        else:
            replacement = render(key)
            shown.add(key)
        # 模型只换行而未留空行时，补齐块边界，避免后文被 Markdown 当成表格数据。
        before, after = body[:start].splitlines(), body[stop:].splitlines()
        if before and before[-1].strip():
            replacement = "\n" + replacement
        if len(after) > 1 and after[1].strip():
            replacement += "\n"
        pieces.append(replacement)
        end = stop
    pieces.append(body[end:])
    result = "".join(pieces)
    fallback_notice_shown = False
    for key in fallback:
        if unresolved and not fallback_notice_shown:
            result += "\n\n以下为本次查询返回的结果："
            fallback_notice_shown = True
        result += "\n\n" + render(key)
        shown.add(key)
    if unresolved and not registry:
        result += "\n\n本次未取得可展示的查询结果。"
    for result_id, download in downloads.items():
        if download.get("status") == "ok" and download.get("complete") is True and download.get("file"):
            if not any((source.get("data") or {}).get("result_id") == result_id
                       for key, source in registry.items() if key in shown):
                result += "\n\nCSV 已下载。"
        elif download.get("status") in {"ok", "partial"} and download.get("file"):
            result += "\n\nCSV 已下载（仅含已取得部分）。"
        else:
            result += "\n\nCSV 下载未完成：" + (_message(download.get("error")) or _message(download.get("message"))
                                             or "服务端未提供具体原因。")
    if filter_blocks:
        result += "\n\n" + "\n\n".join(filter_blocks)
    return result if body.strip() else result.strip()


def merge_presentation_repair(original, repaired, history=()):
    """正常正文仅补译名；没有有效数据引用的草稿允许模型重新组织交付。"""
    body, annotations = _document(original)
    fixed, supplements = _document(repaired)
    if fixed is None:
        return original
    if body is None or not body.strip():
        return repaired

    def without_references(text):
        end, pieces = 0, []
        for start, stop, _ in _references(text):
            pieces.append(text[end:start])
            end = stop
        pieces.append(text[end:])
        return re.sub(r"\n{3,}", "\n\n", "".join(pieces)).strip()

    registry = _registry(history)
    original_has_data = any(key in registry for _, _, key in _references(body))
    repaired_refs = list(_references(fixed))
    repaired_has_data = bool(repaired_refs) and all(key in registry for _, _, key in repaired_refs)
    # 旧草稿自行抄表或先答数值时，锁定原文会把重复答案与真实数据块一起交付。
    if (registry and not original_has_data and repaired_has_data
            or without_references(body) == without_references(fixed)):
        body = fixed
    merged = {key: dict(value) for key, value in annotations.items()}
    for key, value in supplements.items():
        merged.setdefault(key, {}).update(value)
    return json.dumps({"body": body, "blocks": [{"block_id": key, **value} for key, value in merged.items()]},
                      ensure_ascii=False)
