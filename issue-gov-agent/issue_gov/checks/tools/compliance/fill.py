"""按模板顺序渲染模型整理的字段内容，未归类内容放在末尾。"""

import re
from typing import Any

from markdown_it import MarkdownIt

from issue_gov.checks.tools.compliance.parse import _fields, _label
from issue_gov.checks.tools.compliance.rules import load_rules


def fill_fields(template: dict[str, Any]) -> list[dict[str, Any]]:
    """用稳定编号区分同名字段，顺序与模板的填写章节一致。"""
    return [{"id": f"F{index}", "label": field["attributes"]["label"], "type": field["type"],
             "description": field["attributes"].get("description", ""),
             "render": field["attributes"].get("render", ""),
             "placeholder": field["attributes"].get("placeholder", ""),
             "options": field["attributes"].get("options", []),
             "multiple": field["type"] == "checkboxes" or bool(field["attributes"].get("multiple"))}
            for index, field in enumerate(_fields(template), start=1)]


def _validate(raw: Any, template: dict) -> dict[str, dict] | None:
    """检查标题、字段和选项的格式；标题前缀识别与内容整理由模型判断。"""
    if not isinstance(raw, dict) or raw.get("template") != template["name"]:
        return None
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip() or "\n" in title or "\r" in title:
        return None
    supplied = raw.get("fields")
    if not isinstance(supplied, list) or not isinstance(raw.get("remainder"), str):
        return None
    fields = {item["id"]: item for item in fill_fields(template)}
    result = {}
    for item in supplied:
        if not isinstance(item, dict):
            return None
        field_id = item.get("field")
        if not isinstance(field_id, str) or field_id not in fields or field_id in result:
            return None
        field = fields[field_id]
        if field["type"] in {"input", "textarea"}:
            content = item.get("content")
            if not isinstance(content, str) or item.get("selections"):
                return None
            result[field_id] = {"content": content, "selected": []}
        else:
            selected = item.get("selections")
            options = {option if isinstance(option, str) else option["label"] for option in field["options"]}
            if (not isinstance(selected, list) or item.get("content")
                    or any(not isinstance(option, str) or option not in options for option in selected)):
                return None
            if field["type"] == "dropdown" and not field["multiple"] and len(set(selected)) > 1:
                return None
            result[field_id] = {"content": "", "selected": selected}
    return result


def _render_body(template: dict, assignments: dict[str, dict], remainder: str, skeleton: str) -> str | None:
    """把模型整理的内容写入模板章节，保留填写说明及代码展示格式。"""
    lines = skeleton.splitlines(keepends=True)
    tokens = MarkdownIt("commonmark").parse(skeleton)
    headings = [(token.map[0], token.map[1], _label(tokens[i + 1].content))
                for i, token in enumerate(tokens) if token.type == "heading_open" and token.level == 0]
    edits, cursor = [], 0
    for field in fill_fields(template):
        position = next((i for i in range(cursor, len(headings)) if headings[i][2] == _label(field["label"])), None)
        if position is None:
            return None
        cursor = position + 1
        line_start = headings[position][1]
        line_end = headings[cursor][0] if cursor < len(headings) else len(lines)
        assigned = assignments.get(field["id"], {"content": "", "selected": []})
        content, selected = assigned["content"], set(assigned["selected"])
        original = "".join(lines[line_start:line_end])
        if field["type"] in {"input", "textarea"}:
            if not content.strip():
                continue
            if field["render"] and not any(token.type in {"fence", "code_block"}
                                           for token in MarkdownIt("commonmark").parse(content)):
                fence = "`" * max(3, 1 + max((len(m[0]) for m in re.finditer(r"`+", content)), default=0))
                content = f"{fence}{field['render']}\n{content}\n{fence}"
        elif field["type"] == "dropdown":
            content = "、".join(option for option in field["options"] if option in selected)
        else:
            required_hint = load_rules().copy["checkbox_required"]
            content = "\n".join(f"- [{'x' if option['label'] in selected else ' '}] {option['label']}"
                                + (required_hint if option.get("required") else "") for option in field["options"])
        # 保留模板中的填写说明；被填写的示例正文由模型整理的内容替换。
        hints = re.findall(r"<!--[\s\S]*?-->", original)
        replacement = "\n" + "\n\n".join([*hints, content]).rstrip() + "\n\n"
        edits.append((line_start, line_end, replacement))
    for start, end, replacement in reversed(edits):
        lines[start:end] = [replacement]
    rendered = "".join(lines).rstrip()
    if remainder.strip():
        rendered += "\n\n### 其他原文内容\n\n" + remainder
    return rendered


def fill_template(raw: Any, template: dict, *, skeleton: str) -> dict[str, str] | None:
    """把现有 Issue 内容填入调用方生成的模板正文。

    Args:
        raw: 模型整理的不含类型前缀的标题、字段内容、选项和未归类内容。
        template: 推荐的已解析模板。
        skeleton: 已按推荐模板生成的可复制 Markdown 正文。
    Returns:
        填充后的 title 和 body；返回格式无效或无法对应模板章节时返回 None，
        由调用方保留原模板。
    """
    assignments = _validate(raw, template)
    if assignments is None:
        return None
    rendered = _render_body(template, assignments, raw["remainder"], skeleton)
    if rendered is None:
        return None
    title = " ".join(part for part in (template.get("title", "").strip(), raw["title"].strip()) if part)
    return {"title": title, "body": rendered}
