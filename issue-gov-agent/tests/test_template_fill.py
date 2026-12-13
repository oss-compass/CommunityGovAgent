"""模型直接整理字段内容，程序保持模板结构与原有评估流程。"""

from copy import deepcopy
import unittest
from unittest.mock import patch

from markdown_it import MarkdownIt
import yaml

from issue_gov.checks.tools.compliance import assess, comment, fill, parse, run

TEMPLATE = {"name": "缺陷", "title": "[Bug] ", "body": [
    {"type": "textarea", "attributes": {"label": "现象", "placeholder": "请说明现象"},
     "validations": {"required": True}},
    {"type": "textarea", "attributes": {"label": "日志", "render": "text"}},
    {"type": "dropdown", "attributes": {"label": "环境", "options": ["Linux", "Windows"], "default": 1}},
    {"type": "checkboxes", "attributes": {"label": "确认", "options": [
        {"label": "已阅读说明", "required": True}, {"label": "同意公开日志"}]}},
    {"type": "textarea", "attributes": {"label": "复现步骤", "placeholder": "请填写步骤"},
     "validations": {"required": True}},
]}
BODY = "启动报错，版本 1.0。\n\n```text\nversion=2.0\n  error: failed\n```\n\n" \
       "使用 Linux。\n\n- [x] 已阅读说明\n- [ ] 同意公开日志\n\n" \
       "补充链接：[日志](https://example.org/log)，联系 @someone。"


def mapping():
    return {"template": "缺陷", "title": "启动失败", "fields": [
        {"field": "F2", "content": "```text\nversion=2.0\n  error: failed\n```"},
        {"field": "F1", "content": "启动报错，版本 1.0。"},
        {"field": "F3", "selections": ["Linux"]},
        {"field": "F4", "selections": ["已阅读说明"]},
    ], "remainder": "补充链接：[日志](https://example.org/log)，联系 @someone。"}


def fill_result(raw, template):
    """从实际模板渲染结果取得正文，供填充规则测试使用。"""
    rendered = "\n".join(comment._format_template(template))
    fences = [token.content for token in MarkdownIt("commonmark").parse(rendered) if token.type == "fence"]
    return fill.fill_template(raw, template, skeleton=fences[-1].removesuffix("\n"))


class TemplateFillTests(unittest.TestCase):
    def test_fills_in_template_order_and_keeps_unmapped_original_last(self):
        before = deepcopy(TEMPLATE)
        result = fill_result(mapping(), TEMPLATE)
        self.assertEqual(result["title"], "[Bug] 启动失败")
        text = result["body"]
        self.assertLess(text.index("### 现象"), text.index("启动报错"))
        self.assertLess(text.index("启动报错"), text.index("### 日志"))
        self.assertIn("```text\nversion=2.0\n  error: failed\n```", text)
        self.assertIn("\nLinux\n", text)
        self.assertNotIn("\nWindows\n", text)
        self.assertIn("- [x] 已阅读说明", text)
        self.assertIn("- [ ] 同意公开日志", text)
        self.assertIn("请填写步骤", text)
        self.assertLess(text.index("### 复现步骤"), text.index("### 其他原文内容"))
        self.assertIn("[日志](https://example.org/log)，联系 @someone", text)
        self.assertEqual(text.count("version=2.0"), 1)
        self.assertEqual(TEMPLATE, before)

    def test_no_choice_is_inferred_from_template_defaults(self):
        raw = {"template": "缺陷", "title": "启动失败", "fields": [], "remainder": "原文"}
        result = fill_result(raw, TEMPLATE)
        self.assertNotIn("\nWindows\n", result["body"])
        self.assertNotIn("- [x]", result["body"])
        self.assertIn("### 其他原文内容\n\n原文", result["body"])

    def test_inline_code_links_and_rewording_can_fill_separate_fields(self):
        # 原句包含行内代码和链接，整理结果无需逐字匹配或引用原文块编号。
        raw = {"template": "缺陷", "title": "启动失败", "fields": [
            {"field": "F1", "content": "`docs/example.md` 中的[链接](https://example.org)指向中文页面。"},
            {"field": "F5", "content": "打开英文文档，点击链接，进入中文页面。"},
        ], "remainder": "另有一个尚未归类的问题。"}
        text = fill_result(raw, TEMPLATE)["body"]
        self.assertIn("`docs/example.md`", text)
        self.assertIn("[链接](https://example.org)", text)
        self.assertLess(text.index("指向中文页面"), text.index("### 日志"))
        self.assertGreater(text.index("打开英文文档"), text.index("### 复现步骤"))
        self.assertTrue(text.endswith("另有一个尚未归类的问题。"))

    def test_semantic_confirmation_does_not_require_keyword_evidence(self):
        raw = {"template": "缺陷", "title": "启动失败", "fields": [{"field": "F4", "selections": ["已阅读说明"]}],
               "remainder": "已阅读说明，未见同类问题。"}
        text = fill_result(raw, TEMPLATE)["body"]
        self.assertIn("- [x] 已阅读说明", text)
        self.assertIn("已阅读说明，未见同类问题。", text)

    def test_invalid_output_structure_falls_back(self):
        bad = [None, [], {}, {"template": "其他", "fields": [], "remainder": ""},
               {"template": "缺陷", "title": "启动失败", "fields": {}},
               {"template": "缺陷", "title": "启动失败", "fields": [], "remainder": []}]
        invalid_fields = [[{"field": "F999", "content": "内容"}],
                          [{"field": "F1", "content": None}],
                          [{"field": "F1", "content": ["内容"]}],
                          [{"field": "F1", "content": "内容", "selections": ["Linux"]}],
                          [{"field": "F4", "selections": {}, "content": ""}],
                          [{"field": "F4", "selections": [{}]}],
                          [{"field": [], "content": "内容"}],
                          [{"field": "F1", "content": "甲"}, {"field": "F1", "content": "乙"}]]
        bad.extend({"template": "缺陷", "title": "启动失败", "fields": fields, "remainder": ""} for fields in invalid_fields)
        for value in bad:
            with self.subTest(value=value):
                self.assertIsNone(fill_result(value, TEMPLATE))

    def test_single_select_rejects_multiple_and_unknown_options(self):
        raw = {"template": "缺陷", "title": "启动失败", "fields": [{"field": "F3", "selections": ["Linux", "Windows"]}],
               "remainder": ""}
        self.assertIsNone(fill_result(raw, TEMPLATE))
        multiple = deepcopy(TEMPLATE)
        multiple["body"][2]["attributes"]["multiple"] = True
        self.assertIn("Linux、Windows", fill_result(raw, multiple)["body"])
        raw["fields"][0]["selections"] = ["macOS"]
        self.assertIsNone(fill_result(raw, multiple))

    def test_native_markdown_and_nested_yaml_keep_template_structure(self):
        skeleton = "## 填写内容\n\n### 现象\n<!-- 请说明 -->\n占位内容\n\n### 日志\n待填写\n\n## 使用说明\n保留说明\n"
        markdown = parse.parse_template("---\nname: 缺陷\ntitle: '[Bug] '\n---\n" + skeleton, "bug.md")
        nested = {"name": "缺陷", "title": "[Bug] ", "body": [
            {"type": "textarea", "attributes": {"label": "详情", "value": skeleton}}]}
        for template in (markdown, nested):
            with self.subTest(template=template):
                raw = {"template": "缺陷", "title": "启动失败", "fields": [{"field": "F1", "content": "启动报错"}], "remainder": ""}
                text = fill_result(raw, template)["body"]
                self.assertIn("## 填写内容", text)
                self.assertIn("<!-- 请说明 -->", text)
                self.assertIn("启动报错", text)
                self.assertNotIn("占位内容", text)
                self.assertIn("### 日志\n待填写", text)
                self.assertIn("## 使用说明\n保留说明", text)

    def test_long_content_and_reference_definitions_are_sent_to_model(self):
        body = "现象。\n\n```log\n" + "x" * 12000 + "\n```\n\n[报告][ref]\n\n[ref]: https://example.org/trace\n"
        payload = assess.review_payload("标题", body, [TEMPLATE], {"status": "no_match", "checks": []})
        self.assertEqual(payload["issue"]["body"], body)
        raw = {"template": "缺陷", "title": "启动失败", "fields": [{"field": "F1", "content": "现象。"}],
               "remainder": body.removeprefix("现象。\n\n")}
        text = fill_result(raw, TEMPLATE)["body"]
        self.assertIn("x" * 12000, text)
        self.assertIn("[ref]: https://example.org/trace", text)
        self.assertIn("[报告][ref]", text)

    def test_duplicate_labels_keep_distinct_fields(self):
        template = {"name": "重复", "body": [
            {"type": "textarea", "attributes": {"label": "内容"}},
            {"type": "textarea", "attributes": {"label": "内容"}}]}
        raw = {"template": "重复", "title": "原题", "fields": [
            {"field": "F1", "content": "第一段"}, {"field": "F2", "content": "第二段"}], "remainder": ""}
        text = fill_result(raw, template)["body"]
        self.assertEqual(text.count("### 内容"), 2)
        self.assertLess(text.index("第一段"), text.rindex("### 内容"))
        self.assertGreater(text.index("第二段"), text.rindex("### 内容"))

    def test_rendered_fields_and_formatted_labels_preserve_their_format(self):
        template = deepcopy(TEMPLATE)
        template["body"][1]["attributes"]["label"] = "**日志**"
        raw = {"template": "缺陷", "title": "启动失败", "fields": [{"field": "F2", "content": "error E42"}], "remainder": ""}
        text = fill_result(raw, template)["body"]
        self.assertIn("### **日志**", text)
        self.assertIn("```text\nerror E42\n```", text)
        self.assertIn("- [ ] 已阅读说明", text)

    def test_model_title_keeps_subject_tags_language_and_scope(self):
        for title in ("[QBMMV3] 建议调整 TilingData", "(en) fix links", "-1 is rejected"):
            with self.subTest(title=title):
                raw = {**mapping(), "title": title}
                self.assertEqual(fill_result(raw, TEMPLATE)["title"], "[Bug] " + title)
                no_prefix = {**TEMPLATE, "title": ""}
                self.assertEqual(fill_result(raw, no_prefix)["title"], title)

    def test_missing_or_invalid_model_title_falls_back(self):
        for value in (None, [], 123, "", "  ", "第一行\n第二行", "第一行\r第二行"):
            with self.subTest(value=value):
                self.assertIsNone(fill_result({**mapping(), "title": value}, TEMPLATE))
        raw = mapping()
        del raw["title"]
        self.assertIsNone(fill_result(raw, TEMPLATE))

    def test_copy_fences_cannot_be_closed_by_original_content(self):
        body = "````html\n</details>\n```\n````\n"
        raw = {"template": "缺陷", "title": "启动失败", "fields": [{"field": "F2", "content": body}], "remainder": ""}
        text = comment.format_decision({"comment_kind": "template", "comment_parts": {
            "template": "缺陷", "template_fill": raw}},
            templates=[TEMPLATE])
        fences = [token.content for token in MarkdownIt("commonmark").parse(text) if token.type == "fence"]
        self.assertEqual(len(fences), 2)
        self.assertIn(body.strip(), fences[1])


class FillFlowTests(unittest.TestCase):
    def analyze(self, raw, *, configured=True, title="启动失败", template=None):
        files = [{"filename": "bug.yml", "source": "bug.yml", "content": yaml.safe_dump(template or TEMPLATE)}]
        with patch.object(assess, "consult", return_value=raw) as model:
            result = run.analyze_issue(title, BODY, files, "key" if configured else "", "model",
                                       "https://example.org", repository="example/repo", number=1)
        return result, model

    def review(self):
        return {"template_fit": "wrong", "template": "缺陷", "reason": "应使用缺陷模板", "maintainer": None,
                "fields": [{"field": "复现步骤", "status": "absent", "evidence": [], "ask": "请填写复现步骤"}],
                "conflicts": [], "template_fill": mapping()}

    def test_one_assessment_call_fills_only_recommended_template(self):
        result, model = self.analyze(self.review())
        self.assertEqual(model.call_count, 1)
        self.assertEqual(result["summary"]["recommendation_status"], "recommended")
        self.assertTrue(result["publish_comment"])
        self.assertIn("展开以下模板，核对后复制标题和正文，并按下方提示补充、修改", result["comment"])
        self.assertIn("### 其他原文内容", result["comment"])
        self.assertIn("[Bug] 启动失败", result["comment"])
        self.assertIn("启动报错", result["comment"])
        self.assertIn("请填写复现步骤", result["comment"])
        payload = model.call_args.args[0]
        self.assertEqual(payload["issue"]["body"], BODY)
        self.assertEqual(payload["templates"][0]["fill_fields"], fill.fill_fields(TEMPLATE))

    def test_comment_copy_title_replaces_old_type_prefix(self):
        for title in ("[Bug]: 启动失败", "[Documentation|文档反馈]: 启动失败", "【需求】[Bug] 启动失败",
                      "【可靠性异常反馈】启动失败"):
            with self.subTest(title=title):
                result, model = self.analyze(self.review(), title=title,
                                             template={**TEMPLATE, "title": "[Bug-Report|缺陷反馈]: "})
                fences = [token.content for token in MarkdownIt("commonmark").parse(result["comment"])
                          if token.type == "fence"]
                self.assertEqual(fences[0], "[Bug-Report|缺陷反馈]: 启动失败\n")
                self.assertEqual(model.call_count, 1)
                self.assertEqual(model.call_args.args[0]["issue"]["title"], title)

    def test_missing_or_invalid_fill_keeps_original_template_and_verdict(self):
        for value in (None, {}, {"template": "缺陷", "fields": [{"field": "bad"}]},
                      {key: value for key, value in mapping().items() if key != "title"}):
            raw = self.review()
            raw["template_fill"] = value
            result, model = self.analyze(raw)
            self.assertEqual(model.call_count, 1)
            self.assertEqual(result["summary"]["label_verdict"], "failed")
            self.assertIn("展开以下模板，核对后复制标题和正文，并按下方提示补充、修改", result["comment"])
            self.assertIn("```text\n[Bug] \n```", result["comment"])
            self.assertNotIn("启动报错", result["comment"])

    def test_no_model_or_no_recommendation_does_not_fill(self):
        insufficient = {**self.review(), "template_fit": "insufficient_info", "template": None,
                        "fields": [], "conflicts": []}
        for raw, configured in ((self.review(), False), (insufficient, True),
                                ({**self.review(), "template_fit": "correct"}, True)):
            with self.subTest(configured=configured, fit=raw["template_fit"]):
                result, model = self.analyze(raw, configured=configured)
                self.assertEqual(model.call_count, int(configured))
                self.assertNotIn("### 其他原文内容", result["comment"])
                self.assertNotIn("启动报错", result["comment"])

    def test_filling_preserves_conflict_notice_and_both_versions(self):
        raw = self.review()
        payload = assess.review_payload("启动失败", BODY, [TEMPLATE], {"status": "no_match", "checks": []})
        segments = payload["issue"]["segments"]
        raw["conflicts"] = [{"kind": "version_env", "left": segments[0]["id"], "right": segments[1]["id"],
                             "note": "正文版本与日志版本不一致"}]
        result, _ = self.analyze(raw)
        self.assertIn("版本 1.0", result["comment"])
        self.assertIn("version=2.0", result["comment"])
        self.assertIn("前后描述不一致", result["comment"])
        self.assertIn("正文版本与日志版本不一致", result["comment"])


if __name__ == "__main__":
    unittest.main()
