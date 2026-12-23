"""按原始问数 JSON 绘制数据块，兼容旧版结构化答复。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
import html
import json
import re

_DATE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?")
_NUMBER = re.compile(r"(?<![\d.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\d.])")
_SKIPPED = {"METISAI_QUERY_STOPPED", "METISAI_QUERY_SKIPPED"}
_CHINESE = re.compile(r"[\u3400-\u9fff]")
_COLUMN_LABELS = {"product_code": "产品代码", "product_name": "产品名称",
                  "net_assets": "净资产", "total_net_assets": "净资产合计"}
_MODEL_DATES = (r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}|"
                r"(?<![\d.])(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?![\d.])")


def _column_key(column):
    value = (column.get("code") or column.get("key") or column.get("name")) if isinstance(column, dict) else column
    return value if isinstance(value, str) and value.strip() else ""


def _column_title(column):
    if not isinstance(column, dict):
        return _column_key(column)
    names = [column.get(key) for key in ("display_name", "label", "name", "code", "key")]
    names = [name for name in names if isinstance(name, str) and name.strip()]
    return next((name for name in names if _CHINESE.search(name)), names[0] if names else "")


def _preview_data(body):
    """展示和预览分析共用结构校验，禁止列行错位后继续解释。"""
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    columns, rows, count = data.get("columns"), data.get("rows"), data.get("row_count")
    if (isinstance(columns, list) and bool(columns) and all(_column_key(c) for c in columns)
            and isinstance(rows, list) and all(isinstance(row, list) and len(row) == len(columns) for row in rows)
            and (type(count) is not int or count >= len(rows))):
        return columns, rows
    return None


def _full_result_shown(body):
    """仅在结果完整且全部记录已展示时省略预览限定，不能用行数相等掩盖缺失范围。"""
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    preview = _preview_data(body)
    return (body.get("status") == "ok" and data.get("complete") is not False
            and not body.get("coverage_notice") and data.get("preview_truncated") is not True
            and type(data.get("row_count")) is int and preview is not None
            and len(preview[1]) == data["row_count"])


def _analysis_scope(value, entries):
    """完整展示时修正模型沿用的预览措辞，保留部分结果的分析边界。"""
    if entries and all(_full_result_shown(body) for body in entries):
        return re.sub(r"从预览(?:数据)?(?:来)?看", "从结果看", value)
    return value


def _valid_column_label(value):
    """统一校验模型译名，补译结果与表格展示使用相同的接纳条件。"""
    return (isinstance(value, str) and 0 < len(value.strip()) <= 80
            and bool(_CHINESE.search(value)) and not re.search(r"[\x00-\x1f\x7f|`<>]", value))


def _table_headers(columns, column_labels):
    """译名仅绑定原字段，不改变字段编码、数据或下载文件。"""
    keys = [_column_key(column) for column in columns]
    headers = []
    for column, key in zip(columns, keys):
        original = _column_title(column)
        translated = column_labels.get(key) if isinstance(column_labels, dict) else None
        safe = _valid_column_label(translated)
        # 模型未提供有效译名时，仅对含义明确的常用字段兜底。
        fallback = _COLUMN_LABELS.get(key.lower())
        headers.append((translated.strip() if safe else fallback or original)
                       if keys.count(key) == 1 and not _CHINESE.search(original) else original)
    # 同名译文保留原编码，避免把不同指标误认为同一列。
    return [f"{title}（{keys[index]}）" if headers.count(title) > 1 and keys.count(keys[index]) == 1
            else title for index, title in enumerate(headers)]


def _date_column(column, column_label=""):
    """按类型及字段含义识别日期，不能仅凭八位数字把金额误认成日期。"""
    declared = (column.get("type") or column.get("data_type")) if isinstance(column, dict) else None
    kind = re.split(r"[\s(]", str(declared or "").strip().lower())[0]
    if kind in {"date", "datetime", "datetime2", "timestamp", "timestamptz"}:
        return True
    names = [column_label, _column_key(column), _column_title(column)]
    for name in names:
        if not isinstance(name, str):
            continue
        if re.search(r"日期|年月日|(?:业务|交易|估值|观察|到期|起息|成立|截止|报告|结算|统计|"
                     r"开放|申购|赎回|兑付|付息|分红|认购|清算|上市|发行|终止)日", name):
            return True
        normalized = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
        normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", normalized).lower()
        if re.search(r"(?:^|[^a-z])(?:date|dt|day|datetime|timestamp)(?:[^a-z]|$)", normalized):
            return True
    return False


def _column_group(column, values):
    """优先相信声明类型；无类型时仅识别实际值，不把数字字符串转成数值。"""
    if _date_column(column):
        return 0
    declared = (column.get("type") or column.get("data_type")) if isinstance(column, dict) else None
    kind = re.split(r"[\s(]", str(declared or "").strip().lower())[0]
    if kind in {"string", "str", "text", "char", "varchar", "nvarchar", "nchar", "uuid", "date", "datetime", "timestamp"}:
        return 0
    if kind in {"number", "numeric", "decimal", "int", "integer", "bigint", "smallint", "tinyint",
                "float", "double", "real", "money"}:
        return 2
    if kind in {"boolean", "bool"}:
        return 1
    values = [value for value in values if value is not None]
    if values and all(isinstance(value, str) for value in values):
        return 0
    if values and all(type(value) in {int, float} or isinstance(value, Decimal) for value in values):
        return 2
    return 1


def _column_indexes(columns, rows, column_order):
    """字符串在前、数值在后；组内采用有效序号建议，未建议列保持原相对顺序。"""
    keys = [_column_key(column) for column in columns]
    order = column_order if isinstance(column_order, dict) else {}
    ranks = {key: rank for key, rank in order.items() if key in keys and keys.count(key) == 1
             and type(rank) is int and 1 <= rank <= len(columns)}
    return sorted(range(len(columns)), key=lambda index: (
        _column_group(columns[index], [row[index] for row in rows]),
        ranks.get(keys[index], len(columns) + index + 1), index))


def _empty_table_cell(value):
    """仅将空值、空白文本和非数缺失值视为空，保留零和布尔值。"""
    return (value is None or isinstance(value, str) and not value.strip()
            or isinstance(value, float) and value != value
            or isinstance(value, Decimal) and value.is_nan())


def _visible_column_indexes(columns, rows, column_order):
    """按本次返回行统计空值占比，达到七成的列仅在展示时隐藏。"""
    if not rows:
        return []
    return [index for index in _column_indexes(columns, rows, column_order)
            if sum(_empty_table_cell(row[index]) for row in rows) * 10 < len(rows) * 7]


def _date_text(value, *, compact=False):
    """只规范明确的日期；日期时间保留时间和时区，不推算业务日期。"""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if compact and (type(value) in {int, float} or isinstance(value, Decimal)):
        number = Decimal(str(value))
        if number.is_finite() and number == number.to_integral_value() and 10000101 <= number <= 99991231:
            value = str(int(number))
    if not isinstance(value, str):
        return value
    text = value.strip()
    match = _DATE.fullmatch(text)
    parts = match.groups() if match else None
    if parts is None and compact and re.fullmatch(r"[0-9]{8}", text):
        parts = (text[:4], text[4:6], text[6:])
    if parts:
        try:
            return date(*(int(part) for part in parts)).isoformat()
        except ValueError:
            pass
    return value


def _cell(value):
    """转义单元格，避免换行、竖线或富文本改变表格结构。"""
    if value is None:
        return "—"
    if isinstance(value, bool):
        value = "true" if value else "false"
    elif isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(value, (float, Decimal)):
        value = format(Decimal(str(value)), "f")
    text = html.escape(str(value), quote=False).replace("\\", "\\\\")
    text = re.sub(r"[\r\n\t]+", " ", text)
    return re.sub(r"([`*_\[\]{}|~])", r"\\\1", text)


def _table_cell(value, column, column_label=""):
    """仅对含小数点的数值换算万、亿并保留四位小数；整数和文本字段不变。"""
    if _date_column(column, column_label):
        return _cell(_date_text(value, compact=True))
    value = _date_text(value)
    number = None
    group = _column_group(column, [])
    numeric_text = format(Decimal(str(value)), "f") if isinstance(value, (float, Decimal)) else str(value)
    if group == 0 or "." not in numeric_text:
        return _cell(value)
    if type(value) in {int, float} or isinstance(value, Decimal):
        number = Decimal(str(value))
    elif (isinstance(value, str) and (group == 2 or "." in value or "e" in value.lower())
          and re.fullmatch(r"[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", value)):
        number = Decimal(value)
    if number is not None and number.is_finite():
        magnitude = number.copy_abs()
        scale, places, suffix = (8, 4, "亿") if magnitude >= 100000000 else (
            (4, 4, "万") if magnitude >= 10000 else (0, 4, ""))
        with localcontext() as context:
            context.rounding = ROUND_HALF_UP
            context.prec = max(context.prec, len(number.as_tuple().digits))
            value = format(number.scaleb(-scale), f".{places}f")
        if value == "-" + format(0, f".{places}f"):
            value = value[1:]
        value += suffix
    return _cell(value)


def _message(value):
    if isinstance(value, dict):
        value = value.get("message") or value.get("reason") or ""
    return _cell(value) if value else ""


def _observation_dates_text(values):
    """多日只展示首尾和实际观察日数，不把日期跨度当成数据覆盖天数。"""
    normalized = [_date_text(value, compact=True) for value in values]
    try:
        dates = sorted({date.fromisoformat(value) for value in normalized})
    except (TypeError, ValueError):
        return "、".join(_cell(value) for value in normalized)
    if len(dates) > 1:
        return f"{dates[0].isoformat()} 至 {dates[-1].isoformat()}（共{len(dates)}个观察日）"
    return dates[0].isoformat() if dates else ""


def _filter_items_lines(items):
    """把工具回读的结构化筛选口径逐行展示，不经过 LLM 改写。"""
    lines = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "raw" and item.get("text"):
            lines.append(_cell(item["text"]))
            continue
        # 观察日期已在上面的日期行展示，筛选规则不再重复。
        if item.get("kind") == "date":
            continue
        field_raw = str(item.get("field") or "").lower()
        if any(hint in field_raw for hint in ("date", "日期", "day", "观察日", "交易日", "observation")):
            continue
        field = _cell(item.get("field") or "")
        value = item.get("value")
        if isinstance(value, list):
            value_text = "、".join(_cell(part) for part in value)
        else:
            value_text = _cell(value)
        if field and value_text:
            lines.append(f"{field}: {value_text}")
        elif value_text:
            lines.append(value_text)
    return lines


def filter_rule_block(body):
    """从工具回读生成筛选规则块；Markdown 行尾空格保证逐行显示。"""
    actual = body.get("readback") if isinstance(body.get("readback"), dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    status = body.get("status")
    dates = actual.get("dates") or []
    if not isinstance(dates, list):
        dates = []
    date_lines = []
    if dates:
        label = "实际观察日期" if status in {"ok", "partial"} else "计划观察日期"
        date_lines.append(label + "：" + _observation_dates_text(dates))
    business_date = data.get("business_date") or actual.get("business_date")
    if business_date and (not dates or str(business_date) not in dates):
        label = "业务日期" if status in {"ok", "partial"} else "计划业务日期"
        date_lines.append(label + "：" + _cell(_date_text(business_date, compact=True)))
    filter_items = actual.get("filter_items") or []
    filter_lines = _filter_items_lines(filter_items) if isinstance(filter_items, list) else []
    if not date_lines and not filter_lines:
        return ""
    blocks = []
    if date_lines:
        blocks.append("\n".join(date_lines))
    if filter_lines:
        muted = "  \n".join(
            f'<span style="color:#9ca3af">{line}</span>' for line in filter_lines
        )
        label = '<span style="color:#6b7280">筛选规则</span>'
        blocks.append(label + "  \n" + muted)
    return "\n\n".join(blocks)


def _query_key(body, arguments):
    """查询身份同时保留目录和业务日期，供重试去重及旧引用恢复共用。"""
    arguments = body.get("_metisai_query_arguments") or (arguments if isinstance(arguments, dict) else {})
    question = body.get("_metisai_question") or arguments.get("question") or body.get("question")
    return (str(question), arguments.get("catalog_code"), arguments.get("business_date")) if question else None


def query_entries(history):
    """按调用顺序收集本轮结果；相同问题重试时以最新结果替换。"""
    entries, seen = [], set()
    replaced = set()
    for row in reversed(history):
        if not isinstance(row, dict):
            continue
        body = getattr(row.get("result"), "struct_rst", row.get("result"))
        if not isinstance(body, dict):
            continue
        name = (body.get("_mcp") or {}).get("raw_name") or row.get("tool_name", "")
        meta = body.get("_mcp") or {}
        adapted = meta.get("workflow") == "v25" and meta.get("presentation") == "query_data"
        if name != "query_data" and not name.endswith("__query_data") and not adapted:
            continue
        if body.get("code") in _SKIPPED:
            continue
        if body.get("request_id") in replaced:
            continue
        if ((body.get("_mcp", {}).get("repair") or adapted) and body.get("status") in {"ok", "partial"}
                and body.get("_metisai_replaces_request_id")):
            replaced.add(body["_metisai_replaces_request_id"])
        # 日期和目录不同的同名子问题必须独立保留，不能相互覆盖。
        key = _query_key(body, row.get("arguments"))
        if key is not None and key in seen:
            continue
        if key is not None:
            seen.add(key)
        entries.append(body)
    return list(reversed(entries))


def render_result(body, readback="", column_labels=None, preview_analysis="", column_order=None, *,
                  data_only=False, show_filter_rules=True):
    """状态、日期、数量和表格均从原始 JSON 生成，不计算任何合计。"""
    from .business_presentation import present, enabled
    business_view = enabled(body)
    body = present(body)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    status = body.get("status")
    partial = status == "partial" or data.get("complete") is False or bool(body.get("coverage_notice"))
    labels = {"ok": "部分完成" if partial else "完成", "partial": "部分完成",
              "to_confirm": "待确认", "failed": "查询失败", "error": "查询失败"}
    parts = [] if status == "ok" and not partial else ["状态：" + labels.get(status, "未完成")]
    scope_parts, analysis_part = [], ""
    if readback:
        scope_parts.append(_cell(readback))
    filter_rules = filter_rule_block(body) if show_filter_rules else ""

    if status in {"ok", "partial"} and data:
        count = data.get("row_count")
        preview = _preview_data(body)
        indexes = _visible_column_indexes(*preview, column_order) if preview else []
        single_value = bool(preview and len(preview[0]) == 1 and len(preview[1]) == 1)
        fully_shown = _full_result_shown(body)
        total = data.get("total_rows")
        if type(count) is int and count >= 0:
            if type(total) is int and total > count and (data.get("truncated") is True or partial):
                summary = f"总数据量{total}条，已取得部分共{count}条记录"
            else:
                summary = f"{'已取得部分' if partial else '本次结果'}共{count}条记录"
        else:
            summary = "工具未提供有效的总记录数"
        if body.get("auto_downloaded") is True and body.get("file"):
            summary += "，已取得部分数据已下载成CSV文件" if partial else "，完整数据已下载成CSV文件"
        elif body.get("next") == "download":
            summary += "，完整明细可按需下载"
        if count != 0 and indexes and not single_value and not fully_shown:
            summary += f"。以下表格仅预览显示{len(preview[1])}条数据："
        else:
            summary += "。"
        if not (business_view and data_only and fully_shown and count != 0
                and status == "ok" and not partial and not body.get("auto_downloaded")):
            parts.append(("" if data_only else "**查询结果**\n\n") + summary)
        if single_value and not fully_shown:
            parts.append("以下仅展示已返回的1条预览数据。")
        if count == 0:
            parts.append("当前已取得部分未返回记录，缺失范围不能按零处理。" if partial
                         else "按本次查询口径未查到符合条件的数据。")
        else:
            if preview is None:
                parts.append("工具返回的预览列或行结构不一致，暂无法展示表格。")
            elif not preview[1]:
                parts.append("工具未返回可展示的预览行。")
            elif not indexes:
                parts.append("各列空值占比均达到70%，暂无可展示的字段。")
            else:
                columns, rows = preview
                headers = _table_headers(columns, column_labels)
                formatted_rows = []
                for row in rows:
                    values = []
                    for index in indexes:
                        column, value = columns[index], row[index]
                        values.append(_table_cell(value, column, headers[index]))
                    formatted_rows.append(values)
                if single_value:
                    parts.extend(f'**<span style="color: #1e3a8a; font-weight: 700">'
                                 f'{_cell(headers[index])}：{value}。</span>**'
                                 for index, value in zip(indexes, formatted_rows[0]))
                else:
                    table = ["| " + " | ".join(_cell(headers[index]) for index in indexes) + " |",
                             "| " + " | ".join("---" for _ in indexes) + " |"]
                    table.extend("| " + " | ".join(values) + " |" for values in formatted_rows)
                    parts.append("\n".join(table))
                shown = len(rows)
                if preview_analysis:
                    scope = "" if fully_shown else f"（基于展示的 {shown} 条预览）"
                    analysis_part = "**分析判断" + scope + "**\n\n" + _cell(_analysis_scope(preview_analysis, [body]))
    elif status in {"failed", "error"}:
        reason = (_message(body.get("failure_explanation")) or _message(body.get("error"))
                  or _message(body.get("message")) or "服务端未提供具体原因。")
        parts.append("原因：" + reason)
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        if error.get("suggested_action"):
            parts.append("下一步：" + _message(error["suggested_action"]))
        if body.get("request_id"):
            parts.append("请求编号：" + _cell(body["request_id"]))

    if scope_parts:
        label = "计划口径" if status in {"failed", "error"} else "口径说明"
        parts.append(("" if data_only else "**" + label + "**\n\n") + "\n\n".join(scope_parts))

    notices, advisories = [], []
    for item in body.get("warnings") or []:
        if (body.get("_mcp", {}).get("repair") and isinstance(item, dict)
                and item.get("code") == "DUPLICATE_FIELD_SHORT_NAME"
                and item.get("selection_reason") == "same_binding"
                and item.get("affects_completeness") is False):
            # 已消解的同源字段提示保留在原始结果，不误报为业务缺失。
            continue
        if business_view and isinstance(item, dict) and item.get("affects_completeness") is False:
            advisories.append(_message(item))
            continue
        if isinstance(item, dict) and item.get("missing_dates"):
            notices.append("、".join(_cell(_date_text(v, compact=True)) for v in item["missing_dates"])
                           + " 缺少数据快照，缺失日期不能按零处理。")
        else:
            notices.append(_message(item))
    notices.extend(_message(item) for item in body.get("missing") or [])
    notices.extend(_message(item.get("error") or item) for item in body.get("errors") or [] if isinstance(item, dict))
    if body.get("coverage_notice"):
        notices.append(_message(body["coverage_notice"]))
    if notices:
        parts.append("未完成说明：" + "；".join(dict.fromkeys(v for v in notices if v)))
    elif partial:
        parts.append("未完成说明：结果不完整，服务端未提供具体缺失范围，不能视为全量结果。")
    if advisories:
        parts.append("数据提示：" + "；".join(dict.fromkeys(value for value in advisories if value)))
    issue = body.get("to_confirm")
    if status == "to_confirm" and isinstance(issue, dict) and issue.get("question"):
        parts.append("请说明：" + _cell(issue["question"]))
    elif status == "to_confirm" and body.get("next") == "stop":
        parts[0] = "状态：未完成"
        parts.append(_message(body.get("message")) or "必要信息仍未确定，本次已停止。")
    if body.get("grounding_form"):
        encoded = json.dumps([body["grounding_form"]], ensure_ascii=False).replace("`", "\\u0060")
        parts.append("```form\n" + encoded + "\n```")
    if analysis_part and not data_only:
        parts.append(analysis_part)
    if filter_rules:
        parts.append(filter_rules)
    return "\n\n".join(parts)


def model_payload(body):
    """模型接收回读、原始预览行及数据引用，不提供可重复照抄的展示正文。"""
    from .business_presentation import enabled, model_view
    body = model_view(body)
    keys = ("status", "next", "request_id", "readback", "to_confirm", "error", "warnings",
            "coverage_notice", "missing", "errors", "planned_query", "failure_explanation",
            "auto_downloaded", "auto_download_error", "file", "output_dir", "local_sha256",
            "artifact_truncated", "grain", "unit_verified", "snapshot_consistent",
            "business_date", "observation_dates", "data_version", "repair_basis")
    payload = {key: body[key] for key in keys if key in body}
    # filter_items 只供程序在答复末尾渲染筛选规则，不给 LLM 复述或总结。
    if isinstance(payload.get("readback"), dict):
        payload["readback"] = {key: value for key, value in payload["readback"].items()
                               if key != "filter_items"}
    # 新增 SQL 证据仅交给 V2.5，保留其他智能体原有的模型输入。
    if enabled(body):
        payload.update({key: body[key] for key in (
            "logical_sql", "execution_attempted", "result_available") if key in body})
    from .query_data_narrative import data_block_id, block_token
    block_id = data_block_id(body)
    payload.update(block_id=block_id, data_block_token=block_token(block_id))
    data = body.get("data")
    if isinstance(data, dict):
        payload["data"] = {key: data[key] for key in (
            "result_id", "columns", "row_count", "complete", "preview_truncated", "business_date") if key in data}
        # 分析和固定表格均使用工具 JSON 实际返回的全部行。
        payload["data"]["rows"] = data.get("rows", [])
    return payload


def _analysis_text(value, evidence, *, computed=False):
    """保留模型判断，数字须有数据依据；新增计算须有程序结果。"""
    if (not isinstance(value, str) or len(value) > 1500
            or re.search(r"[\x00-\x1f|`<>]|" + _MODEL_DATES, value)):
        return ""
    if not computed and re.search(r"(?:共|查到|返回)\s*\d|\d\s*(?:条|行)|计算得|求和|汇总得|"
                                  r"(?:合计|总计|平均值|占比)\s*(?:为|是|等于)", value):
        return ""
    return value.strip() if set(_NUMBER.findall(value)) <= set(_NUMBER.findall(evidence)) else ""


def _preview_analysis(value, body):
    """允许基于展示行的业务判断，数据引用限原值，不接纳新增统计。"""
    preview = _preview_data(body)
    if body.get("status") not in {"ok", "partial"} or not preview or not preview[1]:
        return ""
    return _analysis_text(value, "\n".join(_cell(cell) for row in preview[1] for cell in row))


def _general_analysis(value, history, entries):
    """综合判断直接基于查询结果；程序只为确有必要的新数值计算提供依据。"""
    computed = [row["result"] for row in history if isinstance(row, dict)
                and row.get("tool_name", "").rsplit("__", 1)[-1] == "py_exec"
                and getattr(row.get("result"), "status", None) == "Success"]
    evidence = [str((item.struct_rst or {}).get("stdout") or item.msg or "") for item in computed]
    for body in entries:
        preview = _preview_data(body)
        if body.get("status") in {"ok", "partial"} and preview:
            evidence.extend(_cell(cell) for row in preview[1] for cell in row)
    analysis = _analysis_text(value, "\n".join(evidence), computed=bool(computed)) if evidence else ""
    return _analysis_scope(analysis, entries)


def _explanations(content, entries):
    """接纳约定的模型补充，异常输出不能覆盖程序生成的数据。"""
    text = (content or "").strip()
    match = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    try:
        payload = json.loads(match.group(1) if match else text)
    except (ValueError, TypeError):
        return {}, ""
    if not isinstance(payload, dict):
        return {}, ""
    annotations = {}
    for item in payload.get("readbacks", []) if isinstance(payload.get("readbacks"), list) else []:
        if not isinstance(item, dict):
            continue
        index, explanation = item.get("query"), item.get("text")
        if type(index) is not int or not 1 <= index <= len(entries):
            continue
        body = entries[index - 1]
        annotation = annotations.setdefault(index, {})
        # 译名独立于口径文字校验，中文名称最终仍由表格渲染器逐字段验证。
        if isinstance(item.get("column_labels"), dict):
            annotation["column_labels"] = item["column_labels"]
        if isinstance(item.get("column_order"), dict):
            annotation["column_order"] = item["column_order"]
        annotation["preview_analysis"] = _preview_analysis(item.get("analysis"), body)
        # 筛选阈值和指标名称里的数字必须来自回读，结果数字和日期由固定展示负责。
        if (isinstance(explanation, str)
                and len(explanation) <= 1000 and not re.search(
                    r"[|`<>]|" + _MODEL_DATES + "|"
                    r"(?:共|合计|总计|查到|返回)\s*\d|\d\s*(?:条|行)|"
                    r"请.{0,8}(?:确认|选择|补充)|\b(?:WHERE|SELECT|readback|QuerySpec)\b",
                    explanation, re.I)):
            source = json.dumps(body.get("readback"), ensure_ascii=False)
            numbers = set(_NUMBER.findall(explanation))
            if numbers <= set(_NUMBER.findall(source)):
                annotation["readback"] = explanation.strip()
    analysis = payload.get("analysis")
    return annotations, analysis.strip() if isinstance(analysis, str) else ""


def assemble_reply(content, history):
    entries = query_entries(history)
    if not entries:
        return content
    from .query_data_narrative import assemble_narrative
    narrative = assemble_narrative(content, history)
    if narrative is not None:
        return narrative
    annotations, analysis = _explanations(content, entries)
    parts = []
    for index, body in enumerate(entries, 1):
        rendered = render_result(body, **annotations.get(index, {}))
        parts.append((f"查询 {index}\n\n" if len(entries) > 1 else "") + rendered)
    # 显式下载独立反馈，不能因固定查询表格替换正文而丢失下载的成功或失败状态。
    downloads = {}
    for row in history:
        if not isinstance(row, dict):
            continue
        body = getattr(row.get("result"), "struct_rst", row.get("result"))
        if not isinstance(body, dict):
            continue
        name = (body.get("_mcp") or {}).get("raw_name") or row.get("tool_name", "")
        if name != "download_data" and not name.endswith("__download_data"):
            continue
        arguments = row.get("arguments") or {}
        result_id = body.get("result_id") or (arguments.get("result_id") if isinstance(arguments, dict) else None)
        downloads[result_id] = body
    for body in downloads.values():
        if body.get("status") in {"ok", "partial"} and body.get("file"):
            parts.append("CSV 已下载" + ("（仅含已取得部分）" if body.get("complete") is False else "") + "。")
        else:
            parts.append("CSV 下载未完成：" + (_message(body.get("error")) or _message(body.get("message"))
                                               or "服务端未提供具体原因。"))
    # 综合分析不以调用 Python 为前提，不能替换任何程序生成的查询展示块。
    analysis = _general_analysis(analysis, history, entries)
    if analysis and entries[-1].get("status") != "to_confirm":
        label = "综合分析判断" if len(entries) > 1 else "分析判断"
        scope = "" if all(_full_result_shown(body) for body in entries) else "（基于本次展示结果）"
        parts.append("**" + label + scope + "**\n\n" + _cell(analysis))
    return "\n\n".join(parts)


def needs_model_annotations(content, history, *, include_translations=True):
    """检查数据交付缺口，可单独排除后续独立处理的字段译名。"""
    entries = query_entries(history)
    if not entries:
        return False
    from .query_data_narrative import narrative_issues
    issues = narrative_issues(content, history, include_translations=include_translations)
    if issues is not None:
        return bool(issues)
    annotations, analysis = _explanations(content, entries)
    analysis = _general_analysis(analysis, history, entries)
    for index, body in enumerate(entries, 1):
        if body.get("status") not in {"ok", "partial"}:
            continue
        preview = _preview_data(body)
        if not preview or not preview[1]:
            continue
        annotation = annotations.get(index, {})
        if not annotation.get("readback") or not (annotation.get("preview_analysis") or analysis):
            return True
        if not include_translations:
            continue
        columns = preview[0]
        keys = [_column_key(column) for column in columns]
        headers = _table_headers(columns, annotation.get("column_labels"))
        for column, key, header in zip(columns, keys, headers):
            original = _column_title(column)
            if (keys.count(key) == 1 and re.search(r"[a-zA-Z]", original)
                    and not _CHINESE.search(original) and header == original):
                return True
    return False
