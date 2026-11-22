"""Review pagination and per-row context for `gui.api` (pure data, no printing)."""

from __future__ import annotations

from pathlib import Path

from gui import prefs as prefs_mod
from huoban.fonts import missing_chars
from huoban.model import chapter_groups


_ALERT_BRIEF = {
    # 不可不察：东西丢了，得回去看原文件
    "no_chapters": "整本没切出章节",
    "chapter_empty": "{n} 章没有正文",
    "chapter_blank": "{n} 章全是空行",
    "oneline": "整本糊成了一行",
    # 请君端详：结构错了，目录会跳错、调整没生效
    "empty_title": "{n} 章标题是空的",
    "bad_level": "{n} 章层级不合法",
    "number_dup": "{n} 章编号重复",
    "number_decrease": "{n} 章编号是倒的",
    "ad_title": "{n} 个标题夹着广告",
    "toc_unsure": "开头像目录块，没敢删",
    "toc_empty_prefix": "开头 {n} 章只有标题、没有正文",
    "adjust_ignored": "{n} 处调整没生效",
    "adjust_unmatched": "{n} 处调整没落点",
    "adjust_no_hit": "{n} 处调整一处没中",
    "front_paragraphs": "第一章前漏了 {n} 段",
    # 请您留意：排版瑕疵，书照读
    "encoding_empty": "没记下原编码",
    "suspicious": "{n} 处可疑字符",
    "bad_kinds": "{n} 段类型不认识",
    "image_name": "{n} 张图没有文件名",
    "caption_on_text": "{n} 段图说没有图",
    "bad_anchor": "{n} 个锚点不合法",
    "bad_ref": "{n} 处引用指空",
    "ad_inline": "{n} 处行内广告没切掉",
    # —— 打包期才知道的（决定30）。这些只能在 ⑤ 出现：打包之前无从知道，
    #    而且它们都还有救（装字体、换封面图、再打一次），不是死账。
    "bad_level_num": "{n} 章层级不是数字",
    "bad_level_range": "{n} 章层级越界",
    "bad_xhtml": "{n} 章 XHTML 有错",
    "no_chapters_or_matter": "只打出了信息页",
    "no_chapters_split": "前言后记并成了一页",
    "cover_ext": "{n} 张封面认不出格式",
    "cover_read": "{n} 张封面读不出来",
    "cover_empty": "{n} 张封面是空文件",
    "cover_magic": "{n} 张封面文件头不对",
    "font_none": "没有可内嵌的中文字体",
    "font_subset": "{n} 套字体没子集化",
    "font_gap": "{n} 种字不在字体里",
    "font_not_ofl": "{n} 套字体不是开源的",
    "font_absent": "{n} 套字体文件不存在",
    "image_missing": "{n} 张插图没进包",
    "meta_problem": "书信息没存上",
}


REVIEW_PAGE = 40


_BRIEF_LEN = 60


def _brief(text, limit: int = _BRIEF_LEN) -> str:
    """压成一行摘要：换行折成空格，超长截断加省略号。"""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


def _rows_del(report: dict, adjust: dict | None) -> list[dict]:
    """删除清单：一行一条。原文全文不在这里，点开才取（见 `_detail_del`）。"""
    keep = {n for n in ((adjust or {}).get("protect_lines") or []) if isinstance(n, int)}
    rows: list[dict] = []
    for it in report.get("dropped_lines") or []:
        if not isinstance(it, dict):
            continue
        no = it.get("line")
        if not isinstance(no, int):
            continue
        rows.append(
            {
                "ln": no,
                "tx": _brief(it.get("text")),
                "tag": {"toc": "目录", "marker": "标记"}.get(it.get("kind"), "广告"),
                "kept": no in keep,
            },
        )
    rows.sort(key=lambda r: r["ln"])
    return rows


def _rows_merge(session, merges: list[dict], adjust: dict | None) -> list[dict]:
    """合并处：一处一条。

    `cut` 是"想断开的话该填哪个行号"。`merge_breaks` 的语义是"这一行别并进
    上一行"，所以候选点是除首行之外的每一行；一处只给一个勾，取第二行 ——
    那正是这段拼接发生的位置。

    断开过的那一处**会从合并清单里消失**（它已经不合并了），但用户得能把勾
    取消掉 —— 所以这里给断开的行号补一条"已断开"的合成行，勾选态由它承载。
    不补的话，「别并」就成了单向门。
    """
    brk = {n for n in ((adjust or {}).get("merge_breaks") or []) if isinstance(n, int)}
    rows: list[dict] = []
    for g in merges or []:
        if not isinstance(g, dict):
            continue
        lines = [int(n) for n in (g.get("lines") or []) if isinstance(n, int)]
        if not lines:
            continue
        pieces = [p for p in (g.get("pieces") or []) if isinstance(p, dict)]
        cut = lines[1] if len(lines) > 1 else lines[0]
        rows.append(
            {
                "ln": lines[0],
                "ln2": lines[-1],
                "cut": cut,
                "tx": _brief(g.get("result")),
                "tag": "并 %d 行" % max(2, len(pieces) or len(lines)),
                "brk": cut in brk,
            },
        )
    seen = {r["cut"] for r in rows}
    extra = sorted(n for n in brk if n not in seen)
    if extra:
        lines = _source_lines(session)
        for n in extra:
            a = lines[n - 2].strip() if 2 <= n <= len(lines) else ""
            b = lines[n - 1].strip() if 1 <= n <= len(lines) else ""
            rows.append(
                {
                    "ln": n - 1,
                    "ln2": n,
                    "cut": n,
                    "tx": _brief((a + b) or "（这两行没并起来）"),
                    "tag": "已断开",
                    "brk": True,
                },
            )
    rows.sort(key=lambda r: r["ln"])
    return rows


_CHAP_CODES = ("toc_unsure", "toc_empty_prefix", "no_chapters", "oneline")


def _rows_chap(report: dict) -> list[dict]:
    rows: list[dict] = []
    front = int((report.get("chapters") or {}).get("front_paragraphs") or 0)
    if front > 1:
        rows.append(
            {
                "ln": "",
                "code": "front_paragraphs",
                "tx": _brief(_ALERT_BRIEF["front_paragraphs"].format(n=front), 120),
                "tag": "切章",
            },
        )
    for it in report.get("warning_items") or []:
        if not isinstance(it, dict):
            continue
        code = str(it.get("code") or "")
        if code not in _CHAP_CODES:
            continue
        tpl = _ALERT_BRIEF.get(code) or str(it.get("text") or "")
        try:
            text = tpl.format(n=int(it.get("count") or 1))
        except (KeyError, IndexError, ValueError):
            text = str(it.get("text") or tpl)
        rows.append({"ln": "", "code": code, "tx": _brief(text, 120), "tag": "切章"})
    return rows


def _chapter_rows(book) -> list[dict]:
    """章节树：把结构性毛病逐条列出来（空章、空标题、编号重复/倒退）。

    编号比较必须**按卷分组**：每一卷的章号都从 1 重新开始，全书一条线
    比较必然把卷二的第一章报成"编号倒退"，全是假警报。分组规则复用
    model.chapter_groups()（validate_items() 用的就是它），界面不另立标准。
    卷/部/集（level=2）是容器标题，正文都在它下面的章里，本身 0 段是
    正常形态，不报"空章"。
    """
    chapters = list(getattr(book, "chapters", []) or [])
    if not chapters:
        return []
    rows: list[dict] = []
    # 每条按 (章节下标, 同类顺序) 排，保证点开 _detail_tree 能按 idx 对回原章。
    order = {"empty_title": 0, "chapter_empty": 1, "number_dup": 2, "number_decrease": 3}

    def add(i: int, ch, code: str, tx: str, tag: str) -> None:
        num = ch.number
        label = num if num is not None else i + 1
        rows.append({"ln": label, "idx": i, "code": code, "tx": tx, "tag": tag})

    for i, ch in enumerate(chapters):
        title = (ch.title or "").strip()
        shown = title or "（无标题）"
        if not title:
            add(i, ch, "empty_title", shown, "空标题")
        # 卷容器（level=2）本身没有段落是正常的，正文在下面的章里。
        count = len([p for p in ch.paragraphs if (p.text or "").strip()])
        if count == 0 and ch.level != 2:
            add(i, ch, "chapter_empty", "%s · 0 段" % shown, "空章")

    for _group_name, items in chapter_groups(book):
        first_seen: dict[int, int] = {}
        prev: tuple[int, int] | None = None
        for i, ch in items:
            num = ch.number
            if num is None:
                continue
            shown = (ch.title or "").strip() or "（无标题）"
            if num in first_seen:
                add(i, ch, "number_dup", shown, "编号重复")
            else:
                first_seen[num] = i
            if prev is not None and num < prev[0]:
                add(i, ch, "number_decrease", shown, "编号倒退")
            prev = (num, i)

    rows.sort(key=lambda r: (r["idx"], order.get(r["code"], 9)))
    return rows


def _font_group(book) -> tuple[int, list[str], str]:
    """缺字：只算"这本书要用到的字里，内嵌字库有几个没有"。

    口径与打包时一致：正文 + 标题 + 书名 + 作者，不算导航/NCX（那些字由
    模板自带，模板自己保证可读）。粒度按简版走 —— 只报个数，不列每字上下文
    （规格定稿：缺的字必然不是多数）。
    """
    chars: set[str] = set()
    for ch in getattr(book, "chapters", []) or []:
        chars |= set(ch.title or "")
        for p in ch.paragraphs:
            chars |= set(p.text or "")
    for p in getattr(book, "front_matter", []) or []:
        chars |= set(p.text or "")
    chars |= set(getattr(book, "title", "") or "")
    chars |= set(getattr(book, "author", "") or "")
    try:
        miss, name = missing_chars(chars)
    except Exception:  # noqa: BLE001
        # 字体层出问题不该让整页复核打不开：缺字是"看一眼"级别的信息。
        return 0, [], ""
    return len(miss), miss[:12], name


def _review_groups(session) -> list[dict]:
    """复核页的五类，按界面上从左到右的顺序排（决定38 的 N 项横排）。

    每类都带 `act`：能不能勾。能勾的只有删除与合并 —— 切章、章节树、缺字
    都是"只能看"的事实，改它们要回原文改，界面里给个假开关是骗人。
    """
    result = session.result
    report = result.report
    book = result.book
    del_rows = _rows_del(report, session.adjust)
    merge_rows = _rows_merge(session, getattr(result, "merges", None) or [], session.adjust)
    chap_rows = _rows_chap(report)
    tree_rows = _chapter_rows(book)
    # 偏好页关掉内嵌字体时，不跑缺字检测：不嵌字体就没「缺字」这回事。
    if prefs_mod.load().get("fonts"):
        font_num, _font_miss, font_name = _font_group(book)
    else:
        font_num, font_name = 0, ""

    note = ""
    if font_num:
        note = "这 %d 种字内嵌字库没有。" % font_num
    elif font_name:
        note = "这本书的字，内嵌字库都认得。"

    return [
        {
            "key": "del",
            "name": "删除",
            "unit": "行",
            "act": True,
            "hint": "默认全删，想留的勾「别删」",
            "num": len(del_rows),
            "rows": del_rows,
            "note": "",
        },
        {
            "key": "merge",
            "name": "合并",
            "unit": "处",
            "act": True,
            "hint": "默认全并，想断开的勾「别并」",
            "num": len(merge_rows),
            "rows": merge_rows,
            "note": "",
        },
        {
            "key": "chap",
            "name": "切章",
            "unit": "处",
            "act": False,
            "hint": "只能看，改不了",
            "num": len(chap_rows),
            "rows": chap_rows,
            "note": "",
        },
        {
            "key": "tree",
            "name": "章节树",
            "unit": "处",
            "act": False,
            "hint": "只能看，改不了",
            "num": len(tree_rows),
            "rows": tree_rows,
            "note": "",
        },
        *(
            [
                {
                    "key": "font",
                    "name": "缺字",
                    "unit": "种",
                    "act": False,
                    "hint": "只能看，改不了",
                    "num": font_num,
                    "rows": [],
                    "note": note,
                }
            ]
            if prefs_mod.load().get("fonts")
            else []
        ),
    ]


def _groups_of(session) -> list[dict]:
    """复核页的五类清单，挂在会话上缓存。

    `apply_adjust` 会复用同一个 Session（见那个方法的注释），所以缓存不能用
    "算过没有"来判断，要认 `id(result)` —— 重跑之后 result 是个新对象，
    id 一变缓存自动作废。一本 2,000 条删除的书重算一次要几十毫秒，
    每点开一行都重算就明显了。
    """
    stamp = id(session.result)
    cached = session.extra.get("review")
    if cached and cached[0] == stamp:
        return cached[1]
    groups = _review_groups(session)
    session.extra["review"] = (stamp, groups)
    return groups


def _review_payload(session) -> dict:
    """③ 复核页要的那一份数据。

    只送每类的前 `REVIEW_PAGE` 行；`more` 为真表示还有，滚到底再调
    `Api.review_more`。类目的 `num` 是全量条数，界面上的数字用它。

    **`keys` 是全量候选的行号**（只有能勾的两类给），一次送完，与分页无关。
    为什么必须有它：界面的「全选」原来只遍历已经加载的那 40 行 —— 用户得先
    一直往下滚、把所有行都拉出来，才可能真的全选上（他原话："我得先一直
    不断地下拉，把所有的都显示出来，然后才能全选"）。只送数字不送文本，
    几千行也就几十 KB；比"再开一个 all=true 的语义"简单得多 —— 勾选态仍然
    是一个普通的行号集合，apply_adjust 那条路一行都不用改。
    """
    groups = _groups_of(session)
    out: list[dict] = []
    for g in groups:
        rows = g["rows"]
        # del 的身份是行号 ln，merge 的身份是断开点 cut（与 rvPickKey 同口径）。
        keys: list[int] = []
        if g["act"]:
            keys = [r["cut"] if g["key"] == "merge" else r["ln"] for r in rows]
        out.append(
            {
                "key": g["key"],
                "name": g["name"],
                "unit": g["unit"],
                "act": g["act"],
                "hint": g["hint"],
                "num": g["num"],
                "note": g["note"],
                "rows": rows[:REVIEW_PAGE],
                "keys": keys,
                "more": len(rows) > REVIEW_PAGE,
            },
        )
    book = session.result.book
    return {"name": (book.title or "").strip(), "groups": out, "page": REVIEW_PAGE}


def _source_lines(session) -> list[str]:
    """原文按行切开 —— 复核页要看"这一行前后是什么"。

    行号来自清洗层的 `_Line.no`，那是**原文**的行号；而 `result.text` 是清洗
    之后的文本，删掉的行已经不在里面，按它取第 n 行会一路错位。所以这里重新
    读一遍原文，用清洗层认定的编码解码。读不出来就返回空表，界面退化成只显示
    摘要 —— 比抛异常让整页打不开好。
    """
    cached = session.extra.get("raw_lines")
    if cached is not None:
        return cached
    lines: list[str] = []
    try:
        data = Path(session.source).read_bytes()
        enc = str(getattr(session.result.book, "encoding", "") or "utf-8")
        try:
            text = data.decode(enc, errors="replace")
        except LookupError:
            text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
    except OSError:
        lines = []
    session.extra["raw_lines"] = lines
    return lines


def _detail_del(session, row: dict) -> dict:
    """删掉的这一行，前后各是什么。

    左右两栏同构：左栏夹着那行（带删除线），右栏是去掉它之后的样子 ——
    对照本身说明一切，不需要一句"删掉 1 行，前后文不动"。
    """
    lines = _source_lines(session)
    n = int(row.get("ln") or 0)

    def near(step: int) -> dict | None:
        j = n + step
        while 1 <= j <= len(lines):
            s = lines[j - 1].strip()
            if s:
                return {"t": s, "ln": j}
            j += step
        return None

    before, after = near(-1), near(1)
    gone = lines[n - 1].strip() if 1 <= n <= len(lines) else str(row.get("tx") or "")
    left: list[dict] = []
    if before:
        left.append(before)
    left.append({"t": gone, "ln": n, "cls": "gone"})
    if after:
        left.append(after)
    right = [{"t": x["t"]} for x in (before, after) if x]
    return {"lcap": "原文", "rcap": "删除后", "ro": False, "left": left, "right": right}


def _detail_merge(session, row: dict) -> dict:
    """这一处合并：左边是原来的几行（带行号），右边是并出来的那一段。"""
    want = row.get("ln")
    for g in getattr(session.result, "merges", None) or []:
        if not isinstance(g, dict):
            continue
        lines = [int(n) for n in (g.get("lines") or []) if isinstance(n, int)]
        if not lines or lines[0] != want:
            continue
        left = [
            {"t": _brief(p.get("text"), 400), "ln": int(p.get("line") or 0)}
            for p in (g.get("pieces") or [])
            if isinstance(p, dict)
        ]
        return {
            "lcap": "原文",
            "rcap": "合并后",
            "ro": False,
            "left": left,
            "right": [{"t": str(g.get("result") or "")}],
        }
    return {
        "lcap": "原文",
        "rcap": "合并后",
        "ro": False,
        "left": [],
        "right": [{"t": str(row.get("tx") or "")}],
    }


def _detail_chap(session, row: dict) -> dict:
    """切章类：左边给原文/章节树的一段，右边说"这会怎样"。"""
    book = session.result.book
    report = session.result.report
    code = str(row.get("code") or "")
    chapters = list(getattr(book, "chapters", []) or [])
    first = chapters[0] if chapters else None
    first_title = ((first.title or "").strip() if first else "") or "第一章"

    if code == "front_paragraphs":
        front = [p for p in (getattr(book, "front_matter", []) or []) if (p.text or "").strip()]
        left = [{"t": _brief(p.text, 110)} for p in front[:3]]
        if len(front) > 3:
            left.append({"t": "……另有 %d 段" % (len(front) - 3), "cls": "more"})
        left.append({"t": first_title, "cls": "hot"})
        prose = (
            "这 %d 段排在「%s」前面，不属于任何一章。打包时它们会收进「前附」卷，"
            "单独一页 —— 正文不会丢，也不会再挤在第一章开头。"
            % (len(front), first_title)
        )
        return {"lcap": "原文", "rcap": "会怎样", "ro": True, "left": left, "prose": prose}

    if code == "toc_unsure":
        toc = [it for it in ((report.get("samples") or {}).get("toc") or []) if isinstance(it, dict)][:3]
        left = [{"t": _brief(it.get("text"), 90), "ln": it.get("line")} for it in toc]
        prose = (
            "开头有一块看着像目录的东西，但没能确认它和正文的对应关系。现在按目录块"
            "处理 —— 万一它其实是正文，这几行就删错了。"
        )
        return {"lcap": "原文", "rcap": "怎么了", "ro": True, "left": left, "prose": prose}

    if code == "toc_empty_prefix":
        # 只列开头连续那一段空壳，与 clean.py 的 _toc_like_empty_prefix 同口径：
        # 正文中间另有空章时不该混进"目录残留"这里来。最多列 5 章 ——
        # 目录特别长的时候（几百条）没必要把整屏都填满。
        shells = []
        for ch in chapters:
            if ch.level == 2 or [p for p in ch.paragraphs if (p.text or "").strip()]:
                break
            shells.append(ch)
            if len(shells) >= 5:
                break
        left = [{"t": _brief((ch.title or "").strip() or "（无标题）", 90), "ln": ch.number or ""} for ch in shells]
        prose = (
            "开头这几章只有标题、没有正文 —— 它们是原文开头的目录条目，被当成章节标题"
            "切了出来；真正的正文在它们后面。一条都没删：那个位置上也可能放着真的"
            "前言，删错就找不回来了。成书后这几章会是几张空页，目录里也是空的。"
            "要彻底干净，请回原文把开头那段目录删掉，再导一次。"
        )
        return {"lcap": "原文", "rcap": "怎么了", "ro": True, "left": left, "prose": prose}

    if code == "no_chapters":
        src = [p for p in (getattr(book, "front_matter", []) or []) if (p.text or "").strip()]
        if not src and first is not None:
            src = [p for p in first.paragraphs if (p.text or "").strip()]
        left = [{"t": _brief(p.text, 110)} for p in src[:3]]
        prose = (
            "整本没切出章节。成书后是一个没有目录的大文件 —— 能读，但翻起来费劲。"
            "多半是这本书的标题写法不在已知的几种格式里。"
        )
        return {"lcap": "原文", "rcap": "怎么了", "ro": True, "left": left, "prose": prose}

    if code == "oneline":
        left = [{"t": _brief(row.get("tx"), 110)}]
        prose = (
            "整本被读成了一行 —— 原文可能压根没有换行，段落是硬折出来的。"
            "这种情况清洗帮不上忙，先回原文把换行修好再来。"
        )
        return {"lcap": "原文", "rcap": "怎么了", "ro": True, "left": left, "prose": prose}

    return {"lcap": "原文", "rcap": "怎么了", "ro": True, "left": [], "prose": str(row.get("tx") or "")}


_TREE_PROSE = {
    "chapter_empty": "这一章只有标题、底下没有正文。成书后是翻过去的一页空白。",
    "empty_title": "这一章没有标题，目录里会是一条空白。",
    "number_dup": "目录里会出现两条同样的编号，点哪条都只能到其中一条。",
    "number_decrease": "编号倒着走。阅读器按编号排序时，这一章会被排到前面去。",
}


def _detail_tree(session, row: dict) -> dict:
    """章节树类：左边列前后三章（带段数），右边说这一章哪里不对。"""
    chapters = list(getattr(session.result.book, "chapters", []) or [])
    i = int(row.get("idx") or 0)
    if not (0 <= i < len(chapters)):
        return {"lcap": "章节树", "rcap": "怎么了", "ro": True, "left": [], "prose": str(row.get("tx") or "")}

    def line(j: int) -> dict:
        ch = chapters[j]
        title = (ch.title or "").strip() or "（无标题）"
        count = len([p for p in ch.paragraphs if (p.text or "").strip()])
        return {
            "t": "%s · %d 段" % (title, count),
            "ln": ch.number if ch.number is not None else j + 1,
        }

    left: list[dict] = []
    if i > 0:
        left.append(line(i - 1))
    left.append({**line(i), "cls": "hot"})
    if i + 1 < len(chapters):
        left.append(line(i + 1))
    prose = _TREE_PROSE.get(str(row.get("code") or ""), str(row.get("tx") or ""))
    return {"lcap": "章节树", "rcap": "怎么了", "ro": True, "left": left, "prose": prose}


_DETAILS = {
    "del": _detail_del,
    "merge": _detail_merge,
    "chap": _detail_chap,
    "tree": _detail_tree,
}


def _detail(session, key: str, index: int) -> dict:
    groups = _groups_of(session)
    group = next((g for g in groups if g["key"] == key), None)
    if group is None:
        return {"error": "没有这一类"}
    rows = group["rows"]
    if not (0 <= index < len(rows)):
        return {"error": "这一条已经不在了"}
    fn = _DETAILS.get(key)
    if fn is None:
        return {"lcap": "", "rcap": "", "ro": True, "left": [], "prose": group.get("note") or ""}
    return fn(session, rows[index])


def review_page(api, job_id: str) -> dict:
    """③ 复核页：五类各给前 REVIEW_PAGE 行。

    同步返回（与 preview_cover 同理）：不起 worker。一本 2,000 条删除的书
    建一遍清单实测 30ms 量级，比一次 300ms 的轮询间隔还短，为它起线程
    反而多一层状态。清单算一次就挂在会话上缓存，翻页与点开都不重算。
    """
    session, err = api._session_of(job_id)
    if err:
        return err
    return _review_payload(session)


def review_more_page(api, job_id: str, key: str, offset: int = 0, count: int = REVIEW_PAGE) -> dict:
    """复核页滚到底了：再要一批行（决定27）。

    `offset` 是"已经拿到第几行"，不是页码 —— 前端把已有的行数传上来就行。
    """
    session, err = api._session_of(job_id)
    if err:
        return err
    groups = _groups_of(session)
    group = next((g for g in groups if g["key"] == str(key)), None)
    if group is None:
        return {"rows": [], "total": 0, "more": False}
    rows = group["rows"]
    try:
        off = max(0, int(offset))
        num = max(1, min(int(count), 500))
    except (TypeError, ValueError):
        off, num = 0, REVIEW_PAGE
    chunk = rows[off : off + num]
    return {"rows": chunk, "total": len(rows), "more": off + len(chunk) < len(rows)}


def review_detail_page(api, job_id: str, key: str, index: int) -> dict:
    """复核页点开某一行：取那一处的原文对照（决定24/25）。

    按需取，不随列表一起送 —— 一本书两千条删除，每条都带前后两段，
    光 JSON 就几十 MB，而用户真正会点开的也就三五条。
    """
    session, err = api._session_of(job_id)
    if err:
        return err
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return {"error": "行号不对"}
    return _detail(session, str(key), idx)
