"""render_plan_docx: the styled plan document renderer.

The output must clone the operator's reference plan doc (ISSUE-318): cover
block, metadata table with the Review-status accent, threadharbor-workspace-blue H1s,
Courier inline code, bullet/numbered lists, header rule and footer status
line. These tests pin the structure so the format cannot drift back into
a markdown dump — the failure the renderer exists to end.
"""

from __future__ import annotations

import io
import unittest
import zipfile
from xml.etree import ElementTree as ET

from threadharbor.docxplan import (
    DOCX_MIME,
    _Ctx,
    _parse_inline,
    _pipe_table,
    render_plan_docx,
)

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _render(md: str = "## Executive summary\nBody.", **kwargs) -> zipfile.ZipFile:
    defaults = dict(
        jira_key="ISSUE-397",
        title="Update Preparation Failure",
        review_status="Approved 2/2",
        meta_rows=[("Review status", "Approved 2/2"), ("Target branch", "beta")],
        body_markdown=md,
    )
    defaults.update(kwargs)
    return zipfile.ZipFile(io.BytesIO(render_plan_docx(**defaults)))


def _document(zf: zipfile.ZipFile) -> str:
    return zf.read("word/document.xml").decode()


class PackageTests(unittest.TestCase):
    def test_all_parts_are_well_formed_xml(self) -> None:
        zf = _render()
        self.assertIsNone(zf.testzip())
        for name in zf.namelist():
            if name.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(name))
        for part in (
            "[Content_Types].xml", "_rels/.rels", "docProps/core.xml",
            "word/document.xml", "word/_rels/document.xml.rels",
            "word/styles.xml", "word/numbering.xml", "word/fontTable.xml",
            "word/settings.xml", "word/footnotes.xml", "word/endnotes.xml",
            "word/header1.xml", "word/footer1.xml",
        ):
            self.assertIn(part, zf.namelist())

    def test_mime_constant_is_the_wordprocessing_docx_type(self) -> None:
        self.assertIn("wordprocessingml.document", DOCX_MIME)

    def test_header_names_the_ticket_and_footer_carries_status_and_page(self) -> None:
        zf = _render()
        header = zf.read("word/header1.xml").decode()
        footer = zf.read("word/footer1.xml").decode()
        self.assertIn("the configured service Engineering  |  ISSUE-397", header)
        self.assertIn("2557A7", header)  # blue rule under the header
        self.assertIn("Plan review status: Approved 2/2", footer)
        self.assertIn("PAGE", footer)

    def test_headerless_jira_key_falls_back_to_a_generic_header(self) -> None:
        zf = _render(jira_key="")
        self.assertIn("Implementation plan", zf.read("word/header1.xml").decode())


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload"


class DiagramEmbedTests(unittest.TestCase):
    """The plan diagram embeds in the document itself (the maintainer, 2026-08-21)."""

    def test_png_part_content_type_and_relationship(self) -> None:
        zf = _render(diagram_png=PNG_BYTES, diagram_px=(600, 400))
        self.assertIn("word/media/image1.png", zf.namelist())
        self.assertEqual(zf.read("word/media/image1.png"), PNG_BYTES)
        types = zf.read("[Content_Types].xml").decode()
        self.assertIn('Extension="png"', types)
        rels = zf.read("word/_rels/document.xml.rels").decode()
        self.assertIn('Id="rIdimg1"', rels)
        self.assertIn('Target="media/image1.png"', rels)
        for name in zf.namelist():
            if name.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(name))

    def test_inline_drawing_sits_between_meta_table_and_body(self) -> None:
        zf = _render("## Executive summary\nBODY-MARKER", diagram_png=PNG_BYTES,
                     diagram_px=(600, 400))
        document = _document(zf)
        self.assertIn("<w:drawing>", document)
        self.assertIn('r:embed="rIdimg1"', document)
        self.assertLess(document.index("<w:drawing>"), document.index("BODY-MARKER"))
        # 600px at 9525 EMU/px fits inside the 6.5in cap untouched; 400px
        # height scales 1:1 with it.
        self.assertIn('cx="5715000" cy="3810000"', document)

    def test_wide_diagram_caps_at_printable_width(self) -> None:
        zf = _render(diagram_png=PNG_BYTES, diagram_px=(2000, 1000))
        document = _document(zf)
        self.assertIn('cx="5943600" cy="2971800"', document)

    def test_missing_px_uses_a_safe_default(self) -> None:
        zf = _render(diagram_png=PNG_BYTES, diagram_px=None)
        document = _document(zf)
        self.assertIn("<w:drawing>", document)
        self.assertIn('cx="5943600"', document)  # 1200x800 default, capped

    def test_no_diagram_render_is_unchanged(self) -> None:
        zf = _render()
        self.assertNotIn("word/media/image1.png", zf.namelist())
        self.assertNotIn('Extension="png"', zf.read("[Content_Types].xml").decode())
        self.assertNotIn("rIdimg1", zf.read("word/_rels/document.xml.rels").decode())
        self.assertNotIn("<w:drawing>", _document(zf))

    def test_core_props_title_and_creator(self) -> None:
        core = _render().read("docProps/core.xml").decode()
        self.assertIn("ISSUE-397 Implementation Plan", core)
        self.assertIn("<dc:creator>ThreadHarbor</dc:creator>", core)


class CoverAndMetaTests(unittest.TestCase):
    def test_cover_block_matches_the_reference(self) -> None:
        doc = _document(_render())
        # Ticket line: bold threadharbor-workspace blue 12pt; title 21pt; gray subtitle.
        self.assertIn(">ISSUE-397<", doc.replace("</w:t>", "<").replace('<w:t xml:space="preserve">', ">"))
        self.assertIn('w:color w:val="2557A7"', doc)
        self.assertIn('w:sz w:val="42"', doc)
        self.assertIn("Implementation plan for human engineering approval", doc)
        self.assertIn('w:color w:val="5F6B7A"', doc)

    def test_no_jira_key_skips_the_ticket_line(self) -> None:
        doc = _document(_render(jira_key=""))
        self.assertNotIn('w:sz w:val="24"/></w:rPr><w:t xml:space="preserve">ISSUE', doc)

    def test_meta_table_review_status_gets_the_accent_fill(self) -> None:
        doc = _document(_render())
        self.assertIn("FFF4D6", doc)  # Review status label
        self.assertIn("F3F4F6", doc)  # other labels
        self.assertIn('w:color="D0D5DD"', doc)
        self.assertIn('<w:tblW w:type="dxa" w:w="9360"/>', doc)

    def test_meta_value_links_render_as_hyperlinks(self) -> None:
        zf = _render(meta_rows=[("Jira", "[ISSUE-397](https://example.atlassian.net/browse/ISSUE-397)")])
        rels = zf.read("word/_rels/document.xml.rels").decode()
        self.assertIn("https://example.atlassian.net/browse/ISSUE-397", rels)
        self.assertIn("<w:hyperlink", _document(zf))


class BlockTests(unittest.TestCase):
    def test_section_levels_shift_down_one_from_markdown(self) -> None:
        doc = _document(_render("## Section\n### Sub\n#### Deep\n# Stray"))
        self.assertEqual(doc.count('w:pStyle w:val="Heading1"'), 2)  # ## and stray #
        self.assertIn('w:pStyle w:val="Heading2"', doc)
        self.assertIn('w:pStyle w:val="Heading3"', doc)

    def test_h1_is_organization_blue_and_h2_is_dark(self) -> None:
        doc = _document(_render("## Blue\n### Dark"))
        h1 = doc.split('w:pStyle w:val="Heading1"')[1][:400]
        h2 = doc.split('w:pStyle w:val="Heading2"')[1][:400]
        self.assertIn('w:color w:val="2557A7"', h1)
        self.assertIn('w:color w:val="1F2937"', h2)

    def test_bullets_numbers_and_nesting(self) -> None:
        doc = _document(_render("- top\n  - nested\n1. first\n2. second"))
        self.assertIn('<w:numId w:val="2"/>', doc)  # bullets
        self.assertIn('<w:numId w:val="3"/>', doc)  # numbered
        self.assertIn('<w:ilvl w:val="1"/>', doc)  # nesting
        self.assertIn('w:pStyle w:val="ListParagraph"', doc)

    def test_code_fence_renders_courier_paragraphs(self) -> None:
        doc = _document(_render("```\nbash tests/run.sh\n\n./x --flag\n```"))
        self.assertIn("bash tests/run.sh", doc)
        self.assertIn("./x --flag", doc)
        self.assertIn('w:ascii="Courier New"', doc)

    def test_unclosed_fence_consumes_to_the_end(self) -> None:
        doc = _document(_render("```\norphan line"))
        self.assertIn("orphan line", doc)

    def test_important_lead_renders_red_and_bold(self) -> None:
        doc = _document(_render("Important: one objection is unresolved."))
        self.assertIn('w:color w:val="B42318"', doc)
        self.assertIn("Important: ", doc)

    def test_pipe_table_renders_with_header_shading(self) -> None:
        doc = _document(_render("| Check | Result |\n| --- | --- |\n| calls | blocked |"))
        self.assertIn("<w:tbl>", doc)
        self.assertIn(">Check<".replace(">", ""), doc)
        self.assertIn("blocked", doc)

    def test_separator_only_pipe_block_renders_nothing(self) -> None:
        self.assertEqual(_pipe_table(["| --- | --- |"], _Ctx()), "")

    def test_blank_lines_are_skipped(self) -> None:
        doc = _document(_render("\n\npara one\n\n\npara two\n"))
        self.assertIn("para one", doc)
        self.assertIn("para two", doc)

    def test_control_characters_are_stripped(self) -> None:
        doc = _document(_render("bad \x07bell and \x00nul"))
        self.assertIn("bad bell and nul", doc)


class InlineTests(unittest.TestCase):
    def test_all_token_kinds_parse(self) -> None:
        runs = _parse_inline(
            "see `code` and [label](https://a.example/x) and "
            "<https://b.example/y|slack label> and https://c.example/z "
            "plus **bold** and *ital*"
        )
        kinds = [(r.code, bool(r.link), r.bold, r.italic) for r in runs if r.text.strip()]
        self.assertIn((True, False, False, False), kinds)   # code
        self.assertIn((False, True, False, False), kinds)   # links
        self.assertIn((False, False, True, False), kinds)   # bold
        self.assertIn((False, False, False, True), kinds)   # italic
        labels = {r.text for r in runs if r.link}
        self.assertIn("label", labels)
        self.assertIn("slack label", labels)
        self.assertIn("https://c.example/z", labels)

    def test_slack_link_without_label_uses_the_url(self) -> None:
        runs = _parse_inline("<https://d.example/only|>")
        self.assertEqual(runs[0].text, "https://d.example/only")

    def test_hyperlink_rels_accumulate_with_unique_ids(self) -> None:
        ctx = _Ctx()
        first = ctx.hyperlink_rel("https://one.example")
        second = ctx.hyperlink_rel("https://two.example?a=1&b=2")
        self.assertNotEqual(first, second)
        self.assertIn("&amp;", ctx.rels[1])


if __name__ == "__main__":
    unittest.main()
