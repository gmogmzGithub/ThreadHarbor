"""Deterministic markdown -> styled .docx renderer for implementation plans.

The output clones the operator's reference plan document ("ISSUE-318
Implementation Plan", a raw .docx served through Drive's Office view) —
same cover block, metadata table, heading scale, bullet glyphs, Courier
inline code, header rule, and footer status line. Plan publishing has now
failed EIGHT reported times while any part of it was improvised, so the
whole visual layer is code: agents hand over markdown text and every byte
of styling comes from here.

Only ``word/document.xml``, the header/footer, rels, and doc properties are
generated; ``styles.xml``, ``numbering.xml``, ``fontTable.xml``,
``settings.xml`` and the footnote/endnote stubs are copied verbatim from the
reference file (see ``threadharbor/docxtpl/``), so the base typography cannot
drift from what the operator approved.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

TEMPLATE_DIR = Path(__file__).parent / "docxtpl"

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# Palette / metrics lifted from the reference document (half-points, dxa).
INK = "1F2937"
MUTED = "5F6B7A"
ACCENT = "2557A7"  # ThreadHarbor blue: ticket line, H1s, header rule
ALERT = "B42318"  # "Important:" lead-ins
CELL_BORDER = "D0D5DD"
LABEL_FILL = "F3F4F6"
STATUS_FILL = "FFF4D6"
TABLE_WIDTH = 9360
LABEL_WIDTH = 2520
MONO = "Courier New"

_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _clean(text: str) -> str:
    return _XML_BAD.sub("", text or "")


@dataclass
class _Run:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    color: str = ""
    link: str = ""


@dataclass
class _Ctx:
    rels: list[str] = field(default_factory=list)

    def hyperlink_rel(self, url: str) -> str:
        rid = f"rIdlink{len(self.rels) + 1}"
        self.rels.append(
            f'<Relationship Id="{rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f'Target="{escape(url, {chr(34): "&quot;"})}" TargetMode="External"/>'
        )
        return rid


_TOKEN_RE = re.compile(
    r"(?P<code>`[^`]+`)"
    r"|(?P<md>\[(?P<mdtext>[^\]]+)\]\((?P<mdurl>https?://[^\s)]+)\))"
    r"|(?P<slack><(?P<slurl>https?://[^|>]+)\|(?P<sltext>[^>]*)>)"
    r"|(?P<bare><?(?P<bareurl>https?://[^\s<>|]+)>?)"
    r"|(?P<bold>\*\*[^*]+\*\*)"
    r"|(?P<ital>(?<![\w*])\*[^*\n]+\*(?![\w*]))"
)


def _parse_inline(text: str) -> list[_Run]:
    """Markdown-subset inline parser (code, links, bold, italic).

    Slack-style ``<url|label>`` is accepted too: the writing agents live in
    Slack and slip into its syntax no matter what the contract says.
    """
    runs: list[_Run] = []
    pos = 0
    for m in _TOKEN_RE.finditer(text):
        if m.start() > pos:
            runs.append(_Run(text[pos : m.start()]))
        if m.group("code"):
            runs.append(_Run(m.group("code")[1:-1], code=True))
        elif m.group("md"):
            runs.append(_Run(m.group("mdtext"), link=m.group("mdurl")))
        elif m.group("slack"):
            label = m.group("sltext") or m.group("slurl")
            runs.append(_Run(label, link=m.group("slurl")))
        elif m.group("bare"):
            url = m.group("bareurl")
            runs.append(_Run(url, link=url))
        elif m.group("bold"):
            runs.append(_Run(m.group("bold")[2:-2], bold=True))
        elif m.group("ital"):
            runs.append(_Run(m.group("ital")[1:-1], italic=True))
        pos = m.end()
    if pos < len(text):
        runs.append(_Run(text[pos:]))
    return [r for r in runs if r.text]


def _rpr(run: _Run, *, size: int = 22, bold: bool | None = None, color: str = "") -> str:
    font = MONO if run.code else "Arial"
    b = run.bold if bold is None else bold
    chosen = run.color or color or INK
    style = '<w:rStyle w:val="Hyperlink"/>' if run.link else ""
    return (
        "<w:rPr>"
        f"{style}"
        f'<w:rFonts w:ascii="{font}" w:cs="{font}" w:eastAsia="{font}" w:hAnsi="{font}"/>'
        f"<w:b w:val=\"{'true' if b else 'false'}\"/>"
        f"<w:i w:val=\"{'true' if run.italic else 'false'}\"/>"
        + ("" if run.link else f'<w:color w:val="{chosen}"/>')
        + f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
        "</w:rPr>"
    )


def _emit_runs(runs: list[_Run], ctx: _Ctx, *, size: int = 22, color: str = "") -> str:
    parts: list[str] = []
    for run in runs:
        body = (
            f"{_rpr(run, size=size, color=color)}"
            f'<w:t xml:space="preserve">{escape(_clean(run.text))}</w:t>'
        )
        if run.link:
            rid = ctx.hyperlink_rel(run.link)
            parts.append(f'<w:hyperlink r:id="{rid}" w:history="1"><w:r>{body}</w:r></w:hyperlink>')
        else:
            parts.append(f"<w:r>{body}</w:r>")
    return "".join(parts)


def _para(
    inner: str,
    *,
    style: str = "",
    keep_next: bool = False,
    before: int = 0,
    after: int = 120,
    line: int = 300,
    num: tuple[int, int] | None = None,
) -> str:
    ppr = ""
    if style:
        ppr += f'<w:pStyle w:val="{style}"/>'
    if num is not None:
        ppr += f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>'
    if keep_next:
        ppr += "<w:keepNext/>"
    ppr += f'<w:spacing w:before="{before}" w:after="{after}" w:line="{line}"/>'
    return f"<w:p><w:pPr>{ppr}</w:pPr>{inner}</w:p>"


_LEAD_RE = re.compile(r"^(Important|Warning|Caution)(:\s*)(.*)$", re.DOTALL)


def _body_paragraph(text: str, ctx: _Ctx, *, num: tuple[int, int] | None = None) -> str:
    lead = _LEAD_RE.match(text)
    runs: list[_Run] = []
    if lead:
        runs.append(_Run(f"{lead.group(1)}{lead.group(2)}", bold=True, color=ALERT))
        text = lead.group(3)
    runs += _parse_inline(text)
    spacing = {"after": 90, "line": 280} if num else {"after": 120, "line": 300}
    style = "ListParagraph" if num else ""
    return _para(_emit_runs(runs, ctx), style=style, num=num, **spacing)


def _heading(text: str, level: int, ctx: _Ctx) -> str:
    # `# ` is the document title (consumed by the cover), so markdown `##`
    # is a SECTION — the reference's Heading1 — and each deeper level shifts
    # down one. A stray `# ` inside the body renders as a section too.
    spec = {
        1: ("Heading1", 32, ACCENT, 260),
        2: ("Heading2", 27, INK, 180),
        3: ("Heading3", 24, INK, 140),
    }[min(max(level - 1, 1), 3)]
    runs = [_Run(r.text, bold=True, italic=r.italic, code=r.code, link=r.link) for r in _parse_inline(text)]
    inner = _emit_runs(runs, ctx, size=spec[1], color=spec[2])
    return _para(inner, style=spec[0], keep_next=True, before=spec[3], after=120)


def _code_block(lines: list[str], ctx: _Ctx) -> str:
    out = []
    for line in lines:
        run = _Run(line or " ", code=True)
        out.append(_para(_emit_runs([run], ctx), after=40, line=280))
    return "".join(out)


def _cell(
    content: str,
    *,
    width: int,
    fill: str,
) -> str:
    borders = "".join(
        f'<w:{side} w:val="single" w:color="{CELL_BORDER}" w:sz="1"/>'
        for side in ("top", "left", "bottom", "right")
    )
    return (
        "<w:tc><w:tcPr>"
        f'<w:tcW w:type="dxa" w:w="{width}"/>'
        f"<w:tcBorders>{borders}</w:tcBorders>"
        f'<w:shd w:val="clear" w:fill="{fill}"/>'
        '<w:tcMar><w:top w:type="dxa" w:w="110"/><w:left w:type="dxa" w:w="140"/>'
        '<w:bottom w:type="dxa" w:w="110"/><w:right w:type="dxa" w:w="140"/></w:tcMar>'
        '<w:vAlign w:val="center"/>'
        f"</w:tcPr>{content}</w:tc>"
    )


def _table_shell(rows: str) -> str:
    borders = "".join(
        f'<w:{side} w:val="single" w:color="auto" w:sz="4"/>'
        for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    return (
        "<w:tbl><w:tblPr>"
        f'<w:tblW w:type="dxa" w:w="{TABLE_WIDTH}"/>'
        f"<w:tblBorders>{borders}</w:tblBorders>"
        f"</w:tblPr>{rows}</w:tbl>"
    )


def _meta_table(meta_rows: list[tuple[str, str]], ctx: _Ctx) -> str:
    rows = []
    for label, value in meta_rows:
        accent = label.strip().lower() == "review status"
        label_para = _para(
            _emit_runs([_Run(label, bold=True)], ctx), after=0, line=300
        )
        value_para = _para(_emit_runs(_parse_inline(value), ctx), after=0, line=300)
        rows.append(
            "<w:tr>"
            + _cell(label_para, width=LABEL_WIDTH, fill=STATUS_FILL if accent else LABEL_FILL)
            + _cell(value_para, width=TABLE_WIDTH - LABEL_WIDTH, fill="FFFFFF")
            + "</w:tr>"
        )
    return _table_shell("".join(rows))


def _pipe_table(lines: list[str], ctx: _Ctx) -> str:
    grid = []
    for line in lines:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells and all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
            continue  # markdown separator row
        grid.append(cells)
    if not grid:
        return ""
    cols = max(len(r) for r in grid)
    width = TABLE_WIDTH // cols
    rows = []
    for idx, cells in enumerate(grid):
        cells += [""] * (cols - len(cells))
        tcs = []
        for cell_text in cells:
            runs = _parse_inline(cell_text)
            if idx == 0:
                runs = [_Run(r.text, bold=True, italic=r.italic, code=r.code, link=r.link) for r in runs]
            tcs.append(
                _cell(
                    _para(_emit_runs(runs, ctx), after=0, line=300),
                    width=width,
                    fill=LABEL_FILL if idx == 0 else "FFFFFF",
                )
            )
        rows.append(f"<w:tr>{''.join(tcs)}</w:tr>")
    return _table_shell("".join(rows))


_BULLET_RE = re.compile(r"^(\s*)([-*•]|\d+\.)\s+(.*)$")


def _blocks(markdown_body: str, ctx: _Ctx) -> str:
    lines = _clean(markdown_body).replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            fence: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                fence.append(lines[i])
                i += 1
            i += 1  # closing fence
            out.append(_code_block(fence, ctx))
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            table_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i])
                i += 1
            out.append(_pipe_table(table_lines, ctx))
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if heading:
            out.append(_heading(heading.group(2).strip(), len(heading.group(1)), ctx))
            i += 1
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            level = 1 if len(bullet.group(1)) >= 2 else 0
            num_id = 3 if bullet.group(2).rstrip(".").isdigit() else 2
            out.append(_body_paragraph(bullet.group(3), ctx, num=(num_id, level)))
            i += 1
            continue
        out.append(_body_paragraph(stripped, ctx))
        i += 1
    return "".join(out)


def _cover(jira_key: str, title: str, ctx: _Ctx) -> str:
    parts = []
    if jira_key:
        parts.append(
            _para(_emit_runs([_Run(jira_key, bold=True, color=ACCENT)], ctx, size=24), after=120)
        )
    parts.append(_para(_emit_runs([_Run(title, bold=True)], ctx, size=42), after=120))
    parts.append(
        _para(
            _emit_runs([_Run("Implementation plan for human engineering approval", color=MUTED)], ctx, size=25),
            after=220,
        )
    )
    return "".join(parts)


_HEADER_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    "<w:p><w:pPr>"
    f'<w:pBdr><w:bottom w:val="single" w:color="{ACCENT}" w:sz="6" w:space="1"/></w:pBdr>'
    '<w:spacing w:after="80"/></w:pPr>'
    '<w:r><w:rPr><w:rFonts w:ascii="Arial" w:cs="Arial" w:eastAsia="Arial" w:hAnsi="Arial"/>'
    f'<w:color w:val="{MUTED}"/><w:sz w:val="18"/><w:szCs w:val="18"/></w:rPr>'
    '<w:t xml:space="preserve">the configured service Engineering  |  {ticket}</w:t></w:r></w:p></w:hdr>'
)

_FOOTER_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<w:p><w:pPr><w:tabs><w:tab w:val="right" w:pos="9026"/></w:tabs>'
    '<w:spacing w:before="80"/></w:pPr>'
    '<w:r><w:rPr><w:rFonts w:ascii="Arial" w:cs="Arial" w:eastAsia="Arial" w:hAnsi="Arial"/>'
    f'<w:color w:val="{MUTED}"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr>'
    '<w:t xml:space="preserve">Plan review status: {status}</w:t></w:r>'
    '<w:r><w:rPr><w:rFonts w:ascii="Arial" w:cs="Arial" w:eastAsia="Arial" w:hAnsi="Arial"/>'
    f'<w:color w:val="{MUTED}"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr>'
    '<w:t xml:space="preserve">\tPage </w:t></w:r>'
    '<w:r><w:rPr><w:rFonts w:ascii="Arial" w:cs="Arial" w:eastAsia="Arial" w:hAnsi="Arial"/>'
    f'<w:color w:val="{MUTED}"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr>'
    '<w:fldChar w:fldCharType="begin"/></w:r>'
    '<w:r><w:instrText xml:space="preserve">PAGE</w:instrText></w:r>'
    '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p></w:ftr>'
)

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default ContentType="application/vnd.openxmlformats-package.relationships+xml" Extension="rels"/>'
    '<Default ContentType="application/xml" Extension="xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml" PartName="/word/document.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml" PartName="/word/styles.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-package.core-properties+xml" PartName="/docProps/core.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml" PartName="/word/numbering.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml" PartName="/word/footnotes.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml" PartName="/word/endnotes.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml" PartName="/word/settings.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.fontTable+xml" PartName="/word/fontTable.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml" PartName="/word/header1.xml"/>'
    '<Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml" PartName="/word/footer1.xml"/>'
    "</Types>"
)

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
    "</Relationships>"
)

_STATIC_DOC_RELS = (
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/fontTable" Target="fontTable.xml"/>'
    '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>'
    '<Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>'
    '<Relationship Id="rId6" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>'
    '<Relationship Id="rId7" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
    '<Relationship Id="rId8" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
)

_SECT_PR = (
    "<w:sectPr>"
    '<w:headerReference w:type="default" r:id="rId7"/>'
    '<w:footerReference w:type="default" r:id="rId8"/>'
    '<w:pgSz w:w="12240" w:h="15840" w:orient="portrait"/>'
    '<w:pgMar w:top="1080" w:right="1440" w:bottom="1080" w:left="1440" w:header="540" w:footer="540" w:gutter="0"/>'
    "<w:pgNumType/>"
    '<w:docGrid w:linePitch="360"/>'
    "</w:sectPr>"
)

# Plan-diagram embedding: 6.5in printable width (12240 twips page minus the
# two 1440-twip margins) expressed in EMU. Pixels convert at 96dpi (9525 EMU
# per px); the image scales down to fit, never up past its native size.
_MAX_DIAGRAM_EMU = 5_943_600
_EMU_PER_PX = 9525
_PNG_CONTENT_TYPE = '<Default ContentType="image/png" Extension="png"/>'
_IMAGE_REL = (
    '<Relationship Id="rIdimg1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
    'Target="media/image1.png"/>'
)


def _diagram_paragraph(px: tuple[int, int] | None) -> str:
    """A centered inline-picture paragraph for the plan diagram."""
    width, height = px if px and px[0] > 0 and px[1] > 0 else (1200, 800)
    cx = min(width * _EMU_PER_PX, _MAX_DIAGRAM_EMU)
    cy = round(cx * height / width)
    return (
        '<w:p><w:pPr><w:jc w:val="center"/><w:spacing w:after="160"/></w:pPr>'
        "<w:r><w:drawing>"
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        '<wp:docPr id="1" name="Plan diagram" descr="Architecture/flow diagram of the plan"/>'
        "<a:graphic>"
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        "<pic:pic>"
        '<pic:nvPicPr><pic:cNvPr id="1" name="plan-diagram.png"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rIdimg1"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/>'
        f'<a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    )


def render_plan_docx(
    *,
    jira_key: str,
    title: str,
    review_status: str,
    meta_rows: list[tuple[str, str]],
    body_markdown: str,
    diagram_png: bytes | None = None,
    diagram_px: tuple[int, int] | None = None,
) -> bytes:
    """Render the full plan .docx and return its bytes.

    diagram_png (with its native pixel size in diagram_px) embeds the plan's
    architecture diagram as an inline picture between the metadata table and
    the body — the same PNG post_plan_diagram posts to the thread.
    """
    ctx = _Ctx()
    body = (
        _cover(jira_key, _clean(title), ctx)
        + _meta_table(meta_rows, ctx)
        + _para("", after=60)
        + (_diagram_paragraph(diagram_px) if diagram_png else "")
        + _blocks(body_markdown, ctx)
        + _SECT_PR
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f"<w:body>{body}</w:body></w:document>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + _STATIC_DOC_RELS
        + (_IMAGE_REL if diagram_png else "")
        + "".join(ctx.rels)
        + "</Relationships>"
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{escape(_clean(f'{jira_key} Implementation Plan'.strip()))}</dc:title>"
        "<dc:creator>ThreadHarbor</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
        "</cp:coreProperties>"
    )
    header = _HEADER_XML.replace("{ticket}", escape(_clean(jira_key or "Implementation plan")))
    footer = _FOOTER_XML.replace("{status}", escape(_clean(review_status)))

    content_types = _CONTENT_TYPES
    if diagram_png:
        content_types = content_types.replace("</Types>", _PNG_CONTENT_TYPE + "</Types>")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", _ROOT_RELS)
        zf.writestr("docProps/core.xml", core)
        zf.writestr("word/document.xml", document)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
        zf.writestr("word/header1.xml", header)
        zf.writestr("word/footer1.xml", footer)
        if diagram_png:
            zf.writestr("word/media/image1.png", diagram_png)
        for part in ("styles", "numbering", "fontTable", "settings", "footnotes", "endnotes"):
            zf.writestr(f"word/{part}.xml", (TEMPLATE_DIR / f"{part}.xml").read_bytes())
    return buffer.getvalue()
