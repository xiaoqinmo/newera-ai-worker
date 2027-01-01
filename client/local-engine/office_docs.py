"""在工作模式里生成 Word / PPT / Excel 文件（服务端生成字节，写入云电脑工作目录）。

只依赖 python-docx / python-pptx / xlsxwriter，不依赖 LibreOffice。
"""
import io
import os
import re
import datetime


def _s(v):
    return "" if v is None else str(v)


def _strip_emoji(text):
    try:
        return re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]", "", _s(text))
    except Exception:
        return _s(text)


# ------------------------------------------------------------------ DOCX
def _docx_set_run_font(run, name="Microsoft YaHei", size=None, bold=None, color=None):
    from docx.shared import Pt, RGBColor
    from docx.oxml.ns import qn
    run.font.name = name
    try:
        rpr = run._element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            from docx.oxml import OxmlElement
            rfonts = OxmlElement("w:rFonts")
            rpr.append(rfonts)
        rfonts.set(qn("w:eastAsia"), name)
    except Exception:
        pass
    if size:
        run.font.size = Pt(size)
    if bold is not None:
        run.bold = bold
    if color:
        run.font.color.rgb = RGBColor.from_string(color)


def _docx_p_border(paragraph, color="D7E3F4", size="6"):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    pPr = paragraph._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), size)
    bottom.set(qn("w:space"), "4")
    bottom.set(qn("w:color"), color)
    pbdr.append(bottom)
    pPr.append(pbdr)


def _docx_cell_shade(cell, color):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    tcPr.append(shd)


def _docx_add_table(doc, table_data):
    if not isinstance(table_data, dict):
        return
    headers = [_strip_emoji(h) for h in (table_data.get("headers") or [])]
    rows = [[_strip_emoji(c) for c in r] for r in (table_data.get("rows") or []) if isinstance(r, (list, tuple))]
    if not headers and rows:
        headers = rows.pop(0)
    ncols = max([len(headers)] + [len(r) for r in rows] + [0])
    if ncols <= 0:
        return
    t = doc.add_table(rows=len(rows) + (1 if headers else 0), cols=ncols)
    t.style = "Table Grid"
    t.autofit = True
    r0 = 0
    if headers:
        for i, h in enumerate(headers[:ncols]):
            cell = t.rows[0].cells[i]
            cell.text = ""
            p = cell.paragraphs[0]
            run = p.add_run(h)
            _docx_set_run_font(run, size=10, bold=True, color="FFFFFF")
            _docx_cell_shade(cell, "1F3A5F")
        r0 = 1
    for ri, row in enumerate(rows):
        for ci in range(ncols):
            val = row[ci] if ci < len(row) else ""
            cell = t.rows[ri + r0].cells[ci]
            cell.text = ""
            p = cell.paragraphs[0]
            run = p.add_run(_s(val))
            _docx_set_run_font(run, size=10, color="334155")
            if ri % 2 == 1:
                _docx_cell_shade(cell, "F5F8FC")
    doc.add_paragraph()


def _parse_markdown(md):
    """把简单 Markdown 转成 sections。"""
    sections = []
    cur = None
    lines = _s(md).splitlines()
    i = 0
    def _ensure():
        nonlocal cur
        if cur is None:
            cur = {"heading": "", "paragraphs": [], "bullets": []}
            sections.append(cur)
        return cur
    while i < len(lines):
        line = lines[i].rstrip()
        s = line.strip()
        if not s:
            i += 1
            continue
        m = re.match(r"^(#{1,3})\s+(.*)$", s)
        if m:
            cur = {"heading": m.group(2).strip(), "paragraphs": [], "bullets": []}
            sections.append(cur)
            i += 1
            continue
        if re.match(r"^[-*•]\s+", s):
            _ensure()["bullets"].append(re.sub(r"^[-*•]\s+", "", s))
            i += 1
            continue
        if re.match(r"^\d+[.、)]\s*", s):
            _ensure()["bullets"].append(s)
            i += 1
            continue
        if "|" in s and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", lines[i + 1]):
            headers = [c.strip() for c in s.strip("|").split("|")]
            rows = []
            j = i + 2
            while j < len(lines) and "|" in lines[j]:
                rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
                j += 1
            _ensure()["table"] = {"headers": headers, "rows": rows}
            i = j
            continue
        _ensure()["paragraphs"].append(s)
        i += 1
    return [x for x in sections if x.get("heading") or x.get("paragraphs") or x.get("bullets") or x.get("table")]


def build_docx(args):
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.enum.section import WD_SECTION
    title = _strip_emoji(args.get("title") or "未命名文档").strip() or "未命名文档"
    subtitle = _strip_emoji(args.get("subtitle") or "").strip()
    author = _strip_emoji(args.get("author") or "").strip()
    sections = args.get("sections")
    if not isinstance(sections, list) or not sections:
        sections = _parse_markdown(args.get("markdown") or args.get("content") or "")
    if not isinstance(sections, list):
        sections = []
    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = Cm(2.2); sec.bottom_margin = Cm(2.2)
    sec.left_margin = Cm(2.4); sec.right_margin = Cm(2.4)
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal.font.size = Pt(10.5)
    try:
        from docx.oxml.ns import qn
        normal.element.get_or_add_rPr()
        rf = normal.element.rPr.rFonts
        if rf is None:
            from docx.oxml import OxmlElement
            rf = OxmlElement("w:rFonts"); normal.element.rPr.append(rf)
        rf.set(qn("w:eastAsia"), "Microsoft YaHei")
    except Exception:
        pass
    # 标题
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(4)
    run = p.add_run(title)
    _docx_set_run_font(run, size=24, bold=True, color="13294B")
    if subtitle:
        p2 = doc.add_paragraph()
        p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p2.paragraph_format.space_after = Pt(4)
        r2 = p2.add_run(subtitle)
        _docx_set_run_font(r2, size=12, bold=False, color="5B6B82")
    meta = " · ".join([x for x in [author, datetime.date.today().strftime("%Y-%m-%d")] if x])
    if meta:
        p3 = doc.add_paragraph()
        p3.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p3.paragraph_format.space_after = Pt(14)
        r3 = p3.add_run(meta)
        _docx_set_run_font(r3, size=9.5, color="8A97A8")
    for idx, sec_data in enumerate(sections):
        if not isinstance(sec_data, dict):
            if _s(sec_data).strip():
                p = doc.add_paragraph()
                r = p.add_run(_strip_emoji(sec_data))
                _docx_set_run_font(r, size=10.5, color="1F2937")
            continue
        heading = _strip_emoji(sec_data.get("heading") or "").strip()
        if heading:
            hp = doc.add_paragraph()
            hp.paragraph_format.space_before = Pt(14)
            hp.paragraph_format.space_after = Pt(6)
            hr = hp.add_run(heading)
            _docx_set_run_font(hr, size=15, bold=True, color="1D4ED8")
            _docx_p_border(hp)
        for para in (sec_data.get("paragraphs") or []):
            txt = _strip_emoji(para).strip()
            if not txt:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.5
            p.paragraph_format.space_after = Pt(6)
            p.paragraph_format.first_line_indent = Cm(0)
            r = p.add_run(txt)
            _docx_set_run_font(r, size=10.5, color="1F2937")
        for b in (sec_data.get("bullets") or []):
            txt = _strip_emoji(b).strip()
            if not txt:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.75)
            p.paragraph_format.first_line_indent = Cm(-0.4)
            p.paragraph_format.line_spacing = 1.45
            p.paragraph_format.space_after = Pt(4)
            r = p.add_run("•  " + txt)
            _docx_set_run_font(r, size=10.5, color="1F2937")
        if isinstance(sec_data.get("table"), dict):
            _docx_add_table(doc, sec_data["table"])
        if sec_data.get("page_break") and idx < len(sections) - 1:
            doc.add_page_break()
    # 页脚
    try:
        footer = sec.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
        fr = footer.add_run("新启年AI · " + title)
        _docx_set_run_font(fr, size=8, color="94A3B8")
    except Exception:
        pass
    try:
        doc.core_properties.title = title
        doc.core_properties.author = author or "新启年AI"
    except Exception:
        pass
    bio = io.BytesIO()
    doc.save(bio)
    return bio.getvalue()


# ------------------------------------------------------------------ PPTX
_PPT_THEMES = {
    "blue": {"cover_bg": "0F2A5C", "cover_fg": "FFFFFF", "cover_sub": "BFDBFE",
             "bg": "FFFFFF", "fg": "0F172A", "muted": "64748B", "accent": "2563EB",
             "soft": "EFF6FF", "line": "DBEAFE", "dark": False},
    "dark": {"cover_bg": "060B14", "cover_fg": "F8FAFC", "cover_sub": "94A3B8",
             "bg": "0B1220", "fg": "F8FAFC", "muted": "94A3B8", "accent": "38BDF8",
             "soft": "111C33", "line": "1E293B", "dark": True},
    "green": {"cover_bg": "064E3B", "cover_fg": "ECFDF5", "cover_sub": "A7F3D0",
              "bg": "FFFFFF", "fg": "10241D", "muted": "55706A", "accent": "059669",
              "soft": "ECFDF5", "line": "D1FAE5", "dark": False},
    "orange": {"cover_bg": "7C2D12", "cover_fg": "FFF7ED", "cover_sub": "FED7AA",
               "bg": "FFFFFF", "fg": "29180F", "muted": "8A6A58", "accent": "EA580C",
               "soft": "FFF7ED", "line": "FFEDD5", "dark": False},
    "minimal": {"cover_bg": "171717", "cover_fg": "FAFAFA", "cover_sub": "D4D4D4",
                "bg": "FFFFFF", "fg": "171717", "muted": "6B7280", "accent": "171717",
                "soft": "F4F4F5", "line": "E4E4E7", "dark": False},
}


def _ppt_rgb(h):
    from pptx.dml.color import RGBColor
    h = (h or "000000").lstrip("#")
    return RGBColor(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _ppt_font(run, size, bold=False, color="000000", name="Microsoft YaHei"):
    from pptx.util import Pt
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.name = name
    run.font.color.rgb = _ppt_rgb(color)
    try:
        from pptx.oxml.ns import qn
        rPr = run._r.get_or_add_rPr()
        ea = rPr.find(qn("a:ea"))
        if ea is None:
            from lxml import etree
            ea = etree.SubElement(rPr, qn("a:ea"))
        ea.set("typeface", name)
    except Exception:
        pass


def _ppt_bg(slide, color):
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = _ppt_rgb(color)


def _ppt_rect(slide, x, y, w, h, color, line=None):
    from pptx.util import Inches, Pt
    from pptx.enum.shapes import MSO_SHAPE
    shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    shp.fill.solid()
    shp.fill.fore_color.rgb = _ppt_rgb(color)
    if line:
        shp.line.color.rgb = _ppt_rgb(line)
        shp.line.width = Pt(0.75)
    else:
        shp.line.fill.background()
    shp.shadow.inherit = False
    return shp


def _ppt_textbox(slide, x, y, w, h, anchor=None):
    from pptx.util import Inches
    from pptx.enum.text import MSO_ANCHOR
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = 0; tf.margin_right = 0; tf.margin_top = 0; tf.margin_bottom = 0
    if anchor:
        tf.vertical_anchor = anchor
    return tb, tf


def _ppt_bullets(slide, items, x, y, w, h, color, accent, size=18, numbered=False):
    from pptx.util import Pt
    items = [str(i).strip() for i in (items or []) if str(i).strip()]
    if not items:
        return
    if len(items) > 8:
        size = max(13, size - (len(items) - 8) * 0.8)
    tb, tf = _ppt_textbox(slide, x, y, w, h)
    first = True
    for idx, item in enumerate(items):
        p = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        p.space_after = Pt(10) if len(items) <= 6 else Pt(6)
        p.line_spacing = 1.2
        prefix = ("%d. " % (idx + 1)) if numbered else "•  "
        r0 = p.add_run()
        r0.text = prefix
        _ppt_font(r0, size, True, accent)
        r1 = p.add_run()
        r1.text = item
        _ppt_font(r1, size, False, color)


def _ppt_table(slide, table_data, x, y, w, h, theme):
    if not isinstance(table_data, dict):
        return
    headers = [str(h) for h in (table_data.get("headers") or [])]
    rows = [[str(c) for c in r] for r in (table_data.get("rows") or []) if isinstance(r, (list, tuple))]
    if not headers and rows:
        headers = rows.pop(0)
    ncols = max([len(headers)] + [len(r) for r in rows] + [0])
    if ncols <= 0:
        return
    nrows = len(rows) + (1 if headers else 0)
    if nrows <= 0:
        return
    from pptx.util import Inches, Pt
    gt = slide.shapes.add_table(nrows, ncols, Inches(x), Inches(y), Inches(w), Inches(h)).table
    try:
        gt.first_row = bool(headers)
    except Exception:
        pass
    ri0 = 0
    if headers:
        for ci in range(ncols):
            cell = gt.cell(0, ci)
            cell.fill.solid(); cell.fill.fore_color.rgb = _ppt_rgb(theme["accent"])
            cell.text = ""
            p = cell.text_frame.paragraphs[0]
            r = p.add_run(); r.text = headers[ci] if ci < len(headers) else ""
            _ppt_font(r, 12, True, "FFFFFF")
        ri0 = 1
    for ri, row in enumerate(rows):
        for ci in range(ncols):
            cell = gt.cell(ri + ri0, ci)
            cell.fill.solid()
            cell.fill.fore_color.rgb = _ppt_rgb(theme["soft"] if ri % 2 else ("FFFFFF" if not theme["dark"] else theme["bg"]))
            cell.text = ""
            p = cell.text_frame.paragraphs[0]
            val = row[ci] if ci < len(row) else ""
            r = p.add_run(); r.text = val
            _ppt_font(r, 11, False, theme["fg"])


def _ppt_header(slide, theme, title, page_no, total):
    from pptx.util import Inches
    _ppt_rect(slide, 0, 0, 13.333, 0.09, theme["accent"])
    tb, tf = _ppt_textbox(slide, 0.7, 0.38, 11.9, 0.95)
    p = tf.paragraphs[0]
    r = p.add_run(); r.text = _strip_emoji(title or "")
    _ppt_font(r, 27, True, theme["fg"])
    # 页码
    tb2, tf2 = _ppt_textbox(slide, 11.9, 6.95, 0.9, 0.3)
    p2 = tf2.paragraphs[0]
    p2.alignment = 3  # right
    r2 = p2.add_run(); r2.text = "%d / %d" % (page_no, total)
    _ppt_font(r2, 9, False, theme["muted"])


def build_pptx(args):
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from pptx.enum.text import PP_ALIGN
    from pptx.enum.shapes import MSO_SHAPE
    theme_key = str(args.get("theme") or "blue").strip().lower()
    theme = _PPT_THEMES.get(theme_key) or _PPT_THEMES["blue"]
    title = _strip_emoji(args.get("title") or "未命名演示").strip() or "未命名演示"
    subtitle = _strip_emoji(args.get("subtitle") or "").strip()
    author = _strip_emoji(args.get("author") or "").strip()
    slides_data = args.get("slides")
    if not isinstance(slides_data, list):
        slides_data = []
    if not slides_data:
        content = _s(args.get("content") or "").strip()
        if content:
            slides_data = [{"title": title, "bullets": [x.strip("-•* ") for x in content.splitlines() if x.strip()]}]
    slides_data = [s for s in slides_data if isinstance(s, dict)]
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]
    show_cover = args.get("cover", True) is not False
    total = len(slides_data) + (1 if show_cover else 0)
    page_no = 0
    # 封面
    if show_cover:
        page_no += 1
        slide = prs.slides.add_slide(blank)
        _ppt_bg(slide, theme["cover_bg"])
        # 装饰色块
        shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(0.22), Inches(7.5))
        shp.fill.solid(); shp.fill.fore_color.rgb = _ppt_rgb(theme["accent"]); shp.line.fill.background()
        tb, tf = _ppt_textbox(slide, 1.0, 2.1, 11.2, 1.9)
        p = tf.paragraphs[0]
        r = p.add_run(); r.text = title
        _ppt_font(r, 40 if len(title) <= 24 else 32, True, theme["cover_fg"])
        if subtitle:
            tb2, tf2 = _ppt_textbox(slide, 1.0, 4.25, 10.8, 1.1)
            p2 = tf2.paragraphs[0]
            r2 = p2.add_run(); r2.text = subtitle
            _ppt_font(r2, 19, False, theme["cover_sub"])
        meta = " · ".join([x for x in [author, datetime.date.today().strftime("%Y-%m-%d")] if x])
        if meta:
            tb3, tf3 = _ppt_textbox(slide, 1.0, 6.55, 10.8, 0.4)
            p3 = tf3.paragraphs[0]
            r3 = p3.add_run(); r3.text = meta
            _ppt_font(r3, 11, False, theme["cover_sub"])
        # 右下角小标记
        tb4, tf4 = _ppt_textbox(slide, 10.4, 6.55, 2.2, 0.4)
        p4 = tf4.paragraphs[0]; p4.alignment = PP_ALIGN.RIGHT
        r4 = p4.add_run(); r4.text = "NewEra AI"
        _ppt_font(r4, 10, True, theme["accent"])
    for s in slides_data:
        page_no += 1
        layout = str(s.get("layout") or "content").strip().lower()
        stitle = _strip_emoji(s.get("title") or "").strip()
        ssub = _strip_emoji(s.get("subtitle") or "").strip()
        slide = prs.slides.add_slide(blank)
        if layout == "section":
            _ppt_bg(slide, theme["cover_bg"])
            shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.9), Inches(3.1), Inches(0.8), Inches(0.09))
            shp.fill.solid(); shp.fill.fore_color.rgb = _ppt_rgb(theme["accent"]); shp.line.fill.background()
            tb, tf = _ppt_textbox(slide, 0.9, 2.1, 11.3, 0.9)
            p = tf.paragraphs[0]
            r = p.add_run(); r.text = stitle or ("第 %d 部分" % page_no)
            _ppt_font(r, 36, True, theme["cover_fg"])
            if ssub:
                tb2, tf2 = _ppt_textbox(slide, 0.9, 3.45, 11.2, 1.1)
                p2 = tf2.paragraphs[0]
                r2 = p2.add_run(); r2.text = ssub
                _ppt_font(r2, 17, False, theme["cover_sub"])
            if s.get("notes"):
                try:
                    slide.notes_slide.notes_text_frame.text = _strip_emoji(s.get("notes"))
                except Exception:
                    pass
            continue
        _ppt_bg(slide, theme["bg"])
        _ppt_header(slide, theme, stitle, page_no, total)
        top = 1.42
        if ssub:
            tb, tf = _ppt_textbox(slide, 0.72, 1.32, 11.8, 0.45)
            p = tf.paragraphs[0]
            r = p.add_run(); r.text = ssub
            _ppt_font(r, 13, False, theme["muted"])
            top = 1.88
        body_top = top
        if layout == "two_column":
            cols = []
            left = s.get("left") if isinstance(s.get("left"), dict) else None
            right = s.get("right") if isinstance(s.get("right"), dict) else None
            if left: cols.append(left)
            if right: cols.append(right)
            if not cols:
                items = [str(x) for x in (s.get("bullets") or []) if str(x).strip()]
                half = (len(items) + 1) // 2
                cols = [{"heading": "", "bullets": items[:half]}, {"heading": "", "bullets": items[half:]}]
            n = min(2, len(cols))
            colw = (11.9 - 0.35) / 2
            for ci in range(n):
                col = cols[ci]
                cx = 0.72 + ci * (colw + 0.35)
                card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(cx), Inches(body_top), Inches(colw), Inches(4.9))
                card.fill.solid(); card.fill.fore_color.rgb = _ppt_rgb(theme["soft"])
                card.line.color.rgb = _ppt_rgb(theme["line"]); card.line.width = Pt(1)
                card.shadow.inherit = False
                try:
                    card.adjustments[0] = 0.05
                except Exception:
                    pass
                if col.get("heading"):
                    tb, tf = _ppt_textbox(slide, cx + 0.3, body_top + 0.25, colw - 0.6, 0.5)
                    p = tf.paragraphs[0]
                    r = p.add_run(); r.text = _strip_emoji(col.get("heading"))
                    _ppt_font(r, 18, True, theme["accent"])
                _ppt_bullets(slide, col.get("bullets") or col.get("paragraphs") or [],
                             cx + 0.3, body_top + 0.95, colw - 0.6, 3.7,
                             theme["fg"], theme["accent"], size=16)
        elif isinstance(s.get("table"), dict):
            _ppt_table(slide, s["table"], 0.72, body_top + 0.05, 11.9, 4.8, theme)
        else:
            content_bottom = 6.8
            body_h = content_bottom - body_top
            bullets = s.get("bullets") or []
            paras = s.get("paragraphs") or []
            if bullets:
                _ppt_bullets(slide, bullets, 0.85, body_top + 0.08, 11.6, body_h * (0.62 if paras else 0.95),
                             theme["fg"], theme["accent"], size=19)
            if paras:
                y_para = body_top + 0.08 + (body_h * 0.62 if bullets else 0)
                tb, tf = _ppt_textbox(slide, 0.85, y_para, 11.6, body_h - (body_h * 0.62 if bullets else 0))
                first = True
                for para in paras:
                    txt = _strip_emoji(para).strip()
                    if not txt:
                        continue
                    p = tf.paragraphs[0] if first else tf.add_paragraph()
                    first = False
                    p.space_after = Pt(8); p.line_spacing = 1.3
                    r = p.add_run(); r.text = txt
                    _ppt_font(r, 16, False, theme["fg"])
        if s.get("notes"):
            try:
                slide.notes_slide.notes_text_frame.text = _strip_emoji(s.get("notes"))
            except Exception:
                pass
    try:
        prs.core_properties.title = title
        prs.core_properties.author = author or "新启年AI"
    except Exception:
        pass
    bio = io.BytesIO()
    prs.save(bio)
    return bio.getvalue()


# ------------------------------------------------------------------ XLSX
def _xlsx_sheet_name(name, used):
    base = re.sub(r"[\\/*?:\[\]]", " ", _s(name) or "Sheet").strip()[:31] or "Sheet"
    cand = base
    n = 2
    while cand.lower() in used:
        suffix = " (%d)" % n
        cand = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(cand.lower())
    return cand


def _norm_cols(cols):
    headers, keys, widths = [], [], []
    for c in cols or []:
        if isinstance(c, dict):
            label = _s(c.get("label") or c.get("name") or c.get("title") or c.get("key") or "")
            key = c.get("key") if c.get("key") is not None else label
            headers.append(label)
            keys.append(str(key))
            w = c.get("width")
            widths.append(int(w) if isinstance(w, (int, float)) and w > 0 else None)
        else:
            label = _s(c)
            headers.append(label)
            keys.append(label)
            widths.append(None)
    return headers, keys, widths


def _xlsx_disp_width(v):
    s = _s(v)
    w = 0
    for ch in s:
        w += 2 if ord(ch) > 127 else 1
    return w


def build_xlsx(args):
    import xlsxwriter
    bio = io.BytesIO()
    wb = xlsxwriter.Workbook(bio, {"in_memory": True})
    title = _strip_emoji(args.get("title") or "").strip()
    sheets = args.get("sheets")
    if not isinstance(sheets, list) or not sheets:
        sheets = [{
            "name": _s(args.get("sheet_name") or "Sheet1"),
            "columns": args.get("columns") or args.get("headers") or [],
            "rows": args.get("rows") or [],
            "widths": args.get("widths") or [],
        }]
    tmp_used = set()
    base_font = "Microsoft YaHei"
    fmt_header = wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#1F3A5F",
                                "border": 1, "border_color": "#1F3A5F", "align": "center",
                                "valign": "vcenter", "text_wrap": True, "font_name": base_font,
                                "font_size": 10.5})
    def _cell_fmt(row_i):
        return wb.add_format({"border": 1, "border_color": "#DCE3EC", "valign": "top",
                              "text_wrap": True, "font_name": base_font, "font_size": 10,
                              "bg_color": "#F7FAFD" if row_i % 2 == 1 else "#FFFFFF"})
    fmt_num = wb.add_format({"border": 1, "border_color": "#DCE3EC", "valign": "top",
                             "align": "right", "font_name": base_font, "font_size": 10,
                             "num_format": "#,##0.00"})
    fmt_int = wb.add_format({"border": 1, "border_color": "#DCE3EC", "valign": "top",
                             "align": "right", "font_name": base_font, "font_size": 10,
                             "num_format": "#,##0"})
    for sd in sheets:
        if not isinstance(sd, dict):
            continue
        sname = _xlsx_sheet_name(sd.get("name") or title or "Sheet1", tmp_used)
        ws = wb.add_worksheet(sname)
        try:
            ws.set_tab_color("#2563EB")
            ws.set_landscape()
            ws.set_paper(9)
        except Exception:
            pass
        headers, keys, widths = _norm_cols(sd.get("columns") or sd.get("headers") or [])
        rows = sd.get("rows") or []
        if not headers and rows:
            first = rows[0]
            if isinstance(first, dict):
                headers = [str(k) for k in first.keys()]
                keys = list(headers)
            elif isinstance(first, (list, tuple)):
                headers = [_s(c) for c in first]
                keys = list(headers)
                rows = rows[1:]
        if not headers and not rows:
            ws.write(0, 0, "（空表）", fmt_header)
            continue
        if not headers:
            headers = ["列 %d" % (i + 1) for i in range(max(len(r) if isinstance(r, (list, tuple)) else 1 for r in rows))]
            keys = list(headers)
        ncols = max(len(headers), 1)
        # 表头
        for ci, h in enumerate(headers):
            ws.write(0, ci, h, fmt_header)
        ws.set_row(0, 24)
        col_widths = []
        for ci in range(ncols):
            if ci < len(widths) and widths[ci]:
                col_widths.append(widths[ci])
            else:
                w = _xlsx_disp_width(headers[ci] if ci < len(headers) else "") + 4
                col_widths.append(max(10, min(42, w)))
        numeric_cols = [True] * ncols
        for ri, row in enumerate(rows):
            if isinstance(row, dict):
                vals = [row.get(keys[ci], row.get(headers[ci], "")) if ci < len(keys) else "" for ci in range(ncols)]
            elif isinstance(row, (list, tuple)):
                vals = [row[ci] if ci < len(row) else "" for ci in range(ncols)]
            else:
                vals = [row]
            for ci in range(ncols):
                v = vals[ci] if ci < len(vals) else ""
                if isinstance(v, bool):
                    ws.write_string(ri + 1, ci, "是" if v else "否", _cell_fmt(ri))
                    numeric_cols[ci] = False
                elif isinstance(v, (int, float)):
                    if isinstance(v, int) or float(v).is_integer():
                        ws.write_number(ri + 1, ci, int(v), fmt_int)
                    else:
                        ws.write_number(ri + 1, ci, float(v), fmt_num)
                    col_widths[ci] = min(42, max(col_widths[ci], len(str(v)) + 3))
                elif isinstance(v, str) and v.strip() and re.match(r"^-?\d+(\.\d+)?%?$", v.strip()):
                    ws.write_string(ri + 1, ci, v, _cell_fmt(ri))
                else:
                    txt = _strip_emoji(v)
                    ws.write_string(ri + 1, ci, txt, _cell_fmt(ri))
                    numeric_cols[ci] = False
                    col_widths[ci] = min(42, max(col_widths[ci], min(42, _xlsx_disp_width(txt) + 3)))
        for ci, w in enumerate(col_widths[:ncols]):
            try:
                ws.set_column(ci, ci, max(8, min(42, int(w))))
            except Exception:
                pass
        if rows:
            try:
                ws.autofilter(0, 0, len(rows), ncols - 1)
            except Exception:
                pass
        try:
            ws.freeze_panes(1, 0)
        except Exception:
            pass
    wb.close()
    return bio.getvalue()


BUILDERS = {
    "docx": build_docx,
    "pptx": build_pptx,
    "xlsx": build_xlsx,
}


def build(kind, args):
    fn = BUILDERS[kind]
    return fn(args or {})
