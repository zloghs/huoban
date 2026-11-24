"""EPUB 导入（G6）：把一本现成的 EPUB 拆回章节树（中间态）+ 图片目录。

为什么要做这条线：清洗与打包只通过章节树对话，
所以"导入一本 EPUB"最自然的落点就是**产出同一份章节树**。之后的流程
（改字、调排版、重新打包）与 TXT 那条线完全一样，不需要两套渲染器。

设计边界（docs/gui-design.md 的「EPUB 导入」一节）：
- **重排，不是转换**：走章节树重新决定每段是什么（正文/标题/图说/脚注），
  字符级格式（加粗、斜体、字号）一律丢弃；**注音（ruby）是例外** —— 它算信息不算
  格式（人名怎么念、代号原文是哪个英文词），收进 `Paragraph.ruby`，打包时还原成
  `<ruby>`，TXT 输出只留 base；
- **章节边界以 NCX/nav 为准**，不信正文里的大字标题 —— 网上下载的
  txt 的"标题"经常是整段加粗正文；
- **图片落盘不落内存**：一本 54 张图的画册全塞进内存再写盘，峰值会翻倍；
- 不支持 DRM（内容被加密就报错，不猜密钥）；固定版式（pre-paginated）报错。

三条"宁缺勿滥"的纪律：
1. 图片文件名一律由我们自己生成（img001.jpg…），不用原书名字 ——
   真实样本里出现过 `**::**::::…` 这种带 `*` 与 `:` 的混淆文件名，
   在 Windows 上根本写不出来；
2. 装饰图（同一张图全书引用超过阈值）与封面图不进正文；
3. 读不出来的东西（尺寸、锚点、缺图）只降级 + 记警告，不让整本书导入失败。
"""

from __future__ import annotations

import hashlib
import html.parser
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from .clean import _is_separator_line
from .encoding import decode_markup
from .model import (
    Book,
    Chapter,
    Paragraph,
    fit_refs,
    normalize_rows,
    parse_heading,
    table_plain_text,
)
from .writes import atomic_write, ensure_safe_directory, same_file

# 图片扩展名与 media-type。与 epub.py 的 _IMAGE_TYPES 保持一致（那边是打包侧）。
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif")
_MEDIA_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
}

# 各图片格式的文件头。只用来判"这到底是不是一张图"与决定落盘扩展名 ——
# 扩展名是原书随口写的，字节才是事实（真实样本里有 .jpg 里装 PNG 的）。
_MAGIC_PNG = b"\x89PNG\r\n\x1a\n"
_MAGIC_JPG = b"\xff\xd8\xff"
_MAGIC_GIF = b"GIF8"

# 装饰图阈值（docs/gui-design.md 的「三类图片判定」一节）：同一张图全书被引用超过这么多次，就认为它不是内容，
# 而是"每章顶部的 logo""脚注引用图标"这类排版装饰。
#
# 这个数 2026-10-28 用 349 本真 EPUB（其中 91 本带图，共 3,157 张图次引用）实测过：
# 引用 1 次的 2,951 张（93.5%）、2 次 107 张，3–8 次合计只有 35 张，
# **9 与 10 是空的**，家具图从 11 次起跳（11/15/16/18…直到 2,241 与 3,386）。
# 所以 10 落在真正的空带上：观察到的每一张家具图都还能被丢掉，而 3–8 次那一小撮
# 分不清是插图还是纹样的，一律按"是内容"处理。
# 原来写 5 的依据是"装饰图 79~2241 次、插图 1 次，5 是很宽的缝"—— 那句已被这批
# 样本证伪：家具图的下限其实低到 11 次，5 落在 3–10 这条模糊带里。
# 留下装饰图的代价是一本书里多几张废图，误删插图的代价是内容没了 —— 不对等。
DECORATIVE_THRESHOLD = 10

# 书前内容的标题关键词（docs/gui-design.md 的「章节切分」一节里的「前附」）。
# 只在切出第一个正文章节之前生效：之后标题里带「序」也当章节（番外里常有「序」）。
#
# 「序」类不靠这张表做主判（见 _is_xu_title）：序章/序曲 与 序言 同一个字开头，
# `any(word in key)` 分不开。但它仍是**带副标题写法**的唯一判据 ——
# "译序 致中国读者"去掉空白后以"读者"结尾，首尾两条规则都够不着。
_FRONT_WORDS = (
    "版权", "版权页", "扉页", "彩页", "制作说明", "内容简介", "简介", "前言",
    "序言", "自序", "代序", "译序", "推荐序", "出版说明", "编者的话",
    "凡例", "编例", "献词", "导读",
    # 「前附」是本工具自己打出来的书前卷（见 epub.FRONT_MATTER_TITLE）。
    # 认回前附卷，往返才闭环：不认的话它会被当成普通章，卷内子章的父子关系
    # 在第二次打包时就丢了。
    "前附",
)

# 「序」类标题的**正文**身份：以这些词开头的是正文章节，不是前附。
# 原来这里是拿长度挡的（`len(key) <= 3`），序曲只有两个字、比"序言"还短，
# 于是整首序曲被吞进前附、第一章前面多出 29 段（todo/0.3.1.md 记的那次）。
# 判据只能是"它是不是叙事结构的标记"，字数不是判据。
_BODY_XU_WORDS = (
    # 叙事结构（戏剧/音乐式的分段）
    "序章", "序篇", "序卷", "序部", "序幕", "序曲", "序诗", "序歌",
    "序场", "序回", "序奏", "序乐", "序集",
    # 编号/对局/军事类章节名（科幻、游戏、战争题材常见）
    "序列", "序号", "序数", "序盘", "序战",
    # 学术书的"序论/序说"是正文第一个论证单元（导论），不是序跋
    "序论", "序说",
)

# 「X序」形态的**前附**：序本身，序一/序二，自序/代序/译序/总序/小序，
# 推荐序/主编序/丛书序，第二版序/修订版序。
# 只认这些修饰语，**不认"短标题以序结尾"**：秩序、失序、乱序、时序、程序
# 都是两字的正文章节名，一刀切会把它们整批吞进前附。
# 代价是"王蒙序"这类"人名+序"会漏判成正文章节 —— 漏判只是书首多一个短章，
# 误判是正文段落跑进前附、章边界消失，两边代价不对等，宁可漏。
_XU_TAIL = re.compile(
    r"^(?:"
    r"[自代译原总小]|编者|作者|著者|译者|校注者|主编|出版者|推荐|丛书|文库|全集|文集"
    r"|新|再版|初版|新版|增订版?|修订版?|校订版?|重订版?|补订版?"
    r"|第[一二三四五六七八九十百零〇0-9]{1,3}(?:版|次印刷|次印|刷)"
    r"|(?:19|20)[0-9]{2}年(?:版)?"
    r")?[序叙]$"
)

# 「序」类标题只判主干：冒号/破折号/间隔号/括号之后是副标题，不参与判定。
# 真实目录里有"自序：我为什么写这本书""序——致读者""序（某某作）"。
_XU_SUBTITLE = re.compile(r"[：:、·・—–―\-－，,（(]")

# 包在标题最外层的括号（目录里"（序）""【自序】""「序」"这种写法）：括号本身
# 不是内容，判之前先脱掉 —— 不脱的话"（序）"既不以"序"开头也不以"序"结尾，
# 两条规则都够不着，会掉进正文变成一个章。
_XU_WRAP = "（）()【】〔〕[]「」『』《》〈〉"

# 前附卷在目录里的标题。必须与 epub.FRONT_MATTER_TITLE 一致；不能从 epub 导入
# （epub 反过来依赖 model/epubread 的数据结构，会成环）。导入自家产物时靠这个
# 名字认出已经成卷的前附，避免再套一层「前附」。
_FRONT_VOLUME_TITLE = "前附"

# 掌阅注标（`<img class="zhangyue-footnote" zy-footnote="注文">`）：整只标签抓下来
# 再单独取 src —— 属性顺序不受我们控制，正则不能依赖固定顺序，否则换序后会静默失效。
_ZY_NOTE_IMG_RE = re.compile(r"""<img\b[^>]*\bzy-footnote\s*=[^>]*>""", re.I)
_IMG_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"']+)["']""", re.I)

# 目录页：整页都是链接，重排后没有意义，直接丢弃（不占章节、不进前言）。
_TOC_WORDS = ("目录", "目次", "contents", "tableofcontents")

# 分片合并时允许剥掉的尾部标记（docs/gui-design.md 的「章节切分」一节）：「第二章 xxx（上）」与「（中）」
# 属于同一章。只认括号里是这些字/数字的，正文里合法的括号（如"（笑）"）不剥。
_PIECE_SUFFIX = re.compile(
    r"[（(]\s*(?:[一二三四五六七八九十百零〇0-9]{1,3}|上|中|下|全|续|完|终)\s*[）)]\s*$",
)

# 章节树里 title 可能带零宽字符（网上下载的 txt 常见），比标题前一律清掉。
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2028\u2029\ufeff\u2060]")


class EpubReadError(ValueError):
    """EPUB 读不进来（不是合法 ZIP / 没有 OPF / DRM 加密 / 固定版式）。

    为什么继承 ValueError：CLI 层已经在用 `except ValueError` 兜打包期的
    元数据错误，导入期"这本书根本读不了"属于同一类"用户得改输入"的错，
    不需要再教它认识一个新异常类型。
    """


# ---------- 小型数据结构 ----------


@dataclass
class _ManifestItem:
    id: str
    href: str
    media: str
    properties: str


@dataclass
class _Opf:
    base: str  # OPF 所在目录（包内路径），manifest href 都相对它
    version: str
    title: str
    author: str
    lang: str
    items: dict[str, _ManifestItem]
    spine: list[str]
    cover_id: str | None
    cover_page_href: str | None  # guide 里 type="cover" 指向的页面
    back_page_href: str | None   # guide 里 type="back" 指向的封底页
    meta: dict[str, str]


@dataclass
class _NavNode:
    """目录树的一个节点（NCX navPoint 或 nav.xhtml 的 <li>）。"""

    title: str
    doc: str = ""       # 已解析成 zip 条目名的目标文档（找不到就是空串）
    fragment: str = ""  # #anchor 部分（文档内切分用）
    children: list[_NavNode] = field(default_factory=list)
    order: int = 0      # 先序遍历序号（位置回退时保持目录顺序）
    depth: int = 0      # 原目录深度，与标题采用的卷章排版分开保存
    front: bool = False # 是否书前内容：自己命中前附词，或父条目已经是书前内容


@dataclass
class EpubImport:
    """一次导入的结果：章节树 + 一份给人看的报告。

    为什么报告与 Book 分开返回：Book 是给下游（打包/编辑）用的，
    报告是给人核对"这本书拆得对不对"用的 —— 混在一起会让章节树里
    塞满统计字段。
    """

    book: Book
    report: dict


# ---------- 文本小工具 ----------


def _clean_text(text: str) -> str:
    """段落/标题文本归一：去零宽、压 ASCII 空白、去首尾空白。

    为什么**保留**内部的 \\u3000（全角空格）：它是中文排版的一部分
    （"第一章　开端"里那个间隔、对话里的对齐空白），压成半角空格会让
    回环后的标题与原文逐字不一致。首尾的 \\u3000 由 strip() 去掉 ——
    网上下载的 txt 常用"　　正文"表示缩进，缩进交给 CSS text-indent，不能留。
    """
    if not text:
        return ""
    s = _ZERO_WIDTH.sub("", text).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\n\f\v]+", " ", s)
    return s.strip()


def _norm_key(text: str) -> str:
    """比较用的强归一：去掉所有空白。"""
    return re.sub(r"\s+", "", _ZERO_WIDTH.sub("", text or ""))


# 行内引用（正文里的 [1] 这类上标）在解析期间用哨兵占位：
# 解析时还不知道这段文字最后会被清洗成什么样（空白会被压缩、首尾会被 strip），
# 直接记字符偏移一定对不上。先塞一个不会被 _clean_text 动到的哨兵
# （\x01 和 \x02 都不属于它压缩的空白字符集），清洗完再按哨兵的真实位置
# 反算偏移，才不会把链接插到错的地方。
_REF_SENTINEL = re.compile("\x01(\\d+)\x02")

# 注音（`<ruby>文<rt>AYA</rt></ruby>`）的 base 也用哨兵标位：起点 \x03N\x04、
# 终点 \x05N\x06。理由与行内引用完全相同 —— `_clean_text` 会压空白、去零宽、
# strip 首尾，解析期记下的字符偏移到那时候已经不可信；而且 base 的长度只有
# 两个哨兵之间的文字定下来才知道（「和泉早希」是 4 个字，「文」是 1 个）。
# 两个哨兵一起被扫掉时，cur 已经是"干净文字"的下标，at/len 直接可用。
_RUBY_START = "\x03%d\x04"
_RUBY_END = "\x05%d\x06"
# 三种哨兵一次扫完：先删引用哨兵再删注音哨兵会让后者的偏移把前者的字符算进去。
# 上面那条 `_REF_SENTINEL` 留作引用哨兵的形状说明（本文件已不再单独用它扫描，
# 三种标记统一走这条合并正则）。
_INLINE_SENTINEL = re.compile("\x01(\\d+)\x02|\x03(\\d+)\x04|\x05(\\d+)\x06")


def _ext_from_magic(data: bytes) -> str | None:
    if data.startswith(_MAGIC_PNG):
        return ".png"
    if data.startswith(_MAGIC_JPG):
        return ".jpg"
    if data.startswith(_MAGIC_GIF):
        return ".gif"
    return None


def _image_size(data: bytes) -> tuple[int, int]:
    """从图片字节里读宽高（docs/gui-design.md 的「尺寸必须在解析时拿到」一节）。读不出来返回 (0, 0)，绝不抛异常。

    为什么不用 Pillow：它是可选依赖，打包/导入这条主路径不能因为
    "没装 Pillow"就整体不可用。三种格式的尺寸都在文件头里，标准库够了：
    - PNG：IHDR 块，偏移 16–19 宽、20–23 高，big-endian；
    - JPEG：扫段，遇到 SOF0/SOF1/SOF2… 时段内偏移 5–6 高、7–8 宽；
    - GIF：逻辑屏幕描述符，偏移 6–7 宽、8–9 高，little-endian。
    """
    if data.startswith(_MAGIC_PNG) and data[12:16] == b"IHDR" and len(data) >= 24:
        return (
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
        )
    if data.startswith(_MAGIC_GIF) and len(data) >= 10:
        return (
            int.from_bytes(data[6:8], "little"),
            int.from_bytes(data[8:10], "little"),
        )
    if data.startswith(_MAGIC_JPG):
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            # 填充字节（连续的 0xFF）与无长度的标记：跳过
            if marker == 0xFF:
                i += 1
                continue
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = int.from_bytes(data[i + 2:i + 4], "big")
            if seg_len < 2:
                break
            # SOF0/SOF1/SOF2/SOF3/SOF5/SOF6/SOF7/SOF9…SOF15（除 DHT/JPG/DAC）
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height = int.from_bytes(data[i + 5:i + 7], "big")
                width = int.from_bytes(data[i + 7:i + 9], "big")
                return width, height
            i += 2 + seg_len
    return (0, 0)


def _warn_once(warnings: list[str], message: str) -> None:
    if message not in warnings:
        warnings.append(message)


# ---------- 包内路径解析 ----------


def _make_resolver(names: list[str]):
    """造一个"包内 href → zip 条目名"的解析器。

    为什么不能直接 endswith 比对：真实样本（缝隙）的 href 是百分号编码的
    （`%2A` = `*`、`%3A` = `:`），zip 条目名里却是字面字符；另外 OPF 可能
    不在包根（OEBPS/content.opf），href 相对 OPF 目录。两层都要处理。
    """
    exact: dict[str, str] = {}
    folded: dict[str, str] = {}
    for name in names:
        decoded = unquote(name)
        exact[decoded] = name
        folded.setdefault(decoded.lower(), name)

    def resolve(href: str | None, base: str = "") -> str | None:
        if not href:
            return None
        raw = unquote(str(href).split("#")[0]).strip()
        if not raw:
            return None
        if raw.startswith(("http://", "https://", "data:", "//")):
            return None
        if raw.startswith("/"):
            cand = posixpath.normpath(raw.lstrip("/"))
        else:
            cand = posixpath.normpath(posixpath.join(base, raw)) if base else posixpath.normpath(raw)
        if cand in exact:
            return exact[cand]
        if cand.lower() in folded:
            return folded[cand.lower()]
        # 兜底：有的包 base 目录写错（href 已经带了 OEBPS/），按后缀唯一匹配。
        hits = [n for decoded, n in exact.items() if decoded.endswith("/" + raw)]
        if len(hits) == 1:
            return hits[0]
        return None

    return resolve


def _find_opf(zf: zipfile.ZipFile, names: list[str], warnings: list[str]) -> str:
    """找 OPF：先信 container.xml，其次在包里扫 *.opf。

    **必须返回包里真实存在的条目名**（B09）：container 的 `full-path` 可能是
    百分号编码（`%E5%86%85%E5%AE%B9.opf`），而 zip 条目叫 `内容.opf`。
    校验时 unquote 了、返回时却交编码串给 `zf.read()`，会漏出 KeyError。
    """
    lookup = {unquote(n): n for n in names}
    if "META-INF/container.xml" in names:
        try:
            root = ET.fromstring(zf.read("META-INF/container.xml"))
        except ET.ParseError:
            root = None
        if root is not None:
            for el in root.iter():
                if el.tag.split("}")[-1] == "rootfile":
                    path = el.get("full-path")
                    if path:
                        hit = lookup.get(unquote(path))
                        if hit:
                            return hit
                        warnings.append(
                            f"container.xml 指向的 {path} 在包里不存在，改为扫描 *.opf",
                        )
    cands = [n for n in names if n.lower().endswith(".opf")]
    if not cands:
        raise EpubReadError("这个包里没有 OPF（content.opf）：不是一本完整的 EPUB")
    if len(cands) > 1:
        warnings.append(f"包里有 {len(cands)} 个 .opf，取第一个：{cands[0]}")
    return cands[0]


def _parse_opf(zf: zipfile.ZipFile, opf_path: str) -> _Opf:
    try:
        root = ET.fromstring(zf.read(opf_path))
    except ET.ParseError as exc:
        raise EpubReadError(f"OPF 不是合法的 XML（{opf_path}）：{exc}") from exc

    def local(tag: str) -> str:
        return tag.rsplit("}", maxsplit=1)[-1].lower()

    items: dict[str, _ManifestItem] = {}
    spine: list[str] = []
    meta: dict[str, str] = {}
    title = author = lang = ""
    cover_id = None
    cover_page = None
    back_page = None
    for el in root.iter():
        name = local(el.tag)
        if name == "item":
            iid = el.get("id") or ""
            if iid:
                items[iid] = _ManifestItem(
                    id=iid,
                    href=el.get("href") or "",
                    media=(el.get("media-type") or "").lower(),
                    properties=(el.get("properties") or "").lower(),
                )
        elif name == "itemref":
            idref = el.get("idref")
            if idref:
                spine.append(idref)
        elif name == "meta":
            key = el.get("property") or el.get("name") or ""
            # EPUB3 的 <meta property="...">pre-paginated</meta> 把值写成元素文本，
            # EPUB2 的 <meta name="..." content="..."/> 把值写成属性 —— 两种都要认。
            value = el.get("content")
            if value is None:
                value = (el.text or "").strip()
            if key:
                meta[key.lower()] = value
            if (el.get("name") or "").lower() == "cover" and value:
                cover_id = value
        elif name == "reference":
            rtype = (el.get("type") or "").lower()
            if rtype == "cover" and el.get("href"):
                cover_page = el.get("href")
            elif rtype == "back" and el.get("href"):
                # 封底页的来源：封底页本身会被整页跳过（见 _is_generated_page），
                # 这条 href 只在"页面里抠不出图 / 页面缺失"时当兜底。
                back_page = el.get("href")
        elif name == "title" and not title:
            title = _clean_text("".join(el.itertext()))
        elif name == "creator" and not author:
            author = _clean_text("".join(el.itertext()))
        elif name == "language" and not lang:
            lang = _clean_text("".join(el.itertext()))

    # cover 的两条来源：EPUB2 的 <meta name="cover">，EPUB3 的 properties="cover-image"。
    if not cover_id:
        for item in items.values():
            if "cover-image" in item.properties:
                cover_id = item.id
                break
    return _Opf(
        base=posixpath.dirname(opf_path),
        version=(root.get("version") or "").strip(),
        title=title,
        author=author,
        lang=lang,
        items=items,
        spine=spine,
        cover_id=cover_id,
        cover_page_href=cover_page,
        back_page_href=back_page,
        meta=meta,
    )


def _check_fixed_layout(opf: _Opf, warnings: list[str] | None = None) -> None:
    """固定版式（pre-paginated）直接报错：它每一页都是设计好的版心，
    重排等于把漫画拆成一堆散图，不如明说做不了。

    EPUB3 声明固定版式有两个地方，两个都得认：
    - 全局：`<meta property="rendition:layout">pre-paginated</meta>`；
    - 按条目覆盖：manifest 里 `properties="rendition:layout-pre-paginated"`
      （或省略前缀的 `page-layout` 变体）。
    只查全局 meta 会漏掉「整本漫画只在每个正文条目上标了固定版式」这种包 ——
    那会把设计好的整页当普通正文重排，出来的书全乱。

    部分条目才是固定版式时不整本报错（混排的包里其余章节仍然可读），
    改成一条警告点名数量，让用户自己判断要不要继续用这份产物。
    """
    layout = (opf.meta.get("rendition:layout") or "").strip().lower()
    fixed = (opf.meta.get("fixed-layout") or "").strip().lower()
    if layout == "pre-paginated" or fixed in ("true", "yes", "1"):
        raise EpubReadError("这本是固定版式（pre-paginated），无法重排")
    # spine 才是"正文条目"：图片、字体等资源也可能在 properties 里带别的标记，
    # 只按 spine 数，避免把一本正常重排书里的某张图误判成固定版式整本。
    spine_items = [opf.items[idref] for idref in opf.spine if idref in opf.items]
    fixed_items = [it for it in spine_items if "pre-paginated" in it.properties]
    if not fixed_items:
        return
    if len(fixed_items) == len(spine_items):
        raise EpubReadError("这本是固定版式（pre-paginated），无法重排")
    if warnings is not None:
        warnings.append(
            f"spine 里有 {len(fixed_items)}/{len(spine_items)} 个文档声明了固定版式"
            "（pre-paginated），这几篇重排后会变形",
        )


def _check_drm(
    zf: zipfile.ZipFile,
    names: list[str],
    resolve,
    warnings: list[str],
    opf: _Opf | None = None,
) -> list[str]:
    """检查 META-INF/encryption.xml：正文被加密就报错，其余资源分别说清楚。

    为什么不一见 encryption.xml 就拒绝：Adobe 的字体混淆（idpf.org/2008/embedding）
    与"只加密一个 CSS"在真实样本里都出现过（缝隙那本），正文完全可读，
    拒掉等于白白丢掉一本能导入的书。真正读不了的只有正文被加密这一种。

    分类不能只看扩展名：加密条目的 URI 写成 `Text/ch` 这种没扩展名的形式就绕过去了。
    所以"是不是正文"优先按 manifest 的 media-type 判，扩展名只作兜底。
    各类资源的后果也不一样，得分别说——原来那句「已跳过，不影响正文导入」是空话：
    代码里没有任何跳过逻辑，被加密的图片会和正常图片一样落盘（只是内容是乱码）。
    """
    if "META-INF/encryption.xml" not in names:
        return []
    try:
        root = ET.fromstring(zf.read("META-INF/encryption.xml"))
    except ET.ParseError:
        warnings.append("META-INF/encryption.xml 不是合法 XML，按没有加密处理")
        return []
    encrypted: list[str] = []
    for el in root.iter():
        if el.tag.split("}")[-1] == "CipherReference":
            uri = el.get("URI")
            if uri:
                encrypted.append(unquote(uri))
    if not encrypted:
        return []
    # 按 media-type 认正文（比扩展名可靠）；解析不出来的条目再看扩展名。
    doc_paths: set[str] = set()
    img_paths: set[str] = set()
    if opf is not None:
        for item in opf.items.values():
            resolved = resolve(item.href, opf.base)
            if not resolved:
                continue
            media = item.media.lower()
            if media.endswith("xhtml+xml") or media.endswith("html") or media.endswith("xml"):
                doc_paths.add(resolved)
            elif media.startswith("image/"):
                img_paths.add(resolved)
    blocking = [
        u for u in encrypted
        if u in doc_paths
        or (u not in img_paths and u.lower().endswith((".xhtml", ".html", ".htm", ".opf", ".ncx", ".xml")))
    ]
    if blocking:
        raise EpubReadError(
            f"这本 EPUB 的正文有 DRM 加密（{len(blocking)} 个文档被加密，例如 "
            f"{posixpath.basename(blocking[0])}），无法导入",
        )
    imgs = [u for u in encrypted if u in img_paths or u.lower().endswith(IMAGE_EXTS)]
    others = [u for u in encrypted if u not in imgs]
    if imgs:
        warnings.append(
            f"包里有 {len(imgs)} 张图片被加密（DRM），无法解密：导入后这些图会缺失或变成乱码",
        )
    if others:
        warnings.append(
            f"包里有 {len(others)} 个非正文资源被加密（样式/字体），一律忽略：正文文字不受影响，"
            "但排版样式与内嵌字体会丢失",
        )
    return encrypted


# ---------- 目录（NCX / nav.xhtml） ----------


def _local(tag: str) -> str:
    return tag.rsplit("}", maxsplit=1)[-1]


def _parse_ncx(zf: zipfile.ZipFile, name: str, base: str, resolve, warnings: list[str]) -> list[_NavNode]:
    try:
        root = ET.fromstring(zf.read(name))
    except ET.ParseError:
        warnings.append(f"{posixpath.basename(name)} 不是合法 XML：当作没有 NCX 目录")
        return []
    navmap = None
    for el in root.iter():
        if _local(el.tag) == "navMap":
            navmap = el
            break
    if navmap is None:
        return []
    counter = [0]

    def build(node) -> list[_NavNode]:
        out: list[_NavNode] = []
        for child in node:
            if _local(child.tag) != "navPoint":
                continue
            label = ""
            src = ""
            for sub in child:
                if _local(sub.tag) == "navLabel":
                    label = _clean_text("".join(sub.itertext()))
                elif _local(sub.tag) == "content":
                    src = sub.get("src") or ""
            raw, frag = (src.split("#", 1) + [""])[:2] if "#" in src else (src, "")
            doc = resolve(raw, base) or ""
            counter[0] += 1
            out.append(
                _NavNode(
                    title=label,
                    doc=doc,
                    fragment=frag,
                    children=build(child),
                    order=counter[0],
                ),
            )
        return out

    return build(navmap)


class _NavParser(html.parser.HTMLParser):
    """解析 EPUB3 nav.xhtml 里的 <nav epub:type="toc"><ol> 结构。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.roots: list[_NavNode] = []
        self._lists: list[list[_NavNode]] = [[]]
        self._li: list[_NavNode] = []
        self._in_a = False
        self._a_text: list[str] = []
        self._a_href = ""
        self._in_toc_nav = 0
        self._nav_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "nav":
            etype = (a.get("epub:type") or a.get("type") or "").lower()
            if "toc" in etype:
                self._in_toc_nav = 1
            elif self._in_toc_nav:
                self._in_toc_nav += 1
            self._nav_depth += 1
            return
        if not self._in_toc_nav:
            return
        if tag == "li":
            self._li.append(_NavNode(title=""))
        elif tag == "ol":
            self._lists.append([])
        elif tag == "a" and self._li:
            self._in_a = True
            self._a_text = []
            self._a_href = a.get("href") or ""

    def handle_data(self, data):
        if self._in_a:
            self._a_text.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "nav":
            if self._in_toc_nav:
                self._in_toc_nav -= 1
            self._nav_depth = max(0, self._nav_depth - 1)
            return
        if not self._in_toc_nav:
            return
        if tag == "a" and self._in_a:
            self._in_a = False
            node = self._li[-1]
            node.title = _clean_text("".join(self._a_text))
            href = self._a_href
            if "#" in href:
                raw, frag = href.split("#", 1)
            else:
                raw, frag = href, ""
            node.fragment = frag
            node.doc = raw  # 暂存 href 原文，调用方统一 resolve
            self._a_href = ""
        elif tag == "ol" and len(self._lists) > 1:
            kids = self._lists.pop()
            if self._li:
                self._li[-1].children.extend(kids)
            else:
                self._lists[-1].extend(kids)
        elif tag == "li" and self._li:
            node = self._li.pop()
            self._lists[-1].append(node)


def _parse_nav(zf: zipfile.ZipFile, name: str, base: str, resolve, warnings: list[str]) -> list[_NavNode]:
    parser = _NavParser()
    try:
        parser.feed(zf.read(name).decode("utf-8", "replace"))
        parser.close()
    except Exception:  # HTMLParser 对畸形输入理论上不抛，兜底不阻断导入
        warnings.append(f"{posixpath.basename(name)} 解析失败：当作没有 nav 目录")
        return []
    roots = parser._lists[0]
    # href 在 <a> 里，解析时暂存的是原文；统一补 resolve（相对 nav 文档目录）。
    def fix(nodes: list[_NavNode]) -> None:
        for node in nodes:
            if node.doc:
                node.doc = resolve(node.doc, base) or ""
            fix(node.children)

    fix(roots)
    return roots


def _flatten(nodes: list[_NavNode]) -> list[_NavNode]:
    """先序遍历，保留原目录深度并打上连续序号（位置回退与未消费统计用）。

    顺便把「是否书前内容」的判定一次定死：自己命中前附词，或者父条目已经是
    书前内容。后者不是锦上添花 ——《啸风山庄》的「导读」底下挂着作者生平述要等
    五节，这五节一个前附词都不含，只按标题判就会从导读里漏出去。
    """
    out: list[_NavNode] = []

    def walk(items: list[_NavNode], depth: int = 0, parent_front: bool = False) -> None:
        for node in items:
            node.order = len(out) + 1
            node.depth = depth
            node.front = parent_front or _is_front_title(_clean_text(node.title))
            out.append(node)
            walk(node.children, depth + 1, node.front)

    walk(nodes)
    return out


# ---------- 正文解析（html.parser，不用 ElementTree） ----------

# 整棵子树都不要的标签：脚本/样式/文档头，以及 nav（正文文档里偶尔夹目录块）。
_SKIP_TAGS = {"script", "style", "head", "title", "meta", "link", "nav"}

# 块级标签：每个块是"一个段落候选"。真实 EPUB 里 div/p 混用极其常见。
_BLOCK_TAGS = {
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote",
    "pre", "td", "dd", "dt", "figure", "figcaption", "aside", "section", "article",
    "header", "footer", "center", "address", "caption", "th",
}

# 图说常见的 class 关键词（多看系：duokan-image-maintitle；其它书：caption 等）。
# figcap 是自家产物的类名：图说渲成 `<p class="figcap">` 而不是 figcaption ——
# 掌阅会把 figcaption 整个元素接管（字号强制 1em、左对齐，样式表撬不动），
# 换成 <p> 才跟得上样式表；代价是导入侧不能再靠标签名认，得靠这个类名。
_CAPTION_WORDS = ("maintitle", "caption", "imgtitle", "img-title", "img_caption", "figcap")

# 自家 EPUB 产物（epub.py 渲出）用 class 标记段落语义：verse/note/sep 全都渲成
# <p class="...">，只看 tag 全是 p，必须靠 class 才分得回来。这是"自家产物回环
# 保真"的关键判据 —— class 命中优先于 blockquote/分隔线这类形态猜测。
# 注意只认整词："notes"（注释区容器）不在表里，容器本身也不该变成一个段落。
_CLASS_KINDS = {
    "note": "note",
    "verse": "verse",
    "sep": "sep",
    "separator": "sep",
}

# ---------- 原书样式表："这段靠右排" ----------

# 真实样本（《占星术杀人魔法》的 .luokuan/.luokuan-x、《谁的问题》的 .right-info）
# 把落款、日期、署名写成 `<p class="luokuan">` + `p.luokuan { text-align: right }`。
# 重排后正文一律两端对齐 + 2em 首行缩进，这些段落会顶到左边，读者分不清
# "作者落款"和"正文的最后一句"。所以要把这个版式意图搬进章节树
# （Paragraph.align，见 model.py），打包时换成自己的 p.align-right。
#
# 只认**单类选择器**（`.foo` 或 `p.foo`）：
# - 后代/子选择器（`.a .b`、`.a > .b`）、多类（`.a.b`）判不了 —— 段落上写着
#   class="a b" 时到底命中哪条规则，要先拼出祖先链、再算特异性，那是浏览器的
#   活；按单类硬猜会把 `.content .note` 这种布局规则当成段落本身的样式；
# - 伪类、属性选择器同理跳过；
# - 标签级规则（`p { text-align: right }`）不认：那是整本书靠右，更像排版事故
#   （版权页、目录页常这么写），按正文排反而安全。
_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.S)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_ALIGN = re.compile(r"text-align\s*:\s*([a-zA-Z-]+)", re.I)
_CSS_SINGLE_CLASS = re.compile(r"^(?:[a-zA-Z][\w:-]*)?\.([-\w]+)$")
_CSS_STYLE_BLOCK = re.compile(r"<style[^>]*>(.*?)</style>", re.S | re.I)


def _right_aligned_classes(css_texts: list[str]) -> set[str]:
    """扫样式表，返回"声明为靠右排"的类名集合。

    同一个类在别的规则里被改成非靠右（`.x{text-align:right}` 之后又有
    `.x{text-align:center}`）时整个类不认：层叠要靠特异性与出现顺序才算得准，
    这里只做单类这一层，判不清就以"不靠右"为准 —— 少排一段右对齐只是版式
    差一点，把正文整段排错边是读者一眼就看得见的错。

    值的白名单是 right / end：`end` 是逻辑值，竖排书里等于靠"行尾"，
    横排下与 right 同义（《象首迷宫》这类台湾竖排书会这么写）。
    """
    right: set[str] = set()
    other: set[str] = set()
    for css in css_texts:
        text = _CSS_COMMENT.sub("", css or "")
        for rule in _CSS_RULE.finditer(text):
            m = _CSS_ALIGN.search(rule.group(2))
            if m is None:
                continue
            value = m.group(1).strip().lower()
            target = right if value in ("right", "end") else other
            for part in rule.group(1).split(","):
                hit = _CSS_SINGLE_CLASS.match(part.strip())
                if hit:
                    target.add(hit.group(1).lower())
    return right - other


# 自家信息页的指纹（书名/作者/来源/章节数/生成时间/由谁生成）。重排时整页跳过：
# 那是打包器自己写的元数据，不是书的内容；不跳过的话每过一遍重排就多出一段
# "章节数：N"，重排几遍书里就攒一堆自家统计数字。
_GENERATED_PAGE_MARK = "由 txt2epub 生成"

# 封底页的指纹。封底页整页只有一张图、一个字都没有，_GENERATED_PAGE_MARK 那条
# 「靠可见文字认」的路走不通。打包层（epub.py 的 _back_doc）在页面里留了一条
# XHTML 注释 `<!-- back-cover -->`，这里解析成 ["marker", "back-cover"] 并整页跳过。
#
# 为什么不复用 _GENERATED_PAGE_MARK：那条是"由 txt2epub 生成"，而生成物里刻意
# 不留这句自带广告词（tests/test_epub.py 有断言）；而且封底页没有文字可写。
# 为什么不能只靠 guide 的 <reference type="back">：实测带不带 guide，封底页都会
# 被当成"目录里没有的文档"续接进最后一章，每导一次多两段 —— 必须靠页面自身的标记。
_BACK_COVER_MARK = "back-cover"


def _is_foreign_note(attrs: dict) -> bool:
    """这条 note 是"别人的"脚注条目（多看 li / epub:type=footnote）吗？

    只有别人的脚注才需要剥开头的编号（"1 注释文字"）；自家产物的 note 文本
    就是章节树里的原文，剥了就不保真。
    """
    cls = (attrs.get("class") or "").lower()
    if "duokan-footnote" in cls:
        return True
    return any(word in _type_words(attrs) for word in _NOTE_WORDS)


# 注释块/注释引用的语义关键词。真实书里三种写法都要认：
# - epub:type="footnote"（标准 EPUB3）
# - type="footnote"（**Calibre 转换出来的 EPUB2 就这么写**，没有 epub: 前缀）
# - class="duokan-footnote-item"（多看）
_NOTE_WORDS = ("footnote", "endnote", "rearnote", "endnote-ref")


def _type_words(attrs: dict) -> str:
    """取"语义类型"属性：epub:type 优先，其次无前缀的 type。

    为什么必须认无前缀的 type：Calibre 把带脚注的书转成 EPUB2 时写的是
    `<a type="noteref">` / `<aside type="rearnote">`（EPUB2 没有 epub:type）。
    只认 epub:type 的话，这类书的注释会整批退化成普通正文 —— 实测的
    "弹注全部失效"就是这个（三国演义那本 7104 个 noteref 一个都没认出来）。
    """
    return ((attrs.get("epub:type") or "") + " " + (attrs.get("type") or "")).lower()


# 没有 type="noteref" 的注释引用，靠"显示文字是不是一个注码"来认。
# 《三国演义》那本就是这样：正文里是 <a id="p1" href="#pnote1">〚1〛</a>，
# 注释本体在每回末尾，也是同样形状的 <a id="pnote1" href="#p1">〚1〛</a>。
# 两个都没有 type 属性 —— 只认 type 的话，5322 个注码全部退化成正文。
# 括号里带"注"字（`（注1）`）是台湾角川竖排书的写法（实测《象首迷宫》），
# 回跳标签写成 `注1：` 带冒号也是同一家：两种都只比裸数字多一个字，
# 却因为判据写死了形状而全部漏掉 —— 那本书 10 条脚注因此一条弹注都没有。
_NOTE_MARKER = re.compile(
    r"^[〚\[【〔（(]\s*(?:注\s*)?[0-9０-９一二三四五六七八九十百千零〇]+\s*[〛\]】〕）)]$"
    r"|^[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]+$"
    r"|^注\s*[0-9０-９一二三四五六七八九十百]+\s*[：:]?$",
)


# 注释正文开头那个"〚3〛"：不是 href 链接时（有的书条目上只有 id），它就是一串
# 死文字，得在转成 note 时剥掉 —— 否则每一条注释前面都顶着一个注码。
# ⊙ / ◉ 是多看系的回指标记（`<a href="#noteref_1">⊙</a>` 指回正文的注码）：
# 链接没被认成引用时，这个符号会以纯文字落在注文开头，读者点开弹窗第一眼
# 看到的就是它（《啸风山庄》229 条注释全带）。
# 冒号那一支是给「注1：」这种回跳标签用的（《象首迷宫》）：只剥到数字，
# 弹窗第一行会剩一个孤零零的冒号。
_NOTE_LEAD = re.compile(
    r"^\s*(?:[〚\[【〔（(]\s*(?:注\s*)?[0-9０-９一二三四五六七八九十百千零〇]+\s*[〛\]】〕）)]"
    r"|[0-9０-９]{1,3}\s*(?:[\]）)\.、:：]\s*|\s+)"
    r"|[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]"
    r"|[⊙◉]"
    r"|注\s*[0-9０-９一二三四五六七八九十百]+\s*[：:]?)\s*",
)


def _is_note_marker(label: str) -> bool:
    """这串显示文字是不是一个注码（〚1〛、【2】、（注3）、①、注 4）？

    为什么拿显示文字当判据：没有 type 属性的 <a href="#pnote1"> 和目录里的
    <a href="#ch3">第三章</a> 在结构上完全一样，唯一能分开的就是"里面写着
    什么"。注码的形态很窄（括号包一个数字、圈号、注N），目录标题不会长这样。
    """
    return bool(_NOTE_MARKER.match((label or "").strip()))


def _is_note_box(attrs: dict) -> bool:
    """这个块元素是不是"注释容器"（它的子段落都算注释）？

    区分"容器"和"注释本身"没有意义 —— 两种都会让里面的文字变成 note，
    区别只在容器自己没有文字、由子元素认领。
    """
    if "duokan-footnote" in (attrs.get("class") or "").lower():
        return True
    return any(word in _type_words(attrs) for word in _NOTE_WORDS)


# 为什么：见 docs/notes/spine-tail-page-pollutes-reflow.md
def _is_generated_page(items: list[list]) -> bool:
    """只有整页没有正文时才允许按生成页标记跳过。

    封底标记必须整页无文字；旧信息页允许书名/作者与固定元数据行，但任何额外
    正文都否决跳过。注释只是线索，不是吞掉同页正文的授权。
    """
    texts = [item[1].strip() for item in items if item[0] == "text" and item[1].strip()]
    if any(item[0] == "marker" and item[1] == _BACK_COVER_MARK for item in items):
        return not texts
    if not any(_GENERATED_PAGE_MARK in text for text in texts):
        return False
    prefixes = ("来源文件：", "章节数：", "段落数：", "生成时间：")
    for index, text in enumerate(texts):
        if _GENERATED_PAGE_MARK in text or text.startswith(prefixes):
            continue
        if index < 2 and len(text) <= 60:  # 旧信息页的书名与作者
            continue
        return False
    return True


def _has_back_marker(items: list[list]) -> bool:
    """这一页是不是带 `<!-- back-cover -->` 标记的封底页？

    单独拆出来是给"跳过之前先把图捞出来"用的：只有封底页有图可捞，
    文字版信息页没有，不必多读一遍包。
    """
    return any(item[0] == "marker" and item[1] == _BACK_COVER_MARK for item in items)


class _DocParser(html.parser.HTMLParser):
    """把一个正文 xhtml 解析成"块序列"。

    产出 items 是三种东西的有序列表：
    - ["anchor", id]            文档内锚点（目录片段切分用）
    - ["text", text, kind]      一个块级元素归一后的文字
    - ["image", src, caption]   一张图（src 还是相对路径，调用方 resolve）

    文本块后面可以跟三个附加项，下标固定（再加新的就顺延到 6）：
    - item[3] refs：`[(哨兵号, 目标 id, 显示文字)]`，text 里仍留着 `\\x01N\\x02`
      哨兵，由 _resolve_refs 在整篇解析完之后统一定位、去掉哨兵。
    - item[4] ruby：注音表（seq → 读音），_resolve_refs 换成 `[{at, len, rt}]`。
    - item[5] align：`"right"`，原书 CSS 把这一段声明成 text-align:right
      （落款/日期/署名，见 _right_aligned_classes）。
    靠后的项出现时，前面缺的用空列表占位，所以按下标取永远不会串位。

    为什么用 html.parser 而不是 ElementTree：真实 EPUB 大量不规范
    （未闭合的 <p>、&nbsp;、重复属性、大小写混乱），ElementTree 直接
    ParseError；html.parser 是容错的，坏文档也能尽量抠出内容。
    """

    def __init__(self, key=None, align_classes=None) -> None:
        super().__init__(convert_charrefs=True)
        # 引用目标 → 全书唯一键。None 时按"只取片段名"处理（单篇解析的旧行为）。
        self._key = key or (lambda href: href.split("#", 1)[1].strip() if "#" in href else "")
        # 原书样式表里声明为靠右的类名（见 _right_aligned_classes）。
        # 单个文档解析时默认空集合：不给样式表就谁都不靠右，不会凭 class 名字猜。
        self._align_classes = frozenset(align_classes or ())
        self.items: list[list] = []
        # 每帧：[tag, attrs, 直接文本缓冲, 有子块, 有图, 行内引用, 是注释容器, 有序事件]
        # 事件只有 raw（本帧直接文字）与 item（子块/图片）两种，收帧时按 DOM 顺序展开。
        self._frames: list[list] = []
        # 待认领的锚点：块元素上的 id 往往在容器上（<aside id="note1">），
        # 文字却在子元素里 —— 所以不能把 id 记在帧上，要挂到"下一段落地的
        # 文字"上。容器没有文字时它会顺延给后面第一段，总比丢掉强。
        self._pending_anchor = ""
        self._body_buf: list[str] = []
        self._body_refs: list[tuple] = []
        self._skip: list | None = None  # [tag, 深度]
        self.last_image_idx: int | None = None
        self.text_since_image = False
        # 正在收集的注释引用：{"frag": 目标 id, "buf": [显示文字]}
        self._ref: dict | None = None
        self._ref_seq = 0
        # 注音：`<ruby>文<rt>AYA</rt></ruby>`。base 用哨兵标位（见 _RUBY_START），
        # 读音收在 _rt_buf 里、不进正文缓冲。`ruby` 是本篇的 seq → 读音表，
        # 整篇解析完由 _resolve_refs 一起定位成 at/len。
        self._ruby: dict[int, str] = {}
        self._ruby_seq = 0
        # 还没闭合的 <ruby>：每层 {"seq": n, "closed_base": bool}
        self._ruby_stack: list[dict] = []
        self._rt_buf: list[str] | None = None  # 非 None = 正在收 <rt> 里的字
        self._rp_depth = 0  # <rp>(</rp> 那对括号是给不支持 ruby 的阅读器看的
        # 正在收集的表格（不在表格里时是 None）。结构见 _tbl_begin。
        self._tbl: dict | None = None

    # -- 内部工具 --

    def _flush_body(self) -> None:
        if self._frames and self._frames[-1][2]:
            frame = self._frames[-1]
            text = _clean_text("".join(frame[2]))
            refs = frame[5]
            frame[2] = []
            frame[5] = []
            if text:
                frame[7].append(["raw", text, refs])
            return
        if not self._body_buf:
            return
        text = _clean_text("".join(self._body_buf))
        refs = self._body_refs
        self._body_buf = []
        self._body_refs = []
        if not text:
            return
        if self._pending_anchor:
            self.items.append(["anchor", self._pending_anchor])
            self._pending_anchor = ""
        item = ["text", text, "body"]
        if refs:
            item.append(refs)
        self.items.append(item)
        self.text_since_image = True

    def _emit_item(self, item: list) -> None:
        if self._frames:
            self._frames[-1][7].append(["item", item])
            return
        self.items.append(item)
        if item[0] == "image":
            self.last_image_idx = len(self.items) - 1
            self.text_since_image = False
        elif item[0] == "text":
            self.text_since_image = True

    def _append(self, data: str) -> None:
        if self._skip is not None or not data:
            return
        if self._rt_buf is not None:
            # <rt> 里的读音不是正文：它要跟着注音区间走，混进正文就成了
            # 「梦泽文AYA哉KA」。收在单独的缓冲里，<ruby> 闭合时落进 _ruby。
            self._rt_buf.append(data)
            return
        if self._rp_depth:
            return  # <rp>(</rp>：给不支持 ruby 的阅读器兜底的括号，不要
        if self._ref is not None:
            # 注释引用的显示文字（"[1]"）单独收，不混进正文缓冲 ——
            # 它要以链接的形式回到原位，直接写进正文就成了死文字。
            self._ref["buf"].append(data)
            return
        if self._tbl is not None:
            self._tbl_append(data)
            return
        if self._frames:
            self._frames[-1][2].append(data)
        else:
            self._body_buf.append(data)

    def _flush_rt(self) -> None:
        """把正在收的 `<rt>` 落地：读音存进 `_ruby`，缓冲清空。

        归一用 `_clean_text`（压空白、去零宽、strip）：注音是"词"不是段落，
        前后不该带空白。落不到任何一个 `<ruby>` 里就丢弃 —— 没有 base 的
        读音无处可说。
        """
        if self._rt_buf is None:
            return
        text = _clean_text("".join(self._rt_buf))
        self._rt_buf = None
        if not text or not self._ruby_stack:
            return
        seq = self._ruby_stack[-1]["seq"]
        self._ruby.setdefault(seq, text)

    def _append_raw(self, data: str) -> None:
        """把哨兵写进当前缓冲，绕开引用收集（哨兵不是正文）。"""
        if self._tbl is not None:
            self._tbl_append(data)
            return
        if self._frames:
            self._frames[-1][2].append(data)
        else:
            self._body_buf.append(data)

    def _refs_sink(self) -> list:
        """行内引用该记到哪儿：单元格 > 当前帧 > 正文缓冲。

        格内的注码必须跟着格子走 —— 记到段落的 refs 里，偏移是相对整段的，
        而格子的偏移相对那一格，两套坐标混在一起会让链接插到别的字中间。
        """
        if self._tbl is not None and self._tbl["cell"] is not None:
            return self._tbl["cell"]["refs"]
        if self._frames:
            return self._frames[-1][5]
        return self._body_refs

    def _on_zy_note(self, note_text: str) -> None:
        """记一条自带注文的引用：注标处插哨兵，注文跟着这条引用走。

        它压根不是图，所以不走 `_on_image`；文档里也没有注释块，这条引用没有
        落点（frag 为空），文字全靠第四元带走。
        """
        self._ref_seq += 1
        seq = self._ref_seq
        self._append_raw("\x01%d\x02" % seq)
        self._refs_sink().append((seq, "", "", _clean_text(note_text)))

    def _on_image(self, src: str, attrs: dict) -> None:
        src = (src or "").strip()
        if not src:
            return
        if self._frames:
            self._frames[-1][4] = True
        self._emit_item(["image", src, ""])

    def _close_frame(self, frame: list) -> None:
        tag, attrs, buf, had_child, had_image, refs, note_box, events = frame
        cls = (attrs.get("class") or "").lower()
        ordered = list(events)
        if buf:
            ordered.append(["raw", _clean_text("".join(buf)), refs])
        rendered: list[list] = []
        last_image_idx: int | None = None
        text_since_image = False
        in_note_box = note_box or any(f[6] for f in self._frames)

        def append_item(item: list) -> None:
            nonlocal last_image_idx, text_since_image
            if self._pending_anchor and item[0] == "text":
                rendered.append(["anchor", self._pending_anchor])
                self._pending_anchor = ""
            rendered.append(item)
            if item[0] == "image":
                last_image_idx = len(rendered) - 1
                text_since_image = False
            elif item[0] == "text":
                text_since_image = True

        for event in ordered:
            if event[0] == "items":
                for item in event[1]:
                    append_item(item)
                continue
            if event[0] == "item":
                append_item(event[1])
                continue
            if event[0] == "caption":
                if last_image_idx is not None and not text_since_image:
                    item = rendered[last_image_idx]
                    if item[0] == "image" and not item[2]:
                        item[2] = event[1]
                        continue
                append_item(["text", event[1], "body"])
                continue
            if event[0] != "raw":
                append_item(event)
                continue
            text, raw_refs = event[1], event[2]
            if tag == "figcaption" or any(word in cls for word in _CAPTION_WORDS):
                if text and last_image_idx is not None and not text_since_image:
                    item = rendered[last_image_idx]
                    if item[0] == "image" and not item[2]:
                        item[2] = text
                        continue
                if text and self._frames:
                    self._frames[-1][7].append(["caption", text])
                    continue
                if text and self.last_image_idx is not None and not self.text_since_image:
                    item = self.items[self.last_image_idx]
                    if item[0] == "image" and not item[2]:
                        item[2] = text
                        continue
            if not text:
                continue
            kind = self._kind_of(tag, attrs, text)
            if kind == "body" and in_note_box:
                kind = "note"
            if kind == "note" and (_is_foreign_note(attrs) or in_note_box):
                # 脚注条目常以编号开头（"1 注释文字"），编号对重排没有意义。
                # 只对"别人的"脚注做这一步：自家产物里的 note 文本是章节树原文，
                # 动它就不是保真了（自家 note 的 class 恰好是 "note"，见 _CLASS_KINDS）。
                # 走 _NOTE_LEAD 而不是就地再写一条正则：回指标记（多看系的 ⊙）、
                # 圈号、〚3〛 是同一件事的几种写法，两处各写一套必然走偏。
                lead = _NOTE_LEAD.match(text)
                if lead:
                    text = text[lead.end():] or text
            item = ["text", text, kind]
            if raw_refs:
                item.append(raw_refs)
            # 原书把这一段声明成靠右（落款/日期/署名）：记进 item[5]，交给 _import
            # 落进 Paragraph.align。只有正文段（body）收这个标记 —— 标题、
            # 注文、诗词各有自己的排版，靠右会把那几种样式整个顶掉。
            if kind == "body" and any(w in self._align_classes for w in cls.split()):
                while len(item) < 5:  # 占住 refs / ruby 两个位置，align 固定在下标 5
                    item.append([])
                item.append("right")
            append_item(item)

        if not rendered and tag in ("p", "div") and not had_child and not had_image:
            rendered.append(["text", "", "blank"])
        if self._frames:
            self._frames[-1][7].append(["items", rendered])
        else:
            self.items.extend(rendered)
            for index, item in enumerate(self.items):
                if item[0] == "image":
                    self.last_image_idx = index
                    self.text_since_image = False
                elif item[0] == "text":
                    self.text_since_image = True

    # -- 表格 --

    def _tbl_begin(self, anchor: str) -> None:
        """开始收集一张表。

        不复用帧栈，是因为帧栈表达"一个块对应一个段落"，无法直接保存表格的
        行列与跨度。旧白名单只识别 td/th、不识别 table/tr，导致单元格被拆成
        独立段落；因此在表格闭合前单独维护二维状态，再一次性产出 ["table", rows]。
        """
        if self._tbl is not None:
            # 嵌套表：结构不再分叉，内层文字并进外层格。真实 EPUB 里嵌套表
            # 极少，为它加"表格套表格"的模型不值当，但文字不能丢。
            self._tbl["depth"] += 1
            return
        self._flush_body()
        if self._frames:
            self._frames[-1][3] = True
        self._tbl = {
            "depth": 1,
            "rows": [],
            "row": None,
            "cell": None,
            "loose": [],   # 表内但未归入单元格的文字（如 <caption> 表题）
        }
        if anchor and not self._pending_anchor:
            self._pending_anchor = anchor

    def _tbl_append(self, data: str) -> None:
        if self._tbl is None:
            return
        if self._tbl["cell"] is not None:
            self._tbl["cell"]["buf"].append(data)
        else:
            self._tbl["loose"].append(data)

    def _tbl_tag_start(self, tag: str, a: dict) -> None:
        t = self._tbl
        if t is None or t["depth"] > 1:
            return
        if tag == "tr":
            self._tbl_end_row()
            t["row"] = []
            return
        if tag in ("td", "th"):
            self._tbl_end_cell()
            if t["row"] is None:
                t["row"] = []
            t["cell"] = {
                "buf": [],
                "header": tag == "th",
                # colspan/rowspan 先按原样的字符串收着，归一交给
                # model.normalize_rows —— "10"、""、"abc" 都在那一处收敛，
                # 解析层不该自己再写一套整数校验。
                "colspan": a.get("colspan") or "",
                "rowspan": a.get("rowspan") or "",
                "anchor": a.get("id") or a.get("name") or "",
                "refs": [],
            }
            return
        if tag == "br":
            self._tbl_append(" ")
            return
        # 其余标签（span / strong / p / div / a …）在格内一律当行内标记：
        # 文字照收，不建帧、不切段。图片不搬 —— 表格里塞位图极少见，
        # 硬搬会把一张表拆成"表 + 图 + 表"三截，反而毁了结构。

    def _tbl_tag_end(self, tag: str) -> None:
        if self._tbl is None or self._tbl["depth"] > 1:
            return
        if tag in ("td", "th"):
            self._tbl_end_cell()
        elif tag == "tr":
            self._tbl_end_row()

    def _tbl_end_cell(self) -> None:
        t = self._tbl
        if t is None or t["cell"] is None:
            return
        cell = t["cell"]
        t["cell"] = None
        if t["row"] is None:
            t["row"] = []
        t["row"].append(
            {
                "text": _clean_text("".join(cell["buf"])),
                "header": cell["header"],
                "colspan": cell["colspan"],
                "rowspan": cell["rowspan"],
                "anchor": cell["anchor"],
                "refs": cell["refs"],
            }
        )

    def _tbl_end_row(self) -> None:
        t = self._tbl
        if t is None:
            return
        self._tbl_end_cell()
        if t["row"]:
            t["rows"].append(t["row"])
        t["row"] = None

    def _tbl_end(self) -> None:
        """收完一张表：把网格吐成一个 item。

        表题及表内未归入单元格的文字单独成段，排在表前 ——
        表题是读者理解这张表的入口，不能随表格解析丢失。
        它不抢表格自己的 id：那个 id 是别人链接过来的落点。
        """
        t = self._tbl
        if t is None:
            return
        if t["depth"] > 1:
            t["depth"] -= 1
            return
        self._tbl_end_row()
        self._tbl = None
        loose = _clean_text("".join(t["loose"]))
        if loose:
            self.items.append(["text", loose, "body"])
            self.text_since_image = True
        if any(t["rows"]):
            if self._pending_anchor:
                self.items.append(["anchor", self._pending_anchor])
                self._pending_anchor = ""
            self.items.append(["table", t["rows"]])

    @staticmethod
    def _kind_of(tag: str, attrs: dict, text: str) -> str:
        types = _type_words(attrs)
        cls = (attrs.get("class") or "").lower()
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            return "heading"
        if any(word in types for word in _NOTE_WORDS):
            return "note"
        if "duokan-footnote-item" in cls:
            return "note"
        if "duokan-footnote-content" in cls:
            return "note"
        # 自家产物的 class 标记（见 _CLASS_KINDS）：<p class="verse"> 等。
        for token in cls.split():
            kind = _CLASS_KINDS.get(token)
            if kind:
                return kind
        if tag == "blockquote":
            # 引文/诗词：模型里最接近的是 verse（居中楷体、与正文拉开距离）。
            return "verse"
        if _is_separator_line(text):
            return "sep"
        return "body"

    # -- HTMLParser 回调 --

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if self._skip is not None:
            if tag == self._skip[0]:
                self._skip[1] += 1
            return
        if tag in _SKIP_TAGS:
            self._skip = [tag, 1]
            return
        style = (a.get("style") or "").replace(" ", "").lower()
        if "display:none" in style:
            # 隐藏标题（网上下载的 txt 里用来藏"书名/作者"或重复标题）不算内容。
            self._skip = [tag, 1]
            return
        cls = (a.get("class") or "").lower()
        # 掌阅弹注：注文写在注标图的 zy-footnote 属性里，文档没有注释块可指，
        # 读成一条"自带注文"的引用（refs[].text）。必须排在通用 <img> 之前，
        # 否则注标被当成插图，属性里那份注文（全书唯一副本）跟着丢掉。
        if tag == "img" and (a.get("zy-footnote") or "").strip():
            self._on_zy_note(a["zy-footnote"])
            return
        if tag in ("a", "sup", "span", "img") and "duokan-footnote" in cls:
            # 多看式注码：`<a class="duokan-footnote" epub:type="noteref"
            # href="#note_120"><span><img alt="note"/></span></a>`，图标只是一层
            # 皮，**带片段的 href 才是真引用**。以前这里一律整块跳过，等于把
            # 整本书的注码全部丢掉 —— 《啸风山庄》229 个 noteref 就是这么没的：
            # 没有引用指向注文，注文段连带被当死 id 清掉，读起来像这本书没有注。
            # 现在带落点的 <a> 按 noteref 收；只有没落点的图标/编号才跳过。
            href = (a.get("href") or "").strip()
            if tag == "a" and "#" in href:
                self._ref = {
                    "frag": self._key(href),
                    "buf": [],
                    "cand": False,
                }
                return
            self._skip = [tag, 1]
            return
        # 正文里的注释引用：<a type="noteref" href="#note1">[1]</a>。
        # 只认带 #片段 的 href：跨文件的引用（注释块回指正文那种）在本篇里
        # 没有落点，交给 _resolve_refs 还原成纯文字，不硬造死链接。
        if tag == "a":
            href = (a.get("href") or "").strip()
            frag = self._key(href)
            if "noteref" in _type_words(a):
                self._ref = {"frag": frag, "buf": [], "cand": False}
                return
            if frag:
                # 可能是"没有 type 属性的注释引用"（见 _NOTE_MARKER）：先把
                # 显示文字收进候选缓冲，结束标签时看它是不是注码再定。
                # 不是注码就把文字原样放回正文 —— 目录链接走的正是这条路。
                aid = a.get("id") or a.get("name")
                self._ref = {"frag": frag, "buf": [], "cand": True, "aid": aid}
                # 注释条目自己的 id 也挂在这类 <a> 上（<a id="pnote1">〚1〛</a>
                # 注文…）。注释正文要靠它才能被正文里的注码指到，所以先登记
                # 待认领锚点；结束标签时若发现它根本不是注码，再撤回去 ——
                # 不然每一条目录链接都会给所在段落平白添一个锚点。
                if aid and not self._pending_anchor:
                    self._pending_anchor = aid
                return
        # 注音必须排在表格分支之前：表格里的 <ruby>/<rt> 若不在这里认领，
        # 会被 _tbl_tag_start 当陌标签忽略，rt 的文字随后当正文写进格子
        # （实测「梦泽文哉」变成「梦泽ZAWA文哉」）。
        if tag == "ruby":
            # base 起点插哨兵，读音在 <rt> 里单独收（见 _append）。表格里不插
            # 哨兵 —— 单元格没有注音这一列，只留 base 文字。
            self._ruby_seq += 1
            seq = self._ruby_seq
            if self._tbl is None:
                self._append_raw(_RUBY_START % seq)
            self._ruby_stack.append({"seq": seq, "closed_base": False})
            return
        if tag in ("rt", "rtc"):
            # <rt> 开始 = base 结束：在这里插终点哨兵，中间的字符数就是 base
            # 的长度。rtc 是 EPUB3 的写法（一个 ruby 里可以有多组 rt）。
            if self._ruby_stack:
                frame = self._ruby_stack[-1]
                if not frame["closed_base"]:
                    if self._tbl is None:
                        self._append_raw(_RUBY_END % frame["seq"])
                    frame["closed_base"] = True
                self._rt_buf = []
            return
        if tag == "rp":
            # <rp>(</rp><rt>……</rt><rp>)</rp>：括号是给不支持 ruby 的阅读器
            # 看的兜底。真留下来会变成「文（AYA）」这种括号串。
            self._rp_depth += 1
            return
        # 表格要整张收成一个结构化项，不能按块级标签一格一段地拆（见 _tbl_begin）。
        # 这一分支必须排在"块级标签"之前：table / tr / td 在白名单里出现过
        # 一半（td/th 有、table/tr 没有），照旧走过去的结果就是每个单元格
        # 各成一段，行列关系全部丢失。
        if tag == "table":
            self._tbl_begin(a.get("id") or a.get("name") or "")
            return
        if self._tbl is not None:
            self._tbl_tag_start(tag, a)
            return
        anchor_id = a.get("id") or a.get("name")
        if anchor_id and tag not in _BLOCK_TAGS:
            # 段内的 id（脚注锚点几乎都在段内的 <a>/<sup> 上）：挂到待认领，
            # 由这一段的收尾认领。直接往 items 里插 ["anchor", id]
            # 会把一段正文从中间劈成两段。
            if not self._pending_anchor:
                self._pending_anchor = anchor_id
        if tag == "img":
            if self._ref is not None:
                # 引用里的图标（多看式注码 `<a …><span><img alt="note"/></span></a>`）
                # 是注码的外观，不是插图：收成 image 段会在正文里凭空多一张图。
                return
            self._on_image(a.get("src") or a.get("data-src") or "", a)
            return
        if tag == "image":  # SVG 里的位图（<svg><image xlink:href="..."/></svg>）
            self._on_image(a.get("xlink:href") or a.get("href") or "", a)
            return
        if tag == "hr":
            # 自家产物把场景分隔线渲成 <hr class="sep"/>。重排时要认回来，
            # 否则回环一遍分隔线就退化成普通空行（回环不动点当场破掉）。
            # 别的 <hr>（精排书里当分节线用的那种）仍按空行处理。
            self._emit_item(["text", "", "sep" if "sep" in cls else "blank"])
            return
        if tag == "br":
            self._append(" ")
            return
        if tag in _BLOCK_TAGS:
            # 块开始还没闭合的 <rt> 一律就地收尾：脏文档里漏一个 </rt>，
            # 后面整章的正文都会被当成读音收走（正文一个字不剩）。
            self._flush_rt()
            self._flush_body()
            if self._frames:
                self._frames[-1][3] = True
            if anchor_id and not self._pending_anchor:
                # 容器的 id（<aside id="note1"> 这种）由它内部的第一个文字块认领：
                # 文字在子元素里，直接记在容器帧上会在容器"没有自己的文字"
                # 时丢掉 —— 注释块恰好全是这种形态。
                self._pending_anchor = anchor_id
            self._frames.append(
                [tag, a, [], False, False, [], _is_note_box(a), []],
            )

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self._skip is not None:
            if tag == self._skip[0]:
                self._skip[1] -= 1
                if self._skip[1] <= 0:
                    self._skip = None
            return
        if tag in ("rt", "rtc"):
            self._flush_rt()
            return
        if tag == "rp":
            if self._rp_depth:
                self._rp_depth -= 1
            return
        if tag == "ruby":
            self._flush_rt()
            if self._ruby_stack:
                self._ruby_stack.pop()
            return
        if tag == "a" and self._ref is not None:
            label = _clean_text("".join(self._ref["buf"]))
            frag = self._ref["frag"]
            cand = bool(self._ref.get("cand"))
            aid = self._ref.get("aid") or ""
            self._ref = None
            # 候选引用只有"显示文字是注码"时才算数；否则把文字放回正文，
            # 连同刚才替它登记的锚点一起撤销。
            if frag and cand and not _is_note_marker(label):
                frag = ""
                if aid and self._pending_anchor == aid:
                    self._pending_anchor = ""
                if label:
                    self._append_raw(label)
                return
            if frag:
                self._ref_seq += 1
                seq = self._ref_seq
                self._append_raw("\x01%d\x02" % seq)
                self._refs_sink().append((seq, frag, label, ""))
            elif label:
                # 没有 #片段：不是可跳转的引用，把显示文字原样放回正文。
                self._append_raw(label)
            return
        # 表格内部的收尾：必须排在 <a> 之后（格内的注码要先把哨兵落进格子里），
        # 排在块级标签收帧之前（格内的 <p>/<div> 不建帧，只当行内标记）。
        if tag == "table":
            self._tbl_end()
            return
        if self._tbl is not None:
            self._tbl_tag_end(tag)
            return
        if tag not in _BLOCK_TAGS:
            return
        idx = None
        for i in range(len(self._frames) - 1, -1, -1):
            if self._frames[i][0] == tag:
                idx = i
                break
        if idx is None:
            return
        # 未闭合的内层帧一并按"内→外"收掉（容错），不能只弹最上面一个。
        while len(self._frames) > idx:
            self._close_frame(self._frames.pop())

    def handle_data(self, data):
        self._append(data)

    def handle_comment(self, data):
        """只认自家封底页那条标记注释，别的一律丢掉。

        为什么封底要靠注释认：那一页整页只有一张图，没有任何文字，没法像
        信息页那样靠"由 txt2epub 生成"这句可见文字认出来；而它只要没被认出来，
        就会掉进"目录里没有的文档"分支被续接进最后一章 —— 每导一次多两段，
        回环不动点当场破掉（实测 2→4→6→8）。

        为什么不写成可见的水印文字：封底上不该有字（用户定的规格是"只有纸纹
        和一枚印"），而且任何写进正文的字都会真的被读者看见。
        """
        mark = (data or "").strip()
        if mark == _BACK_COVER_MARK:
            self._emit_item(["marker", mark])

    def close(self) -> None:
        super().close()
        if self._ref is not None:
            # 未闭合的 <a>（真实 EPUB 里并不罕见）：把显示文字放回正文，
            # 不然这一段末尾的字会整块消失。
            self._append_raw(_clean_text("".join(self._ref["buf"])))
            self._ref = None
        if self._tbl is not None:
            # 截断的文档里表格没闭合：把已经收到的部分吐出来，
            # 宁可少几格，也别把整张表静悄悄咽掉。
            self._tbl["depth"] = 1
            self._tbl_end()
        while self._frames:
            self._close_frame(self._frames.pop())
        self._flush_body()


def _resolve_inline(
    text: str, raw_refs: list, raw_ruby: dict | None, drop_leading: bool
) -> tuple[str, list[dict], list[dict]]:
    """把一段文字里的两种哨兵换掉，返回 (干净文字, 引用清单, 注音清单)。

    **三种哨兵必须一趟扫完**：先删引用哨兵再算注音偏移，注音的 at 会把已经
    删掉的引用哨兵字符算进去（反之亦然），两种标记必然有一边错位。

    drop_leading=True 时丢掉落在第 0 字的引用：那是注释段开头指回正文的
    反向链接，留着会在注释开头多印一个"〔1〕"。

    注音的 base 长度由「起点哨兵到终点哨兵之间还剩几个干净字符」决定，
    所以 `at`/`len` 天然是清洗后的坐标，不用另做换算。

    段落与表格单元格共用本函数 —— 单元格里的偏移相对那一格，段落里的相对
    整段，两边的算法必须是同一份，否则总有一边插错位置。
    """
    pieces: list[str] = []
    kept: list[dict] = []
    ruby: list[dict] = []
    if "\x01" not in text and "\x03" not in text:
        return text, kept, ruby
    by_seq = {seq: (frag, label, own) for seq, frag, label, own in raw_refs}
    rt_of = raw_ruby or {}
    opened: dict[int, int] = {}  # 注音起点：seq → 干净文字里的下标
    pos = 0
    cur = 0
    for m in _INLINE_SENTINEL.finditer(text):
        chunk = text[pos:m.start()]
        pieces.append(chunk)
        cur += len(chunk)
        ref_seq, ruby_start, ruby_end = m.groups()
        if ref_seq is not None:
            info = by_seq.get(int(ref_seq))
            if info is None:
                pass  # 找不到对应记录（不该发生）：哨兵直接消失
            elif drop_leading and cur == 0:
                pass
                # 注释段开头那个 "[1]" 是"回到正文"的反向链接（几乎总是跨
                # 文件，本篇里没有落点）。还原成文字只会变成注释开头的
                # 多余编号 —— 正文那边已经有指过来的链接了，这里直接丢掉。
                # 这条判断必须排在"目标存在就保留"之前：反向链接指向的是
                # 正文里的锚点，全书锚点表里通常真能找到它。
            else:
                # 目标不在本文档也先留着：Calibre 这类书把正文和注释
                # 分成两个 xhtml 文件，注释的落点在别的文件里。真正的
                # 有效性由全书锚点表在 _finalize_refs 里统一裁决。
                if info[2]:
                    # 自带注文（掌阅注标）：没有落点可指，文字跟着这条引用走
                    kept.append({"at": cur, "note": "", "label": info[1], "text": info[2]})
                else:
                    kept.append({"at": cur, "note": info[0], "label": info[1]})
        elif ruby_start is not None:
            opened[int(ruby_start)] = cur
        else:
            seq = int(ruby_end)
            start = opened.pop(seq, None)
            rt = rt_of.get(seq, "")
            # 空 base（<ruby><rt>x</rt></ruby>）无处可注；没有 rt 的 ruby
            # 只是普通文字，别在正文里留一对空标签。
            if start is not None and rt and cur > start:
                ruby.append({"at": start, "len": cur - start, "rt": rt})
        pos = m.end()
    pieces.append(text[pos:])
    return "".join(pieces), kept, ruby


def _resolve_refs(items: list[list], ruby_of_doc: dict | None = None) -> None:
    """把哨兵定位成真实字符偏移，记下每条引用的落点与段内的注音。

    分两趟的原因：解析一个块的时候还不知道整篇有哪些 id（注释块可能排在
    引用之后），所以先记哨兵、整篇解析完再定。

    本文档里有落点的引用直接定下来；没有落点的**先保留**（note 段开头的
    反向链接除外 —— 那是注释自己的编号，正文那边已经有指过来的链接了）。
    跨文件的落点要靠全书锚点表才能判，见 _finalize_refs。

    表格走另一条：格内的哨兵收在 cell["text"] 里、引用收在 cell["refs"] 里，
    跟段落的 item[1]/item[3] 不是同一处。格内的注音**只留 base 不留读音**
    —— 单元格没有 ruby 这一列，硬塞会把读音混进格子文字。
    """
    for item in items:
        if item[0] == "text":
            while len(item) < 5:
                item.append([])
            item[1], item[3], item[4] = _resolve_inline(
                item[1], item[3], ruby_of_doc, item[2] == "note"
            )
        elif item[0] == "table":
            for row in item[1]:
                for cell in row:
                    cell["text"], cell["refs"], _ = _resolve_inline(
                        cell["text"], cell["refs"], None, False
                    )


def _iter_cells(para):
    """遍历一个段落里的所有表格单元格（非 table 段什么都不吐）。"""
    if getattr(para, "kind", "") != "table":
        return
    for row in getattr(para, "rows", []) or []:
        for cell in row:
            yield cell


def _iter_paragraphs(book):
    """遍历整本书的所有段落（前言、各章、后记）。"""
    yield from book.front_matter
    for ch in book.chapters:
        yield from ch.paragraphs
    yield from book.tail_matter


def _finalize_refs(book) -> None:
    """全书锚点表建好之后，把指向不存在锚点的引用还原成纯文字。

    为什么要等全书解析完：Calibre 把正文和注释拆成两个 xhtml，正文里的
    `<a type="noteref" href="part0178.html#rearnote_1">` 目标根本不在
    同一个文件里。单篇解析时看不到那个 id，只能先留着；整本解析完才知道
    哪些落点真实存在。

    落点不存在的引用（残缺书、被删掉的注释页）一律还原成它的显示文字：
    留一条点了没反应的死链接，比不链接更让人困惑。
    """
    anchors = {p.anchor for p in _iter_paragraphs(book) if p.anchor}
    # 表格单元格也能被链接（"见表 3"指向格子的 id），落点表要一并收进来。
    anchors |= {
        cell["anchor"]
        for para in _iter_paragraphs(book)
        for cell in _iter_cells(para)
        if cell.get("anchor")
    }

    def _fix_refs(text: str, refs: list[dict]) -> tuple[str, list[dict]]:
        """落点不存在的引用还原成显示文字，返回 (新文字, 留下的引用)。"""
        text = text or ""
        kept: list[dict] = []
        shift = 0
        for ref in sorted(refs, key=lambda r: r.get("at", 0)):
            at = ref.get("at")
            if not isinstance(at, int) or isinstance(at, bool):
                continue
            pos = at + shift
            if pos < 0 or pos > len(text):
                continue
            note = ref.get("note") or ""
            label = ref.get("label") or ""
            if ref.get("text"):
                # 自带注文：没有落点可查，也就无所谓"死链接"，原样留下
                kept.append({"at": pos, "note": "", "label": label, "text": str(ref["text"])})
            elif note in anchors:
                kept.append({"at": pos, "note": note, "label": label})
            else:
                text = text[:pos] + label + text[pos:]
                shift += len(label)
        return text, kept

    for para in _iter_paragraphs(book):
        if para.refs:
            para.text, para.refs = _fix_refs(para.text or "", para.refs)
        for cell in _iter_cells(para):
            if cell.get("refs"):
                cell["text"], cell["refs"] = _fix_refs(cell["text"], cell["refs"])

    # 标题注同理：落点不存在时还原成纯文字（偏移跟着 label 修正）。
    # 标题不是注释段，不参与下面"把正文段转成 note"那一趟。
    for ch in book.chapters:
        if ch.refs:
            ch.title, ch.refs = _fix_refs(ch.title or "", ch.refs)

    # 被注码指到的段落就是注释本体。Calibre 和毛宗岗评本这类书的注释条目没有
    # 任何 type 属性（<p><a id="pnote1">〚1〛</a>注文…</p>），唯一线索就是"正文里
    # 有注码指着它"；不转成 note，正文里点得开、注释区却还是普通正文。
    # 只认 at > 0 的引用：注释段开头那个注码是指回正文的反向链接（at == 0），
    # 拿它当判据会把整段正文转成注释 —— 实测一本来会多出 3000 多个假注释段。
    def _pointing(refs) -> set:
        """这批引用里"往外指"的落点。注释自己的回指（at == 0）不算。"""
        return {
            r.get("note")
            for r in list(refs or [])
            if isinstance(r, dict)
            and isinstance(r.get("at"), int)
            and not isinstance(r.get("at"), bool)
            and r["at"] > 0
            and r.get("note")
        }

    referenced = set()
    for para in _iter_paragraphs(book):
        referenced |= _pointing(para.refs)
        for cell in _iter_cells(para):
            referenced |= _pointing(cell.get("refs"))
    # 标题注也要算：`<h1>AZOTH<a href="#a1">[1]</a></h1>` 指着的注文段，
    # 除了这条注码没有第二个人指着它。漏了标题这一趟，它就停在普通正文里，
    # 打包时找不到注文可写，标题上那个注码退化成点不开的死链接（实测
    # 《占星术杀人魔法》AZOTH 那一章）。`_iter_anchor_keys`、
    # `_drop_unreferenced_anchors` 早就补了这一趟，这里原本是同一处遗漏。
    for ch in book.chapters:
        referenced |= _pointing(getattr(ch, "refs", None))
    for para in _iter_paragraphs(book):
        if para.kind != "body" or not para.anchor or para.anchor not in referenced:
            continue
        para.kind = "note"
        # 开头那个指回正文的注码是反向链接：正文那边已有一个指过来的，留着
        # 会在注释开头多印一个 〚1〛。
        para.refs = [r for r in (para.refs or []) if r.get("at") != 0]
        # 条目上只有 id、没有 href 时，注码不成链接、只是死文字：剥掉它，剩下的
        # 才是注文；剥掉的长度要从 refs 的偏移里减掉。
        lead = _NOTE_LEAD.match(para.text or "")
        if lead:
            cut = lead.end()
            para.text = (para.text or "")[cut:]
            if para.refs:
                para.refs = [
                    {**r, "at": max(0, int(r.get("at", 0)) - cut)} for r in para.refs
                ]


def _drop_unreferenced_anchors(book) -> int:
    """清除未被保留的段落或单元格 refs 指向的 id，返回清除条数。

    Kobo 常在段落外套 `<span id="kobo.12.3">` 记录阅读位置，版式容器上还会
    挂 `book-columns` 这类 id。一本 820 KB 的书能攒下 2500 多个：分片合并时，
    按源文件重新编号的 id 会在同一文件里重复，触发 EPUBCheck 的 RSC-005；
    这些 id 在样本正文中占 37 KB，压缩后也还有 9 KB。

    判据是引用关系，不是 id 的命名或所在段类型。注释段的 id 自己不带 href，
    但只要正文注码的 refs 指向它，就必须保留；未被保留 refs 指向的注释落点
    则清除锚点。本项目生成的 nav/ncx 只指向文件，不在这里的保留判据内。
    """
    used: set[str] = set()
    for para in _iter_paragraphs(book):
        for ref in para.refs or []:
            if isinstance(ref, dict) and ref.get("note"):
                used.add(str(ref["note"]))
        for cell in _iter_cells(para):
            for ref in cell.get("refs") or []:
                if isinstance(ref, dict) and ref.get("note"):
                    used.add(str(ref["note"]))
    # 标题注也指着锚点：不算进来的话，注文段的 id 会被当死 id 清掉，
    # 标题里的注码随即失去落点。
    for ch in book.chapters:
        for ref in getattr(ch, "refs", None) or []:
            if isinstance(ref, dict) and ref.get("note"):
                used.add(str(ref["note"]))

    dropped = 0
    for para in _iter_paragraphs(book):
        if para.anchor and para.anchor not in used:
            para.anchor = ""
            dropped += 1
        for cell in _iter_cells(para):
            if cell.get("anchor") and cell["anchor"] not in used:
                cell["anchor"] = ""
                dropped += 1
    return dropped


# 章末注释区的小标题（「注释：」「注　释」「Annotations」）不是内容。注文被注码
# 指到、变成 note（掌阅弹注）之后，这个小标题没有任何注码指向，会以普通正文段
# 留在章末 —— 实测《鱼不存在》10 章各留一行孤零零的「注释：」。
#
# 判据是"整串相等"而不是"含注释二字"：正文里以注释开头的句子（"注释是理解
# 的桥梁"）不能碰。写法枚举覆盖简繁与常见的「编者注/校注/尾注」。
_NOTE_HEADING_WORDS = (
    "注", "注释", "注釋", "註釋", "注解", "註解", "脚注", "腳註", "尾注",
    "译注", "譯註", "编者注", "編者註", "校注", "注释说明", "注释表",
)


def _is_note_heading(text: str) -> bool:
    """这段文字是不是注释区的小标题？（去空白、去尾部冒号后整串相等）"""
    return _norm_key(text).rstrip("：:．.。,，、") in _NOTE_HEADING_WORDS


def _drop_note_headings(book) -> int:
    """删掉章末注释区的小标题，返回删掉的条数。

    只在同一段落序列里它后面确实还有注释段时才删 —— 这是"它是注释区标题"
    的证据。正文里单独成段的「注释」两个字（作者自己的小标题）后面没有注释段，
    不会被牵连。

    必须排在 `_drop_unreferenced_anchors` 之后：那一趟已经把没人指向的 id 清掉，
    这里才能用 `para.anchor` 判断"这个标题是否正被某条链接指着"。还带着 anchor
    的说明有链接落在这里，删段就断了链接，宁可留着。
    """
    dropped = 0
    holders = [book.front_matter, book.tail_matter]
    holders += [ch.paragraphs for ch in book.chapters]
    for paras in holders:
        keep = []
        for i, para in enumerate(paras):
            if (
                para.kind == "body"
                and not para.refs
                and not para.anchor
                and _is_note_heading(para.text or "")
                and any(p.kind == "note" for p in paras[i + 1:])
            ):
                dropped += 1
                continue
            keep.append(para)
        if len(keep) != len(paras):
            paras[:] = keep
    return dropped


# ---------- 锚点命名空间 ----------

# 解析期把"某份源文件里的某个片段"写成 `文件␟片段`。没有这一层，全书只按片段名
# 索引锚点：一章一文件的书每章都从 note_1 编号，凑成一张表就互相覆盖，正文的注码
# 全部指到同一批注文上（《谁的问题》103 条注文只剩 7 种）。␟ 是控制字符，
# 这里以源路径和片段名不含它为前提，只作导入期的内部分隔符，不改 atom 的最终
# id 规则；复合键会随解析结果进入 Book，并在 _finalize_refs 前由 _localize_anchors 收缩。
_NS = "\x1f"


def _doc_slug(name: str) -> str:
    """源文件名 → 可作 id 前缀的短名（OEBPS/Text/part0008.xhtml → part0008）。"""
    stem = posixpath.splitext(posixpath.basename(name or ""))[0]
    return re.sub(r"[^0-9A-Za-z_-]+", "-", stem).strip("-") or "doc"


def _doc_key(name: str, resolve):
    """构造「本文件里的 href → 全书唯一锚点键」。

    空片段（`href="chapter2.xhtml"`，目录链接那种）返回空串 —— 它不是锚点引用，
    调用方据此把它当普通链接还原成文字。
    """
    here = posixpath.dirname(name)

    def key(href: str) -> str:
        href = (href or "").strip()
        if not href:
            return ""
        path, _, frag = href.partition("#")
        frag = frag.strip()
        if not frag:
            return ""
        doc = name if not path else (resolve(path, here) or path)
        return f"{doc}{_NS}{frag}"

    return key


def _namespace_items(items: list[list], key) -> None:
    """给本篇的段落与表格单元格锚点套上同样的命名空间。"""
    for item in items:
        if item[0] == "anchor":
            if item[1]:
                item[1] = key("#" + item[1])
        elif item[0] == "table":
            for row in item[1]:
                for cell in row:
                    if cell.get("anchor"):
                        cell["anchor"] = key("#" + cell["anchor"])


def _iter_anchor_keys(book):
    """遍历全书所有锚点与引用目标（解析期的复合键）。"""
    for para in _iter_paragraphs(book):
        yield para.anchor
        for ref in para.refs or []:
            if isinstance(ref, dict):
                yield ref.get("note")
        for cell in _iter_cells(para):
            yield cell.get("anchor")
            for ref in cell.get("refs") or []:
                if isinstance(ref, dict):
                    yield ref.get("note")
    for ch in book.chapters:
        for ref in getattr(ch, "refs", None) or []:
            if isinstance(ref, dict):
                yield ref.get("note")


def _localize_anchors(book) -> None:
    """把解析期的「文件␟片段」复合键收缩成最终 id。

    规则只有一条：某个片段名全书只在一份源文件里出现过，就去掉前缀、原样留下；
    多份文件都有同名片段时，各加自己的文件前缀（part0008-note_1）。这样既能让
    每章的 note_1 各归各位，又不至于让自家产物重新导入时 id 越串越长 —— 产物里
    的 id 已经唯一，第二趟走的正是"原样留下"这条，回环不动点保住。
    """
    owners: dict[str, set[str]] = {}
    for key in _iter_anchor_keys(book):
        if not key or _NS not in key:
            continue
        doc, _, frag = key.partition(_NS)
        if frag:
            owners.setdefault(frag, set()).add(doc)

    prefix: dict[str, str] = {}
    taken: set[str] = set()
    for frag, docs in owners.items():
        if len(docs) < 2:
            continue
        for doc in sorted(docs):
            if doc in prefix:
                continue
            base = _doc_slug(doc)
            name, n = base, 2
            while name in taken:
                name, n = f"{base}{n}", n + 1
            prefix[doc] = name
            taken.add(name)

    def final(key: str) -> str:
        if not key or _NS not in key:
            return key
        doc, _, frag = key.partition(_NS)
        if len(owners.get(frag) or ()) < 2:
            return frag
        return f"{prefix.get(doc) or _doc_slug(doc)}-{frag}"

    def fix_refs(refs) -> None:
        for ref in refs or []:
            if isinstance(ref, dict) and ref.get("note"):
                ref["note"] = final(ref["note"])

    for para in _iter_paragraphs(book):
        if para.anchor:
            para.anchor = final(para.anchor)
        fix_refs(para.refs)
        for cell in _iter_cells(para):
            if cell.get("anchor"):
                cell["anchor"] = final(cell["anchor"])
            fix_refs(cell.get("refs"))
    for ch in book.chapters:
        fix_refs(getattr(ch, "refs", None))


def _parse_doc(data: bytes, key=None, align_classes=None) -> list[list]:
    parser = _DocParser(key, align_classes)
    parser.feed(decode_markup(data))
    parser.close()
    items = parser.items
    if key is not None:
        _namespace_items(items, key)
    _resolve_refs(items, parser._ruby)
    return items


# ---------- 章节切分辅助 ----------


def _stem_title(title: str) -> str:
    """去掉分片尾标（（上）（中）…（十一）），得到"主干"标题。"""
    out = title.strip()
    prev = None
    while out and prev != out:
        prev = out
        out = _PIECE_SUFFIX.sub("", out).rstrip()
    return out


def _is_xu_title(title: str) -> bool | None:
    """「序」类标题是哪一种：True=前附（序跋），False=正文（序章/序曲），None=跟序无关。

    三条判据按顺序来，"正文"必须压在"序字头"之前：否则 序章/序曲 全会被
    第一个字带进前附。只看主干（副标题切掉、外层括号脱掉），因为
    "自序：我为什么写这本书"的重心在前两个字上。
    """
    key = _norm_key(title).strip(_XU_WRAP)
    if not key:
        return None
    stem = _XU_SUBTITLE.split(key, 1)[0] or key
    if stem.startswith(_BODY_XU_WORDS):
        return False
    if stem.startswith("序"):
        return True
    if _XU_TAIL.match(stem):
        return True
    return None


def _is_front_title(title: str) -> bool:
    """这个目录标题算不算书前内容（版权页/扉页/序跋/制作说明…）。

    先判「序」类 —— 它有明确的正反两族；判不出结论才落到关键词表。关键词按
    「包含」匹配，所以「版权」能一并盖住「版权页」「版权信息」这些写法。
    """
    xu = _is_xu_title(title)
    if xu is not None:
        return xu
    key = _norm_key(title).lower()
    if not key:
        return False
    return any(word in key for word in _FRONT_WORDS)


def _is_toc_title(title: str) -> bool:
    key = _norm_key(title).lower()
    return bool(key) and (key in _TOC_WORDS or (key.startswith("目录") and len(key) <= 4))


# 重复封面页的关键词：这些页面跟目录页同一条路，整页丢弃。封面图由打包器重做，
# 版权页已经写着书名与作者，再排一页只是重复。
# 「封面」是最直白的写法，不少书的导航里就这么一条，比「书封」更常见；
# 三个词同权，不单独给「封面」另开判据。
_COVER_PAGE_WORDS = ("书名", "书封", "封面")


def _is_cover_page(title: str) -> bool:
    """这一页是不是封面/书名页的重复页（与目录页同一条路：整页丢弃）？

    封面图由打包器重做，版权页已经写着书名与作者，再排一页只有这两行或一张
    封面图，读者翻过去只觉得重复 —— 实测《谁的问题》的「书名页」、
    《象首迷宫》目录里的「书封」都是这种页。

    判据与 `_is_toc_title` 同一口径：`_norm_key` 去掉空白后"含"关键词，所以
    「书名页」「书名：…」「书封」「封面」都算。「版权信息」不含这三个词，
    照旧留在书前 —— 那一页里的「书名：…」是版权信息的一部分，不动。
    """
    key = _norm_key(title).lower()
    return any(word in key for word in _COVER_PAGE_WORDS)


def _split_positions(items: list[list], nodes: list[_NavNode], key=None) -> list[int]:
    """算出每个目录节点在 items 里的起始下标（单调不减）。

    优先靠 #anchor 定位；缺少或找不到锚点时，在相邻已知位置之间找唯一的
    同名标题块。找不到或有歧义才均分，避免把标题和开头正文切到前一项；
    均分虽然粗糙，仍能避免首个节点吞掉整篇、后续节点为空。
    `key` 与解析时用的是同一份：items 里的锚点已带文件命名空间，目录片段
    也要换成同一种键才比得上。
    """
    # 一个文档只对应一个目录节点、又没有 #fragment（绝大多数"一文件一章"的书
    # 都是这样，包括本工具自己打出来的 EPUB）：整篇文档都属于它，从 0 开始。
    # 不特殊处理的话下面的均分会把它从中间劈开，前半截被塞给上一章。
    if len(nodes) == 1 and not nodes[0].fragment:
        return [0]
    to_key = key or (lambda frag: frag)
    anchor_at: dict[str, int] = {}
    for idx, item in enumerate(items):
        if item[0] == "anchor":
            anchor_at.setdefault(item[1], idx)
    pos: list[int | None] = [None] * len(nodes)
    prev = 0
    for i, node in enumerate(nodes):
        want = to_key("#" + node.fragment) if node.fragment else ""
        if want and want in anchor_at and anchor_at[want] >= prev:
            pos[i] = anchor_at[want]
            prev = pos[i]
    headings: dict[str, list[int]] = {}
    for idx, item in enumerate(items):
        if item[0] == "text" and item[2] == "heading":
            headings.setdefault(_norm_key(item[1]), []).append(idx)
    for i, node in enumerate(nodes):
        if pos[i] is not None:
            continue
        start = next((p for p in reversed(pos[:i]) if p is not None), 0)
        end = next((p for p in pos[i + 1:] if p is not None), len(items))
        matches = [p for p in headings.get(_norm_key(node.title), []) if start <= p < end]
        if len(matches) == 1:
            pos[i] = matches[0]
    i = 0
    while i < len(nodes):
        if pos[i] is not None:
            i += 1
            continue
        j = i
        while j < len(nodes) and pos[j] is None:
            j += 1
        start = pos[i - 1] if i > 0 and pos[i - 1] is not None else 0
        end = pos[j] if j < len(nodes) else len(items)
        run = j - i
        if i == 0:
            # 这一段是文档的**开头**：前一个节点都没有，就没有"让出第一段"的理由。
            # 按 run 段分而不是 run+1 段 —— 原来多留的那一段会掉到**上一章**的尾巴上。
            # 真池 194 本里命中 414 次，绝大多数只漏 1 段，而那一段通常是章标题。
            step = (end - start) / run
            for k in range(run):
                pos[i + k] = int(start + step * k)
        else:
            step = (end - start) / (run + 1)
            for k in range(run):
                pos[i + k] = int(start + step * (k + 1))
        i = j
    return [int(p or 0) for p in pos]


def _strip_layout_padding(items: list[list]) -> list[list]:
    """掐掉首尾的版式留白；整批只剩空行时返回空表。

    日式排版的章首页爱在标题上方垫两三行空 `<p>`（有的还挂一个目录锚点），
    `<p>　　<br /></p>` 这种"全角空格 + 换行"也算一行。目录给这一页定位时落到
    锚点或标题那一项，标题之前的几项就被当成"书前内容"推给 front —— 书前多出
    几个空段，打包器据此造出一条只剩标题的「前附」卷，读者点开是白页（实测
    《象首迷宫》的序章页首）。

    只处理"第一批前置内容"：中间夹着正文时一个字都不动，锚点跟着后面的正文
    块走。整批只剩空行与锚点时判成"没有内容"，返回空表 —— 调用方据此跳过，
    front 不会被空行点亮。
    """
    def _is_padding(item: list) -> bool:
        # 只有空行算留白。sep 是分隔线：文本可能也是空的（<hr> 没有字），
        # 但它是个元素，不许当空行掐掉。
        return item[0] == "text" and not item[1].strip() and item[2] != "sep"

    start, end = 0, len(items)
    while start < end and _is_padding(items[start]):
        start += 1
    while end > start and _is_padding(items[end - 1]):
        end -= 1
    rest = items[start:end]
    if not rest or all(item[0] == "anchor" for item in rest):
        return []
    return rest


def _drop_duplicate_heading(items: list[list], title: str) -> tuple[list[list], list]:
    """去掉章节开头那个"和目录标题重复"的标题块，返回 (剩下的块, 被删块的注码)。

    真实样本里几乎每章正文开头都重复一遍章标题（宰执天下是
    `<h2 class="head"><b>第一章</b><br/> 劫后梦醒世事更</h2>`），
    不去掉的话 EPUB 里会出现"h1 章标题 + h2 同标题"上下贴在一起。

    两条规则，宽严不同：
    1. **章首第一个非空文本块逐字等于目录标题 → 删**。TXT 改出来的 EPUB 十有
       八九把章标题写成 `<p>` 而不是 `<h1>`（多样本矩阵里 28 本合成样本全中），
       规则 2 的 heading 匹配对这种包完全不生效，成品里就是"标题 + 一模一样的
       一段正文"。这条要求**完全相等且只看开头**，所以吃不掉正常句子。
    2. 前 3 个标题块里允许互相包含（`第一章` 与 `第一章　劫后梦醒` 是同一章）。

    注码不跟着标题一起消失：被删块上的 refs 单独交回调用方，由 `_new_chapter`
    存进 `Chapter.refs`，打包时写回标题末尾。列入 NCX/nav 的前附也有自己的
    Chapter，不再走无名前言的退化路径。若注码随标题删除，`_finalize_refs`
    会因没有引用而继续删除注文，成品会无提示地同时丢失注码和注文；
    真样本《嘯風山莊》曾因此丢失三条注释。
    """
    key = _norm_key(title)
    if not key:
        return items, []
    for idx, item in enumerate(items):
        if item[0] != "text" or item[2] == "blank":
            continue
        if item[2] != "note" and _norm_key(item[1]) == key:
            return items[:idx] + items[idx + 1:], item[3] if len(item) > 3 else []
        break
    # 扫描范围：正文块不限个数 —— 本工具自己打出的 EPUB 会把"前言"折进第一个
    # 叶子章的章标题**之前**，前言可以很长（死灵之书 53 段，其中还有一个自己的
    # 小标题）。改为限制"最多看前 3 个标题块"：章首重复标题基本都在这个窗口里，
    # 而章内后段再出现的同名标题是作者的分节写法，不该删。
    headings_seen = 0
    for idx, item in enumerate(items):
        if item[0] != "text" or item[2] == "blank":
            continue
        if item[2] == "heading":
            head = _norm_key(item[1])
            if head == key or (len(head) >= 4 and (head in key or key in head)):
                return items[:idx] + items[idx + 1:], item[3] if len(item) > 3 else []
            headings_seen += 1
            if headings_seen >= 3:
                break
    return items, []


def _merge_pieces(chapters: list[Chapter]) -> tuple[list[Chapter], int, int]:
    """相邻同主干的分片合并（docs/gui-design.md 的「章节切分」一节），返回 (合并后的章节, 组合数, 合并前片数)。

    为什么要求"相邻"：不相邻的同名章（"第一章"出现在两卷里）合并会把
    两段隔了几百章的内容缝到一起。相邻、同主干、都是章且目录深度相同才合。
    """
    pieces = sum(1 for ch in chapters if ch.level == 1)
    merged: list[Chapter] = []
    groups = 0
    in_group = False
    for ch in chapters:
        stem = _stem_title(ch.title)
        if (
            merged
            and ch.level == 1
            and merged[-1].level == 1
            and ch.toc_depth == merged[-1].toc_depth
            and stem
            and stem == _stem_title(merged[-1].title)
        ):
            if not in_group:
                groups += 1
                in_group = True
            merged[-1].paragraphs.extend(ch.paragraphs)
            merged[-1].title = stem
            continue
        in_group = False
        merged.append(ch)
    return merged, groups, pieces


# ---------- 主流程 ----------

# 解压预算：ZIP 头里的 uncompressed size 是包自己声明的，一个几百 KB 的包
# 可以声明展开后几 GB（压缩炸弹）。原来十几处 `zf.read()` 是整条目读进内存，
# 没有条目数 / 单条目 / 累计量 / 膨胀比任何一层上限 —— 一本构造过的 EPUB
# 足以把机器打爆，而界面只会停在"导入中"。
#
# 这些数不是"最优值"，是"远大于任何正常书、远小于能压垮机器"：
# 一本 746 章的小说连插图通常在 100 MB 以内；单张插图 64 MB 已经很离谱。
MAX_ZIP_ENTRIES = 20000
MAX_ENTRY_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_EXPANSION_RATIO = 200
_RATIO_MIN_TOTAL = 8 * 1024 * 1024


class _ZipBudget:
    """`zipfile.ZipFile` 的只读外壳：每次 `read()` 都先过预算，再流式计数。

    为什么套这一层而不是逐处改：`_import` 与它的六个辅助函数都直接 `zf.read()`，
    一处一处加检查必然会漏（这次审计已经证明了这点）。外壳让"所有读"只有一条路。

    为什么流式读：`zipfile` 的 `read()` 会把整个条目一次读进内存，等拿到 `len()`
    再拦就已经分配完了。这里按 1 MB 一块读、边读边数，超限立刻停。
    """

    def __init__(self, zf: zipfile.ZipFile, src: Path) -> None:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise EpubReadError(
                f"这本 EPUB 里有 {len(infos)} 个文件条目，超过 {MAX_ZIP_ENTRIES} 的上限："
                "包结构不正常，已拒绝导入。",
            )
        self._zf = zf
        self._infos = {info.filename: info for info in infos}
        declared = sum(info.file_size for info in infos)
        try:
            compressed = src.stat().st_size
        except OSError:
            compressed = 0
        if declared > MAX_TOTAL_BYTES:
            raise EpubReadError(
                f"这本 EPUB 解压后约 {declared / 1024 / 1024:.0f} MB，"
                f"超过 {MAX_TOTAL_BYTES // 1024 // 1024} MB 上限，已拒绝导入。",
            )
        if (
            declared > _RATIO_MIN_TOTAL
            and compressed > 0
            and declared / compressed > MAX_EXPANSION_RATIO
        ):
            raise EpubReadError(
                f"这本 EPUB 的解压膨胀比异常（约 {declared / compressed:.0f} 倍，"
                f"上限 {MAX_EXPANSION_RATIO} 倍）：包里高度压缩的内容展开会吃掉"
                "大量内存，已拒绝导入。",
            )
        self._read = 0

    def namelist(self) -> list[str]:
        return self._zf.namelist()

    def read(self, name: str) -> bytes:
        info = self._infos.get(name)
        if info is None:
            raise KeyError(name)
        if info.file_size > MAX_ENTRY_BYTES:
            raise EpubReadError(
                f"包里的 {name} 解压后约 {info.file_size / 1024 / 1024:.1f} MB，"
                f"超过单条目 {MAX_ENTRY_BYTES // 1024 // 1024} MB 上限，已拒绝导入。",
            )
        chunks: list[bytes] = []
        size = 0
        with self._zf.open(name) as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_ENTRY_BYTES:
                    raise EpubReadError(
                        f"包里的 {name} 实际解压超过单条目 "
                        f"{MAX_ENTRY_BYTES // 1024 // 1024} MB 上限，已拒绝导入。",
                    )
                if self._read + size > MAX_TOTAL_BYTES:
                    raise EpubReadError(
                        f"这本 EPUB 累计解压超过 "
                        f"{MAX_TOTAL_BYTES // 1024 // 1024} MB 上限，已拒绝导入。",
                    )
                chunks.append(chunk)
        self._read += size
        return b"".join(chunks)



def read_epub(path, image_dir=None) -> Book:
    """把一本 EPUB 读成章节树（图片按需落盘到 image_dir）。

    这是对外的主入口：只返回 Book，报告用 read_epub_with_report 取。
    不 print、不写日志 —— 业务结果由 CLI 层负责展示（项目代码约定）。
    """
    return read_epub_with_report(path, image_dir=image_dir).book


def read_epub_with_report(path, image_dir=None) -> EpubImport:
    """同 read_epub，另外返回一份导入报告（章节数/合并组数/图片统计/警告）。

    **所有解析期异常都在这里收成 EpubReadError**（文件坏、章节 CRC 坏、加密 zip、
    deflate 流损坏、EPUB3 的压缩算法不支持）。理由：调用方（CLI / 界面）只有
    "这个文件不能处理"与"我们自己的 bug"两种话可说，把 `BadZipFile` / `zlib.error`
    的英文原文连同包内路径透到界面上，既看不懂也暴露了不该看的内部结构。
    """
    src = Path(path)
    try:
        zf = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError) as exc:
        raise EpubReadError(
            f"打不开 {src.name}：它不是一个合法的 ZIP/EPUB（{exc.__class__.__name__}）",
        ) from exc
    with zf:
        try:
            return _import(_ZipBudget(zf, src), src, image_dir)
        except EpubReadError:
            raise
        except KeyError as exc:
            # 包内条目查找失败（B09）：这是"包里没有这个文件"，不是我们的 bug。
            raise EpubReadError(
                f"读不下去 {src.name}：包里缺一个它自己声明过的文件（{exc}）"
                "——文件可能没下完整，或者被别的工具改过",
            ) from exc
        except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError) as exc:
            # 这些不是"文件不够规范"而是"文件已损坏/不支持"：章节条目 CRC 坏、
            # 压缩流被截断、加密 zip 需要口令、EPUB3 声明了我们不实现的压缩算法。
            #
            # 括号里的类名是给排查用的，但**不能直接写 `exc.__class__.__name__`**：
            # `zlib.error` 的类名就是 "error"，用户会看到「包里有损坏或不支持的内容
            # （error）」—— 一个叫 error 的东西是什么？实测踩过（截断的压缩流
            # 抛的正是 zlib.error）。所以要给这几类补一句人话。
            raise EpubReadError(
                f"读不下去 {src.name}：包里有损坏或不支持的内容（{_digest_exc(exc)}）"
                "——文件可能没下完整，或者带了 DRM",
            ) from exc


# 异常类名对用户没有信息量的时候，补一句人话。
# 键是"类名"，值是"这是怎么回事"。只用类名不用类型对象，
# 是为了不把 zipfile/zlib 的类都 import 到模块级（也方便这张表被测试直接查）。
_EXC_HINTS: dict[str, str] = {
    "BadZipFile": "ZIP 结构坏了",
    "error": "压缩流解不开",  # zlib.error 的类名就叫 error
    "RuntimeError": "包里有加密或需要口令的内容",
    "NotImplementedError": "用了我们还不支持的压缩算法",
    "EOFError": "文件被截断了",
}


def _digest_exc(exc: BaseException) -> str:
    """把异常翻成「类名：人话」，认不出来就只给类名。

    为什么不用 `isinstance` 分支：`zlib.error` 是内建 `Exception` 的别名式异常，
    和别的异常没有共同的基类可挂；按类名查表最直白，也不会漏。
    """
    name = exc.__class__.__name__
    hint = _EXC_HINTS.get(name)
    return f"{name}：{hint}" if hint else name


def _import(zf: zipfile.ZipFile, src: Path, image_dir) -> EpubImport:
    warnings: list[str] = []
    names = zf.namelist()
    if "mimetype" in names:
        try:
            if zf.read("mimetype").strip() != b"application/epub+zip":
                warnings.append("mimetype 不是 application/epub+zip：仍按 EPUB 尝试读取")
        except Exception:
            pass
    else:
        warnings.append("包里没有 mimetype：仍按 EPUB 尝试读取")

    resolve = _make_resolver(names)
    opf_path = _find_opf(zf, names, warnings)
    opf = _parse_opf(zf, opf_path)
    _check_fixed_layout(opf, warnings)
    _check_drm(zf, names, resolve, warnings, opf)

    # 图片目录：**先不建**，等 spine 校验通过再建（M3）。
    # 早先在这里直接 mkdir，结果是"文件解析到一半就失败"（空 spine、DRM、章节坏）
    # 也会在用户的输入目录旁边留下一个 `<文件名>_gui\images` 空目录 —— 界面上表现为
    # "报错了但多了个空文件夹"，用户不知道要不要删。目录建在确定要继续读之后。
    out_dir = Path(image_dir) if image_dir is not None else None

    # guide 里 type="back" 指向的封底页：封底页本身会被整页跳过（见
    # _is_generated_page），但它的图要在跳过前捞出来。页面缺失或页里抠不出图时，
    # 这条 href 也是兜底的定位来源。
    back_page_name = resolve(opf.back_page_href, opf.base) if opf.back_page_href else None

    # --- 封面图 ---
    cover_name = ""
    if opf.cover_id:
        item = opf.items.get(opf.cover_id)
        if item:
            resolved = resolve(item.href, opf.base)
            if resolved and item.media.startswith("image/"):
                cover_name = resolved
            elif resolved and (
                item.media.endswith("xhtml+xml") or resolved.lower().endswith((".xhtml", ".html", ".htm"))
            ):
                # 封面指向一个页面：从页面里剥出第一张位图
                # （docs/gui-design.md 的「三类图片判定」一节里的 SVG 包位图写法）。
                cover_name = _first_image_in_doc(zf, resolved, resolve) or ""
    if not cover_name:
        # 兜底：manifest 里 properties="cover-image" 的那张
        for item in opf.items.values():
            if "cover-image" in item.properties:
                resolved = resolve(item.href, opf.base)
                if resolved:
                    cover_name = resolved
                    break
    if not cover_name:
        warnings.append("这本 EPUB 没找到封面图：重排后不会有封面")

    # --- spine 文档顺序 ---
    spine_docs: list[str] = []
    skipped_media: Counter[str] = Counter()
    for idref in opf.spine:
        item = opf.items.get(idref)
        if item is None:
            warnings.append(f"spine 里的 {idref} 在 manifest 里找不到，已跳过")
            continue
        if not (item.media.endswith("xhtml+xml") or item.media.endswith("html")):
            # 非 XHTML 的 spine 文档（text/xml 正文、SVG 漫画整本等）不能按
            # XHTML 解析，只能跳过——但"整本无声丢光"不可接受，聚合点名。
            skipped_media[item.media or "（无 media-type）"] += 1
            continue
        resolved = resolve(item.href, opf.base)
        if resolved is None:
            warnings.append(f"spine 文档 {item.href} 在包里找不到，已跳过")
            continue
        if resolved not in spine_docs:
            spine_docs.append(resolved)
    if skipped_media:
        _skipped_total = sum(skipped_media.values())
        _skipped_kinds = "、".join(
            f"{m}×{c}" for m, c in sorted(skipped_media.items(), key=lambda kv: -kv[1])
        )
        warnings.append(
            f"spine 里有 {_skipped_total} 个非 XHTML 文档（{_skipped_kinds}），"
            "不能重排，已整批跳过——正文可能缺章",
        )
    if not spine_docs:
        # 没有 spine 的包（不规范）：按 manifest 里 xhtml 的声明顺序排。
        warnings.append("OPF 里没有可用的 spine：按 manifest 顺序读正文")
        for item in opf.items.values():
            if item.media.endswith("xhtml+xml"):
                resolved = resolve(item.href, opf.base)
                if resolved and resolved not in spine_docs:
                    spine_docs.append(resolved)
    if not spine_docs:
        raise EpubReadError("这本 EPUB 里没有任何正文文档（spine 与 manifest 都是空的）")

    # spine 校验通过 = 确定要往下读了，这时候才建图片目录（见上面 out_dir 的注释）。
    if out_dir is not None:
        ensure_safe_directory(out_dir)

    # --- 要整篇跳过的文档：目录页、封面页 ---
    skip_docs: set[str] = set()
    for item in opf.items.values():
        if "nav" in item.properties:
            resolved = resolve(item.href, opf.base)
            if resolved:
                skip_docs.add(resolved)
    if opf.cover_page_href:
        resolved = resolve(opf.cover_page_href, opf.base)
        if resolved:
            skip_docs.add(resolved)

    # --- 目录 ---
    nav_nodes: list[_NavNode] = []
    ncx_item = next(
        (i for i in opf.items.values() if i.media == "application/x-dtbncx+xml"), None,
    )
    if ncx_item is not None:
        ncx_name = resolve(ncx_item.href, opf.base)
        if ncx_name:
            nav_nodes = _parse_ncx(
                zf, ncx_name, posixpath.dirname(ncx_name), resolve, warnings,
            )
    if not nav_nodes:
        nav_item = next((i for i in opf.items.values() if "nav" in i.properties), None)
        if nav_item is not None:
            nav_name = resolve(nav_item.href, opf.base)
            if nav_name:
                nav_nodes = _parse_nav(
                    zf, nav_name, posixpath.dirname(nav_name), resolve, warnings,
                )
    if not nav_nodes:
        warnings.append("这本书没有可用的 NCX/nav 目录：按 spine 顺序一章一文件切分")

    flat = _flatten(nav_nodes)
    nodes_by_doc: dict[str, list[_NavNode]] = {}
    for node in flat:
        if node.doc:
            nodes_by_doc.setdefault(node.doc, []).append(node)

    # --- 第一遍：统计图片引用（装饰图/孤儿图判定要用全书计数） ---
    img_refs: Counter[str] = Counter()
    css_refs: Counter[str] = Counter()
    # 全书样式表的原文（manifest 里的 .css 与文档内联 <style> 都算）。
    # 用来找"哪些类被声明成靠右"，见 _right_aligned_classes。
    css_texts: list[str] = []
    img_re = re.compile(
        r"""(?:src|data-src|xlink:href|href)\s*=\s*["']([^"']+)["']""", re.IGNORECASE,
    )
    # 掌阅注标：注文已经当行内引用收走了，这张图只是按钮，不是插图。
    zy_marks: Counter[str] = Counter()
    for name in spine_docs:
        if name in skip_docs:
            continue
        try:
            data = zf.read(name)
        except KeyError:
            continue
        text = data.decode("utf-8", "replace")
        for m in _CSS_STYLE_BLOCK.finditer(text):
            # 有些书把样式表直接写在页面的 <style> 里（没有单独的 .css），
            # 只扫 manifest 里的 text/css 会漏掉这一批。
            css_texts.append(m.group(1))
        for m in img_re.finditer(text):
            target = _resolve_ref(m.group(1), posixpath.dirname(name), resolve)
            if target and target.lower().endswith(IMAGE_EXTS):
                img_refs[target] += 1
        for m in _ZY_NOTE_IMG_RE.finditer(text):
            # 变量名别用 src：_import 的入参也叫 src（源文件路径），覆盖之后
            # 报告里的来源会变成一个 re.Match 的 repr，没书名的书还会在
            # `opf.title or src.stem` 上直接崩。
            mark_src = _IMG_SRC_RE.search(m.group(0))
            if mark_src is None:
                continue
            target = _resolve_ref(mark_src.group(1), posixpath.dirname(name), resolve)
            if target:
                zy_marks[target] += 1
    for item in opf.items.values():
        if item.media != "text/css":
            continue
        css_name = resolve(item.href, opf.base)
        if not css_name:
            continue
        try:
            css_text = zf.read(css_name).decode("utf-8", "replace")
        except (KeyError, UnicodeDecodeError):
            continue
        css_texts.append(css_text)
        for m in re.finditer(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", css_text, re.IGNORECASE):
            target = _resolve_ref(m.group(1), posixpath.dirname(css_name), resolve)
            if target and target.lower().endswith(IMAGE_EXTS):
                css_refs[target] += 1

    # 靠右排的类（落款/日期/署名）。重排后正文一律两端对齐 + 首行缩进，
    # 这类段落要靠这一份名单单独标出来（见 _right_aligned_classes）。
    align_classes = _right_aligned_classes(css_texts)

    manifest_images = {
        resolved
        for item in opf.items.values()
        if item.media.startswith("image/")
        for resolved in [resolve(item.href, opf.base)]
        if resolved
    }
    # 判装饰图要把注标图的那几次引用扣掉：注释多的书里同一个 note.png 会被
    # 引几十次，照字面数就顶过阈值，报告里凭空多一条"丢弃 1 张装饰图"——
    # 而它既没被丢（注文已经进引用），也不是装饰。
    decorative = sorted(
        n
        for n, count in img_refs.items()
        if count - zy_marks.get(n, 0) > DECORATIVE_THRESHOLD
    )
    orphans = sorted(
        n for n in manifest_images if n not in img_refs and n not in css_refs and n != cover_name
    )

    # --- 第二遍：切章节、落图片 ---
    front: list[Paragraph] = []
    chapters: list[Chapter] = []
    name_map: dict[str, str] = {}   # zip 内图片名 → 落盘文件名
    size_cache: dict[str, tuple[int, int]] = {}
    current: list[Paragraph] = front   # 当前"续写目标"（前言或某章的段落表）
    front_volume: Chapter | None = None  # 已建的「前附（卷）」；原目录前附条目收在它下面
    # 原目录里「前附」这条自己的深度；本工具自己合成的前附卷没有对应条目，记 -1。
    # 收进卷里的条目按「相对前附的深度」平移，原目录的层级才不会被压平。
    front_source_depth = -1
    chapters_started = False             # 是否已切出第一个正文条目
    front_entries = 0                    # 前附卷下的子章数（报告用）
    toc_dropped = 0        # 被当成目录页丢掉的条目数
    cover_pages_dropped = 0 # 被当成重复封面页丢掉的条目数（与目录页同一条路）
    continuation_docs = 0  # 目录里没有、续接到当前章节的文档数
    generated_pages = 0    # 自家信息页（打包器写的元数据页），整页跳过
    back_file = ""         # 封底图落盘文件名（空串 = 没捞到）
    back_member = ""       # 封底图在 zip 里的条目名（从孤儿图名单里排掉）
    doc_dir = [""]  # 当前文档目录（_emit 闭包用）

    def _resolve_ref_local(ref: str) -> str | None:
        return _resolve_ref(ref, doc_dir[0], resolve)

    def _emit(items: list[list]) -> None:
        pending_anchor = ""
        for item in items:
            if item[0] == "anchor":
                # 锚点先记下，交给紧跟着的那个文本块当它自己的 id ——
                # 段落自己的 id 在阅读器里就是跳转落点（注释块靠它被点开）。
                pending_anchor = item[1]
                continue
            if item[0] == "text":
                refs = item[3] if len(item) > 3 else []
                ruby = item[4] if len(item) > 4 else []
                current.append(
                    Paragraph(
                        text=item[1],
                        kind=item[2],
                        anchor=pending_anchor,
                        refs=refs,
                        ruby=ruby,
                        align=item[5] if len(item) > 5 else "",
                    ),
                )
                pending_anchor = ""
            elif item[0] == "table":
                # 归一在这一层做（列数不齐、span 越界、格子写成裸字符串都在
                # normalize_rows 里收敛），落进章节树的永远是规范网格。
                rows = normalize_rows(item[1])
                if rows and any(rows):
                    current.append(
                        Paragraph(
                            text=table_plain_text(rows),
                            kind="table",
                            anchor=pending_anchor,
                            rows=rows,
                        )
                    )
                    pending_anchor = ""
            elif item[0] == "image":
                _emit_image(item[1], item[2])

    def _emit_image(ref: str, caption: str) -> None:
        target = _resolve_ref_local(ref)
        if target is None:
            _warn_once(warnings, f"图片引用 {posixpath.basename(ref)} 在包里找不到，已跳过")
            return
        if target == cover_name:
            return  # 封面单独处理，不进正文
        if img_refs.get(target, 0) > DECORATIVE_THRESHOLD:
            return  # 装饰图：报告里已经点名
        if out_dir is None:
            _warn_once(warnings, "书里有插图，但没给图片目录（image_dir）：图片段已跳过")
            return
        if target in name_map:
            out_name = name_map[target]
        else:
            try:
                data = zf.read(target)
            except KeyError:
                _warn_once(warnings, f"图片 {posixpath.basename(target)} 在包里读不出来，已跳过")
                return
            ext = _ext_from_magic(data)
            if ext is None:
                _warn_once(warnings, f"图片 {posixpath.basename(target)} 的格式不认识（只支持 jpg/png/gif），已跳过")
                return
            out_name = f"img{len(name_map) + 1:03d}{ext}"
            dest = out_dir / out_name
            # 输入永远只读：图片按序列名落盘，用户目录里恰好有同名文件、而它
            # 又是输入 EPUB 的硬链接时，原书会被一张 PNG 覆盖（返回码仍是 0）。
            if same_file(dest, src):
                # 不是「跳过这一张、其它继续」：那样命令会报成功，用户拿到
                # 一本缺图的书还以为没事（2026-11-30 管家定：一律判失败）。
                raise EpubReadError(
                    f"插图 {out_name} 的落点就是你要导入的这本 EPUB 本身"
                    f"（{src.name} 的硬链接）：拒绝覆盖原稿。"
                    "请换一个图片目录，或先删掉那个硬链接。",
                )
            atomic_write(dest, data, inputs=(src,))
            name_map[target] = out_name
            size_cache[target] = _image_size(data)
        width, height = size_cache.get(target, (0, 0))
        current.append(
            Paragraph(
                text=out_name,
                kind="image",
                caption=caption or "",
                width=width,
                height=height,
            ),
        )

    def _store_back_image(target: str) -> None:
        """把封底图按 back<ext> 抄进 image_dir。

        命名与正文插图的 img001 序列分开：混在一起会让人以为它也是正文图。
        撞上已有同名文件（同一目录导过别的书）时加序号后缀，不覆盖。
        """
        nonlocal back_file, back_member
        if back_file or out_dir is None:
            return
        try:
            data = zf.read(target)
        except KeyError:
            _warn_once(warnings, f"封底图 {posixpath.basename(target)} 在包里读不出来，已跳过")
            return
        ext = _ext_from_magic(data)
        if ext is None:
            _warn_once(
                warnings,
                f"封底图 {posixpath.basename(target)} 的格式不认识（只支持 jpg/png/gif），已跳过",
            )
            return
        out_name = f"back{ext}"
        n = 2
        while (out_dir / out_name).exists():
            out_name = f"back{n}{ext}"
            n += 1
        atomic_write(out_dir / out_name, data, inputs=(src,))
        back_file = out_name
        back_member = target

    def _save_back_cover(doc: str) -> None:
        """从封底页里抠出第一张位图落盘（页里没有图就什么也不做）。"""
        if back_file or out_dir is None:
            return
        target = _first_image_in_doc(zf, doc, resolve)
        if target:
            _store_back_image(target)

    def _new_chapter(
        title: str, level: int, items: list[list], toc_depth: int | None = None
    ) -> Chapter:
        nonlocal current
        ch = Chapter(title=title, level=level, start_line=0, toc_depth=toc_depth)
        heading = parse_heading(title)
        ch.number = heading.number if heading is not None else None
        chapters.append(ch)
        current = ch.paragraphs
        # 标题块被剔掉，但写在它里面的注码要留下 —— 挂到章节上，打包时写回 <h1>。
        rest, title_refs = _drop_duplicate_heading(items, title)
        ch.refs = fit_refs(title_refs, title)
        _emit(rest)
        return ch

    def _start_front_volume(
        title: str, items: list[list], toc_depth: int | None, from_source: bool = True
    ) -> Chapter:
        """建立「前附（卷）」，把此前积在前言里的零散段落收进卷首页。

        两个入口共用：原书目录里本来就写着「前附」这一卷（直接接管，不再套第二层），
        或者先遇到前附条目、卷还没建（由 _ensure_front_volume 触发）。
        `from_source` 区分这两条路：只有接管原目录那一条才知道「前附」在原目录的深度。
        """
        nonlocal current, front_volume, front_source_depth
        ch = Chapter(title=title, number=None, level=2, start_line=0, toc_depth=toc_depth)
        if front:
            ch.paragraphs.extend(front)
            front.clear()
        chapters.append(ch)
        front_volume = ch
        front_source_depth = toc_depth if from_source and isinstance(toc_depth, int) else -1
        current = ch.paragraphs
        rest, title_refs = _drop_duplicate_heading(items, title)
        ch.refs = fit_refs(title_refs, title)
        _emit(rest)
        return ch

    def _ensure_front_volume() -> Chapter:
        """前附卷按需创建：只有真遇到前附条目才多出这一卷，没有前附的书结构不变。"""
        if front_volume is None:
            _start_front_volume(_FRONT_VOLUME_TITLE, [], 0, from_source=False)
        return front_volume

    def _front_depth(node_depth: int | None) -> int:
        """前附条目收进前附卷之后该占的目录深度。

        按「相对前附的深度」平移，前附卷自己的深度打底：
        前附卷占 0 层时，它的直接子条目就是 1；原目录在这条目下面还有一层
        （《啸风山庄》的「导读」底下挂着五节），下一层就落到 2。

        不能直接把原目录深度照抄：本工具合成的「前附」在原目录里根本没有，
        照抄会把平铺的前附条目全推到顶层；也不能一律压成 1，那会把导读
        和它的五节压成六个平级章。
        """
        volume = _ensure_front_volume()
        base = volume.toc_depth if isinstance(volume.toc_depth, int) else 0
        if isinstance(node_depth, int):
            offset = node_depth - front_source_depth
        else:
            offset = 1
        return max(base + offset, base + 1)

    def _new_front_volume(title: str, items: list[list], node_depth: int | None) -> Chapter:
        """前附里自己带子条目的条目：建「卷」，子条目各成章挂在它底下。

        判据与正文一致 —— 目录里有没有子条目说了算，不看标题关键词。《啸风山庄》
        的「导读」在原目录里挂着作者生平述要等五节，它就该是卷；把它当章收进前附，
        那五节会跟着变成平级章，读者在目录里看不出它们属于导读。
        """
        nonlocal current, front_entries
        ch = Chapter(
            title=title,
            number=None,
            level=2,
            start_line=0,
            toc_depth=_front_depth(node_depth),
        )
        chapters.append(ch)
        current = ch.paragraphs
        rest, title_refs = _drop_duplicate_heading(items, title)
        ch.refs = fit_refs(title_refs, title)
        _emit(rest)
        front_entries += 1
        return ch

    def _new_front_chapter(
        title: str, items: list[list], node_depth: int | None = None
    ) -> Chapter:
        """把原目录里的一个前附条目收成前附卷的子章。

        标题必须留下（目录里要显示原名），正文里与它重复的那块标题仍然剔除，
        否则同一个名字会印两遍。目录深度见 _front_depth：卷本身就是原书给的、
        或者原目录在这条目下面还有一层时，子章得跟着走，不能一律写死成 1。
        """
        nonlocal current, front_entries
        ch = Chapter(
            title=title, level=1, start_line=0, toc_depth=_front_depth(node_depth)
        )
        heading = parse_heading(title)
        ch.number = heading.number if heading is not None else None
        chapters.append(ch)
        current = ch.paragraphs
        rest, title_refs = _drop_duplicate_heading(items, title)
        ch.refs = fit_refs(title_refs, title)
        _emit(rest)
        front_entries += 1
        return ch

    if not nav_nodes:
        # 没有目录：spine 一文档一章，标题取正文里第一个标题块（没有就用文件名）。
        for name in spine_docs:
            if name in skip_docs:
                continue
            doc_dir[0] = posixpath.dirname(name)
            try:
                items = _parse_doc(zf.read(name), _doc_key(name, resolve), align_classes)
            except KeyError:
                continue
            if _is_generated_page(items):
                # 自家信息页（书名/来源/章节数/生成时间）：打包器自己写的元数据，
                # 不是书的内容。跳过，否则重排一遍就多攒一段"章节数：N"。
                # 封底页也走这条：跳之前先把封底图捞出来（重新打包要用）。
                if _has_back_marker(items):
                    _save_back_cover(name)
                generated_pages += 1
                continue
            title = ""
            for item in items:
                if item[0] == "text" and item[2] == "heading":
                    title = item[1]
                    break
            if not title:
                title = posixpath.splitext(posixpath.basename(name))[0]
            if not chapters:
                # 第一页之前若有零散文字（版权/扉页），先留在前言里
                pass
            _new_chapter(title, 1, items)
    else:
        leftover: set[int] = set(node.order for node in flat)
        for name in spine_docs:
            if name in skip_docs:
                continue
            doc_dir[0] = posixpath.dirname(name)
            try:
                items = _parse_doc(zf.read(name), _doc_key(name, resolve), align_classes)
            except KeyError:
                continue
            nodes = nodes_by_doc.get(name, [])
            if not nodes:
                if _is_generated_page(items):
                    # 自家信息页：见上面的说明，整页跳过。
                    # 封底页也走这条：跳之前先把封底图捞出来（重新打包要用）。
                    if _has_back_marker(items):
                        _save_back_cover(name)
                    generated_pages += 1
                    continue
                # 目录里没有的文档：续接到当前章节（分片续页）或前言。
                continuation_docs += 1
                body = items if chapters_started else _strip_layout_padding(items)
                if body:
                    _emit(body)
                continue
            positions = _split_positions(items, nodes, _doc_key(name, resolve))
            if positions and positions[0] > 0:
                head = items[: positions[0]]
                if not chapters_started:
                    # 第一章还没切出来：标题之前的这几项先按"版式留白"过一遍，
                    # 别让几个空行把 front 点亮成一条空白「前附」（见
                    # _strip_layout_padding）。有字的前置内容照旧全数保留。
                    head = _strip_layout_padding(head)
                if head:
                    _emit(head)
            for i, node in enumerate(nodes):
                end = positions[i + 1] if i + 1 < len(nodes) else len(items)
                seg = items[positions[i]:end]
                leftover.discard(node.order)
                title = _clean_text(node.title)
                if _is_toc_title(title):
                    toc_dropped += 1
                    continue  # 目录页：丢弃
                if _is_cover_page(title):
                    cover_pages_dropped += 1
                    continue  # 封面/书名页：与目录页同一条路，整页丢弃
                if not title:
                    title = posixpath.splitext(posixpath.basename(name))[0]
                if not chapters_started:
                    # 书前内容只在切出第一章之前成立。自家产物里已经有「前附」卷时
                    # 直接接管它（不再套第二层），其余前附条目收成这一卷的子章。
                    if _norm_key(title) == _FRONT_VOLUME_TITLE:
                        _start_front_volume(title, seg, node.depth)
                        continue
                    if node.front:
                        # 目录里自带子条目的是「卷」，与正文用同一条判据：结构由目录
                        # 给，不由关键词给。不带子条目的才是前附子章。
                        if node.children:
                            _new_front_volume(title, seg, node.depth)
                        else:
                            _new_front_chapter(title, seg, node.depth)
                        continue
                level = 2 if node.children else 1
                _new_chapter(title, level, seg, toc_depth=node.depth)
                chapters_started = True
        if leftover:
            warnings.append(f"目录里有 {len(leftover)} 个条目指向的文档不在 spine 里，已跳过")

    # --- 封底图兜底落盘 ---
    # 与封面同一个口径（cover_file）：封底页整页跳过、不进正文，但"重新打包时
    # 想沿用原书封底"需要一个真实文件路径。正常情况下上面的 spine 循环已经把
    # 封底页里的图捞出来了；走到这里还没捞到，只剩两种情况：
    # - 封底页里没有 <img>（图挂在 guide 指的另一页上）；
    # - 封底页根本不在 spine 里（有的包把它排除在阅读顺序外）。
    # 这两种都用 guide 的 <reference type="back"> 与 manifest 里的 back-image
    # 条目兜底。整本书没有封底就保持空串。
    if not back_file and out_dir is not None:
        if back_page_name:
            _save_back_cover(back_page_name)
        if not back_file:
            for item in opf.items.values():
                if not item.media.startswith("image/"):
                    continue
                target = resolve(item.href, opf.base)
                if not target:
                    continue
                # id 恰好叫 back-image 的是打包器的约定（自家产物就这么写），直接认。
                # 只靠 id/href 里“撞上” back-image 子串的，必须是正文一次都没引用过的
                # 图 —— 正文在用的插图不可能同时是封底，否则「回目-back-image-1.png」
                # 这种命名会把一张正文图误当封底拷走。
                if item.id.lower() == "back-image":
                    _store_back_image(target)
                    break
                if "back-image" in item.href.lower() and img_refs.get(target, 0) == 0:
                    _store_back_image(target)
                    break

    # --- 分片合并 ---
    merged, groups, pieces = _merge_pieces(chapters)

    # --- 组装 Book ---
    book_title = opf.title or src.stem
    book = Book(
        title=book_title,
        author=opf.author,
        encoding="utf-8",
        source=str(src),
        front_matter=front,
        chapters=merged,
        tail_matter=[],
    )
    # 锚点的文件命名空间收掉：同名片段按文件分流，否则全书的 note_1 会认成
    # 同一个落点（见 _localize_anchors）。必须排在 _finalize_refs 之前 ——
    # 那一趟要靠最终 id 判"这个引用的落点到底在不在"。
    _localize_anchors(book)
    # 全书都解析完了，现在才有资格判"这个引用指向的注释到底在不在"。
    _finalize_refs(book)
    # 引用裁完之后，反过来把没人指向的 id 清掉（Kobo 的 kobo.*、版式容器的
    # book-columns 这类）。必须排在 _finalize_refs 之后：那一趟要按完整锚点
    # 表判断引用是否还有落点，先删就分不清"落点不存在"和"落点被删了"。
    ids_dropped = _drop_unreferenced_anchors(book)
    # 注文都定下来之后，章末那行「注释：」才有资格删：它后面确实跟着注释段，
    # 说明它是注释区的标题而不是正文小标题（见 _drop_note_headings）。
    note_headings_dropped = _drop_note_headings(book)

    fonts = sum(
        1 for item in opf.items.values()
        if "font" in item.media or item.media.endswith((".ttf", ".otf", ".woff"))
    )

    # --- 封面落盘 ---
    # 封面不进正文（`_emit_image` 里显式跳过），但"重新打包时想沿用原封面"
    # 需要一个真实文件路径。名字按**输入 EPUB 的路径指纹**隔离（A27）：
    # 固定名 `cover<ext>` 会让同一目录里的第二本书覆盖第一本的封面；而按
    # 路径指纹命名时，同一本书重导仍是同一个名字（复用/覆盖自己），不同书
    # 互不干扰。它和 img001.png 那种正文插图分开，不会被当成正文图。
    cover_file = ""
    if cover_name and out_dir is not None:
        try:
            data = zf.read(cover_name)
        except KeyError:
            _warn_once(warnings, "封面在包里读不出来，已跳过")
            data = b""
        if data:
            ext = _ext_from_magic(data)
            if ext is None:
                _warn_once(warnings, "封面的格式不认识（只支持 jpg/png/gif），已跳过")
            else:
                cover_file = _cover_filename(src, ext)
                atomic_write(out_dir / cover_file, data, inputs=(src,))

    report = {
        "source": str(src),
        "title": book_title,
        "author": opf.author,
        "epub_version": opf.version,
        "nav_entries": len(flat),
        "chapters": len(merged),
        "volumes": sum(1 for ch in merged if ch.level == 2),
        "merged_groups": groups,
        "merged_pieces": pieces,
        "front_matter_entries": front_entries,
        "toc_dropped": toc_dropped,
        # 与 toc_dropped 同一条路（整页丢弃）的重复封面页条目数：封面图由打包器
        # 重做，版权页已经写着书名与作者，再排一页只是重复。
        "cover_pages_dropped": cover_pages_dropped,
        # 清掉的章末「注释：」小标题条数（注文进了弹注，标题没有下文）。
        "note_headings_dropped": note_headings_dropped,
        # 原书带来、但未被保留 refs 指向的 id 条数（Kobo 的 kobo.*、容器 id）。
        # 数值大只说明这类 id 较多，不能据此判断原书是否分片或由何种工具生成。
        "ids_dropped": ids_dropped,
        "continuation_docs": continuation_docs,
        "generated_pages": generated_pages,
        "empty_chapters": sum(1 for ch in merged if not ch.paragraphs),
        "front_matter_paragraphs": len(front),
        "images_kept": len(name_map),
        "images_kept_origin": [posixpath.basename(n) for n in name_map],
        "images_decorative": [posixpath.basename(n) for n in decorative],
        # 封底图不算孤儿：它不在正文里，但已经被封底页（或兜底）认领了。
        # 封底页自己不在 spine 里时，第一遍统计根本不会把它引用计上。
        "images_orphan": [
            posixpath.basename(n) for n in orphans if n != back_member
        ],
        "cover": posixpath.basename(cover_name) if cover_name else None,
        "cover_file": cover_file,
        "back_file": back_file,
        "fonts": fonts,
        "warnings": warnings,
    }
    return EpubImport(book=book, report=report)


def _cover_filename(src: Path, ext: str) -> str:
    """封面的落盘名：`cover-<输入路径指纹 8 位><ext>`（A27）。

    用输入 EPUB 的绝对路径（casefold）做指纹：同一本书重导得到同一个名字，
    不同书在同一目录里互不覆盖。不用书名/标题 —— 它们会随元数据变。
    """
    try:
        key = str(Path(src).resolve())
    except (OSError, ValueError):
        key = str(Path(src).absolute())
    digest = hashlib.sha1(key.casefold().encode("utf-8")).hexdigest()[:8]
    return f"cover-{digest}{ext}"


def _resolve_ref(ref: str, base: str, resolve) -> str | None:
    """把文档里的相对引用（src/href/url()）解析成 zip 条目名。"""
    if not ref:
        return None
    raw = ref.strip()
    if raw.startswith(("http://", "https://", "data:", "//", "#")):
        return None
    return resolve(raw, base)


def _first_image_in_doc(zf: zipfile.ZipFile, doc: str, resolve) -> str | None:
    """从封面页里剥出第一张位图（含 <svg><image xlink:href=...> 的包壳写法）。"""
    try:
        data = zf.read(doc).decode("utf-8", "replace")
    except KeyError:
        return None
    data = re.sub(r"<!--.*?-->", "", data, flags=re.DOTALL)
    for m in re.finditer(
        r"""<(?:img|image)\b[^>]*?(?:src|xlink:href|href)\s*=\s*["']([^"']+)["']""",
        data,
        re.IGNORECASE,
    ):
        target = _resolve_ref(m.group(1), posixpath.dirname(doc), resolve)
        if target and target.lower().endswith(IMAGE_EXTS):
            return target
    return None
