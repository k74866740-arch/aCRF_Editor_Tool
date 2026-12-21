# ==============================================================================
#  aCRF Editor Tool - 核心依賴模組
# ==============================================================================
import os, sys, re, json, time, threading, webbrowser, http.server, html, socketserver, traceback, queue, tempfile, secrets
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

# 現代化 GUI 介面模組
import customtkinter as ctk
from tkinter import filedialog, messagebox

# ============================================================
# 1. XFDF 處理邏輯
# ============================================================

# ------------------------------------------------------------
# 1-0. XFDF 文字節點工具：只改 <contents> 與 rich text 的文字節點，不碰任何 XML 屬性
# ------------------------------------------------------------
# <contents> 必須完整比對標籤名稱，不可誤配 <contents-richtext>，也排除自我關閉標籤
_CONTENTS_RE = re.compile(r'(<contents(?:\s[^>]*)?(?<!/)>)(.*?)(</contents\s*>)', re.DOTALL | re.IGNORECASE)
_BODY_RE = re.compile(r'(<body\b[^>]*(?<!/)>)(.*?)(</body\s*>)', re.DOTALL | re.IGNORECASE)
_TAG_SPLIT_RE = re.compile(r'(<[^>]*>)')   # split 後：偶數索引為文字節點、奇數索引為標籤
_P_OPEN_RE = re.compile(r'<p(?:\s[^>]*)?(?<!/)>$', re.IGNORECASE)
_P_CLOSE_RE = re.compile(r'</p\s*>$', re.IGNORECASE)
_SPAN_OPEN_RE = re.compile(r'<span(?:\s[^>]*)?(?<!/)>$', re.IGNORECASE)


def _norm_nl(s):
    return (s or "").replace("\r\n", "\n").replace("\r", "\n")


def _xml_text_escape(s):
    # 跳脫 & < >，並保留 Acrobat 慣用的 \r 換行實體
    return xml_escape(s, {"\r": "&#13;"})


def _xml_attr_escape(s):
    return xml_escape(s, {'"': "&quot;"})


def _freetext_pattern(node_id=None, allow_self_closing=True):
    """產生定位 <freetext> 區塊的 regex；group(1) 為 name。ID 一律 re.escape。
    起始標籤必須真的包含 name；自我關閉標籤只吃到自己的 '/>'，不會吞掉下一個標註。"""
    name = re.escape(_xml_attr_escape(str(node_id))) if node_id is not None else r'[^"]*'
    tail = r'(?:/>|(?<!/)>.*?</freetext\s*>)' if allow_self_closing else r'(?<!/)>.*?</freetext\s*>'
    return re.compile(rf'<freetext\b(?=[^>]*\sname="({name})")[^>]*?{tail}', re.DOTALL | re.IGNORECASE)


def _join_richtext_paragraphs(para_texts):
    """rich text 段落正規化（解析端與存檔比對端共用）：
    Power PDF 會在 <span> 尾端帶 \\r/\\n，並在結尾多出只有換行的空 <p>，
    因此每段先移除 \\r 與 \\n，再去掉尾端純空白段落，最後以單一 \\n 串接。"""
    lines = [t.replace("\r", "").replace("\n", "") for t in para_texts]
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _richtext_body_text(body_node):
    """解析端（ElementTree）：段落規則與存檔端 _richtext_plain 共用 _join_richtext_paragraphs。"""
    paras = body_node.findall('.//{*}p')
    if paras:
        return _join_richtext_paragraphs("".join(p.itertext()) for p in paras)
    return "".join(body_node.itertext())


def _richtext_paragraphs(tokens):
    paras, current = [], None
    for i, tok in enumerate(tokens):
        if i % 2:
            if _P_OPEN_RE.match(tok):
                current = {"start": i, "texts": []}
            elif _P_CLOSE_RE.match(tok) and current is not None:
                current["end"] = i
                paras.append(current)
                current = None
        elif current is not None:
            current["texts"].append(i)
    return paras


def _richtext_plain(tokens, paras):
    """存檔端（字串）：與 _richtext_body_text 相同的串接規則。"""
    if paras:
        return _join_richtext_paragraphs("".join(html.unescape(tokens[i]) for i in p["texts"]) for p in paras)
    return "".join(html.unescape(tokens[i]) for i in range(0, len(tokens), 2))


def _pick_text_slot(tokens, text_idxs):
    # 優先放進第一個有字的節點；沒有字時放進第一個 <span> 內；再不行就放第一個文字位置
    for i in text_idxs:
        if tokens[i].strip():
            return i
    for i in text_idxs:
        if i > 0 and _SPAN_OPEN_RE.match(tokens[i - 1]):
            return i
    return text_idxs[0] if text_idxs else None


def _render_paragraph(tokens, para, line):
    texts = set(para["texts"])
    slot = _pick_text_slot(tokens, para["texts"])
    parts = []
    for i in range(para["start"], para["end"] + 1):
        if i == slot:
            parts.append(_xml_text_escape(line))
        elif i in texts and tokens[i].strip():
            parts.append("")
        else:
            parts.append(tokens[i])
    return "".join(parts)


def _rewrite_richtext(tokens, paras, new_text):
    """文字橫跨多個節點/段落時，依換行把新文字逐段寫回，保留原本的標籤與樣式結構。"""
    lines = _norm_nl(new_text).split("\n")
    out = list(tokens)
    if not paras:
        idxs = list(range(0, len(tokens), 2))
        slot = _pick_text_slot(tokens, idxs)
        for i in idxs:
            if i == slot:
                out[i] = _xml_text_escape("\n".join(lines))
            elif tokens[i].strip():
                out[i] = ""
        return "".join(out)

    for k, para in enumerate(paras):
        rendered = _render_paragraph(tokens, para, lines[k]) if k < len(lines) else ""  # 多餘段落移除
        for i in range(para["start"], para["end"] + 1):
            out[i] = ""
        out[para["start"]] = rendered

    if len(lines) > len(paras):
        # 行數多於段落：複製最後一段的結構接在後面
        last = paras[-1]
        sep = ""
        if len(paras) > 1:
            gap = "".join(tokens[paras[-2]["end"] + 1:last["start"]])
            if not gap.strip():
                sep = gap
        out[last["end"]] += "".join(sep + _render_paragraph(tokens, last, line) for line in lines[len(paras):])
    return "".join(out)


def _replace_contents(block, old, new_text, force):
    m = _CONTENTS_RE.search(block)
    if not m:
        return block, None
    cur = html.unescape(m.group(2))
    if old and old in cur:
        updated = cur.replace(old, new_text)
    elif force or _norm_nl(cur).strip() == _norm_nl(old):
        updated = new_text
    else:
        return block, False
    return block[:m.start(2)] + _xml_text_escape(updated) + block[m.end(2):], True


def _replace_richtext(block, old, new_text, force):
    m = _BODY_RE.search(block)
    if not m:
        return block, None
    tokens = _TAG_SPLIT_RE.split(m.group(2))
    new_inner = None
    if old:
        # 第一輪：所有包含舊文字的單一文字節點一併替換（每個節點只做一次 replace，不會連環展開）
        changed = False
        for i in range(0, len(tokens), 2):
            cur = html.unescape(tokens[i])
            if old in cur:
                tokens[i] = _xml_text_escape(cur.replace(old, new_text))
                changed = True
        if changed:
            new_inner = "".join(tokens)
    if new_inner is None:
        # 第二輪：文字橫跨多個 span / 段落時，以整段串接結果比對
        paras = _richtext_paragraphs(tokens)
        if force or _norm_nl(_richtext_plain(tokens, paras)).strip() == _norm_nl(old):
            new_inner = _rewrite_richtext(tokens, paras, new_text)
    if new_inner is None:
        return block, False
    return block[:m.start(2)] + new_inner + block[m.end(2):], True


def _replace_annotation_text(block, old_text, new_text, force=False):
    """以 origText 比對並替換文字。回傳 (新區塊, 是否完整套用)。
    force=True 用於複製物件：比對不到時直接覆寫文字節點。"""
    if new_text is None:
        return block, True
    old = (old_text or "").strip()
    if not force and _norm_nl(old) == _norm_nl(new_text).strip():
        return block, True  # 文字未變更
    block, c_status = _replace_contents(block, old, new_text, force)
    block, r_status = _replace_richtext(block, old, new_text, force)
    statuses = [s for s in (c_status, r_status) if s is not None]
    return block, bool(statuses) and all(statuses)


# ------------------------------------------------------------
# 1-0b. 欄位寫回工具：只改 dirty 欄位，其餘屬性與 CSS 原樣保留
# ------------------------------------------------------------
_DIRTY_FIELDS = ("text", "rect", "fontSize", "font", "isBold", "isDash", "color")
_CSS_VALUE = r'(?:&[#\w]+;|[^;"])*'


def _split_start_tag(block):
    end = block.find('>') + 1
    return block[:end], block[end:]


def _set_start_tag_attr(block, name, value):
    """只改寫 <freetext> 起始標籤上的屬性；不存在時補上（value 須已跳脫）。"""
    start, rest = _split_start_tag(block)
    pat = re.compile(r'(\s' + re.escape(name) + r'=")[^"]*(")')
    if pat.search(start):
        start = pat.sub(lambda m: m.group(1) + value + m.group(2), start, count=1)
    else:
        cut = len(start) - (2 if start.endswith('/>') else 1)
        start = f'{start[:cut]} {name}="{value}"{start[cut:]}'
    return start + rest


def _remove_start_tag_attr(block, name, value=None):
    start, rest = _split_start_tag(block)
    val = re.escape(value) if value is not None else '[^"]*'
    return re.sub(r'\s' + re.escape(name) + '="' + val + '"', '', start) + rest


def _set_css(style, prop, value, add):
    """設定 style 字串中的單一 CSS 屬性；add=False 時只更新既有宣告。"""
    pat = re.compile(r'(?<![\w-])' + re.escape(prop) + r'\s*:' + _CSS_VALUE, re.IGNORECASE)
    if pat.search(style):
        return pat.sub(lambda _m: f"{prop}:{value}", style)
    if not add:
        return style
    s = style.rstrip()
    return f"{s}{'' if not s or s.endswith(';') else ';'}{prop}:{value}"


def _set_tag_css(tag, prop, value, add):
    m = re.search(r'(\sstyle=")([^"]*)(")', tag)
    if m:
        return tag[:m.start(2)] + _set_css(m.group(2), prop, value, add) + tag[m.end(2):]
    if not add:
        return tag
    cut = len(tag) - (2 if tag.endswith('/>') else 1)
    return f'{tag[:cut]} style="{prop}:{value}"{tag[cut:]}'


def _apply_rich_style(block, prop, value):
    """在 rich text 的 <span>（沒有 span 時改 <body>）設定 CSS 屬性，不碰 <defaultstyle>。
    回傳 (新區塊, 是否有 rich text 可改)。"""
    m = _BODY_RE.search(block)
    if not m:
        return block, False
    tokens = _TAG_SPLIT_RE.split(m.group(2))
    spans = [i for i in range(1, len(tokens), 2) if _SPAN_OPEN_RE.match(tokens[i])]
    for i in spans:
        tokens[i] = _set_tag_css(tokens[i], prop, value, add=True)
    # 有 span 時 body / p 只更新既有宣告（維持繼承一致）；沒有 span 時由 body 帶入
    for i in range(1, len(tokens), 2):
        if _P_OPEN_RE.match(tokens[i]):
            tokens[i] = _set_tag_css(tokens[i], prop, value, add=False)
    body_tag = _set_tag_css(m.group(1), prop, value, add=not spans)
    return block[:m.start(1)] + body_tag + "".join(tokens) + block[m.start(3):], True


def _apply_dirty_fields(block, item, dirty, warnings, label):
    """依 dirty 標記改寫單一 freetext 區塊（文字另由 origText 比對處理）；未標記的欄位完全不動。"""
    if dirty.get("rect"):
        r = [float(v) for v in item['rect']]
        block = _set_start_tag_attr(block, "rect", f"{r[0]:.6f},{r[1]:.6f},{r[2]:.6f},{r[3]:.6f}")
    if dirty.get("color") and item.get("color"):
        block = _set_start_tag_attr(block, "color", _xml_attr_escape(str(item["color"])))
    if dirty.get("isDash"):
        if item.get("isDash"):
            block = _set_start_tag_attr(block, "dashes", "2,2")
            block = _set_start_tag_attr(block, "style", "dash")
        else:
            block = _remove_start_tag_attr(block, "style", "dash")
            block = _remove_start_tag_attr(block, "dashes")
    if dirty.get("fontSize") and item.get("fontSize") not in (None, ""):
        fs = float(item["fontSize"])
        block = re.sub(r'font-size:\s*\d+\.?\d*pt', f'font-size:{fs:.2f}pt', block)
        block = re.sub(r'(\d+\.?\d*)\s+Tf', f'{fs:.1f} Tf', block)
        body_m = _BODY_RE.search(block)
        if body_m and not re.search(r'font-size\s*:', body_m.group(1) + body_m.group(2), re.IGNORECASE):
            # rich text 完全沒有宣告字級（繼承 defaultstyle）時，依原結構補在 span（無 span 時在 body）
            block, _ = _apply_rich_style(block, "font-size", f"{fs:.2f}pt")
    if dirty.get("font"):
        name = re.sub(r'[\'"`;<>&\\]', '', str(item.get("font") or "")).strip()
        if name:
            block, ok = _apply_rich_style(block, "font-family", f"'{name}'")
            if not ok:
                warnings.append(f"{label}: 此標註沒有 rich text 樣式，字型修改未套用")
    if dirty.get("isBold"):
        bold = bool(item.get("isBold"))
        block, ok = _apply_rich_style(block, "font-weight", "bold" if bold else "normal")
        if not ok and bold:
            warnings.append(f"{label}: 此標註沒有 rich text 樣式，粗體修改未套用")
    return block


def _style_props(style):
    """把 CSS style 字串拆成 {屬性: 值}（屬性名轉小寫）。"""
    props = {}
    for part in (style or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            props[k.strip().lower()] = v.strip()
    return props


def _first_family(value):
    """font-family 清單取第一個字型名稱，去掉引號。"""
    return (value or "").split(",")[0].strip().strip("'\"").strip()


def _is_bold_weight(weight):
    w = (weight or "").strip().lower()
    return w in ("bold", "bolder") or (w.isdigit() and int(w) >= 600)


def _css_pt(value):
    """解析 CSS font-size（支援小數，如 10.0pt）；無法解析時回傳 None。"""
    m = re.match(r'\s*(\d+(?:\.\d+)?)\s*pt\b', value or "", re.IGNORECASE)
    return float(m.group(1)) if m else None


def _richtext_font_info(body_node, base=None):
    """依 CSS 繼承規則（defaultstyle → body → p → span）找出「實際有文字」的節點所用的樣式。
    沒有 <span> 時文字直接在 <p> 內，樣式則由 <p> / <body style> 繼承；base 為 <defaultstyle> 的預設值。
    回傳 (字型清單[依出現順序、不重複], 是否粗體, 是否有文字, 第一個有字節點的字級或 None)。"""
    base = base or {}
    fonts, state = [], {"bold": False, "text": False, "size": None}

    def note(fam, weight, size):
        if not state["text"]:
            state["size"] = size
        state["text"] = True
        if fam and fam not in fonts:
            fonts.append(fam)
        if _is_bold_weight(weight):
            state["bold"] = True

    def walk(el, fam, weight, size):
        props = _style_props(el.attrib.get("style"))
        fam = _first_family(props.get("font-family")) or fam
        weight = props.get("font-weight") or weight
        size = _css_pt(props.get("font-size")) or size
        if (el.text or "").strip():
            note(fam, weight, size)
        for child in el:
            walk(child, fam, weight, size)
            if (child.tail or "").strip():
                note(fam, weight, size)

    walk(body_node, base.get("family", ""), base.get("weight", ""), base.get("size"))
    return fonts, state["bold"], state["text"], state["size"]


def _defaultstyle_info(node):
    """讀取 <defaultstyle>（font-family / font-size / font-weight 或 font 簡寫）。"""
    ds = node.find('.//{*}defaultstyle')
    props = _style_props(ds.text if ds is not None else "")
    info = {"family": _first_family(props.get("font-family")),
            "size": _css_pt(props.get("font-size")),
            "weight": props.get("font-weight", "")}
    m = re.match(r'\s*(?:(bold|bolder|normal|[1-9]00)\s+)?(.+?)\s+(\d+(?:\.\d+)?)pt', props.get("font", ""), re.IGNORECASE)
    if m:
        info["family"] = info["family"] or _first_family(m.group(2))
        info["size"] = info["size"] or float(m.group(3))
        info["weight"] = info["weight"] or (m.group(1) or "")
    return info


def _defaultstyle_family(node):
    """沒有 rich text 文字時，退而讀取 <defaultstyle> 的 font-family 或 font 簡寫。"""
    return _defaultstyle_info(node)["family"]


class SaveRefused(Exception):
    """原始 XFDF 無法解析時拒絕存檔，避免以殘缺資料覆寫輸出檔。"""


_CLIP_MAX_LEN = 64 * 1024
_CLIP_STRIP_ATTRS = ("inreplyto", "irt", "replyType")
_POPUP_RE = re.compile(r'<popup\b[^>]*?(?:/>|(?<!/)>.*?</popup\s*>)', re.DOTALL | re.IGNORECASE)


def _clip_template(xml):
    """驗證跨 session 剪貼簿帶來的 <freetext> 原始區塊（不可信資料）；通過時回傳清理後的區塊，否則回傳 None。"""
    if not isinstance(xml, str) or not xml or len(xml) > _CLIP_MAX_LEN:
        return None
    block = xml.strip()
    if "<!" in block or "<?" in block:
        return None
    if not re.fullmatch(r'<freetext\b[^>]*(?<!/)>.*</freetext\s*>', block, re.DOTALL | re.IGNORECASE):
        return None
    try:
        root = ET.fromstring(f'<xfdf xmlns="http://adobe.com">{block}</xfdf>')
    except ET.ParseError:
        return None
    children = list(root)
    if len(children) != 1 or children[0].tag.split('}')[-1].lower() != "freetext":
        return None
    for attr in _CLIP_STRIP_ATTRS:
        block = _remove_start_tag_attr(block, attr)
    return _POPUP_RE.sub("", block)


def parse_xfdf_to_json(xfdf_path, report=None):
    """解析 XFDF 為前端 JSON。report（可選 dict）會被填入：
    fatal（整份檔案無法解析的原因或 None）、skipped（被略過的標註 name）、warnings。
    單一標註解析失敗只會略過該標註；存檔時被略過的原始節點會原樣保留。"""
    if report is None:
        report = {}
    report.update(fatal=None, skipped=[], warnings=[])
    if not os.path.exists(xfdf_path):
        report["fatal"] = f"XFDF 檔案不存在: {xfdf_path}"
        return []
    try:
        root = ET.parse(xfdf_path).getroot()
    except Exception as e:
        report["fatal"] = f"XFDF 解析失敗: {type(e).__name__}: {e}"
        print(report["fatal"])
        return []

    annots = []
    seen_names = set()
    for node in root.iter():
        tag_name = node.tag.split('}')[-1].lower()
        if tag_name == "freetext":
            annot_id = node.attrib.get('name')
            try:
                if not annot_id:
                    raise ValueError("缺少 name 屬性，無法安全回寫")
                if annot_id in seen_names:
                    raise ValueError("name 重複，僅載入第一個")
                seen_names.add(annot_id)
                r = [float(x) for x in node.attrib['rect'].split(',')]
                if len(r) != 4:
                    raise ValueError(f"rect 格式錯誤: {node.attrib['rect']}")
                page_idx = int(node.attrib.get('page', 0))

                node_xml = ET.tostring(node, encoding='unicode')

                # 字型、粗體、字級：依 span → p → body style → defaultstyle 的繼承順序解析（支援無 span 的結構）
                ds_info = _defaultstyle_info(node)
                body_node = node.find('.//{*}body')
                if body_node is not None:
                    # 字型的 defaultstyle 退回仍由下方 found_fonts 處理，避免與 rich text 字型混成 fontMixed
                    rich_base = {"size": ds_info["size"], "weight": ds_info["weight"]}
                    span_fonts, is_bold_in_xml, has_rich_text, rich_size = _richtext_font_info(body_node, rich_base)
                else:
                    span_fonts, is_bold_in_xml, has_rich_text, rich_size = [], False, False, None
                if not has_rich_text:
                    is_bold_in_xml = _is_bold_weight(ds_info["weight"])
                    # 沒有 rich text 文字時，才去看傳統 PDF 指令
                    da_node = node.find('.//{*}defaultappearance')
                    da = (da_node.text or "").lower() if da_node is not None else ""
                    if "bold" in da or "co-bd" in da:
                        is_bold_in_xml = True

                # 3. 字體大小：rich text（含繼承）→ defaultstyle → 最後才退回 defaultappearance 的 Tf
                font_size = rich_size or ds_info["size"]
                if font_size is None:
                    fs_match = re.search(r'(\d+\.?\d*)\s*Tf', node_xml)
                    font_size = float(fs_match.group(1)) if fs_match else 12.0

                # --- 3.5 字體樣式 (Font Family)：取有文字的 span 實際字型（含 CSS 繼承）---
                # 找不到時保留空值（前端顯示 Unknown）；多種字型以 " / " 串接並標記 fontMixed
                found_fonts = span_fonts or [f for f in [_defaultstyle_family(node)] if f]
                font_family = " / ".join(found_fonts)
                font_mixed = len(found_fonts) > 1
                # ------------------------------------------

                # --- 3.6 新增：動態抓取 MSG 2.0 規範的顏色與不透明度 ---
                # 抓取 color 屬性（如 #FFBE9B），若沒定義則預設為透明白色 #FFFFFF
                xfdf_color = node.attrib.get('color', '#FFFFFF')
                # 抓取 style 屬性（如 "dash"），若沒定義則預設為 "solid"
                border_style = node.attrib.get('style', 'solid')

                is_dash_in_xml = False
                if 'style="dash"' in node_xml or 'dashes="2,2"' in node_xml:
                    is_dash_in_xml = True

                # 同步維持你原本舊的 border_style 變數，做到完美的向下相容
                border_style = "dash" if is_dash_in_xml else "solid"

                # 4. 內容抓取
                text_content = ""
                content_node = node.find('.//{*}contents')
                if content_node is not None:
                    text_content = content_node.text or ""
                if not text_content and body_node is not None:
                    # 多段落以 \n 串接，與存檔端比對規則一致
                    text_content = _richtext_body_text(body_node)

                annots.append({
                    "id": annot_id, 
                    "page": page_idx, 
                    "rect": r, 
                    "type": tag_name, 
                    "text": text_content.strip(),
                    "origText": text_content.strip(),  # 載入時凍結、永不變動的原始文字（存檔比對基準）
                    "fontSize": font_size,
                    "font": font_family,       # 將抓到的字體傳給前端
                    "isBold": is_bold_in_xml,  # 💡 【關鍵傳遞】：將粗體 Boolean 狀態回傳給網頁
                    "color": xfdf_color,
                    "borderStyle": border_style,
                    "isDash": is_dash_in_xml,
                    "fontMixed": font_mixed    # 同一標註含多種字型（QC 視為字型不一致）
                })
            except Exception as e:
                label = annot_id or "(未命名)"
                msg = f"略過無法解析的標註 [{label}]: {type(e).__name__}: {e}"
                print(f"[警告] {msg}")
                report["skipped"].append(label)
                report["warnings"].append(msg)
    return annots
    
def save_json_to_xfdf(json_data, original_xfdf, output_xfdf):
    """成功時回傳警告清單 (list[str])；失敗時拋出例外，由 /save 轉成 HTTP 500。
    原始 XFDF 無法解析時拋出 SaveRefused（/save 轉成 HTTP 409，拒絕存檔）。
    既有標註只改寫前端 dirty 標記的欄位；缺少 dirty 的舊版資料視為全部欄位都要寫回。"""
    try:
        report = {}
        # 只有成功載入的標註才允許被修改或刪除；解析時被略過的節點原樣保留
        loaded_ids = {a["id"] for a in parse_xfdf_to_json(original_xfdf, report)}
        if report["fatal"]:
            raise SaveRefused(report["fatal"])
        with open(original_xfdf, 'r', encoding='utf-8') as f:
            content = f.read()
        # 保留未修改的原始內容：複製物件一律以原始母體為範範本，確保 origText 比對得到
        original_content = content
        warnings = []

        current_ids = {str(item['id']) for item in json_data}
        new_annotations_to_append = []  # 用來收集全新複製出來的物件

        for item in json_data:
            node_id = str(item['id'])
            label = f"P.{int(item.get('page', 0)) + 1} [{node_id}]"
            dirty = item.get('dirty')
            if not isinstance(dirty, dict):
                dirty = dict.fromkeys(_DIRTY_FIELDS, True)  # 舊版資料：全部欄位寫回
            # 文字比對基準：載入時凍結、永不變動的 origText（相容舊欄位 oldText）
            old_text = item.get('origText', item.get('oldText', None))
            new_text = item.get('text', None)

            # 1. 找出該 ID 的完整 freetext 區塊 (修改既有物件；ID 已 re.escape，支援自我關閉標籤)
            match = _freetext_pattern(node_id).search(content)

            if match:
                block = match.group(0)
                # 文字：以 origText 比對，只替換 <contents> 與 rich text 中符合的文字節點（不碰屬性、已跳脫）
                block, text_ok = _replace_annotation_text(block, old_text, new_text)
                if not text_ok:
                    warnings.append(f"{label}: 找不到原始文字「{(old_text or '').strip()}」，文字修改未套用")
                # 其他欄位：只改寫 dirty 欄位，其餘屬性與 CSS（含 defaultstyle）原樣保留
                block = _apply_dirty_fields(block, item, dirty, warnings, label)
                # 寫回主內容（以位置精準置換，避免同內容區塊被重複替換）
                content = content[:match.start()] + block + content[match.end():]

            elif node_id in loaded_ids:
                # 已載入卻定位不到：不可當成新物件複製一份，避免產生重複標註
                warnings.append(f"{label}: 在原始 XFDF 中定位不到此標註，修改未套用")

            else:
                # ============================================================
                # 複製物件：一律以「未修改」的原始母體區塊為範本，只替換 name，
                # 再寫入頁碼、時間與 dirty 欄位（位置與顏色一律寫入）
                # ============================================================
                source_id = item.get('sourceId', None)
                new_block = ""
                template_is_source = False  # True：範本就是母體標註，可用 origText 精準比對文字
                s_node = _xml_attr_escape(str(node_id))
                template = None

                # 0. 跨 session 貼上：優先採用剪貼簿帶來、且通過驗證的母體原始區塊
                src_xml = item.get('srcXml')
                if src_xml:
                    template = _clip_template(src_xml)
                    if template:
                        template_is_source = True
                    else:
                        warnings.append(f"{label}: 剪貼簿附帶的 XML 範本驗證失敗，改用原本範本邏輯")

                if template is None and source_id:
                    # 1. 從原始 XFDF 內容尋找母體標籤（ID 已 re.escape，排除自我關閉標籤）
                    tpl_match = _freetext_pattern(source_id, allow_self_closing=False).search(original_content)
                    if tpl_match:
                        template_is_source = True
                    else:
                        # 2. 找不到母體時借用第一個 freetext 當範本
                        tpl_match = _freetext_pattern(None, allow_self_closing=False).search(original_content)
                    if tpl_match:
                        template = tpl_match.group(0)

                if template:
                    # 3. 只改寫起始標籤內的 name（Unique ID）
                    new_block = _set_start_tag_attr(template, "name", s_node)

                if new_block:
                    if new_text is not None:
                        # 範本為母體：以 origText 比對替換，對不到時整段覆寫；範本不是母體時直接整段覆寫
                        new_block, _ = _replace_annotation_text(
                            new_block, old_text if template_is_source else "", new_text, force=True)
                    # 範本為母體：沿用母體樣式，只寫回 dirty 欄位（位置與顏色一律寫入）；
                    # 範本不是母體：樣式來自別的標註，全部欄位依前端值寫入
                    copy_dirty = (dict(dirty, rect=True, color=True) if template_is_source
                                  else dict.fromkeys(_DIRTY_FIELDS, True))
                else:
                    # 4. 安全兜底（找不到任何可用範本時才啟用）：全部欄位依前端值寫入
                    safe_text = _xml_text_escape(new_text or "")
                    new_block = (
                        f'<freetext rect="0,0,0,0" creationdate="" name="{s_node}" opacity="1" color="#FFFFAA" flags="print" '
                        f'date="" title="User" subject="Text Box" rotation="0" page="0" width="1" head="None" '
                        f'fringe="0.000000,0.000000,0.000000,0.000000"><contents-richtext>'
                        f'<body xmlns="http://www.w3.org/1999/xhtml" xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/" '
                        f'xfa:APIVersion="Acrobat:7.0.0" xfa:spec="2.0.2" style="font-size:12.00pt;font-family:\'Helvetica\'">'
                        f'<p><span style="text-decoration:;font-weight:normal;font-style:normal;font-family:\'Arial\'">{safe_text}</span></p>'
                        f'</body></contents-richtext><defaultappearance>0.000000 0.000000 0.000000 rg /Helv 12.0 Tf</defaultappearance>'
                        f'<defaultstyle>text-decoration:;font-size:12.00pt;font-family:\'Helvetica\'</defaultstyle></freetext>'
                    )
                    copy_dirty = dict.fromkeys(_DIRTY_FIELDS, True)

                new_block = _set_start_tag_attr(new_block, "page", str(int(item.get('page', 0))))
                new_block = _set_start_tag_attr(new_block, "date", f"D:{time.strftime('%Y%m%d%H%M%S')}+08'00'")
                new_block = _apply_dirty_fields(new_block, item, copy_dirty, warnings, label)
                new_annotations_to_append.append(new_block)

        # 2. 刪除邏輯：只刪「成功載入、且已不在前端清單」的標註；每個 ID 只刪第一個（與載入規則一致）
        removed = set()

        def _drop(m):
            f_id = html.unescape(m.group(1))
            if f_id in loaded_ids and f_id not in current_ids and f_id not in removed:
                removed.add(f_id)
                return ""
            return m.group(0)

        content = _freetext_pattern(None).sub(_drop, content)

        if new_annotations_to_append:
            combined_new_blocks = "\n".join(new_annotations_to_append)
            if "</annots>" in content:
                content = content.replace("</annots>", f"{combined_new_blocks}\n</annots>")
            elif "</xfdf>" in content:
                content = content.replace("</xfdf>", f"<annots>\n{combined_new_blocks}\n</annots>\n</xfdf>")

        with open(output_xfdf, 'w', encoding='utf-8') as f:
            f.write(content)
        return warnings
    except Exception as e:
        print(f"儲存異常: {e}")
        raise  # 交由 /save 回傳 HTTP 409/500 與錯誤原因，不再默默回報成功

# ============================================================
# 2. HTML 模板
# ============================================================
HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>aCRF Editor</title>
    <style>
        body { margin: 0; background: #222; color: white; font-family: sans-serif; overflow: hidden; display: flex; flex-direction: column; height: 100vh; }
        #toolbar { height: 50px; background: #111; display: flex; align-items: center; padding: 0 20px; border-bottom: 1px solid #444; gap: 15px; }
        #main { 
            display: flex; 
            flex: 1; 
            overflow: hidden; 
            height: calc(100vh - 50px); /* 扣掉頂部 toolbar 的高度 */
        }
        #viewer { 
            flex: 1; 
            overflow: auto; 
            background: #444; 
            display: block; 
            position: relative; 
            padding: 20px; 
            box-sizing: border-box; 
        }
        #side-panel { width: 280px; background: #2a2a2a; border-left: 5px solid #444; padding: 5px; display: flex; flex-direction: column; gap: 0px; }
        #canvas-wrapper { 
            position: relative; 
            margin: 0 auto; 
            box-shadow: 0 0 15px black; 
            transform-origin: top left !important;
            display: block;
            width: fit-content; 
            user-select: none;
            -webkit-user-select: none;
        }

        /* 書籤項目樣式 */
        .bookmark-item {
            padding: 5px 8px;
            cursor: pointer;
            border-radius: 4px;
            transition: background 0.2s;
            word-break: break-word;
            display: block;
        }
        .bookmark-item:hover {
            background: #3d3d3d;
            color: #fff;
        }
        /* 依據階層自動縮排 */
        .bm-level-0 { padding-left: 5px; font-weight: bold; color: #eee; }
        .bm-level-1 { padding-left: 20px; font-size: 12px; color: #ccc; }
        .bm-level-2 { padding-left: 35px; font-size: 12px; color: #aaa; }
        .bm-level-3 { padding-left: 50px; font-size: 11px; color: #888; }

        canvas { 
            display: block; 
            background: white; 
            transform-origin: top left !important;
            user-select: none;
            -webkit-user-select: none;
        }
        #layer { position: absolute; top: 0; left: 0; width:100%; height:100%; pointer-events: auto; z-index: 500; user-select: none; -webkit-user-select: none; }
        .annot-box { position: absolute; border: 2px solid red; background: rgba(255,0,0,0.1); cursor: move; pointer-events: auto; box-sizing: border-box; user-select: none; -webkit-user-select: none; }
        .annot-box.selected { border: 2px solid #00ff00; background: rgba(0,255,0,0.15); z-index: 1000 !important; }
        .resizer { width: 8px; height: 8px; background: #00ff00; position: absolute; right: -4px; bottom: -4px; cursor: nwse-resize; z-index: 1001; display: none; border-radius: 50%; border: 1px solid white; box-shadow: 0 0 4px rgba(0,0,0,0.5); }
        .annot-box.selected .resizer { display: block; }
        #marquee { position: absolute; border: 1px dashed #3498db; background: rgba(52,152,219,0.2); pointer-events: none; display: none; z-index: 2000; }
        .prop-group { display: flex; flex-direction: column; gap: 5px; }
        input { background: #444; border: 1px solid #666; color: white; padding: 8px; width: 100%; box-sizing: border-box; }
        #txt_info { background: #111; color: #0f0; padding: 10px; font-weight: bold; border: 1px solid #444; min-height: 20px; word-break: break-all; border-radius: 4px; font-size: 14px; }
        button { cursor: pointer; padding: 10px; background: #444; color: white; border: 1px solid #666; width: 100%; }
        button:hover { background: #555; }
        .btn-row { display: flex; gap: 5px; width: 100%; }
        .btn-row > div, .btn-row button { flex: 1; }
        #msg { margin-left: auto; color: #0f0; transition: color 0.3s; }
        /* 左側搜尋面板：加入捲動條 */
        #search-panel { 
            width: 200px; 
            background: #2a2a2a; 
            border-right: 1px solid #444; 
            display: flex; 
            flex-direction: column; 
            padding: 12px; 
            gap: 10px;
            overflow-y: auto; /* 重點：內容過長時顯示捲動條 */
        }

        /* 右側屬性面板：加入捲動條 */
        #side-panel { 
            width: 250px; 
            background: #2a2a2a; 
            border-left: 1px solid #444; 
            padding: 12px; 
            display: flex; 
            flex-direction: column; 
            gap: 8px; 
            overflow-y: auto; /* 重點：內容過長時顯示捲動條 */
        }

        /* 讓捲動條外觀好看一點 (選配) */

        /* 重疊警告樣式：使用橙色虛線外框 */
        .annot-box.overlap-warning {
            border: 2px dashed #ffc107 !important;
            background: rgba(255, 193, 7, 0.2) !important;
        }
        /* 如果同時被選中且重疊，保留選中樣式但疊加警告感 */
        .annot-box.selected.overlap-warning {
            border-color: #00ff00 !important;
            box-shadow: 0 0 10px #ffc107;
        }

        /* 側邊欄標題 */
        #side-panel h3 { 
            font-size: 16px; 
            margin-bottom: 4px; 
            color: #ddd; 
        }
        #search-panel h3 { 
            font-size: 16px; 
            margin-bottom: 4px; 
            color: #ddd; 
        }
        /* 欄位名稱 (Label) */
        .prop-group label { 
            font-size: 16px; 
            color: #ddd; 
            margin-bottom: 4px; 
        }
        /* 輸入框 (Input) */
        #side-panel input { 
            font-size: 14px; 
            padding: 3px 6px; 
            height: 26px; 
            background: #333;
            border: 1px solid #555;
            color: #fff;
        }
        /* 文字資訊顯示盒 (Text Info) */
        #txt_info { 
            font-size: 14px; 
            padding: 6px; 
            min-height: 20px; 
            line-height: 1.2;
        }
        /* 按鈕文字 */
        #side-panel button {
            font-size: 14px;
            padding: 6px 0;
        }

        .search-item {
            padding: 8px;
            border-bottom: 1px solid #444;
            cursor: pointer;
            transition: background 0.2s;
        }
        .search-item:hover {
            background: #3d3d3d;
        }
        .search-item .page-num {
            color: #3498db;
            font-weight: bold;
            margin-right: 5px;
        }

        /* 壓縮所有 h3 的上下間距 */
        #side-panel h3 { 
            margin: 1px 0 1px 0; /* 上 10px, 下 5px */
        }
        #search-panel h3 { 
            margin: 1px 0 1px 0; /* 上 10px, 下 5px */
        }
        /* 強制收窄分隔線間距 */
        #side-panel hr {
            border: 0;
            border-top: 1px solid #444;
            margin: 8px 0 !important; /* 強制設定上下各留 8px */
        }
        #search-panel hr {
            border: 0;
            border-top: 1px solid #444;
            margin: 8px 0 !important; /* 強制設定上下各留 8px */
        }
        /* 移除可能造成間距的 prop-group 預設外距 */
        .prop-group {
            margin-bottom: 3px; 
        }

        .qc-item {
            padding: 8px;
            background: #333;
            border-radius: 4px;
            cursor: pointer;
            display: flex;
            justify-content: space-between;
            transition: background 0.2s;
        }
        .qc-item:hover { background: #444; }
        .qc-label { font-size: 12px; color: #bbb; }
        .qc-count { font-size: 12px; font-weight: bold; }
        #count_overlap { color: #ffc107; } /* 黃橙色表示警告 */
        #count_font { color: #ffc107; }
        #count_color { color: #ffc107; }

        /* ============================================================ */
        /* 🚀 快捷鍵問號按鈕與懸浮字卡核心樣式（修復排版防護） */
        /* ============================================================ */

        /* 1. 預設隱藏字卡，並將其設定為絕對定位（這行能阻止它卡在工具列上） */
        .shortcut-container .shortcut-dropdown {
            display: none;
            position: absolute;
            
            /* 🚀 關鍵修復：從向正下方彈出，改為向左下方斜向彈出 */
            right: 0;                       /* 改為對齊問號按鈕的右側邊界 */
            left: auto;                     /* 解除左側對齊 */
            top: 32px;                      /* 貼近按鈕下緣 */
            
            background: #1e1e1e;
            border: 1px solid #444;
            padding: 12px 16px;
            border-radius: 6px;
            box-shadow: 0 4px 15px rgba(0,0,0,0.6);
            
            /* 🚀 關鍵修復：強制將層級提升到最高，直接浮在所有 PDF 與工具列之上 */
            z-index: 99999 !important; 
        }

        /* 2. 🔥 核心靈魂：當滑鼠指標經過（Hover）整個容器時，字卡才會瞬間彈出 */
        .shortcut-container:hover .shortcut-dropdown {
            display: block !important;     /* 強制覆蓋所有隱藏屬性 */
        }

        /* 3. 鍵盤按鍵美化（讓 Ctrl + Z 看起來像實體按鍵） */
        kbd {
            background: #555;
            color: #fff;
            padding: 2px 5px;
            border-radius: 3px;
            font-family: monospace;
            font-size: 11px;
            box-shadow: 0 1px 0 #111;
        }
    </style>
</head>
<body onkeydown="handleKeyDown(event)">
    <div id="toolbar">
        <button onclick="changePage(-1)" style="width:auto">Prev</button>
        <div style="display:flex; align-items:center; gap:5px;">
            <span>Page:</span>
            <input type="text" id="p_input" min="1" 
                style="width: 50px; text-align: center; padding: 2px; height: 25px;"
                onkeydown="if(event.key==='Enter') jumpToPage(this.value)">
            <span id="p_total">/ -</span>
        </div>
        <button onclick="changePage(1)" style="width:auto">Next</button>
        <button id="btn_save" onclick="submitSave()" style="background:#28a745; border:none; padding: 8px 20px; width:auto; margin-left: 10px;">Save XFDF</button>

        <!-- 懸浮出來的快捷鍵提示字卡 -->
        <div class="shortcut-container" style="position: relative; display: inline-block; margin-left: 10px;">
            
            <!-- 這是實體問號按鈕 -->
            <button type="button" style="background: #444; border: 1px solid #555; color: #fff; width: 30px; height: 30px; padding: 0; border-radius: 4px; font-weight: bold; cursor: pointer;">?</button>
            
            <!-- 這是提示字卡（現在被包在裡面了，絕對不會再單獨印在工具列上） -->
            <div class="shortcut-dropdown">
                <h4 style="margin: 0 0 8px 0; color: #2ecc71; font-size: 14px; border-bottom: 1px solid #444; padding-bottom: 4px; font-family: sans-serif;">Shortcuts Guide</h4>
                <div style="display: grid; grid-template-columns: auto auto; gap: 6px 12px; font-size: 12px; color: #ddd; white-space: nowrap; font-family: sans-serif; text-align: left;">
                    <div><kbd>Ctrl</kbd> + <kbd>Z</kbd></div><div>Undo</div>
                    <div><kbd>Delete</kbd></div><div>Delete selected annotation</div>
                    <div><kbd>*ALL*</kbd></div><div>Select all annotations</div>
                </div>
            </div>
        </div>

        <span id="msg">Ready</span>
    </div>

    <div id="main">
        <!-- 新增：左側搜尋面板 -->
        <div id="search-panel" style="width: 200px; background: #2a2a2a; border-right: 1px solid #444; display: flex; flex-direction: column; padding: 10px; gap: 5px;">
            <h3>Bookmark Search</h3>
            <div class="prop-group">
                <!-- 調整一：改為按下 Enter 鍵才觸發搜尋，或者按右邊的按鈕 -->
                <input type="text" id="bookmark_search_input" placeholder="Enter bookmark keyword..." onkeyup="if(event.key==='Enter') triggerBookmarkSearch()">
                <!-- 調整二：新增實體按鈕，與下方註解搜尋完美對稱 -->
                <button onclick="triggerBookmarkSearch()" style="background:#555; color: #0f0; margin-top:8px; width: 100%; padding: 4px;">Search Bookmarks</button>
            </div>
            <hr style="width:100%; border:0; border-top:1px solid #444; margin:5px 0;">

            <h3>Annotation Search</h3>
            <div class="prop-group">
                <input type="text" id="search_input" placeholder="Enter search keyword..." onkeyup="if(event.key==='Enter') searchAnnotations()">
                <button onclick="searchAnnotations()" style="background:#555; color: #0f0; margin-top:8px;">Search Full Document</button>
            </div>
            <hr style="width:100%; border:0; border-top:1px solid #444; margin:5px 0;">

            <h3>QC Summary</h3>
            <div id="qc_summary" style="display: flex; flex-direction: column; gap: 8px;">
                <!-- 警告統計會顯示在這裡 -->
                <div onclick="filterAnomalies('overlap')" class="qc-item">
                    <span class="qc-label">Duplicate Objects:</span> 
                    <span class="qc-count" id="count_overlap">0</span> <!-- 確保 ID 在這個 span 上 -->
                </div>
                <div onclick="filterAnomalies('font')" class="qc-item">
                    <span class="qc-label">Font Mismatches:</span>
                    <span class="qc-count" id="count_font">0</span>
                </div>
                <div onclick="filterAnomalies('color')" class="qc-item">
                    <span class="qc-label">Color Mismatches:</span>
                    <span class="qc-count" id="count_color">0</span>
                </div>
            </div>
            <div id="search_results" style="flex: 1; overflow-y: auto; font-size: 12px; color: #ccc;">
                <!-- 搜尋結果會顯示在這裡 -->
                <div style="color: #666; text-align: center; margin-top: 10px;">No results found</div>
            </div>
        </div>

        <div id="viewer"><div id="canvas-wrapper"><canvas id="c"></canvas><div id="layer"></div><div id="marquee"></div></div></div>
        <div id="side-panel">
            <h3>Property Editor</h3>
            <div class="prop-group">
                <!-- 使用 flex 讓文字與按鈕並排，並拉開間距 -->
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                    <label style="margin: 0;">Content:</label>
                    <!-- 新增粗體狀態按鈕 -->
                    <div style="display: flex; gap: 6px; margin-right: 8px; margin-left: auto;">
                        <!-- B 按鈕 -->
                        <button id="btn_bold_toggle" onclick="toggleSelectBold()" style="
                        width: 24px; 
                        height: 24px; 
                        padding: 0; 
                        margin: 0;
                        font-weight: bold; 
                        font-size: 13px; 
                        background: #444; 
                        border: 1px solid #666; 
                        color: #fff; 
                        border-radius: 3px;
                        border-top-left-radius: 3px;
                        border-bottom-left-radius: 3px;
                        cursor: pointer;
                        line-height: 22px;
                        transition: all 0.2s;
                        ">B</button>

                        <!-- D 按鈕 -->
                        <button id="btn_dash_toggle" onclick="toggleSelectDash()" style="
                        width: 24px; 
                        height: 24px; 
                        padding: 0; 
                        margin: 0;
                        font-weight: bold; 
                        font-size: 13px; 
                        background: #444; 
                        border: 1px solid #666; 
                        color: #fff; 
                        border-radius: 3px;
                        border-top-right-radius: 3px;
                        border-bottom-right-radius: 3px;
                        cursor: pointer;
                        line-height: 22px;
                        transition: all 0.2s;
                        ">D</button>
                    </div>
                </div>
                <textarea id="txt_info" 
                oninput="updateAnnotText(this.value)"
                style="background: #111; color: #0f0; padding: 8px; font-weight: bold; border: 1px solid #444; 
                min-height: 60px; width: 100%; box-sizing: border-box; border-radius: 4px; 
                font-size: 14px; resize: none; cursor: text;"></textarea>
            </div>


            <div class="btn-row" style="margin-bottom:4px;">
                <div class="prop-group"><label>Width:</label><input type="number" id="inp_w" step="0.1"></div>
                <div class="prop-group"><label>Height:</label><input type="number" id="inp_h" step="0.1"></div>
            </div>

            <div class="prop-group" style="margin-bottom:4px;">
                <label>Font Size / Family:</label>
                <div style="display: flex; gap: 8px; width: 100%; margin-top: 4px;">
                    
                    <!-- 左側：字體大小 (寬度佔 50%，維持你原本的 id="inp_fs") -->
                    <input type="number" id="inp_fs" step="0.5" 
                           style="width: 50%; box-sizing: border-box;">
                    
                    <!-- 右側：字體樣式 (寬度佔 50%，維持你原本的樣式、id="inp_font" 與 oninput) -->
                    <input type="text" id="inp_font" oninput="updateAnnotFont(this.value)" 
                           placeholder="Arial" 
                           style="width: 50%; background: #111; color: #0f0; padding: 14px 8px; font-weight: bold; border: 1px solid #444; box-sizing: border-box;">
                </div>
            </div>

            <div class="prop-group" style="margin-bottom:4px;">
                <label>Annotation Color:</label>
                <div class="prop-group" style="margin-bottom:4px;">

                <div style="position: relative; width: 100%;">
                    <select id="inp_color" onchange="handleColorChange(this.value)" 
                            style="width: 100%; background: #333; color: #fff; padding: 6px 30px 6px 6px; border: 1px solid #555; border-radius: 4px; box-sizing: border-box; font-weight: bold; transition: background-color 0.2s; -webkit-appearance: none; -moz-appearance: none; appearance: none; cursor: pointer;">
                        <option value="#BFFFFF" style="background-color: #BFFFFF; color: #000;">Light Blue (Domain 1)</option>
                        <option value="#FFFF96" style="background-color: #FFFF96; color: #000;">Light Yellow (Domain 2)</option>
                        <option value="#96FF96" style="background-color: #96FF96; color: #000;">Light Green (Domain 3)</option>
                        <option value="#FFBE9B" style="background-color: #FFBE9B; color: #000;">Light Orange (Domain 4)</option>
                        <option value="#1CBBEB" style="background-color: #1CBBEB; color: #fff;">Bright Blue (Domain 5)</option>
                        <option value="#CA7EEF" style="background-color: #CA7EEF; color: #fff;">Light Purple (Domain 6)</option>
                    </select>
                    <div style="position: absolute; right: 10px; top: 50%; transform: translateY(-50%); pointer-events: none; color: inherit; font-size: 10px;">▼</div>
                </div>
            </div>
            </div>

            <div class="btn-row" style="margin-bottom:3px;">
                <div class="prop-group"><label>X1:</label><input type="number" id="inp_x1" step="0.1"></div>
                <div class="prop-group"><label>Y1:</label><input type="number" id="inp_y1" step="0.1"></div>
            </div>
            <button onclick="applyBatchProps()" style="background:#3498db; border:none; margin-top:5px;">Apply Properties Globally</button>

            <hr> <!-- 使用上面 CSS 定義的緊湊 hr -->
            <h3>Bulk Edit Full Document</h3>
            <div class="prop-group" style="margin-bottom:3px;">
                <label>Target Text (Exact Match):</label>
                <input type="text" id="batch_filter_text" placeholder="e.g., AE (Adverse Events)">
            </div>
            <button onclick="applyGlobalUpdate()" style="background:#e67e22; border:none; margin-top:5px;">Apply to All Pages</button>
            <hr>

            <h3>Alignment Tools</h3>
            <div class="btn-row" style="margin-bottom:5px;">
                <button onclick="alignBatch('left')">Align Left</button>
                <button onclick="alignBatch('right')">Align Right</button>
            </div>            
            <div class="btn-row" style="margin-bottom:5px;">
                <button onclick="alignBatch('top')">Align Top</button>
                <button onclick="alignBatch('bottom')">Align Bottom</button>
            </div>
            <div class="btn-row" style="margin-bottom:5px;">
                <button onclick="distribute('v')">Dist. Vertically</button>
                <button onclick="distribute('h')">Dist. Horizontally</button>
            </div>
            <div class="btn-row">
                <button onclick="deleteSelected()" style="background:#dc3545; border:none;">Delete</button>
                <button onclick="undo()" style="background:#6c757d; border:none;">Undo</button>
            </div>
        </div>
    </div>
    <script src="/pdf.js"></script>
    <script>
        const pdfjsLib = window.pdfjsLib;
        pdfjsLib.GlobalWorkerOptions.workerSrc = '/pdf.worker.js';
        let pdfDoc = null, pageNum = 1, viewport = null, annots = __ANNOT_JSON__;
        // origText：載入時凍結的原始文字，永不修改；複製物件透過深拷貝沿用母體的 origText
        annots.forEach(a => { if (typeof a.origText !== "string") a.origText = a.text || ""; });

        // ===== 變更追蹤：每個標註記錄「被修改過的欄位」(dirty)，後端只寫回這些欄位 =====
        // dirty 不會在存檔後清除：後端每次都從原始 XFDF 重新套用全部修改
        const loadInfo = __LOAD_INFO__ || {};
        annots.forEach(a => { if (!a.dirty || typeof a.dirty !== "object") a.dirty = {}; });
        let unsavedChanges = false;
        function markDirty(a, ...fields) {
            if (!a) return;
            if (!a.dirty || typeof a.dirty !== "object") a.dirty = {};
            fields.forEach(f => { a.dirty[f] = true; });
            unsavedChanges = true;
        }
        function isFontAnomaly(a) {
            return !a.font || a.fontMixed === true || !a.font.toLowerCase().includes('arial');
        }
        function normalizeAnnotationColor(value) {
            if (typeof value !== "string") return "";
            let color = value.trim().toUpperCase();
            if (!color) return "";
            if (!color.startsWith("#")) color = "#" + color;
            if (/^#[0-9A-F]{3}$/.test(color)) {
                color = "#" + color[1] + color[1] + color[2] + color[2] + color[3] + color[3];
            }
            return /^#[0-9A-F]{6}$/.test(color) ? color : "";
        }
        function getStandardAnnotationColors() {
            const colorSelect = document.getElementById("inp_color");
            if (!colorSelect) return new Set();
            const standards = new Set();
            Array.from(colorSelect.options).forEach(option => {
                if (option.id !== "temp_unknown_color_opt") {
                    const normalized = normalizeAnnotationColor(option.value);
                    if (normalized) standards.add(normalized);
                }
            });
            return standards;
        }
        function isColorAnomaly(a) {
            const normalized = normalizeAnnotationColor(a && a.color);
            return !normalized || !getStandardAnnotationColors().has(normalized);
        }
        // 目前畫面縮放比（螢幕 px / PDF pt），所有滑鼠/鍵盤位移換算都以此為準
        function curScale() {
            return (viewport && viewport.scale) ? viewport.scale : 1.5;
        }
        // PDF rect -> 螢幕上的 left/top/width/height
        function rectToScreen(r) {
            const m = viewport.transform;
            const x1 = r[0]*m[0] + r[1]*m[2] + m[4], y1 = r[0]*m[1] + r[1]*m[3] + m[5];
            const x2 = r[2]*m[0] + r[3]*m[2] + m[4], y2 = r[2]*m[1] + r[3]*m[3] + m[5];
            return { left: Math.min(x1, x2), top: Math.min(y1, y2), width: Math.abs(x2 - x1), height: Math.abs(y2 - y1) };
        }
        // 焦點在可輸入的元件時，快捷鍵一律交給瀏覽器預設行為（複製/貼上文字）
        function isEditableTarget(el) {
            if (!el) return false;
            const tag = (el.tagName || "").toUpperCase();
            return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable === true;
        }
        window.addEventListener("beforeunload", e => {
            if (!unsavedChanges) return;
            e.preventDefault();
            e.returnValue = "";
            return "";
        });

        // 「Apply to All Pages」只套用這次在面板上動過的欄位（更換選取時重設）
        const panelTouched = new Set();
        let lastPanelSelKey = "";
        [["inp_w", "w"], ["inp_h", "h"], ["inp_fs", "fs"], ["inp_font", "font"]].forEach(([elId, key]) => {
            const el = document.getElementById(elId);
            if (el) el.addEventListener("input", () => panelTouched.add(key));
        });

        if (loadInfo.fatal) {
            const btnSave = document.getElementById("btn_save");
            if (btnSave) { btnSave.disabled = true; btnSave.style.opacity = "0.5"; btnSave.title = "XFDF failed to load. Saving is disabled."; }
            alert("XFDF failed to load. Saving is disabled to protect the original file:\n" + loadInfo.fatal);
        } else if (Array.isArray(loadInfo.skipped) && loadInfo.skipped.length > 0) {
            console.warn("Skipped annotations:", loadInfo.warnings);
            alert(`${loadInfo.skipped.length} annotation(s) could not be parsed and were skipped (they will be kept unchanged on save):\n` +
                  (loadInfo.warnings || []).slice(0, 10).join("\n"));
        }
        let selectedIds = new Set(), isMarquee = false, isDragging = false, isResizing = false;
        let startX, startY, lastMouseX, lastMouseY, historyStack = [];
        let copiedAnnotsArrayBuffer = [];
        const pasteCounts = new Map(); // 頁碼(0-based) -> 本次複製後在該頁貼上的次數
        // 跨 session 剪貼簿：前綴 + JSON；寫入失敗時靜默退回本頁緩衝區
        const CLIP_PREFIX = "ACRF_CLIP_V1:";
        let localCopyAt = 0, lastPasteKey = "", pasteFallbackTimer = null;
        let rawBookmarksList = [];

        // 上次停留頁碼以 PDF 指紋區分，避免不同文件互相干擾
        let pageStoreKey = "last_pdf_page";
        let renderTask = null, renderSeq = 0;

        pdfjsLib.getDocument({ url: "/pdf", isEvalSupported: false }).promise.then(pdf => {
            pdfDoc = pdf;
            const fp = (pdf.fingerprints && pdf.fingerprints[0]) || "";
            if (fp) pageStoreKey = "last_pdf_page:" + fp;
            
            // 1. 讀取原本的頁碼設定（超出範圍則改用預設頁）
            const clampPage = n => (Number.isInteger(n) && n >= 1 && n <= pdf.numPages) ? n : null;
            const defaultPage = clampPage(annots.length > 0 ? (annots[0].page + 1) : 1) || 1;
            const startPage = clampPage(parseInt(localStorage.getItem(pageStoreKey), 10)) || defaultPage;
            renderPage(startPage); 
            initEvents();

            // 2. 【核心新增】：異步抓取 PDF 內建書籤目錄
            return pdfDoc.getOutline();
        }).then(async outline => {
            rawBookmarksList = [];
            const tree = document.getElementById("bookmark_tree");
            if (!outline || outline.length === 0) {
                if (tree) showListNotice(tree, "No bookmarks in this document");
                return;
            }
            
            // 3. 將巢狀的書籤樹，扁平化轉換為帶有階層標記的陣列（等全部頁碼解析完成）
            await processOutlineNode(outline, 0);
            
            // 4. 渲染書籤到畫面上（目前版面沒有書籤樹面板時，只供「書籤搜尋」使用）
            if (tree) renderBookmarks(rawBookmarksList);
        }).catch(err => {
            console.error("Failed to load PDF or bookmarks:", err);
            if (!pdfDoc) {
                const msgEl = document.getElementById("msg");
                msgEl.textContent = "Failed to load PDF: " + (err && err.message ? err.message : err);
                msgEl.style.color = "#ff4d4d";
                return;
            }
            const tree = document.getElementById("bookmark_tree");
            if (tree) showListNotice(tree, "Failed to load bookmarks", "#de6161");
        });

        // 清單類面板的提示文字（一律用 textContent，不拼接 HTML）
        function showListNotice(container, text, color) {
            container.innerHTML = "";
            const d = document.createElement("div");
            d.style.color = color || "#666";
            d.style.textAlign = "center";
            d.style.marginTop = "10px";
            d.textContent = text;
            container.appendChild(d);
        }
        // 「頁碼標籤 + 文字」列：標註文字與書籤標題來自文件內容，必須以 textContent 呈現
        function appendSpan(parent, text, style, className) {
            const s = document.createElement("span");
            if (className) s.className = className;
            if (style) Object.assign(s.style, style);
            s.textContent = text;
            parent.appendChild(s);
            return s;
        }
        function resolveDestPage(dest) {
            const destPromise = typeof dest === 'string' ? pdfDoc.getDestination(dest) : Promise.resolve(dest);
            return destPromise.then(explicitDest => {
                if (Array.isArray(explicitDest) && explicitDest.length > 0) return pdfDoc.getPageIndex(explicitDest[0]);
            }).then(pageIndex => {
                if (typeof pageIndex === "number") renderPage(pageIndex + 1);
            }).catch(e => console.warn("Failed to jump to bookmark:", e));
        }

        async function processOutlineNode(nodes, level) {
            for (const node of nodes) {
                let matchedPage = null;
                
                if (node.dest) {
                    try {
                        // 解析 PDF 複雜的 dest 定位節點
                        const explicitDest = typeof node.dest === 'string' ? await pdfDoc.getDestination(node.dest) : node.dest;
                        if (Array.isArray(explicitDest) && explicitDest.length > 0) {
                            const pageRef = explicitDest[0];
                            // 透過 pageRef 換算成 0-based 的索引，再 +1 得到真實頁碼
                            const pageIndex = await pdfDoc.getPageIndex(pageRef);
                            matchedPage = pageIndex + 1;
                        } else if (typeof node.dest === 'number') {
                            matchedPage = node.dest + 1;
                        }
                    } catch (e) {
                        console.warn("Failed to resolve bookmark page:", e);
                    }
                }

                // 將解析完頁碼的書籤推入清單中
                rawBookmarksList.push({
                    title: node.title,
                    dest: node.dest,
                    level: level,
                    page: matchedPage
                });

                // 如果有子章節，繼續往下遞迴等待
                if (node.items && node.items.length > 0) {
                    await processOutlineNode(node.items, level + 1);
                }
            }
        }

        // 渲染書籤清單的核心函數
        function renderBookmarks(list) {
            const container = document.getElementById("bookmark_tree");
            if (!container) return;
            container.innerHTML = "";
            
            if (list.length === 0) {
                showListNotice(container, "No results found");
                return;
            }

            list.forEach(bm => {
                const div = document.createElement("div");
                div.className = `bookmark-item bm-level-${Math.min(bm.level, 3)}`;
                
                // 【核心修改】：如果這條書籤有成功解析出頁碼，就加上 P.XX 的藍色粗體標籤，排版與下方完美統一
                if (bm.page) appendSpan(div, `P.${bm.page}`, { color: "#3498db", fontWeight: "bold", marginRight: "8px" }, "page-num");
                appendSpan(div, bm.title || "");
                
                // 點擊直接快速跳頁（因為前面已經算好頁碼了，這裡跳轉可以直接沿用 bm.page，速度更快）
                div.onclick = () => {
                    if (bm.page) {
                        renderPage(bm.page);
                    } else if (bm.dest) {
                        // 兜底防護：萬一前期沒解析出來，維持原本舊有的 dest 解析機制
                        resolveDestPage(bm.dest);
                    }
                };
                container.appendChild(div);
            });
        }

        // 【關鍵功能】：書籤即時搜尋過濾器
        function triggerBookmarkSearch() {
            const val = document.getElementById("bookmark_search_input").value;
            filterBookmarks(val);
        }
        function filterBookmarks(keyword) {
            const cleanKw = keyword.trim().toLowerCase();
            
            // 💡 關鍵病因：確保這裡抓到的 container ID 是你最下方那個留白的「搜尋預覽結果」面板！
            // 如果你最下方的 div id 叫 search_results，請用 "search_results"
            const container = document.getElementById("search_results") || document.getElementById("all_search_results"); 
            
            if (!container) {
                console.error("Search results panel not found.");
                return;
            }

            if (!cleanKw) {
                showListNotice(container, "No results found");
                return;
            }
            
            // 當搜書籤時，貼心把註解搜尋框清空，避免雙邊混淆
            document.getElementById("search_input").value = "";

            // 進行陣列過濾
            const filtered = rawBookmarksList.filter(bm => bm.title && bm.title.toLowerCase().includes(cleanKw));
            
            container.innerHTML = "";
            
            if (filtered.length === 0) {
                showListNotice(container, "No results found");
                return;
            }

            // 逐筆生成書籤結果，直接借用你最習慣的樣式噴在最底下
            filtered.forEach(bm => {
                const div = document.createElement("div");
                div.className = "bookmark-item"; // 確保 CSS 有定義這個類別，或者改用 search-result
                div.style.fontSize = "12px";
                div.style.padding = "6px 8px";
                div.style.cursor = "pointer";
                div.style.borderBottom = "1px solid #333";
                
                // 組裝藍色頁碼與書籤文字
                if (bm.page) appendSpan(div, `P.${bm.page}`, { color: "#3498db", fontWeight: "bold", marginRight: "8px" });
                else appendSpan(div, "P.0", { color: "#666", marginRight: "8px" });
                appendSpan(div, bm.title, { color: "#eee" });
                
                // 點擊事件：直接點擊最下方的結果跳頁
                div.onclick = () => {
                    if (bm.page) {
                        renderPage(bm.page);
                    } else if (bm.dest) {
                        resolveDestPage(bm.dest);
                    }
                };
                
                container.appendChild(div);
            });
        }

        function generateUniqueXfdfName() {
            // 產生標準的 32 位元 UUID 格式 (含連字號)，專門用來替換和標記最外層的 XFDF name
            return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function(c) {
                var r = Math.random() * 16 | 0,
                    v = c == 'x' ? r : (r & 0x3 | 0x8);
                return v.toString(16);
            });
        }

        window.addEventListener("keydown", function(e) {
            if (isEditableTarget(document.activeElement) || isEditableTarget(e.target)) {
                return; 
            }

            // --------------------------------------------------------
            // 【動作一】：Ctrl + C 批量複製當前所有選中的物件
            // --------------------------------------------------------
            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c") {
                if (selectedIds.size > 0) {
                    e.preventDefault(); 
                    copiedAnnotsArrayBuffer = []; // 清空上一次的快取
                    pasteCounts.clear();
                    
                    // 遍歷當前畫面上所有被框選/選中的 ID
                    selectedIds.forEach(currentId => {
                        const targetAnnot = annots.find(x => x.id === currentId);
                        if (targetAnnot) {
                            let deepCopy = JSON.parse(JSON.stringify(targetAnnot));
                            deepCopy.sourceId = targetAnnot.sourceId || currentId; // 多代複製一律指向原始母體 ID 供後端定錨
                            copiedAnnotsArrayBuffer.push(deepCopy);
                        }
                    });
                    console.log(`Copied ${copiedAnnotsArrayBuffer.length} annotation(s).`);
                    localCopyAt = Date.now();
                    exportClipboard(copiedAnnotsArrayBuffer, localCopyAt);
                }
            }

            // --------------------------------------------------------
            // 【動作二】：Ctrl + V 交由 document 的 paste 事件處理（不可 preventDefault，否則不會觸發 paste）
            // 保險：50 ms 內未收到 paste 事件時退回本頁緩衝區
            // --------------------------------------------------------
            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") {
                if (copiedAnnotsArrayBuffer.length > 0) {
                    clearTimeout(pasteFallbackTimer);
                    pasteFallbackTimer = setTimeout(() => {
                        pasteFallbackTimer = null;
                        pasteAnnots(copiedAnnotsArrayBuffer, { key: "local:" + localCopyAt });
                    }, 50);
                }
            }
        });

        // 背景補齊母體原始 XML 後寫入系統剪貼簿；任何失敗都靜默退回本頁複製
        async function exportClipboard(items, copiedAt) {
            try {
                if (!items.length || !navigator.clipboard || !navigator.clipboard.writeText) return;
                const need = [...new Set(items.filter(it => !it.srcXml && it.sourceId).map(it => String(it.sourceId)))].slice(0, 500);
                let xmlMap = {};
                if (need.length) {
                    const res = await fetch("/clip", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ ids: need })
                    });
                    const data = await res.json();
                    if (res.ok && data && data.ok && data.xml) xmlMap = data.xml;
                }
                if (copiedAt !== localCopyAt) return; // 期間又複製了新內容
                const clipItems = items.map(it => Object.assign({}, it, {
                    srcXml: it.srcXml || (it.sourceId != null ? xmlMap[String(it.sourceId)] : null) || null
                }));
                const payload = { v: 1, session: loadInfo.session || "", copiedAt: copiedAt, items: clipItems };
                await navigator.clipboard.writeText(CLIP_PREFIX + JSON.stringify(payload));
            } catch (err) {
                console.warn("Clipboard export failed; copy is limited to this window.", err);
            }
        }

        // 解析剪貼簿內容（不可信）；不符格式時回傳 null
        function parseClipPayload(text) {
            if (typeof text !== "string" || !text.startsWith(CLIP_PREFIX) || text.length > 8 * 1024 * 1024) return null;
            try {
                const p = JSON.parse(text.slice(CLIP_PREFIX.length));
                if (!p || p.v !== 1 || !Array.isArray(p.items) || p.items.length === 0 || p.items.length > 500) return null;
                for (const it of p.items) {
                    if (!it || typeof it !== "object") return null;
                    if (!Array.isArray(it.rect) || it.rect.length !== 4 ||
                        !it.rect.every(n => typeof n === "number" && isFinite(n))) return null;
                    if (typeof it.text !== "string") it.text = "";
                    if (typeof it.origText !== "string") it.origText = it.text;
                    if (!it.dirty || typeof it.dirty !== "object") it.dirty = {};
                    if (typeof it.srcXml !== "string") it.srcXml = null;
                }
                return { session: String(p.session || ""), copiedAt: Number(p.copiedAt) || 0, items: p.items };
            } catch (_) {
                return null;
            }
        }

        // 批量貼上到目前頁（獨立 UUID 與座標偏移）
        // opts.foreign：來自其他 session，首次貼上保留原座標、同頁再貼才遞增偏移
        // opts.key：識別同一次複製內容，換內容時重設偏移計數
        function pasteAnnots(items, opts) {
            opts = opts || {};
            if (!items || items.length === 0) return;
            const key = opts.key || "";
            if (key !== lastPasteKey) { pasteCounts.clear(); lastPasteKey = key; }
            if (typeof saveHistory === "function") saveHistory(); // 支援 Ctrl+Z 還原整批物件

            const newSelectedIds = new Set(); // 用來記錄新貼上物件的選取狀態
            // 同一頁重複貼上時偏移量累加 (15, 30, 45...)，避免多份複本完全疊在一起
            const pasteRound = (pasteCounts.get(pageNum - 1) || 0) + 1;
            pasteCounts.set(pageNum - 1, pasteRound);

            items.forEach(item => {
                let newAnnot = JSON.parse(JSON.stringify(item));
                const newId = generateUniqueXfdfName(); // 產生全新唯一的 UUID
                newAnnot.id = newId;

                // 強制將新物件的頁碼，對齊當前網頁正在顯示的正確頁碼 (0-based)
                newAnnot.page = pageNum - 1;

                // 座標處理邏輯：
                // 本頁複製：同一頁貼上整批往右下角偏移；換頁則保持相同絕對座標，方便表格對齊
                // 其他 session：來源頁碼無意義，首次保留原座標，同頁再貼才遞增偏移
                const offset = opts.foreign ? 15 * (pasteRound - 1)
                                            : (item.page === newAnnot.page ? 15 * pasteRound : 0);
                if (offset) {
                    newAnnot.rect[0] += offset;
                    newAnnot.rect[1] += offset;
                    newAnnot.rect[2] += offset;
                    newAnnot.rect[3] += offset;
                }

                annots.push(newAnnot);     // 推進主標註資料庫
                markDirty(newAnnot, "rect");
                newSelectedIds.add(newId); // 塞入新的選取集合中
            });

            // 自動將畫面的選取焦點切換到這整批剛貼好的新物件上
            selectedIds = newSelectedIds;

            // 全介面即時刷新
            if (typeof draw === "function") draw();
            if (typeof updatePropInputs === "function") updatePropInputs();
            if (typeof updateQCSummary === "function") updateQCSummary();

            console.log(`Pasted ${items.length} annotation(s) to P.${pageNum}${opts.foreign ? " (from another session)" : ""}.`);
        }

        document.addEventListener("paste", function(e) {
            const text = (e.clipboardData && e.clipboardData.getData("text/plain")) || "";
            const field = isEditableTarget(e.target) ? e.target : document.activeElement;

            // 可編輯欄位：遇到標註前綴時改插純文字，否則照瀏覽器預設貼上
            if (isEditableTarget(field)) {
                if (!text.startsWith(CLIP_PREFIX)) return;
                e.preventDefault();
                const p = parseClipPayload(text);
                const plain = p ? p.items.map(it => it.text || "").join("\n") : "";
                if (!plain) return;
                if (!document.execCommand || !document.execCommand("insertText", false, plain)) {
                    if (typeof field.setRangeText === "function") {
                        field.setRangeText(plain, field.selectionStart, field.selectionEnd, "end");
                        field.dispatchEvent(new Event("input", { bubbles: true }));
                    }
                }
                return;
            }

            if (pasteFallbackTimer) { clearTimeout(pasteFallbackTimer); pasteFallbackTimer = null; }
            const p = parseClipPayload(text);
            if (p && p.copiedAt > localCopyAt) {
                // 剪貼簿內容比本頁複製新：以剪貼簿為準
                e.preventDefault();
                const foreign = p.session !== (loadInfo.session || "");
                pasteAnnots(p.items, { foreign: foreign, key: "clip:" + p.session + ":" + p.copiedAt });
            } else if (copiedAnnotsArrayBuffer.length > 0) {
                e.preventDefault();
                pasteAnnots(copiedAnnotsArrayBuffer, { key: "local:" + localCopyAt });
            }
        });

        function saveHistory() {
            historyStack.push(JSON.parse(JSON.stringify(annots)));
            if (historyStack.length > 30) historyStack.shift();
        }

        function undo() {
            if (historyStack.length > 0) {
                annots = historyStack.pop(); unsavedChanges = true; draw();
                document.getElementById("msg").textContent = "Undone";
                setTimeout(() => document.getElementById("msg").textContent = "Ready", 1000);
            }
        }

        // 1. 新增跳頁函式
        function jumpToPage(val) {
            const n = parseInt(val);
            if (n >= 1 && n <= pdfDoc.numPages) {
                renderPage(n);
            } else {
                // 如果輸入無效，彈回當前頁碼
                document.getElementById("p_input").value = pageNum;
            }
        }

        function renderPage(num) {
            // 確保頁碼在有效範圍內
            if (!pdfDoc || num < 1 || num > pdfDoc.numPages) return;

            // 快速翻頁時取消上一個尚未完成的渲染，只讓最後一次請求生效
            const seq = ++renderSeq;
            if (renderTask) {
                try { renderTask.cancel(); } catch (err) { /* 已完成的任務無需取消 */ }
                renderTask = null;
            }

            pdfDoc.getPage(num).then(page => {
                if (seq !== renderSeq) return;
                // 1. 重新定義 viewport
                const vp = page.getViewport({ scale: 1.5 });
                const canvas = document.getElementById("c");
                const ctx = canvas.getContext("2d");
                
                // 2. 設定畫布尺寸
                canvas.width = vp.width;
                canvas.height = vp.height;

                // 3. 執行渲染 
                // 加入 intent: 'print' 強制渲染所有底圖內容與圖層 (OCG)
                // 這樣 AE, FA, CO 等彩色區塊即使在隱藏狀態也會被畫出來
                const renderContext = {
                    canvasContext: ctx,
                    viewport: vp,
                    annotationMode: 2,
                    intent: 'print' 
                };

                const task = page.render(renderContext);
                renderTask = task;
                task.promise.then(() => {
                    if (seq !== renderSeq) return;
                    renderTask = null;
                    viewport = vp;
                    pageNum = num;
                    document.getElementById("p_input").value = num;
                    document.getElementById("p_total").textContent = " / " + pdfDoc.numPages; 

                    // 4. 成功後存入 localStorage，下次刷新就會回到這一頁
                    localStorage.setItem(pageStoreKey, num);
                    
                    draw();
                }).catch(err => {
                    if (err && err.name === "RenderingCancelledException") return;
                    console.error("Page render failed:", err);
                });
            });
        }

        // 用來記錄是否已經為當前打字操作存過歷史紀錄
        let isTypingHistorySaved = false;

        // 當鍵盤輸入時即時同步資料
        function updateAnnotText(newText) {
            if (selectedIds.size === 1) {
                const id = Array.from(selectedIds)[0];
                const a = annots.find(x => x.id === id);
                
                if (a) {
                    // 第一次打字時存入歷史紀錄，方便 Ctrl+Z 一鍵還原整段字
                    if (!isTypingHistorySaved) {
                        saveHistory();
                        isTypingHistorySaved = true;
                    }
                    
                    // 更新記憶體資料
                    a.text = newText;
                    markDirty(a, "text");
                    
                    // 即時重新渲染畫面，讓畫布上的文字同步改變
                    draw();
                }
            }
        }

        // 監聽文字框的滑鼠點擊/聚焦事件，當使用者換物件或離開時，重設歷史紀錄旗標
        document.getElementById("txt_info").addEventListener("focus", () => {
            isTypingHistorySaved = false;
        });
        document.getElementById("txt_info").addEventListener("blur", () => {
            isTypingHistorySaved = false;
        });

        function updateAnnotFont(newFont) {
            if (selectedIds.size === 1) {
                const id = Array.from(selectedIds)[0];
                const a = annots.find(x => x.id === id);
                if (a) {
                    a.font = newFont;
                    a.fontMixed = false;
                    markDirty(a, "font");
                    // MSG 2.0 規範即時視覺反饋
                    const fontI = document.getElementById("inp_font");
                    if (newFont.toLowerCase().includes("arial")) {
                        fontI.style.color = "#0f0"; // 合規綠色
                    } else {
                        fontI.style.color = "#ffeb3b"; // 不合規黃色
                    }
                    // 不需要 draw() 重新渲染，因為字體名稱不影響紅框繪製
                }
            }
        }

        // 更新左側面板的警告統計
        function updateQCSummary() {
            const overlapIds = new Set();
            // 遍歷「所有」標註（全文件統計）
            for (let i = 0; i < annots.length; i++) {
                for (let j = i + 1; j < annots.length; j++) {
                    if (annots[i].page === annots[j].page && checkOverlapping(annots[i], annots[j], 0.3)) {
                        overlapIds.add(annots[i].id);
                        overlapIds.add(annots[j].id);
                    }
                }
            }

            const fontAnomalies = annots.filter(isFontAnomaly);
            const colorAnomalies = annots.filter(isColorAnomaly);

            // 更新介面
            const overlapNum = document.getElementById("count_overlap");
            const fontNum = document.getElementById("count_font");
            const colorNum = document.getElementById("count_color");
            
            if (overlapNum) overlapNum.textContent = overlapIds.size;
            if (fontNum) fontNum.textContent = fontAnomalies.length;
            if (colorNum) colorNum.textContent = colorAnomalies.length;
        }


        // 點擊摘要後，直接在下方的搜尋結果清單列出這些問題物件
        function filterAnomalies(type) {
            const container = document.getElementById("search_results");
            container.innerHTML = "";
            let results = [];

            if (type === 'font') {
                results = annots.filter(isFontAnomaly);
                document.getElementById("msg").textContent = "Filtered: Font Mismatches";
            }
            else if (type === 'color') {
                results = annots.filter(isColorAnomaly);
                document.getElementById("msg").textContent = "Filtered: Color Mismatches";
            }
            else if (type === 'overlap') {
                // --- 補上這段偵測重疊的邏輯 ---
                const overlapIds = new Set();
                for (let i = 0; i < annots.length; i++) {
                    for (let j = i + 1; j < annots.length; j++) {
                        if (annots[i].page === annots[j].page && checkOverlapping(annots[i], annots[j], 0.3)) {
                            overlapIds.add(annots[i].id);
                            overlapIds.add(annots[j].id);
                        }
                    }
                }
                // 從所有標註中找出 ID 在 overlapIds 裡的物件
                results = annots.filter(a => overlapIds.has(a.id));
                document.getElementById("msg").textContent = "Filtered: Overlapping Annotations";
                // --------------------------
            }

            // 渲染清單 (這部分你原本的程式碼應該已經有了)
            results.forEach(a => {
                const item = document.createElement("div");
                item.className = "search-item";
                appendSpan(item, `P.${a.page + 1}`, { color: "#ffc107", marginRight: "4px" }, "page-num");
                appendSpan(item, a.text || "(No text)");
                item.onclick = () => { 
                    renderPage(a.page + 1); 
                    selectedIds.clear(); 
                    selectedIds.add(a.id); 
                    setTimeout(() => {
                        draw(); 
                        updatePropInputs(); // 關鍵：手動觸發右側面板更新屬性
                    }, 150); // 稍微加長一點點延遲(150ms)，確保 PDF 渲染更穩定
                };
                container.appendChild(item);
            });
        }

        // 【關鍵功能】：註解即時搜尋過濾器
        function searchAnnotations() {
            const term = document.getElementById("search_input").value.trim();
            const container = document.getElementById("search_results");
            container.innerHTML = "";

            if (!term) return;

            // 篩選所有頁面匹配的標註
            const results = annots.filter(a => a.text && a.text.includes(term));

            if (results.length === 0) {
                showListNotice(container, "No matches found");
                return;
            }

            results.forEach(a => {
                const item = document.createElement("div");
                item.className = "search-item";
                // 顯示頁碼 (a.page 是 0-based) 與文字預覽
                appendSpan(item, `P.${a.page + 1}`, { marginRight: "4px" }, "page-num");
                appendSpan(item, a.text.substring(0, 20));
                
                // 點擊功能：跳轉頁面並選中
                item.onclick = () => {
                    renderPage(a.page + 1); 
                    selectedIds.clear();
                    selectedIds.add(a.id);
                    // 延遲一點點確保頁面渲染完後再畫框
                    setTimeout(() => {
                        draw(); 
                        updatePropInputs(); 
                    }, 150); // 稍微增加到 150ms 確保頁面切換更穩定
                };
                container.appendChild(item);
            });

            // 同步更新右側的「全文件批量修改」目標文字，方便一鍵套用
            document.getElementById("batch_filter_text").value = term;
        }

        function checkOverlapping(a1, a2, threshold = 0.3) {
            const r1 = a1.rect;
            const r2 = a2.rect;

            // 計算交集區域 (Intersection)
            const xLeft = Math.max(r1[0], r2[0]);
            const yBottom = Math.max(r1[1], r2[1]);
            const xRight = Math.min(r1[2], r2[2]);
            const yTop = Math.min(r1[3], r2[3]);

            if (xRight <= xLeft || yTop <= yBottom) return false; // 無重疊

            const intersectArea = (xRight - xLeft) * (yTop - yBottom);
            const area1 = Math.abs(r1[2] - r1[0]) * Math.abs(r1[3] - r1[1]);
            const area2 = Math.abs(r2[2] - r2[0]) * Math.abs(r2[3] - r2[1]);

            // 如果交集佔任一物件面積超過 threshold，就視為嚴重重疊
            return (intersectArea / area1 > threshold) || (intersectArea / area2 > threshold);
        }

        function toggleSelectBold() {
            // 確保當前只有選中一個物件
            if (selectedIds.size === 1) {
                const id = Array.from(selectedIds)[0];
                const a = annots.find(x => x.id === id);
                if (a) {
                    saveHistory(); // 紀錄歷史紀錄，支援 Ctrl+Z 還原
                    
                    // 1. 切換 Boolean 狀態
                    a.isBold = !a.isBold; 
                    markDirty(a, "isBold");
                    
                    // 2. 顯示訊息提示
                    document.getElementById("msg").textContent = a.isBold ? "Bold on" : "Bold off";
                    document.getElementById("msg").style.color = "#0f0";
                    
                    // 3. 重新繪製畫布（文字的 fontWeight 會依據 a.isBold 即時改變）
                    draw(); 
                }
            }
        }

        function toggleSelectDash() {
            // 確保當前只有選中一個物件
            if (selectedIds.size === 1) {
                // 💡 修正 1：加上 [0]，確保拿到單一 ID，而不是整個陣列
                const id = Array.from(selectedIds)[0]; 
                const a = annots.find(x => x.id === id);
                if (a) {
                    saveHistory(); // 紀錄歷史紀錄，支援 Ctrl+Z 還原
                    
                    // 💡 修正 2：完全向 Bold 模式看齊！
                    // 不用兩個變數打架，直接對決 borderStyle，是 dash 就變 solid，反之亦然
                    if (a.borderStyle === "dash" || a.isDash === true) {
                        a.borderStyle = "solid";
                        a.isDash = false;
                    } else {
                        a.borderStyle = "dash";
                        a.isDash = true;
                    }
                    markDirty(a, "isDash");
                    
                    // 2. 顯示訊息提示
                    document.getElementById("msg").textContent = (a.borderStyle === "dash") ? "Dashed border on" : "Dashed border off";
                    document.getElementById("msg").style.color = "#0f0";
                    
                    // 3. 重新繪製畫布（現在 borderStyle 徹底變更，畫布與右側按鈕顏色就會立刻跟著變！）
                    draw(); 
                }
            }
        }


        let lastDrawMsg = null;
        function draw() {
            if (!viewport) return;
            const layer = document.getElementById("layer"); 
            layer.innerHTML = "";
            const pageAnnots = annots.filter(a => a.page === (pageNum - 1));
            
            // 偵測重疊的 ID 集合
            const overlappingIds = new Set();
            for (let i = 0; i < pageAnnots.length; i++) {
                for (let j = i + 1; j < pageAnnots.length; j++) {
                    if (checkOverlapping(pageAnnots[i], pageAnnots[j], 0.3)) {
                        overlappingIds.add(pageAnnots[i].id);
                        overlappingIds.add(pageAnnots[j].id);
                    }
                }
            }
            
            pageAnnots.forEach(a => {
                const sr = rectToScreen(a.rect);
                
                const div = document.createElement("div");
                let className = "annot-box" + (selectedIds.has(a.id) ? " selected" : "");
                if (overlappingIds.has(a.id)) className += " overlap-warning";
                div.className = className;
                
                div.style.left = sr.left + "px"; 
                div.style.top = sr.top + "px";
                div.style.width = sr.width + "px"; 
                div.style.height = sr.height + "px";
                div.dataset.id = a.id;

                // ============================================================
                // 🛠️【修改：遵照 MSG 2.0 規範，直接套用 100% 實色背景，不帶透明度】
                // ============================================================
                const cssBorderStyle = (a.borderStyle === "dash" || a.isDash === true) ? "dashed" : "solid";
                
                if (selectedIds.has(a.id)) {
                    // 被選取時：邊框加粗為 2px，顏色為螢光綠，並且【同步保留虛線樣式】
                    div.style.border = `2px ${cssBorderStyle} #00ff00`; 
                } else {
                    // 平常沒選取時：維持標準 2px、黑色邊框，並依據新舊狀態決定實線或虛線
                    div.style.border = `2px ${cssBorderStyle} black`;
                }
                div.style.backgroundColor = a.color || "#FFFFFF";

                
                // 前端 draw() 函數內部的文字產生片段
                const isBold = a.isBold ? "bold" : "normal";
                const currentScale = curScale();
                
                const textSpan = document.createElement("span");
                textSpan.textContent = a.text || "";
                
                textSpan.style.position = "absolute";
                textSpan.style.left = "0px";
                textSpan.style.top = "0px";
                textSpan.style.width = "100%";
                textSpan.style.height = "100%";
                
                // 強制靠左對齊，置中對齊
                textSpan.style.display = "flex";
                textSpan.style.justifyContent = "flex-start"; 
                textSpan.style.alignItems = "flex-start";         
                
                // 左側內縮補償，達到像素級完美對齊
                textSpan.style.boxSizing = "border-box";
                textSpan.style.paddingLeft = (1.0 * currentScale) + "px"; 
                textSpan.style.paddingRight = (0.5 * currentScale) + "px"; 
                textSpan.style.paddingTop = (1.15 * currentScale) + "px";
                
                textSpan.style.whiteSpace = "pre-wrap"; 
                textSpan.style.wordBreak = "break-word";
                textSpan.style.lineHeight = "1.15";
                textSpan.style.letterSpacing = "0.001em"; 

                textSpan.style.color = "black";
                textSpan.style.fontFamily = "Arial, sans-serif";
                textSpan.style.fontWeight = isBold; // 套用粗體狀態
                textSpan.style.pointerEvents = "none"; 
                textSpan.style.fontSize = (a.fontSize || 10) * currentScale + "px";
                
                // ============================================================
                // 【新增：消除網頁與 PDF 字體飄移的關鍵屬性】
                // ============================================================
                textSpan.style.fontKerning = "none"; 
                textSpan.style.fontVariantLigatures = "none";
                textSpan.style.textRendering = "geometricPrecision"; 
                textSpan.style.webkitFontSmoothing = "antialiased";  

                div.appendChild(textSpan);
                
                // 這裡維持你原本的控制點
                const rs = document.createElement("div"); 
                rs.className = "resizer"; 
                div.appendChild(rs);
                
                layer.appendChild(div);
            });
            
            // 更新狀態列警告：只在「重疊狀態改變」或狀態列仍顯示 draw 自己上次寫的內容時才覆蓋，
            // 避免把「對齊完成」「儲存成功」等操作訊息立刻洗掉
            const msgEl = document.getElementById("msg");
            const drawMsg = overlappingIds.size > 0
                ? ` Warning: ${overlappingIds.size} objects are significantly overlapping`
                : "Ready";
            if (msgEl.textContent === lastDrawMsg || drawMsg !== lastDrawMsg) {
                msgEl.textContent = drawMsg;
                msgEl.style.color = overlappingIds.size > 0 ? "#ffc107" : "#0f0";
            }
            lastDrawMsg = drawMsg;
            updatePropInputs();
            updateQCSummary();
        }

        function handleColorChange(newColor) {
            const colorEl = document.getElementById("inp_color");
            if (!colorEl) return;
            
            // 如果選回了預設的空值選項，不做任何處理
            if (newColor === "") {
                delete colorEl.dataset.chosenColor;
                colorEl.style.backgroundColor = "#333";
                colorEl.style.color = "#fff";
                return;
            }
            
            const upperColor = newColor.toUpperCase().trim();
            
            // 1. 將新顏色精確記錄在暫存標記中，等按按鈕時才讀取
            colorEl.dataset.chosenColor = upperColor;
            
            // 2. 讓選單外殼立刻變色（多選時面板成功更新！）
            colorEl.style.backgroundColor = upperColor;
            if (upperColor === "#1CBBEB" || upperColor === "#CA7EEF") {
                colorEl.style.color = "#ffffff";
            } else {
                colorEl.style.color = "#000000"; 
            }      
        }

        function applyGlobalUpdate() {
            const targetText = document.getElementById("batch_filter_text").value.trim();
            if (!targetText) {
                alert("Enter the text to match, *ALL*, or a '#HEX into NEW_COLOR' command.");
                return;
            }

            const nw = parseFloat(document.getElementById("inp_w").value);
            const nh = parseFloat(document.getElementById("inp_h").value);
            const nfs = parseFloat(document.getElementById("inp_fs").value);
            const fontI = document.getElementById("inp_font");
            const colorEl = document.getElementById("inp_color");
            const nfont = fontI ? fontI.value.trim() : "";
            let ncolor = (colorEl && colorEl.dataset.chosenColor) ? colorEl.dataset.chosenColor : "";

            // 解析動態換色指令：格式如 "#FFFF00 into NEW_COLOR"
            let isColorReplaceMode = false;
            let srcColorToReplace = "";
            if (targetText.toLowerCase().includes(" into new_color")) {
                isColorReplaceMode = true;
                srcColorToReplace = targetText.split(/ into /i)[0].trim().toUpperCase();
                if (srcColorToReplace && !ncolor && colorEl) ncolor = (colorEl.value || "").toUpperCase();
                if (!ncolor || ncolor === "#FFFFFF" || ncolor === srcColorToReplace) {
                    alert("To replace a color, first choose a standard color from the Color menu above.");
                    return;
                }
            }

            // 只套用「這次」在面板上修改過的欄位（顏色：有選新顏色或換色模式時才套用）
            const changes = [];
            if (panelTouched.has("w") && !isNaN(nw)) changes.push({ key: "w", label: `Width = ${nw}` });
            if (panelTouched.has("h") && !isNaN(nh)) changes.push({ key: "h", label: `Height = ${nh}` });
            if (panelTouched.has("fs") && !isNaN(nfs)) changes.push({ key: "fs", label: `Font Size = ${nfs}` });
            if (panelTouched.has("font") && nfont) changes.push({ key: "font", label: `Font = ${nfont}` });
            if (ncolor) changes.push({ key: "color", label: `Color = ${ncolor}` });
            if (changes.length === 0) {
                alert("Change at least one property above (Width, Height, Font Size, Font, or Color). Only the properties you changed will be applied.");
                return;
            }

            const matched = annots.filter(a => isColorReplaceMode
                ? (a.color && a.color.toUpperCase() === srcColorToReplace)
                : (targetText === "*ALL*" || (a.text && a.text.trim() === targetText)));
            if (matched.length === 0) {
                alert("No matching annotations found.");
                return;
            }
            if (!confirm(`Apply the following changes to ${matched.length} annotation(s) in the document?\n\n` +
                         changes.map(c => "• " + c.label).join("\n"))) {
                return;
            }

            saveHistory();
            const keys = new Set(changes.map(c => c.key));
            matched.forEach(a => {
                if (keys.has("w")) { a.rect[2] = a.rect[0] + nw; markDirty(a, "rect"); }
                if (keys.has("h")) { a.rect[3] = a.rect[1] + nh; markDirty(a, "rect"); }
                if (keys.has("fs")) { a.fontSize = nfs; markDirty(a, "fontSize"); }
                if (keys.has("font")) { a.font = nfont; a.fontMixed = false; markDirty(a, "font"); }
                if (keys.has("color")) { a.color = ncolor; markDirty(a, "color"); }
            });

            // 套用完成後清除這次的修改紀錄與換色暫存，防止下一次干擾
            panelTouched.clear();
            if (colorEl) delete colorEl.dataset.chosenColor;
            draw();
            document.getElementById("msg").textContent = isColorReplaceMode
                ? `Color replaced on ${matched.length} annotation(s)`
                : `Updated ${matched.length} annotation(s)`;
            document.getElementById("msg").style.color = "#0f0";
        }


        function updatePropInputs() {
            const wI = document.getElementById("inp_w"), hI = document.getElementById("inp_h");
            const fsI = document.getElementById("inp_fs"), tD = document.getElementById("txt_info");
            const x1I = document.getElementById("inp_x1"), y1I = document.getElementById("inp_y1");
            const fontI = document.getElementById("inp_font");
            // 【新增】：獲取你的 MSG 2.0 顏色下拉選單物件
            const colorI = document.getElementById("inp_color");

            // 更換選取時重設「這次修改過的欄位」，避免把前一個物件的欄位帶進全文件批次
            const selKey = Array.from(selectedIds).sort().join("|");
            const selectionChanged = selKey !== lastPanelSelKey;
            if (selectionChanged) {
                panelTouched.clear();
                lastPanelSelKey = selKey;
            }

            if (selectedIds.size === 1) {
                tD.readOnly = false;
                tD.style.cursor = "text";
                // --- 單選模式：顯示該物件的詳細屬性 ---
                const a = annots.find(x => x.id === Array.from(selectedIds)[0]);
                if (!a) return;

                const activeEl = document.activeElement;

                // 只有在非輸入狀態時才由資料庫同步數值，避免打字時被刷掉
                if (activeEl !== tD) tD.value = a.text || "";
                if (activeEl !== wI) wI.value = Math.abs(a.rect[2] - a.rect[0]).toFixed(1);
                if (activeEl !== hI) hI.value = Math.abs(a.rect[3] - a.rect[1]).toFixed(1);
                if (activeEl !== fsI) fsI.value = a.fontSize || 10;
                if (activeEl !== x1I) x1I.value = a.rect[0].toFixed(1);
                if (activeEl !== y1I) y1I.value = a.rect[1].toFixed(1);

                const currentFont = a.font || "";
                if (activeEl !== fontI) fontI.value = currentFont;
                fontI.placeholder = currentFont ? "Arial" : "Unknown";
                fontI.style.color = isFontAnomaly(a) ? "#ffeb3b" : "#0f0";

                // ============================================================
                // 🛠️【新增：單選物件時，同步更新下拉選單的值、外殼背景與文字顏色】
                // ============================================================
                if (colorI && activeEl !== colorI) {
                    let rawColor = a.color ? a.color.trim() : "#FFFFFF";
                    
                    if (rawColor.startsWith("#") && rawColor.length === 7) {
                        const currentHex = rawColor.toUpperCase();
                        
                        // 1. 先徹底清除所有先前可能殘留的「未知色號」臨時選項
                        const oldTempOption = document.getElementById("temp_unknown_color_opt");
                        if (oldTempOption) {
                            oldTempOption.remove(); 
                        }

                        // 2. 檢查這個顏色是不是標準的 MSG 規範色
                        // 建立一個標準色號陣列 (對應你 HTML 裡的 6 個標準色 + 純白)
                        const standardColors = ["#BFFFFF", "#FFFF96", "#96FF96", "#FFBE9B", "#1CBBEB", "#CA7EEF", "#FFFFFF"];
                        const isStandard = standardColors.includes(currentHex);

                        // 3. 如果不是標準色，立刻動態追加臨時選項，並強制塞入
                        if (!isStandard) {
                            const newOpt = document.createElement("option");
                            newOpt.id = "temp_unknown_color_opt";
                            newOpt.value = currentHex;
                            // 關鍵：強制寫入 textContent，保證畫面上一定看得到字！
                            newOpt.textContent = `Unknown Color (${currentHex})`; 
                            newOpt.style.backgroundColor = currentHex;
                            newOpt.style.color = "#000000";
                            
                            // 暴力塞在選單的最前面
                            colorI.appendChild(newOpt); 
                        }

                        // 4. 強制將選單的值指過去，並同步更新背景與文字顏色
                        colorI.value = currentHex;
                        colorI.style.backgroundColor = currentHex;

                        // 5. 文字對比色防錯處理
                        colorI.style.color = "#000000";

                        // 6. 選取非標準色物件時，把換色指令預填到最下方的批量修改框
                        //    只在「剛更換選取」且欄位是空的或仍是上次自動填入的內容時才填，不覆蓋使用者自己輸入的條件
                        if (!isStandard && selectionChanged) {
                            const batchInput = document.getElementById("batch_filter_text");
                            if (batchInput && activeEl !== batchInput &&
                                (!batchInput.value.trim() || batchInput.value === batchInput.dataset.autoFill)) {
                                batchInput.value = `${currentHex} into NEW_COLOR`;
                                batchInput.dataset.autoFill = batchInput.value;
                            }
                        }
                    }
                }

                // === 新增：同步粗體, 虛線按鈕外觀 ===
                const btnBold = document.getElementById("btn_bold_toggle");
                if (btnBold) {
                    if (a.isBold) {
                        // 如果是粗體，按鈕打亮（綠色背景、黑字）
                        btnBold.style.background = "#0f0";
                        btnBold.style.color = "#000";
                        btnBold.style.borderColor = "#0f0";
                    } else {
                        // 如果不是粗體，維持原本的暗色外觀
                        btnBold.style.background = "#444";
                        btnBold.style.color = "#fff";
                        btnBold.style.borderColor = "#666";
                    }
                    // 單選時確保按鈕可點擊
                    btnBold.disabled = false;
                    btnBold.style.opacity = "1";
                }

                const btnDash = document.getElementById("btn_dash_toggle");
                if (btnDash) {
                    // 💡 關鍵修正：只要符合舊的 borderStyle 或是新的 isDash，按鈕就要亮起螢光綠！
                    if (a.borderStyle === "dash" || a.isDash === true) {
                        // 如果是虛線，D 按鈕打亮（綠色背景、黑字）
                        btnDash.style.background = "#0f0";
                        btnDash.style.color = "#000";
                        btnDash.style.borderColor = "#0f0";
                    } else {
                        // 如果不是虛線，維持原本的暗色外觀
                        btnDash.style.background = "#444";
                        btnDash.style.color = "#fff";
                        btnDash.style.borderColor = "#666";
                    }
                    // 單選時確保按鈕可點擊
                    btnDash.disabled = false;
                    btnDash.style.opacity = "1";
                }

            } else if (selectedIds.size > 1) {
                // --- 多選模式：清空座標與尺寸欄位以防止批量誤改 ---
                // 顯示選取數量
                tD.value = `${selectedIds.size} items selected`;
                tD.readOnly = true;
                tD.style.cursor = "not-allowed";

                // 重要：清空這些欄位。
                x1I.value = "";
                y1I.value = "";

                wI.value = ""; 
                hI.value = "";
                fsI.value = "";
                fontI.value = "";
                fontI.style.color = "#888";

                // ============================================================
                // 🛠️【新增：多選物件時，將選單外殼恢復成你要求不干擾的乾淨淺灰色】
                // ============================================================
                if (colorI) {
                    colorI.value = ""; // 多選時不咬死任何一色
                    colorI.style.backgroundColor = "#333"; // 回歸 Font Size 的淺灰底色
                    colorI.style.color = "#fff";
                }

                // 在多選與無選取模式的區塊內皆加上這段：
                const btnBold = document.getElementById("btn_bold_toggle");
                if (btnBold) {
                    btnBold.style.background = "#222";
                    btnBold.style.color = "#555";
                    btnBold.style.borderColor = "#333";
                    btnBold.disabled = true; // 多選時不開放直接點擊單一開關
                }

                const btnDash = document.getElementById("btn_dash_toggle");
                if (btnDash) {
                    btnDash.style.background = "#222";
                    btnDash.style.color = "#555";
                    btnDash.style.borderColor = "#333";
                    btnDash.disabled = true; // 多選或空選時強制停用
                }

            } else {
                tD.value = "";
                tD.readOnly = true;
                tD.style.cursor = "not-allowed";
                // --- 無選取模式：清空所有欄位 ---
                [tD, wI, hI, fsI, x1I, y1I, fontI].forEach(el => {
                    if (el) el.value = "";
                });
                if (fontI) fontI.style.color = "#888";

                // ============================================================
                // 🛠️【新增：完全無選取物件時，重設選單外殼背景為預設淺灰色】
                // ============================================================
                if (colorI) {
                    colorI.value = "#FFFFFF"; // 預設指回白色
                    colorI.style.backgroundColor = "#333"; // 回歸 Font Size 的淺灰底色
                    colorI.style.color = "#fff";
                }

                // 在多選與無選取模式的區塊內皆加上這段：
                const btnBold = document.getElementById("btn_bold_toggle");
                if (btnBold) {
                    btnBold.style.background = "#222";
                    btnBold.style.color = "#555";
                    btnBold.style.borderColor = "#333";
                    btnBold.disabled = true; // 多選時不開放直接點擊單一開關
                }

                const btnDash = document.getElementById("btn_dash_toggle");
                if (btnDash) {
                    btnDash.style.background = "#222";
                    btnDash.style.color = "#555";
                    btnDash.style.borderColor = "#333";
                    btnDash.disabled = true; // 多選或空選時強制停用
                }
            }
        }


        function deleteSelected() {
            if (selectedIds.size === 0) return;
            if (confirm(`Delete ${selectedIds.size} selected item(s)?`)) {
                saveHistory(); annots = annots.filter(a => !selectedIds.has(a.id)); selectedIds.clear(); unsavedChanges = true; draw();
            }
        }

        // 拖曳/縮放狀態：記錄按下時的滑鼠位置、原始 rect 與畫面位置，移動時以「總位移」換算，放開後才寫歷史紀錄
        const MIN_BOX_SIZE = 2; // PDF pt
        let dragState = null;

        function findBoxDiv(id) {
            const layer = document.getElementById("layer");
            return Array.from(layer.children).find(d => d.dataset && d.dataset.id === id) || null;
        }

        function beginDrag(e, ids, mode) {
            const items = [];
            ids.forEach(id => {
                const a = annots.find(x => x.id === id);
                if (!a) return;
                const div = findBoxDiv(id);
                items.push({
                    a, div, rect: a.rect.slice(),
                    left: div ? parseFloat(div.style.left) || 0 : 0,
                    top: div ? parseFloat(div.style.top) || 0 : 0,
                    width: div ? parseFloat(div.style.width) || 0 : 0,
                    height: div ? parseFloat(div.style.height) || 0 : 0
                });
            });
            dragState = { mode, x: e.clientX, y: e.clientY, scale: curScale(), history: JSON.stringify(annots), items };
        }

        function moveDrag(e) {
            const sx = e.clientX - dragState.x, sy = e.clientY - dragState.y;
            const dx = sx / dragState.scale, dy = sy / dragState.scale;
            if (dragState.mode === "move") {
                dragState.items.forEach(it => {
                    const r = it.rect;
                    it.a.rect = [r[0] + dx, r[1] - dy, r[2] + dx, r[3] - dy];
                    if (it.div) { it.div.style.left = (it.left + sx) + "px"; it.div.style.top = (it.top + sy) + "px"; }
                });
            } else {
                const it = dragState.items[0];
                if (!it) return;
                const r = it.rect;
                // 右下角控制點：右邊界 rect[2] 隨 dx、底邊界 rect[1] 隨 dy（PDF y 向上），並保留最小尺寸
                const right = Math.max(r[2] + dx, r[0] + MIN_BOX_SIZE);
                const bottom = Math.min(r[1] - dy, r[3] - MIN_BOX_SIZE);
                it.a.rect = [r[0], bottom, right, r[3]];
                if (it.div) {
                    it.div.style.width = Math.max(it.width + sx, MIN_BOX_SIZE * dragState.scale) + "px";
                    it.div.style.height = Math.max(it.height + sy, MIN_BOX_SIZE * dragState.scale) + "px";
                }
            }
        }

        function endDrag() {
            const st = dragState;
            dragState = null;
            if (!st) return;
            let changed = false;
            st.items.forEach(it => {
                if (it.a.rect.join(",") !== it.rect.join(",")) { markDirty(it.a, "rect"); changed = true; }
            });
            if (changed) {
                historyStack.push(JSON.parse(st.history));
                if (historyStack.length > 30) historyStack.shift();
            }
            draw(); // 重新計算重疊警示、屬性面板與 QC 統計
        }

        function initEvents() {
            const layer = document.getElementById("layer"), mq = document.getElementById("marquee");
            layer.onmousedown = (e) => {
                lastMouseX = e.clientX; lastMouseY = e.clientY;
                if (e.target.classList.contains("resizer")) {
                    const id = e.target.parentElement && e.target.parentElement.dataset.id;
                    if (!id) return;
                    if (!selectedIds.has(id) || selectedIds.size !== 1) { selectedIds.clear(); selectedIds.add(id); draw(); }
                    isResizing = true; e.stopPropagation();
                    beginDrag(e, [id], "resize");
                } else if (e.target.classList.contains("annot-box")) {
                    isDragging = true; const id = e.target.dataset.id;
                    if (!e.ctrlKey && !selectedIds.has(id)) selectedIds.clear();
                    selectedIds.add(id); draw();
                    beginDrag(e, Array.from(selectedIds), "move");
                } else {
                    isMarquee = true; if (!e.ctrlKey) selectedIds.clear();
                    const rect = layer.getBoundingClientRect();
                    startX = e.clientX - rect.left; startY = e.clientY - rect.top;
                    mq.style.display = "block"; mq.style.width = "0"; mq.style.height = "0"; draw();
                }
            };
            window.onmousemove = (e) => {
                if ((isResizing || isDragging) && dragState) {
                    moveDrag(e);
                } else if (isMarquee) {
                    const rect = layer.getBoundingClientRect();
                    const curX = e.clientX - rect.left, curY = e.clientY - rect.top;
                    const mx = Math.min(startX, curX), my = Math.min(startY, curY), mw = Math.abs(curX - startX), mh = Math.abs(curY - startY);
                    mq.style.left = mx + "px"; mq.style.top = my + "px"; mq.style.width = mw + "px"; mq.style.height = mh + "px";
                    document.querySelectorAll(".annot-box").forEach(box => {
                        const bx = box.offsetLeft, by = box.offsetTop, bw = box.offsetWidth, bh = box.offsetHeight;
                        if (bx < mx + mw && bx + bw > mx && by < my + mh && by + bh > my) selectedIds.add(box.dataset.id);
                    });
                    draw();
                }
            };
            window.onmouseup = () => {
                const wasEditing = isDragging || isResizing;
                isDragging = false; isMarquee = false; isResizing = false; mq.style.display = "none";
                if (wasEditing) endDrag();
            };
        }

        function handleKeyDown(e) {
            // ============================================================
            // 💡【修改 1】：焦點在任何可輸入元件（INPUT/TEXTAREA/SELECT/contentEditable）時完全不觸發快捷鍵
            // ============================================================
            if (isEditableTarget(e.target)) return;
            
            if ((e.ctrlKey || e.metaKey) && e.key === 'z') { e.preventDefault(); undo(); return; }
            if (selectedIds.size === 0) return;
            
            // ============================================================
            // 💡【修改 2】：移除 e.key === "Backspace"，嚴格限制只有 Delete 才能刪除
            // ============================================================
            if (e.key === "Delete") { deleteSelected(); return; }
            
            const step = (e.shiftKey ? 5 : 1) / curScale(); // 每次移動 1 (Shift: 5) 個螢幕像素
            selectedIds.forEach(id => {
                const a = annots.find(x => x.id === id);
                if (!a) return; // 微調：加上防錯，確保選中的 ID 依然存在
                
                if (e.key === "ArrowLeft") { a.rect[0] -= step; a.rect[2] -= step; }
                if (e.key === "ArrowRight") { a.rect[0] += step; a.rect[2] += step; }
                if (e.key === "ArrowUp") { a.rect[1] += step; a.rect[3] += step; }
                if (e.key === "ArrowDown") { a.rect[1] -= step; a.rect[3] -= step; }
                if (e.key.startsWith("Arrow")) markDirty(a, "rect");
            });
            draw(); 
            if (e.key.startsWith("Arrow")) e.preventDefault();
        }


        function applyBatchProps() {
            saveHistory();
            const nw = parseFloat(document.getElementById("inp_w").value), nh = parseFloat(document.getElementById("inp_h").value);
            const nfs = parseFloat(document.getElementById("inp_fs").value), nx1 = parseFloat(document.getElementById("inp_x1").value), ny1 = parseFloat(document.getElementById("inp_y1").value);
            
            // ============================================================
            // 💡【關鍵新增】：獲取你的顏色下拉選單物件
            // ============================================================
            const colorEl = document.getElementById("inp_color");

            selectedIds.forEach(id => {
                const a = annots.find(x => x.id === id);
                if (!a) return; // 防錯機制
                const beforeRect = a.rect.join(","), beforeFs = a.fontSize, beforeColor = a.color;

                if (!isNaN(nx1)) { let w = a.rect[2]-a.rect[0]; a.rect[0]=nx1; a.rect[2]=nx1+w; }
                if (!isNaN(ny1)) { let h = a.rect[3]-a.rect[1]; a.rect[1]=ny1; a.rect[3]=ny1+h; }
                if (!isNaN(nw)) a.rect[2] = a.rect[0] + nw;
                if (!isNaN(nh)) a.rect[3] = a.rect[1] + nh;
                if (!isNaN(nfs)) a.fontSize = nfs;

                // ============================================================
                // 💡【關鍵新增】：只有當選單有被更動、存有新顏色時，按下按鈕才寫入記憶體！
                // ============================================================
                if (colorEl && colorEl.dataset.chosenColor) {
                    a.color = colorEl.dataset.chosenColor;
                }
                if (a.rect.join(",") !== beforeRect) markDirty(a, "rect");
                if (a.fontSize !== beforeFs) markDirty(a, "fontSize");
                if (a.color !== beforeColor) markDirty(a, "color");
            });

            // 批量寫入完成後，執行你原本寫好的核心 draw()，讓畫布上的方框一鍵集體進行變色！
            draw();

            // ============================================================
            // 💡【關鍵新增】：重新繪製完成後，隨手清除選單的多選換色暫存，防止下一次干擾
            // ============================================================
            if (colorEl) delete colorEl.dataset.chosenColor;
        }


        function alignBatch(type) {
            if (selectedIds.size < 2) return; // 至少選兩個才對齊
            saveHistory();
            
            const selectedAnnots = annots.filter(a => selectedIds.has(a.id));
            
            // 取得基準值（PDF 座標 y 軸向上：rect[3] 是上緣、rect[1] 是下緣）
            let base;
            if (type === 'left')   base = Math.min(...selectedAnnots.map(a => a.rect[0]));
            if (type === 'right')  base = Math.max(...selectedAnnots.map(a => a.rect[2]));
            if (type === 'top')    base = Math.max(...selectedAnnots.map(a => a.rect[3]));
            if (type === 'bottom') base = Math.min(...selectedAnnots.map(a => a.rect[1]));

            selectedAnnots.forEach(a => {
                const w = a.rect[2] - a.rect[0];
                const h = a.rect[3] - a.rect[1];
                const before = a.rect.join(",");
                
                if (type === 'left') {
                    a.rect[0] = base; a.rect[2] = base + w;
                } else if (type === 'right') {
                    a.rect[2] = base; a.rect[0] = base - w;
                } else if (type === 'top') {
                    a.rect[3] = base; a.rect[1] = base - h;
                } else if (type === 'bottom') {
                    a.rect[1] = base; a.rect[3] = base + h;
                }
                if (a.rect.join(",") !== before) markDirty(a, "rect");
            });
            
            draw();
            document.getElementById("msg").textContent = `Aligned (${type})`;
        }
                
        function distribute(dir) {
            if (selectedIds.size < 3) {
                alert("Select at least three items."); return;
            }
            saveHistory();
            const selectedAnnots = annots.filter(a => selectedIds.has(a.id));

            if (dir === 'v') {
                // 垂直排列
                selectedAnnots.sort((a, b) => a.rect[1] - b.rect[1]);
                const firstY = selectedAnnots[0].rect[1];
                const lastY = selectedAnnots[selectedAnnots.length - 1].rect[1];
                const totalHeightOfBoxes = selectedAnnots.reduce((sum, a) => sum + Math.abs(a.rect[3] - a.rect[1]), 0);
                const totalGap = (lastY - firstY) - (totalHeightOfBoxes - Math.abs(selectedAnnots[selectedAnnots.length-1].rect[3] - selectedAnnots[selectedAnnots.length-1].rect[1]));
                const stepGap = totalGap / (selectedAnnots.length - 1);

                let currentY = firstY;
                selectedAnnots.forEach((a, i) => {
                    const h = Math.abs(a.rect[3] - a.rect[1]);
                    a.rect[1] = currentY;
                    a.rect[3] = currentY + h;
                    currentY += h + stepGap;
                    markDirty(a, "rect");
                });
            } else {
                // 水平排列 (解決你圖中的問題)
                // 1. 先按左側座標排序
                selectedAnnots.sort((a, b) => a.rect[0] - b.rect[0]);
                
                const firstX = selectedAnnots[0].rect[0];
                const lastX = selectedAnnots[selectedAnnots.length - 1].rect[0];
                
                // 2. 計算所有框框的總寬度 (不含最後一個，因為我們算的是間隙)
                let totalBoxWidths = 0;
                for(let i=0; i < selectedAnnots.length - 1; i++) {
                    totalBoxWidths += Math.abs(selectedAnnots[i].rect[2] - selectedAnnots[i].rect[0]);
                }

                // 3. 計算總間隙並平分
                const totalSpace = lastX - firstX;
                const stepGap = (totalSpace - totalBoxWidths) / (selectedAnnots.length - 1);

                // 4. 重新定位
                let currentX = firstX;
                selectedAnnots.forEach((a) => {
                    const w = Math.abs(a.rect[2] - a.rect[0]);
                    a.rect[0] = currentX;
                    a.rect[2] = currentX + w;
                    currentX += w + stepGap; // 移動到下一個框的起點
                    markDirty(a, "rect");
                });
            }
            draw();
        }

        // --- 核心修改：儲存中的狀態顯示 ---
        function submitSave() {
            const msgEl = document.getElementById("msg");
            if (loadInfo.fatal) {
                alert("XFDF failed to load. Saving is disabled:\n" + loadInfo.fatal);
                return;
            }
            msgEl.textContent = "Saving...";
            msgEl.style.color = "#ffc107"; // 轉為黃色提示

            // 文字比對基準一律使用載入時凍結的 origText（每次存檔後端都重新對原始 XFDF 套用）
            const finalizedAnnots = annots.map(a => {
                return {
                    id: a.id,
                    page: a.page,
                    rect: a.rect,
                    type: a.type,
                    fontSize: a.fontSize,
                    font: a.font,
                    isBold: a.isBold,
                    isDash: a.isDash,
                    color: a.color,
                    borderStyle: a.borderStyle,
                    text: a.text || "",                 // 最新文字
                    origText: a.origText || "",         // 載入時凍結的原始文字（永不清空）
                    dirty: a.dirty || {},               // 只有被修改過的欄位會寫回 XFDF
                    sourceId: a.sourceId || null,
                    srcXml: a.srcXml || null
                };
            });

            // 印出前端打包後的成果，您可以按 F12 檢查 Console 到底有沒有對！
            console.log("Save payload:", finalizedAnnots);

            fetch("/save", { 
                method: "POST", 
                headers: { "Content-Type": "application/json" }, // 加上 Content-Type 確保後端精準解析
                body: JSON.stringify(finalizedAnnots) 
            })
            .then(async res => {
                let payload = null;
                try { payload = await res.json(); } catch (e) { /* 非 JSON 回應 */ }
                if (!res.ok || !payload || payload.ok !== true) {
                    throw new Error((payload && payload.error) ? payload.error : `HTTP ${res.status}`);
                }
                return payload;
            })
            .then(payload => { 
                unsavedChanges = false;
                const warns = Array.isArray(payload.warnings) ? payload.warnings : [];
                if (warns.length > 0) {
                    console.warn("Save warnings:", warns);
                    msgEl.textContent = `Saved with ${warns.length} warning(s)`;
                    msgEl.style.color = "#ffc107";
                    alert(`Saved with ${warns.length} warning(s); some changes were not applied:\n\n` + warns.slice(0, 15).join("\n") + (warns.length > 15 ? "\n..." : ""));
                    return;
                }
                msgEl.textContent = "Saved successfully! Saved as a new file"; 
                msgEl.style.color = "#0f0";

                setTimeout(() => {
                    msgEl.textContent = "Ready";
                    msgEl.style.color = "#0f0";
                }, 3000); // 停留 3 秒
            })
            .catch(err => {
                console.error("Save failed:", err);
                msgEl.textContent = "Save failed: " + (err && err.message ? err.message : String(err));
                msgEl.style.color = "#f00";
            });
        }

        function changePage(num) { renderPage(pageNum + num); }
        // 新增心跳發送，每 3 秒自動通知後端「網頁還開啟著」
        try {
            const workerCode = `
                setInterval(() => {
                    self.postMessage('ping');
                }, 3000);
            `;
            const blob = new Blob([workerCode], { type: 'application/javascript' });
            const worker = new Worker(URL.createObjectURL(blob));
            
            worker.onmessage = function() {
                fetch('/heartbeat', { method: 'POST' }).catch(() => {});
            };
        } catch (e) {
            // 備用方案：如果瀏覽器不支援 Worker，退回原本的 setInterval
            setInterval(() => {
                fetch('/heartbeat', { method: 'POST' }).catch(() => {});
            }, 3000);
        }
    </script>
</body>
</html>
"""

# 設定全域主題風格（可選 'blue', 'green', 'dark-blue'）
ctk.set_appearance_mode("System")  # 跟隨系統主題 (Dark/Light)
ctk.set_default_color_theme("blue")

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

# === UI 選擇 ===
def launch_ui():
    # 背景執行緒不可直接操作 Tk 元件：只把事件放進佇列，由主執行緒用 root.after 輪詢處理
    ui_events = queue.Queue()

    def reset_button():
        start_btn.configure(
            text="Launch Editor",
            state="normal",
            fg_color=["#3a7ebf", "#1f538d"]  # 恢復成原廠預設藍色
        )

    def poll_ui_events():
        try:
            while True:
                if ui_events.get_nowait() == "stopped":
                    reset_button()
        except queue.Empty:
            pass
        root.after(200, poll_ui_events)

    def start_server():
        # 在主執行緒先驗證檔案、port 並綁定 socket；失敗就顯示錯誤，按鈕維持可用
        try:
            server = create_server(pdf_var.get(), xfdf_var.get(), port_var.get())
        except ValueError as e:
            messagebox.showerror("無法啟動 aCRF Editor", str(e))
            return
        except OSError as e:
            messagebox.showerror("無法啟動 aCRF Editor",
                                 f"無法使用 Port {port_var.get().strip()}（可能已被其他程式佔用）：\n{e}")
            return

        threading.Thread(
            target=serve_server,
            args=(server, lambda: ui_events.put("stopped")),
            daemon=True
        ).start()

        # 啟動後讓按鈕顯示已啟動狀態
        start_btn.configure(text="Server Running...", state="disabled", fg_color="#2ecc71")

    def choose_pdf():
        path = filedialog.askopenfilename(filetypes=[("PDF files", "*.pdf")])
        if path:
            pdf_var.set(path)

    def choose_xfdf():
        path = filedialog.askopenfilename(filetypes=[("XFDF files", "*.xfdf")])
        if path:
            xfdf_var.set(path)

    # 初始化主視窗
    root = ctk.CTk()
    root.title("aCRF Editor Launcher")
    root.geometry("520x320")
    root.resizable(False, False)

    pdf_var = ctk.StringVar()
    xfdf_var = ctk.StringVar()
    port_var = ctk.StringVar(value="8080")

    # === 標題區塊 ===
    title_label = ctk.CTkLabel(root, text="aCRF Editor", font=ctk.CTkFont(size=24, weight="bold"))
    title_label.pack(pady=(20, 15))

    # === 輸入表單容器 ===
    form_frame = ctk.CTkFrame(root, fg_color="transparent")
    form_frame.pack(padx=30, fill="x")

    # PDF 欄位
    ctk.CTkLabel(form_frame, text="PDF File:", font=ctk.CTkFont(size=13)).grid(row=0, column=0, sticky="w", pady=8)
    pdf_entry = ctk.CTkEntry(form_frame, textvariable=pdf_var, width=280, placeholder_text="Select aCRF PDF...")
    pdf_entry.grid(row=0, column=1, padx=10, pady=8)
    ctk.CTkButton(form_frame, text="Browse", width=80, command=choose_pdf).grid(row=0, column=2, pady=8)

    # XFDF 欄位
    ctk.CTkLabel(form_frame, text="XFDF File:", font=ctk.CTkFont(size=13)).grid(row=1, column=0, sticky="w", pady=8)
    xfdf_entry = ctk.CTkEntry(form_frame, textvariable=xfdf_var, width=280, placeholder_text="Select XFDF data...")
    xfdf_entry.grid(row=1, column=1, padx=10, pady=8)
    ctk.CTkButton(form_frame, text="Browse", width=80, command=choose_xfdf).grid(row=1, column=2, pady=8)

    # Port 欄位
    ctk.CTkLabel(form_frame, text="Server Port:", font=ctk.CTkFont(size=13)).grid(row=2, column=0, sticky="w", pady=8)
    port_entry = ctk.CTkEntry(form_frame, textvariable=port_var, width=100)
    port_entry.grid(row=2, column=1, sticky="w", padx=10, pady=8)

    # === 底部啟動按鈕 ===
    start_btn = ctk.CTkButton(root, text="Launch Editor", font=ctk.CTkFont(size=15, weight="bold"), width=200, height=40, command=start_server)
    start_btn.pack(pady=(25, 20))

    root.after(200, poll_ui_events)
    root.mainloop()

# ============================================================
# 2. 伺服器邏輯
# ============================================================
_STATIC_FILES = {"/pdf.js": "pdf.js", "/pdf.worker.js": "pdf.worker.js"}


def _app_dirs():
    """靜態檔 (pdf.js) 搜尋目錄：支援原始碼 / exe 同層 / PyInstaller 內嵌資源。"""
    if hasattr(sys, '_MEIPASS'):
        return [os.path.dirname(sys.executable), sys._MEIPASS]
    return [os.path.dirname(os.path.abspath(__file__))]


def _error_log_dirs():
    return [os.path.join(os.path.expanduser("~"), "Desktop"), _app_dirs()[0], tempfile.gettempdir()]


def _write_error_log(text):
    """依序嘗試 桌面 -> 程式目錄 -> 系統暫存目錄寫入錯誤日誌；全部失敗則回傳 None。"""
    for d in _error_log_dirs():
        path = os.path.join(d, "server_error.txt")
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n{text}\n")
            return path
        except OSError:
            continue
    return None


def _json_for_script(obj):
    """安全嵌入 <script> 的 JSON：跳脫 < > &，避免標註含 </script> 破壞頁面。"""
    return (json.dumps(obj, ensure_ascii=True)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def _clean_path(p):
    return str(p or "").strip().strip("{}").strip().strip('"')


class _EditorServer(socketserver.TCPServer):
    # Windows 上 SO_REUSEADDR 允許重複綁定同 port；僅在非 Windows 啟用
    allow_reuse_address = (os.name != "nt")


def create_server(pdf_file, xfdf_file, port):
    """在主執行緒驗證檔案與 port 並綁定 socket；失敗拋出 ValueError / OSError。"""
    pdf_file = _clean_path(pdf_file)
    xfdf_file = _clean_path(xfdf_file)
    if not pdf_file or not os.path.isfile(pdf_file):
        raise ValueError(f"找不到 PDF 檔案：{pdf_file or '(未選擇)'}")
    if not xfdf_file or not os.path.isfile(xfdf_file):
        raise ValueError(f"找不到 XFDF 檔案：{xfdf_file or '(未選擇)'}")
    try:
        port = int(str(port).strip() or "8080")
    except ValueError:
        raise ValueError(f"Port 必須為數字：{port}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"Port 範圍必須在 1 到 65535：{port}")
    output_xfdf_file = os.path.splitext(xfdf_file)[0] + "_updated.xfdf"
    app_dirs = _app_dirs()

    class CustomHandler(http.server.BaseHTTPRequestHandler):
        def _send_bytes(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            # 心跳每 3 秒一次，不寫入日誌；無主控台 (打包成視窗程式) 時 stderr 可能是 None
            if getattr(self, "path", "").split("?", 1)[0] == "/heartbeat" or sys.stderr is None:
                return
            super().log_message(fmt, *args)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                # 先完整產生頁面，成功才送出 200；失敗回 500 並寫錯誤日誌
                try:
                    load_report = {}
                    data = parse_xfdf_to_json(xfdf_file, load_report)
                    load_report["session"] = self.server.session_token
                    subs = {"__ANNOT_JSON__": _json_for_script(data), "__LOAD_INFO__": _json_for_script(load_report)}
                    page = re.sub(r"__ANNOT_JSON__|__LOAD_INFO__", lambda m: subs[m.group(0)], HTML_TEMPLATE)
                    body = page.encode("utf-8")
                except Exception:
                    traceback.print_exc()
                    log_path = _write_error_log(traceback.format_exc())
                    msg = "頁面產生失敗" + (f"（詳見 {log_path}）" if log_path else "")
                    self._send_bytes(500, msg.encode("utf-8"), "text/plain; charset=utf-8")
                    return
                self.server.last_heartbeat = time.time()  # 載入頁面即視為首次活動
                self._send_bytes(200, body, "text/html; charset=utf-8")
                return
            if path == "/pdf":
                # PDF 以二進位串流回傳，避免 Base64 嵌進 HTML 造成卡頓與記憶體膨脹
                try:
                    with open(pdf_file, "rb") as f:
                        pdf_bytes = f.read()
                except OSError:
                    traceback.print_exc()
                    self.send_error(404, "PDF not readable")
                    return
                self._send_bytes(200, pdf_bytes, "application/pdf")
                return
            if path in _STATIC_FILES:
                for d in app_dirs:
                    fp = os.path.join(d, _STATIC_FILES[path])
                    if os.path.isfile(fp):
                        with open(fp, "rb") as f:
                            self._send_bytes(200, f.read(), "application/javascript; charset=utf-8")
                        return
            self.send_error(404, "Not found")

        def _send_json(self, status, payload):
            # 統一錯誤回傳格式：{"ok": true, ...} 或 {"ok": false, "error": "原因"}
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def do_POST(self):
            path = self.path.split("?", 1)[0]

            if path == "/heartbeat":
                self.server.last_heartbeat = time.time()
                self._send_bytes(200, b'{"status":"ok"}', "application/json")
                return

            if path == "/save":
                try:
                    length = int(self.headers.get('Content-Length'))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "Missing or invalid Content-Length"})
                    return
                if length <= 0:
                    self._send_json(400, {"ok": False, "error": "Empty request body"})
                    return
                try:
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                except ValueError as e:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
                    return
                if not isinstance(data, list):
                    self._send_json(400, {"ok": False, "error": "Payload must be a JSON array of annotations"})
                    return

                try:
                    warnings = save_json_to_xfdf(data, xfdf_file, output_xfdf_file)
                except SaveRefused as e:
                    self._send_json(409, {"ok": False, "error": f"拒絕存檔：{e}"})
                    return
                except Exception as e:
                    traceback.print_exc()
                    self._send_json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
                    return

                self._send_json(200, {"ok": True, "output": output_xfdf_file, "warnings": warnings})
                return

            if path == "/clip":
                # 跨 session 複製時依 ID 取得原始 XFDF 中對應的 <freetext> 區塊
                try:
                    length = int(self.headers.get('Content-Length'))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "Missing or invalid Content-Length"})
                    return
                if length <= 0:
                    self._send_json(400, {"ok": False, "error": "Empty request body"})
                    return
                try:
                    req = json.loads(self.rfile.read(length).decode("utf-8"))
                except ValueError as e:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
                    return
                ids = req.get("ids") if isinstance(req, dict) else None
                if not isinstance(ids, list) or len(ids) > 500:
                    self._send_json(400, {"ok": False, "error": "ids must be a list of at most 500 items"})
                    return
                try:
                    with open(xfdf_file, 'r', encoding='utf-8') as f:
                        content = f.read()
                    xml_map = {}
                    for cid in ids:
                        if not isinstance(cid, str) or not cid or cid in xml_map:
                            continue
                        m = _freetext_pattern(cid, allow_self_closing=False).search(content)
                        if m:
                            xml_map[cid] = m.group(0)
                except Exception as e:
                    traceback.print_exc()
                    self._send_json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
                    return
                self._send_json(200, {"ok": True, "xml": xml_map})
                return

            self._send_json(404, {"ok": False, "error": f"Unknown path: {path}"})

    server = _EditorServer(("127.0.0.1", port), CustomHandler)
    server.last_heartbeat = time.time()
    server.session_token = secrets.token_hex(8)
    server.editor_url = f"http://127.0.0.1:{port}"
    return server


def serve_server(server, on_stopped=None, open_browser=True, heartbeat_timeout=30, startup_grace=8):
    """在背景執行緒執行伺服器，心跳逾時自動關閉並釋放 socket，結束時呼叫 on_stopped。"""
    stop_event = threading.Event()

    # 預留瀏覽器首次開啟與載入的寬限期，之後超過 heartbeat_timeout 未收到心跳才關閉
    def check_browser_lifecycle():
        if stop_event.wait(startup_grace):
            return
        while not stop_event.wait(2):
            elapsed = time.time() - server.last_heartbeat
            if elapsed > heartbeat_timeout:
                print(f"瀏覽器已失去連線超過 {elapsed:.1f} 秒，正在自動關閉伺服器...")
                server.shutdown()
                return

    threading.Thread(target=check_browser_lifecycle, daemon=True).start()
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(server.editor_url,), daemon=True).start()

    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
        if on_stopped:
            on_stopped()


def run_server(pdf_file, xfdf_file, port, on_browser_close_callback=None):
    server = create_server(pdf_file, xfdf_file, port)
    serve_server(server, on_browser_close_callback)


if __name__ == "__main__":
    launch_ui()
