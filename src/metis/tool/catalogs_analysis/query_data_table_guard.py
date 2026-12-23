"""在填充真实数据块前清理模型自行绘制的查询表格。"""
from __future__ import annotations

import html
import re


_HTML_TABLE_TAG = re.compile(
    r"<\s*(/?)\s*(table|thead|tbody|tfoot|tr|th|td|caption|colgroup|col)\b[^>]*(?:>|$)", re.I)
_VERTICALS = str.maketrans({char: "|" for char in "｜│┃║¦￨"})


def _table_text(line):
    """只规范识别视图，原文偏移和未删除正文保持不变。"""
    text = html.unescape(line).translate(_VERTICALS)
    text = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", text)
    text = re.sub(r"\\([|`~])", r"\1", text)
    text = text.strip()
    while True:
        stripped = re.sub(r"^(?:>\s*|(?:[-+*]|\d+[.)])\s+)", "", text).lstrip()
        if stripped == text:
            return text
        text = stripped


def _cells(line):
    """宽松识别管道列，兼容转义、实体编码、全角符号和列表引用包装。"""
    text = _table_text(line)
    if "|" not in text:
        return None
    cells = [cell.strip() for cell in text.split("|")]
    if cells[0] == "":
        cells.pop(0)
    if cells and cells[-1] == "":
        cells.pop()
    return cells or [""]


def _tables(body):
    """按表格痕迹删除完整区域，允许残缺列行、替代边框、对齐文本和 HTML。"""
    from .query_data_narrative import _FENCE, _REFERENCE

    lines, offsets, offset = body.splitlines(keepends=True), [], 0
    texts = [_table_text(line) for line in lines]
    rows = [_cells(line) for line in lines]
    aligned = [re.split(r"\t+|[ \u00a0\u3000]{2,}", text) for text in texts]
    marked = [False] * len(lines)
    html_stack = []
    for index, line in enumerate(lines):
        offsets.append(offset)
        offset += len(line)
        text = texts[index]
        if rows[index] is not None:
            # 单个转义符号 A\|B 仍可作为正文；带边界或连续成行的转义管道按表格清理。
            marked[index] = (bool(re.search(r"(?<!\\)(?:\\\\)*[|｜│┃║¦￨]", html.unescape(line)))
                             or text.startswith("|") or text.endswith("|")
                             or any(0 <= other < len(rows) and rows[other] is not None
                                    for other in (index - 1, index + 1)))
        if ((text.count("+") >= 2 and re.fullmatch(r"[+\-=: \t]+", text)
             and re.search(r"[-=]{2}", text))
                or re.fullmatch(r"[┌┐└┘├┤┬┴┼╔╗╚╝╠╣╦╩╬┏┓┗┛┣┫┳┻╋─━═\s]+", text)
                and re.search(r"[─━═]{2}", text)):
            marked[index] = True
        if re.fullmatch(r"[:=\-]+(?:\s+[:=\-]+)+", text):
            marked[index] = True
        tags = list(_HTML_TABLE_TAG.finditer(text))
        if html_stack or tags:
            marked[index] = True
        for tag in tags:
            name = tag[2].lower()
            if tag[1]:
                if name in html_stack:
                    del html_stack[len(html_stack) - 1 - html_stack[::-1].index(name):]
            elif name != "col" and not tag[0].rstrip().endswith("/>"):
                html_stack.append(name)
    offsets.append(offset)

    # 简单表格可能只有空白对齐或分隔线；至少两行多列，或紧邻已有表格痕迹才接纳。
    for index, cells in enumerate(aligned):
        if len(cells) >= 2 and all(cells) and any(
                0 <= other < len(lines) and (len(aligned[other]) >= 2 or marked[other])
                for other in (index - 1, index + 1)):
            marked[index] = True
    for index, text in enumerate(texts):
        if re.fullmatch(r"[:=\-\s]{3,}", text) and text.strip() and any(
                0 <= other < len(lines) and marked[other] for other in (index - 1, index + 1)):
            marked[index] = True

    # 含表格的代码块移除围栏，包含说明的行仍保留；未闭合围栏也不能遮住真实数据引用。
    opening = None
    for index, text in enumerate(texts):
        fence = _FENCE.fullmatch(text)
        if not fence:
            continue
        if opening is None:
            opening = (index, fence)
        elif fence[1][0] == opening[1][1][0] and len(fence[1]) >= len(opening[1][1]) and not fence[2].strip():
            if any(marked[opening[0]:index + 1]):
                marked[opening[0]] = marked[index] = True
            opening = None
    if opening and any(marked[opening[0]:]):
        marked[opening[0]] = True

    # 同一连续区域从首个表格痕迹清到最后一个，连同断行的单元格一起删除。
    # 空行、围栏和真实数据引用是边界，避免跨段吞掉业务正文。
    start = 0
    for stop in range(len(lines) + 1):
        if (stop == len(lines) or not texts[stop] or _FENCE.fullmatch(texts[stop])
                or _REFERENCE.fullmatch(texts[stop])):
            hits = [position for position in range(start, stop) if marked[position]]
            if hits:
                marked[hits[0]:hits[-1] + 1] = [True] * (hits[-1] - hits[0] + 1)
            start = stop + 1

    index = 0
    while index < len(rows):
        if not marked[index]:
            index += 1
            continue
        end = index + 1
        while end < len(rows) and marked[end]:
            end += 1
        headers = next((rows[position] or aligned[position] for position in range(index, end)
                        if rows[position] is not None or len(aligned[position]) >= 2), [""])
        yield offsets[index], offsets[end], headers
        index = end


def _without_empty_fences(body):
    """表格删除后清除空代码块外壳，避免它吞掉随后填充的真实数据块。"""
    from .query_data_narrative import _FENCE, _REFERENCE

    lines, removed, index = body.splitlines(keepends=True), set(), 0
    while index < len(lines):
        opening = _FENCE.fullmatch(_table_text(lines[index]))
        if not opening:
            index += 1
            continue
        end = index + 1
        while end < len(lines):
            closing = _FENCE.fullmatch(_table_text(lines[end]))
            if (closing and closing[1][0] == opening[1][0]
                    and len(closing[1]) >= len(opening[1]) and not closing[2].strip()):
                break
            end += 1
        if all(not line.strip() or _REFERENCE.fullmatch(line.rstrip("\r\n"))
               for line in lines[index + 1:end]):
            removed.update(position for position in range(index, min(end + 1, len(lines)))
                           if not _REFERENCE.fullmatch(lines[position].rstrip("\r\n")))
        index = end + 1
    return "".join(line for index, line in enumerate(lines) if index not in removed)


def _header_key(value):
    text = html.unescape(value)
    text = re.sub(r"\\([\\|`*_\[\]{}~])", r"\1", text)
    text = re.sub(r"[*_`\s]", "", text).lower()
    return re.sub(r"[（(](?:人民币)?(?:元|万元|亿元|万|亿|%|％)[）)]$", "", text)


def _query_headers(source, annotation):
    from .query_data_presentation import _preview_data, _column_key, _column_title, _table_headers

    preview = _preview_data(source)
    if not preview:
        return []
    columns = preview[0]
    translated = _table_headers(columns, annotation.get("column_labels"))
    defaults = _table_headers(columns, {})
    return [{_header_key(name) for name in (_column_key(column), _column_title(column), label, default)}
            for column, label, default in zip(columns, translated, defaults)]


def _same_fields(headers, columns):
    """原查询的重排或部分列仍视为查询表格，不能靠改数值逃过替换。"""
    available = set(range(len(columns)))
    for header in headers:
        matches = [index for index in available if _header_key(header) in columns[index]]
        if len(matches) != 1:
            return False
        available.remove(matches[0])
    return True


def replace_model_tables(body, registry, annotations, history):
    """清掉手写查询表，唯一来源可原位补标记，其余缺失来源交由真实数据兜底。"""
    from .query_data_narrative import _references, block_token

    if not registry:
        return body, set()
    columns = {key: _query_headers(source, annotations.get(key, {})) for key, source in registry.items()}
    selected = {key for _, _, key in _references(body) if key in registry}
    pieces, end, required = [], 0, set()
    for start, stop, headers in _tables(body):
        matches = {key for key, fields in columns.items() if _same_fields(headers, fields)}
        pieces.append(body[end:start])
        if len(matches) == 1:
            key = next(iter(matches))
            # 仅在普通正文中恢复引用，代码块和引用段落里的表格直接删除后走结果兜底。
            if key not in selected and any(found == key for _, _, found in _references(
                    body[:start] + block_token(key) + "\n" + body[stop:])):
                pieces.append(block_token(key) + "\n\n")
                selected.add(key)
            elif key not in selected:
                required.add(key)
        else:
            # 同字段多来源不能猜对应关系，也不能删表后漏掉未引用的真实结果。
            required.update(matches or registry)
        end = stop
    pieces.append(body[end:])
    return _without_empty_fences("".join(pieces)), required
