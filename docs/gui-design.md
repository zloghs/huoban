# GUI 设计方案（M5）

> 状态：**定稿**。岔路全部确认：pywebview + 单文件 HTML / 先单本闭环 / 保护行重跑 / 复核只放开「删除」与「合并」 /
> 封面九款版式 × 六套配色（Calibre 复刻方案作废）/ 产物写在输入文件旁 /
> EPUB 导入 L1 保留插图（四档分流 + caption 字段 + 多看式排版预设 + 分片合并，见「EPUB 导入」一节）。本文档只描述 GUI，不改任何清洗层代码。
> 跨会话契约 **「adjust 接口」已于 2026-10-26 在 `clean.py` 落地并带测试**，GUI 可以直接按「adjust 接口」一节写。

> ## ⚠ 部分过时（2026-11-06 复核）
>
> 这份文档是**设计意图**的权威，不是**当前实现**的权威。
> **要改界面时，视图与接口一律以 `gui/ui.html` / `gui/api.py` 为准。**

## 目标与边界

**一句话**：拖进一个脏 TXT → 出 EPUB。中途可以只点一个按钮，也可以细看每一处改动。

| 决策 | 结论 | 依据 |
|---|---|---|
| 壳 | pywebview 6.2.1 + WebView2 + 单文件 HTML | WebView2 Runtime 本机实测在 `C:/Program Files (x86)/Microsoft/EdgeWebView/Application/`（2026-10-28 时是 155.0.4283.62，2026-11-06 复核已有 156.0.4314.50 / 156.0.4314.58 —— **版本号随 Edge 更新漂移，别把具体版本当常量**）；Python 同进程直调，无 HTTP、无临时文件 |
| 前端 | 一个 HTML，零构建、零 npm | 不引 Node 工具链，保持零依赖；换视图只切 class |
| 导入格式 | TXT 与 EPUB 两条入口，共用同一条产线（「EPUB 导入」一节） | EPUB 难在容错而非猜：章节边界由 OPF spine + nav/NCX 白送，编码由 XHTML 自带声明，目录块与广告行基本不存在 |
| 批量 | 先单本闭环，UI 留「加入队列」占位 | 队列的并发/失败隔离/命名冲突是三件新复杂度；`clean_file(path)` 单文件入口天然可复用 |
| 复核 | **保护行重跑**（「adjust 接口」一节） | 决策落在「行」这一层：`model.Paragraph` 只有 `{text, kind}` 不记行号，被删的行根本不在章节树里，段落级编辑接不回清洗层 |
| 复核范围 | **只放开「删除」与「合并」两类** | 这两类在报告里都带原始行号，语义就是「这一行别动」；修复类（标点归一/零宽/缩进）逐条勾等于重做规则，收益极低 |
| 封面 | Pillow 位图海报：九款版式 × 六套配色，`sha256(书名)` 自动挑，可「换一个」 | 原型已跑通并全量验证（「原型与验证现状」一节）；Calibre 那套已作废（「为什么不做 Calibre 那套」一节） |
| 产物目录 | 写在输入文件旁 `<书名>_gui/` | 书和产物待在一起，换盘时跟着书走；与 CLI 的 `<名>_clean/` 不撞名 |
| 分发 | PyInstaller onedir | 不追求单文件启动速度；`webview/__pyinstaller` 自带 hooks |

**明确不做**：多语言界面、在线更新、自由调色板（只让挑 6 套预设）、字体浏览器、EPUB 内正文编辑、AI 生图封面（Calibre 那个 &AI Generate 是另一套东西，`basic_widgets.py:1311-1313`）。这条说的是**产品不做生图功能**，不涉及素材来源 —— 「整幅背景」那九张整幅底图本身就是 AI 生成的。

---

## 为什么是 pywebview

选型的分水岭只有一条：**文件拖放能不能拿到绝对路径。**

1. **pywebview 已实装**（读 `site-packages/webview` 源码确认，非文档印象）：`platforms/edgechromium.py:229-241`
   在 WebView2 原生 `FilesDropped` 回调里取 `CoreWebView2File` → 存进 `dom/__init__.py:49` 的
   `_dnd_state`（`{"num_listeners": 0, "paths": []}`）；`util.py:288-300` 按 basename（`urllib.parse.unquote`）
   匹配后注入 `event.dataTransfer.files[i]` 的 `pywebviewFullPath` 字段，再 `Thread(target=handler).start()`。
   → 前端 drop，Python 端事件对象里直接有绝对路径。
2. **DOM 事件回调在独立线程**（`util.py:303`），不阻塞 UI 线程；`js_api` 每次调用同样 `Thread(target=_call)`
   （`util.py:335`）。
3. **Tauri v2 拿不到同样便利**：`onDragDropEvent` 只给路径字符串数组且需宿主额外配置，本机又无 Rust 工具链。
   为一个壳引 Rust + 前端构建链，不值。

代价（诚实列出）：

- **单窗口**：Windows 后端多窗口不稳 → 复核界面用覆盖层/抽屉，不开子窗。
- **标题栏加载期闪烁**：`create_window` 内部 `events.shown.wait(15)` / `loaded.wait(15)` → 启动先 load 一张骨架屏。
- 界面字体靠系统回退（WebView2 自理）；EPUB 内嵌字体是 `fonts.py` 的事，与 GUI 无关。

---

## 三个实现陷阱（只有读源码才会发现）

| 陷阱 | 源码证据 | 对策 |
|---|---|---|
| drop 必须**由 Python 端注册**且要 prevent_default | `dom/element.py:412` 只有 `Element.on(那个事件名)` 才让 `_dnd_state` 的 `num_listeners` 加一（`off` 见 `:440`）；`element.py:373` 传裸 callback 时不注入 `e.preventDefault()`，浏览器默认行为会把窗口直接导航到该文件 | 注册 `DOMEventHandler(cb, prevent_default=True)`（`dom/__init__.py:13`，签名 `callback, prevent_default, stop_propagation, stop_immediate_propagation, debounce`）；HTML 里 `dragover` 也要 preventDefault，否则没有放置光标 |
| 二次 `load_html` 会**弄丢拖放监听** | `dom/dom.py:19` 的 `__on_loaded` 每次 loaded 事件把 `self._elements` 清空，注册过监听的元素表就空了 | 启动只 load 一次；后续换视图全部用 `run_js` 切 class，绝不 reload |
| 多文件同名 basename 会**配错路径** | `util.py:291-300` 按 unquote 后的文件名匹配并 remove，同名两个文件必有一个配错 | 本期只接**一个**文件（正好与「先单本」一致）；将来批量要么一次一本，要么走文件选择器多选 |

---

## 视图（一个 HTML，多状态切换）

> **2026-11-06 订正**：本节标题原写「五个视图（五种状态）」。**实际 `gui/ui.html` 有 8 个视图**
> （`body[data-view]` 八选一，见 `gui/ui.html:116-123`）：`drop` 导入 / `busy` 忙碌 /
> `result` 结果 / `review` 复核 / `meta` 元数据 / `done` 完成 / `about` 关于 / `error` 错误。
> 差额是后来加的 **忙碌**（第 2 屏处理中与第 6 屏打包中共用同一屏）、**关于**（第八屏，没有下一步）、
> **错误**（异常页，不计入流程屏）。所以对外有「**七屏**」（流程）+「**关于页**」两种说法，
> 说的是一回事。下面这张 ASCII 已在 2026-11-06 按**当前实现**重画（旧版画的是初版五屏，
> 按钮文案还是「打包 EPUB」「检查清洗结果」，都已过时）；**以 `gui/ui.html` 为准**。

```
┌─ ① 导入　drop ────────────────────────────────────────────────────┐
│ 整窗即拖放区：四角标记 +「把书拖到这里」                           │
│ 右下角一枚「关于」，钉在窗口角上，不进拖放区                       │
│ 这一屏没有按钮：拖进来就开跑                                       │
└────────────────────────────────────────────────────────────────────┘
                          │  拖进来 / 选中，自动开跑
                          │  ▼
┌─ 处理中　busy（不占页码） ────────────────────────────────────────┐
│ 字模动画舞台 + 轮换文案（书名 / 正在做什么）                       │
│ [ 取消 ] = 这次没发生；后端把这次产物收进回收站                    │
│ 两处共用：导入之后清洗、⑤ 之前装帧                                 │
│ 它只负责「还在动」，不回答「走到第几步」                           │
└────────────────────────────────────────────────────────────────────┘
                          │  清洗完
                          │  ▼
┌─ ② 结果　result ──────────────────────────────────────────────────┐
│ 书名（这一页最大的字；不显示路径）                                 │
│ 三个数，就三个：449 章 · 2,140 删行 · 8,3xx 合并                   │
│ 　导入的书换成：449 章 · 12 图 · 3 卷                              │
│ 请君端详：告警最多三行，永不折叠                                   │
│ [ 取消 ]　　[ 复核 ]（导入的书置灰）　　[ 装帧 ]                   │
└────────────────────────────────────────────────────────────────────┘
                          │  复核 → ③（可选）；装帧 → ④
                          │  ▼
┌─ ③ 复核（校定）　review ──────────────────────────────────────────┐
│ 左上角 ← 返回箭头（贴窗口边，不占版面）                            │
│ 左：竖目录五类 —— 删除 / 合并 / 切章 / 章节树 / 缺字               │
│ 右：条 + 行列表；点一行才取上下文，滚到底自动续                    │
│ 只前两类能勾（别删 / 别并）；五类都过了眼按钮才转绿                │
│ 　　　　　　　　　　　　　　　　　　　[ 校定 ]                     │
│ 校定是转场不是命令：字翻成「装帧」，翻完自己往下走                 │
└────────────────────────────────────────────────────────────────────┘
                          │  校定 → ④（改过就先重跑）
                          │  ▼
┌─ ④ 元数据与封面　meta ────────────────────────────────────────────┐
│ 　←　　　　　　　　　04　确认书名与封面                            │
│ 左：封面 —— 自动生成（第二下改叫「换一个」）/ 打开图片             │
│ 　　/ 不要封面 / 用原书封面（只有导入的书才有这颗）                │
│ 右：书名 / 作者 / 语言；「更多选项」收着内嵌字体、AZW3、           │
│ 　　输出目录 —— 默认折叠，标题右边带一句摘要                       │
│ 　　　　　　　　　　　　　　　　　　　[ 付梓 ]                     │
└────────────────────────────────────────────────────────────────────┘
                          │  付梓 → ⑤
                          │  ▼
┌─ ⑤ 完成　done ────────────────────────────────────────────────────┐
│ 05　完成                                                           │
│ 左：真打进包里的那张封面（不是又一版预览）                         │
│ 右：书名 / 作者 / 篇幅 / 另存 AZW3（要了才出现）                   │
│ 打包期才知道的毛病按「丢了 / 会跳错 / 只是难看」分三级             │
│ [ 再来一本 ]　　　　　　　　　　　[ 打开这本书 ]                   │
│ [ 打开所在目录 ]（虚线小字，不跟主按钮平级）                       │
└────────────────────────────────────────────────────────────────────┘

旁挂两屏 —— 不在流程上，从任何一步都能进：

┌─ 关于　about ─────────────────────────────────────────────────────┐
│ 中央：一枚 clamp(72–112px) 的印 + 一行 12px 版本号                 │
│ 页脚：左「小红书主页 | GitHub 项目页」，右「请喝杯茶」             │
│ 悬停「请喝杯茶」→ 按钮正上方浮出爱发电二维码                       │
│   （浅色：朱印直接印在纸面上；深色：一块暖灰纸签）                 │
│ 点按钮或两条链接 → 系统浏览器；Esc 或点空白处回 ①                  │
│ 这一屏连窗口边角都不画；点印面不关页（留给彩蛋连点计数）           │
└────────────────────────────────────────────────────────────────────┘

┌─ 错误　error ─────────────────────────────────────────────────────┐
│ 号码取自断掉的那一步（01–05）；断在第 1 步写 00                    │
│ 标题 + 一句话原因 + [ 技术细节 ▾ ]（默认收起）                     │
│ [ 换一个文件 ]（清会话）/ [ 回上一步 ]（会话留着，能改）           │
│ 不计入流程屏：它是任何一步的岔路，不是第 6 步                      │
└────────────────────────────────────────────────────────────────────┘
```

> **2026-11-14 订正**：上面末两屏写的「旁挂两屏 —— 不在流程上，从任何一步都能进」与实现不符：
> 现役 `gui/ui.html` 的关于屏**只有 ① 首页一个入口**（`closeAbout()` 的注释写明「入口只有 ① 首页一处」），
> Esc 或点空白处都回 ①（`closeAbout()` 里定死 `setView("drop")`）。0.3.0 关于页重做已按该条目落地；
> 后续改动按 `todo/` 对应版本文件的条目办。
>
> **2026-11-14 关于页 v2 已落地**（以 `designs/about-final-v2.html` 为准，见
> `huoban-notes/todo/archive-0.3.0.md` 的「【设计】“关于”页重设计」）：
> 页脚两条外链与「请喝杯茶」按钮、悬停二维码、彩蛋骨架都进了 `gui/ui.html`。实现上有四处要记住：
>
> 1. **三条地址不在 ui.html 里**：由 js_api 的 `about_links()` 提供（白名单单源在 `gui/api.py`），
>    前端只把拿到的地址转手交给 `open_url()`；拿不到时页脚保持隐藏，不给死链。
>    `tests/test_gui.py` 的 `case_ui_has_no_external_links` 仍钉着「ui.html 里不许出现 http(s) 地址」。
> 2. **`--ink-3` 压深只在关于屏生效**：`#view-about { --ink-3: … }`，不动全局变量；
>    全局那一档管着别的屏的次要文字。
> 3. **深色 `--seal` 已改 `#D65E4D`**（连同 `--seal-*` 的 rgba），
>    与 `about_seal_dark.png` 对齐；这是全站深色强调色，不只关于屏。
> 4. **点印面不再关页**：印面接了 1.5 秒内连点 7 次的彩蛋计数（本版只留骨架、无可见效果），
>    所以它的点击被吃掉；关页仍是 Esc 与点其他空白处。点页面上的链接、按钮、二维码也都不关页
>    （链接与按钮走系统浏览器，二维码本身不响应点击）。

要点：

- **① 拖拽迎宾态（2026-11-17 落地，定稿 `designs/拖拽五色-方向稿.html`）**：拖文件进首屏，
  一团墨跟着光标洇开、题字换成「请松手」；颜色从五支（朱 / 青 / 黛 / 赭 / 墨，四支取自
  封面色板 `gui/cover.py`）里抽一支，**一次拖拽内不换色**，下次拖重新抽。
  悬停期**不判书 / 非书**：实测 `dragenter` / `dragover` 里 `getAsFile()` 与
  `webkitGetAsEntry()` 一律 null，`.lnk` 连 MIME 都没有 —— 判了就是猜。旧的三档
  （「书稿已得」/「非书也」/ 不表态）随之退场，判词交给松手后的 Python 按后缀给。
  新态算「已表态」：保持到 `__onDropPath` 到达或 750ms 兜底，不闪回「把书拖到这里」；
  拖的不是文件（`types` 里没有 `"Files"`，如网页里选中的文字）仍不表态。
  为什么这么定见 `docs/notes/drag-welcome-five-colors.md`。

- **④ 三个输入框的右键菜单（2026-11-17 落地）**：书名 / 作者 / 输出目录右键出「粘贴 / 全选」两项，
  语言框不做。菜单是自绘的一块纸（纸底、墨字、悬停压一层印色），跟着深浅主题走 ——
  不是系统弹层。触发用 `mousedown`（右键），`contextmenu` 只做兜底；
  `_debug()` 一个字不动，全局右键仍然关着。后端没有 `paste_text` 时「粘贴」置灰不隐藏。
  为什么这么定（含各引擎对 `contextmenu` 派发的分歧）见 `docs/notes/context-menu-on-inputs.md`。

- **出错页的本事在「怎么办」上（2026-11-17 落地）**：正文说人话 —— 实现术语（pywebview、
  job_poll、轮询、hooks）与英文堆栈一律进「技术细节」，正文只留能照做的动作；
  技术细节的灰框与正文同一条左边缘，矮窗下只留外层一层滚动；
  三颗出口按后果分档（「仍然继续」是描边按钮，「打开所在目录」留在虚线小字那一档，两者拉开 7px）。
  段间距收成一档：正文按空行拆段、段距 12px，标题下 6px，正文到「技术细节」16px（矮窗 12px）——
  原来段间靠空行撑开是 25–26px，四段就吃掉 77px。
  逐条判词与实测数字见 `designs/错误页逐屏清单.md`。


- **②的警告不可折叠**：软件要先给账单再动手，一键式不能等于把账单藏起来。
- ③ 的行展示沿用 `cleanreport.py` 口径（`SAMPLE_LIMIT=8`、截断 `_TEXT_LIMIT=60`），并复用 `redact.shape()`
  的形状描述（`〔长N 中N 西N 空N 符N #指纹〕`）作为**不复制正文**的行标识；要看原文就点行号回本地文件。
  这与 `redact.py` 的立场一致：AI 只看元数据，原文核对留在本地人眼。
- ③ 重跑后回到 ②（数字会变），**调整不丢**：adjust 累积在当前会话里，可逐条撤销。
- **② 页有两套账单，按 `payload.kind` 分支**（两条入口共用产线，但不是同一件事）：
  TXT 是「字数 · 章数 · 删行 · 合并」，明细给编码置信度/删除/改写/碎行/硬折行；
  EPUB 是「字数 · 章数 · 图 · 卷」，明细给版本/目录条目/段落/图片分流/分片/续接/章前/附带。
  **导入的书不给"编码置信度"**（XHTML 自带声明，不存在猜错），
  **也不给"删了多少行"**（它没经过清洗，硬塞一堆 0 会让用户以为清洗跑了却一无所获）。
  相应地 ② 页两个按钮换措辞：「打开导入报告」（导入没有 clean-report.md，报告是 report.json）、
  「检查清洗结果」**置灰**（没有可复核的删除/合并）—— 禁掉而不是隐藏，按钮位置跳来跳去比灰着更让人困惑。
- **关于屏印面资产（2026-11-09 补入 `gui/assets/`）**：那枚手 P 的透明底 PNG 此前只以 base64
  内嵌在 `gui/ui.html` 的 `.ab-mark` 蒙版里，独立文件只在 `backups/trash-20261106/_about_logo.png`
  留过一份。现补三份独立资产，都是 264×264 RGBA：
  `about_seal_light.png`（浅色，印色取浅色 `--seal` `#A83A2E`）、
  `about_seal_dark.png`（深色，印色 `#D65E4D`；2026-11-12 开发者定，见 `docs/notes/about-seal-dark-color.md`）、
  `about_seal_mask.png`（母版，手 P 透明底图本体，与 `gui/ui.html` 内嵌 base64 逐字节一致）。
  浅/深两版都由母版着色导出，形状与做旧边缘完全一致，不重画。浅色 `#A83A2E` 与现役浅色 `--seal` 相同；
  深色按开发者 2026-11-12 决策改为 `#D65E4D`（v2 候选稿的新版朱砂），旧值 `#E07A6C` 作废。
  **2026-11-14 起 `gui/ui.html` 的深色 `--seal` 已同步改为 `#D65E4D`**（含 `--seal-*` 的 rgba），
  资产与运行时对齐；运行时仍是「内嵌 base64 蒙版 + `var(--seal)` 染色」，
  不是引用这三份 PNG。这三份是独立资产留存与设计稿取图用；后续若改成文件引用，深浅切换要同步换文件。

- **④ 页控件的「已定、不由这一页改」态（2026-11-26 定，只为 AZW3 那个勾）**：
  背景 —— 开发者拍定 ④ 页保持原来那一个 AZW3 勾选框（语义＝「这次额外多出 AZW3」），
  「只出 AZW3」只能在偏好页设。于是有这么一个状态：**偏好已设「只出 AZW3」时，④ 页这个勾必须
  显示为已勾且不可取消**（取消就等于什么都不出）。定法四条：

  1. **勾照旧**：实心、墨色、大小都不变 —— 和「正常已勾」**逐像素一致**。
     理由（实测）：原生 `disabled` 会把勾渲染成灰底白勾（最深像素 `#1B1D1E` → `#CBC9C5`），
     一眼看过去像**没勾上**，正好把要表达的意思说反了；而这一项**是要执行的**，不是「不可用」。
  2. **不置灰、字色不动**：那一行的说明文字仍是 `--ink-2`，不加删除线、不降不透明度。
     同一个理由 —— 灰＝「没有这项功能」，这里是「已经生效、但归偏好页管」。
  3. **不可改只体现在「不响应」**：点击不改状态、不发请求、不给任何提示（不弹、不闪、不出文案）。
     鼠标停上去是**普通箭头**（不是手型）—— 这是唯一允许的暗示，且只在悬停时看得见。
  4. **不加字、不加悬停提示、不加新控件**：不写「已在偏好中设为只出 AZW3」，也不给 `title`。
     「工具不是说明书」；约束出自另一屏，硬在本屏讲一遍就是把一条规则写两处。

  **与偏好页「至少点亮一块」是同一条道理，说成一句话**：
  > **状态照实显示（亮着就亮着、勾着就勾着，不因为此刻不能改而画淡）；能不能改只体现在响不响应上。**
  两处的差别只在暗示的轻重，因为「约束看不看得见」不同：
  偏好页那两块印并排在同一屏，哪块该留着自己就说得清，所以**亮着的那块照样亮、点了不动，连鼠标都不变**；
  ④ 页这个勾的来由在另一屏，看不出来，所以**多给一层最轻的暗示**（箭头鼠标）。除此之外两处一模一样。

  **实现口径**（落地时按这个走，别用 `disabled`）：勾保持 `checked` 且**不设** `disabled`
  （否则会被画淡），改为不吃点击（如 `pointer-events:none`，或在 `change` 里把值回写并
  `preventDefault`），那一行的 `cursor` 设 `default`。
  （旧口径：与「这台机器没装 Calibre」（`app_info().azw3 === false`）同时出现时以能力缺失为准、
  按 `disabled` 置灰。**2026-11-28 起 AZW3 是内置能力，`azw3` 恒为 true，这条分支不再触发**；
  置灰那段留着只为兼容老界面，别按它新写。）

---

## 后端：`gui/api.py`（js_api）

`util.py:335` 每次 JS 调用都起新线程 → **Python 侧绝不能全局串行，也不能在 API 方法里跑清洗**。
统一规则：API 方法只做「登记 → 起 worker → 立即返回 job_id」，前端只轮询一个方法。

> **2026-11-06 订正**：下表原列 8 个方法，且把 `preview_cover` 写成 `preview_cover(spec)`（错的）。
> 当日实际 16 个；**2026-11-14 复核为 18 个**（新增 `import_excerpt` 与 `force_import`，界面均已调用）；
> **2026-11-17 复核为 20 个**（再增 `about_links` 与 `open_url`，随关于页 v2 落地）。
> 行号已随实装整体漂移，按文档约定（不写会失效的值）不再写行号，方法一律按签名在 `gui/api.py` 里查。
> 加方法时请顺手加一行到这张表，别让它再漂。

| 方法（签名照抄 `gui/api.py`） | 返回 | 内部 |
|---|---|---|
| `import_excerpt(path: str)` | `{drop: [...], merge: [...]}` | 同步只读解码 TXT 开头一小段（前 256 KB），挑这本书自己的真广告行与真断行对，给忙碌屏飘字用；不跑清洗、不写盘、EPUB 返回空清单 |
| `import_file(path: str)` | `{job_id}` | worker 两条入口：`.txt` → encoding 解码 → `clean_text(text, source=..., encoding=..., confidence=..., size_bytes=..., adjust=None)`；`.epub` → `read_epub_with_report(path, image_dir=<产物>/images)`（**不跑 clean.py**，章节边界由 OPF spine + nav/NCX 白送）→ 落产物 + 存 session |
| `build_epub(job_id: str, meta: dict \| None = None)` | `{job_id2}` | worker：`write_epub(book, path, title=, author=, cover_path=, language=, modified=<输入 mtime>, fonts=)`；`meta.azw3` 为真时再调 `huoban.azw3.convert`（失败只记进 payload，不丢 EPUB） |
| `cancel(job_id: str)` | `{ok}` | 只立取消旗子立刻返回（线程掐不断），界面不等转圈 |
| `discard(job_id: str)` | `{ok}` | 结果页的「取消」：丢掉会话，只把本程序产出的 `_gui` 目录收进回收站，绝不碰输入文件 |
| `job_poll(job_id: str)` | `{done, error, payload}` | 只读、无副作用；payload 就是 report dict |
| `review(job_id: str)` | 五类各前 `REVIEW_PAGE` 行 | 同步返回，不起 worker；清单算一次挂会话上缓存 |
| `review_more(job_id, key: str, offset: int = 0, count: int = REVIEW_PAGE)` | `{rows, total, more}` | 复核页滚到底再要一批（决定 27）；`offset` 是「已有几行」不是页码 |
| `review_detail(job_id, key: str, index: int)` | 那一处的前后文 | 按需取，不随列表送（两千条带前后文会是几十 MB JSON） |
| `apply_adjust(job_id: str, adjust: dict \| None = None)` | `{job_id2}` | worker：带 adjust 重跑，产物覆盖写；收的是**完整**新 adjust，不是增量（撤销一条 = 去掉再调一次） |
| `force_import(job_id: str)` | `{job_id}` | 糊行书错误页的「仍然继续」：把 `force_one_line` 旗子挂回同一会话再跑一次导入；同一会话后续重跑不再被拦第二次 |
| `pick_cover(job_id: str)` | `{data_url, name}` / `{cancelled}` | 选自己的图当封面；导入口即归一化（EXIF 方向 + 保比例缩到 1650×2200 内 + 重编码），打包层仍不引 Pillow |
| `preview_cover(job_id: str, opts: dict \| None = None)` | `{data_url}` | 同步可算：一张约 100KB PNG，实测约 119ms。**★ opts 必须是位置参数第二项，不能 keyword-only** —— pywebview 的 `js_bridge_call` 把 JS 传的对象塞进 `func_params` 第二位 |
| `pick_file()` / `pick_dir(current: str = "")` | `{paths}` | `window.create_file_dialog(dialog_type=webview.FileDialog.OPEN, ...)` / `FileDialog.FOLDER`；`FileDialog` 是 IntEnum，`OPEN=10 / FOLDER=20 / SAVE=30`（`webview/__init__.py:112`，旧的 `OPEN_FILE`/`SAVE_DIALOG` 已废弃） |
| `reveal_in_explorer(path: str)` | `{ok}` | 给文件就打开它所在目录，给目录就直接开 |
| `open_file(path: str)` | `{ok}` | 用系统默认程序打开文件（② 页「查看清洗报告」用） |
| `about_links()` | `{links: {xiaohongshu, github, ifdian}}` | 关于页页脚三条外链地址的单源，与 `open_url` 的白名单同一份；ui.html 零外链，渲染时来取；无失败路径 |
| `open_url(url: str)` | `{ok}` / `{error}` | 关于页外链通道：去掉首尾空白后只放行三条地址、逐字比对，其余一律拒绝并返回人话；经系统浏览器打开 |
| `app_info()` | `{version, max_input_mb, azw3, azw3_tick}` | 启动时调一次。`azw3` 是「能不能导 AZW3」——**2026-11-28 起是内置能力，恒为 true**；`azw3_tick` 是那个勾的初值与可否取消（按偏好里的格式档）。界面据此决定 ④ 页那个复选框的状态 |

前端只消费已有 JSON：`clean.py` 的 report 键、`model.to_dict()` 的顶层键（version / title / author /
encoding / source / front_matter / chapters / tail_matter）**都不新增**。例外只有「adjust 接口」实装时新增的
三处：report 顶层 `dropped_lines`（全量删除清单）与 `adjust`（人工调整的账）、以及样例项上的
`protected` 标记。

---

## 数据契约与产物目录

清洗与打包之间永远隔着 `model.py` 的章节树，GUI 不引入新中间格式：

```
<书目录>/示例书名/
  示例书名.txt        ← 只读，永不修改
  示例书名_gui/       ← GUI 产物目录（CLI 用 <名>_clean/，不撞）
    book.json         model.to_dict()，版本号见 model.SCHEMA_VERSION
    clean-report.md   cleanreport.render_clean_markdown(report)
    report.json       clean.py 的 report dict（键已冻结）
    adjust.json       复核勾选，见「adjust 接口」一节；同时是「这版产物带 12 处人工调整」的凭证
    cover.png         仅「自动生成」时存在
    示例书名.epub
    示例书名.azw3     勾了「导出 AZW3」时存在（内置能力，不再看本机装没装 Calibre）
```

**EPUB 导入的产物目录略不同**（没洗过，所以没有清洗报告，但多一份插图目录）：

```
<书目录>/示例插图书/
  示例插图书v1.2.epub ← 只读，永不修改
  示例插图书_gui/     ← 目录名跟着「书名」走，不跟文件名（书名解析完才知道）
    book.json
    report.json       导入报告（epubread 的 report dict），**没有 clean-report.md**
    images/           带回的插图，打包时按 image_dir 塞回包里
    死灵之书.epub
```

目录名从 `<文件名>_gui` 改成 `<书名>_gui` 是靠**一次整目录 rename**（图片在解析过程中就落盘了，
那时书名还不知道）。rename 失败或目标已存在时退回 `<文件名>_gui` ——
宁可目录叫文件名，也不把两份产物混进一个目录。

三条硬约束（全部从 CLI 继承）：

1. **永不写输入文件**：沿用 `cli._write_epub_output` 的做法，用 `os.path.samefile`（不是 `resolve()`，
   硬链接也要算）在写盘层拒绝「输出 == 输入」。
2. **可复现**：`write_epub(modified=<输入 mtime>)`，与 CLI 默认一致。GUI **不加**「用当前时间」开关，
   否则同一本书 GUI 与 CLI 会产出不同的包。
3. **目录可整体换盘**：设置里留一个「产物根目录」覆盖项（默认跟随输入文件）。

---

## adjust 接口 —— 已实现（2026-10-26）

> 变更记录：本节原本写的是「现状：没有任何保护入口」+「提议的形状」。2026-10-26 已按下面的契约
> 实装到 `huoban/clean.py`，并补了 CLI 与测试。**实际形状与最初提议有两处不同**，都记在下面
> 「与提议的差异」里，GUI 按本节写就行，不用再看历史版本。

### 入口

```python
clean_text(text, *, ..., adjust: dict | None = None) -> CleanResult
clean_bytes(raw, *, source="", adjust=None) -> CleanResult
clean_file(path, *, adjust=None) -> CleanResult
```

CLI：`clean` 与 `epub` 两个子命令都有 `--adjust`，值是 **JSON 文本**（以 `{` 或 `[` 开头）
或**装着 JSON 的文件路径**（其余一律当路径）。复核界面把勾选状态写成临时文件丢过来，
人手工试一条时直接贴 JSON。`[1,2]` 这种"想贴 JSON 但贴错了形状"也按 JSON 处理，
报「应该是 JSON 对象，实际是 list」，不会误导成"读不到文件"。

```bash
python -m huoban clean 书.txt --adjust '{"protect_lines": [1024, 1051]}'
python -m huoban clean 书.txt --adjust adj.json
python -m huoban epub  书.txt --adjust adj.json -o out/
```

`epub --book-json` 时 `--adjust` 无效（那一步跳过清洗），会打一行提示说明，不静默吞掉。

**失败一律同一个出口**：读不到文件、不是合法 JSON、不是 JSON 对象、以及清洗层的形状错，
全部兜成一行 `人工调整有问题：…` + **返回码 2**，不给 traceback。文件读失败不再走另一套
文案与返回码 1 —— 复核界面只需要认一种失败形态。

### 输入形状

```python
adjust = {
    "protect_lines":  [1024, 1051],   # 原始 1 基行号：不许当整行广告/目录删除
    "protect_ranges": [[200, 240]],   # **闭区间**，同义（框选一片时用）
    "merge_breaks":   [1052],         # 强制在该行之前断开碎行合并
}
```

- 行号一律是**清洗前原文的 1 基行号**，与 `book.json` 里 `Chapter.start_line`、
  报告里 `samples[].line`、`dropped_lines[].line` 同一口径。
- `merge_breaks` 只在"这一行本来会被并进上一段"时才起作用；本来就不会合并的行
  指定了也白指定（`merge_breaks_hit` 只数真的拦住的那几次）。
- 保护的语义是**"这一行的文字别删"**，不是"把它升成标题"。三类受保护行落地方式不同：
  - **整行广告**：以**独立一段**留在书里（`entry` 非空让并碎行跳过它）。整行广告没有
    可切的正文前缀，硬焊进上一段只会把段落弄脏。
  - **目录标记行**（`目录` / `目次` / `目录：`）：降级成**普通正文行**。这类行同时落在
    前言类标题家族里（`_FRONT_BACK_WORDS` 含「目录」），不清掉标题标记就会凭空多出一个
    空章节「目录」挂进书里 —— 而删它的那条规则本来就在说"这不是标题、是标记"。
  - **目录块里的条目行**（受保护后不再删）：同样降级成普通正文行，且**各自独立成段**
    （`_Line.frozen`）。两条理由：目录条目带页码尾巴，当标题用会凭空多出假章节；相邻条目
    又短又没句末标点，正是并碎行最爱焊的形态，焊起来用户就分不清哪一行是哪一条了。
  - **带行内广告的正文行**：整行原样保留，**尾巴不切**（`inline_ad_cut_lines` 不计这一行）。
    行内切除本来就不删行，所以它不出现在 `dropped_lines` 里 —— 如果 `protect_lines` 也不管它，
    用户就没有任何入口能救回这一行（复核界面是拿 `dropped_lines` 勾选的）。

### 两类错误，两种处理（这条是实装时才定下来的）

| 错在哪 | 处理 | 为什么 |
|---|---|---|
| **结构**：不是 dict / 有不认识的键 / `protect_lines` 等三个字段不是列表（**`null`、`0`、`""`、`false`、`{}` 也算**） / `protect_ranges` 的某一项不是 `[起, 止]` 两元组 | 抛 `ValueError` | 键名和形状是调用方与清洗层的契约，写错了说明两边对不上。猜着执行会变成"用户以为保护了 A、程序保护了 B"，报告上看不出来。**假值尤其要挡**：`{"protect_lines": null}` 和 `{"protect_lines": [3]}` 差一个字符，静默当空列表等于"用户以为保护了、程序什么都没做" |
| **行号数据**：越界 / 不是整数 / bool / 区间起点大于终点 / 区间元素不是整数 | 忽略该项，记进 `report["adjust"]["ignored"]`，并升一条 warning | 换一本书、或原文改过，行号必然对不上，这是可预期的日常情况，抛异常等于让界面卡死。但**绝不静默** |

**给了行号却没命中**的，逐行点名，不只报总数：

```python
report["adjust"]["unmatched"] = {
    "protect_lines": [5],     # 给了"保护第 5 行"，但第 5 行没有任何可保护的东西
    "merge_breaks": [],       # 给了"断开第 7 行"，但那行本来就不合并
}
```

这一项配一条 warning 升出去。**「没命中」不等于「行号算错了」**——两种情形在这一层分不开：
1. 行号对不上这份原文（换书、原文改过）——行号只对本次输入有效；
2. 行号对得上，但那一行本来就不会被删/被并（正文里的普通句子）。

所以文案只陈述事实（"没有对应的可改动位置"），不猜原因。早先只在"一条都没命中"时
报警、且文案写死"可能不是按当前原文算的"，对第 2 种是**误诊**，而且部分命中时
（要 3 行、只保住 1 行）连提示都没有，用户会以为 3 行都保住了。

CLI 侧把 `ValueError` 兜成一行 `人工调整有问题：…` 并返回码 2，不给 traceback。

### 报告形状（实际）

`report` 新增两个顶层键：

```python
report["dropped_lines"] = [
    # 全量清单，**不受 samples 的 8 条上限约束**，按 (line, kind) 排序
    {"line": 1024, "kind": "ad", "protected": False, "text": "（前 60 字）"},
    {"line": 1051, "kind": "toc", "protected": True,  "text": "（前 60 字）"},
]

report["adjust"] = {
    "applied": {                      # 实际生效的，界面据此把勾选态画回去
        "protect_lines": [1024, 1051],
        "merge_breaks": [1052],
        "protect_count": 2,
    },
    "requested": {"protect": 2, "merge_breaks": 1},   # 用户要了几个（含没生效的）
    "protected": {"ad": 1, "toc": 1, "inline": 0, "lines": 2},  # 保护住没删的行，按类别
    "merge_breaks_hit": 1,                            # 真的拦住了一次合并
    "unmatched": {                                    # 给了行号、那儿却没事可做（逐行点名）
        "protect_lines": [],
        "merge_breaks": [],
    },
    "ignored": [{"field": "protect_lines", "line": 9999,
                 "reason": "越界（本次输入共 5000 行）"}],
}
```

`protected.lines` = `ad + toc`（**物理行数**，`inline` 不算进去）：行内切除本来就不删行，
把它混进"保护未删的行"会让恒等式对不上（`dropped.ad` 是 0，保护却记了 1）。
`protected.inline` 单独一个数，只表示"这几行的广告尾巴按你说的没切"。

`samples.ad[]` / `samples.toc[]` / `samples.inline_ad[]` 的每一项都多了 `protected: true|false`，
界面可以直接拿 8 条样例画勾选态；但**要列全量必须读 `dropped_lines`** —— samples 只有 8 条，
第 9 条以后的广告拿 samples 永远勾不到。

**`dropped_lines` 里有正文，必须脱敏**：`--redact` 下每条 `text` 会被换成形状指纹
（`〔长23 中4 西14 空1 符4 #72fdf336〕`），`line` / `kind` / `protected` 原样保留。
这是实装时才补的一处 —— 原先 `redact_report()` 只处理 `samples`，`dropped_lines` 是后加的字段，
漏掉等于 `--redact` 直接失效。

`clean-report.md` 新增 `## 人工调整` 小节，**只在真用了 adjust 时出现**
（保护了行、断开了合并，或**给了行号却没命中**——第三种最需要写进报告，
用户以为保住了一行、实际什么都没发生，只有这里点名他才看得见）；没传 adjust 时
报告与以前一字不差。样例区也**按"删掉的"和
"人工保护留下的"分表**：混在一张「（已删除）」表里，caption 的"共 N 条"会和表格行数
自相矛盾，用户会以为自己保护的那行其实被删了。

### 四条硬要求的验收方式

1. **adjust=None 与今天逐字节相同** —— 比的是三个落盘产物：`book.json`、`book.txt`、
   `clean-report.md`。报告 dict 会多出 `dropped_lines` / `adjust` 两个键（给复核界面用），
   但它们不进 markdown，所以交付物不变。用例：`case_adjust_none_is_same_as_absent`。
2. **账对平** —— 命中保护的行不进 `dropped.ad` / `dropped.toc`，而记进
   `adjust.protected`，恒等式 `不保护时的删除行数 = 实删 + 保护未删` 成立。
   用例：`case_adjust_protect_ad_line_keeps_it` 直接断言这条等式。
3. **samples 加 `protected`** —— 已加；另配 `dropped_lines` 全量清单（见「报告形状」一节）。
   用例：`case_adjust_dropped_lines_is_full_list`（12 条广告 → dropped_lines 12 条、
   samples 仍 8 条）。
4. **同一 adjust 跑两遍一致** —— 用例：`case_adjust_same_twice_identical`。

另外这几条是实装后被 review 打回、补上的（都带用例，别再改回去）：

| 保证什么 | 用例 |
|---|---|
| 受保护的目录条目真的留下、且不变章节 | `case_adjust_protect_toc_entry_keeps_text` |
| 相邻受保护目录条目不并成一坨 | `case_adjust_protect_adjacent_toc_entries_not_merged` |
| 广告行落在目录区里只记一次账 | `case_adjust_protect_ad_line_in_toc_no_double_count` |
| 文末重印目录里保护广告行不改变该删的行数 | `case_adjust_protect_ad_line_in_reprint_toc` |
| 行内广告受保护后尾巴不切 | `case_adjust_protect_inline_ad_not_cut` |
| 假值不是列表时抛错而不是当空列表 | `case_adjust_falsy_value_raises` |
| 区间元素不是两元组时抛错 | `case_adjust_range_element_not_pair_raises` |
| 一条都没命中要报警 | `case_adjust_nothing_hit_warns` |
| 报告里删掉的与保护的分表 | `case_adjust_samples_split_from_deleted`、`case_adjust_toc_samples_split_from_deleted` |
| `--redact` 下 dropped_lines 也脱敏 | `case_redact_wipes_dropped_lines_text` |

第三遍 review（861b52a6）判定「无功能缺陷、可以交付」，但抓到 3 条**测试覆盖缺口**
（代码对、改坏了也不会红），同样都补了用例：

| 保证什么 | 用例 |
|---|---|
| 标点残渣型整行广告（`。天才一秒记住本站`）走的是第二个删除分支，保护同样生效 | `case_adjust_protect_punct_residue_ad_line` |
| 只有一边受保护时也不许焊段（`_merge_fragments` 的 `not it.frozen` / `not prev.frozen` 两半各自守） | `case_adjust_protected_toc_marker_not_merged_into_previous` |
| 结构错的**返回码是 2**、不给 traceback（clean 与 epub 两条命令、两个 except 落点各钉住） | `case_bad_adjust_exits_2_on_both_subcommands`、`case_epub_clean_time_adjust_error_exits_2`（在 `tests/test_cli.py`） |
| 区间单端越界只往文件内钳制、两端都出界整段作废 | `case_adjust_clamped_range_keeps_the_inner_part` |
| `merge_breaks:[1]` 计入 requested 但不计入 applied/unmatched | `case_adjust_merge_break_line_one_counts_as_requested` |
| 目录条目里带广告词的行，`adjust=None` 时行为与改动前逐字节相同（守 `_Line.ad_kept` 那条回归） | `case_toc_entry_with_ad_words_keeps_adjust_none_unchanged` |
| 受保护目录行也进 `dropped_lines`（界面要能看见它"本来会被删"） | `case_adjust_protected_toc_entry_is_in_dropped_lines` |
| 文末重印目录里的受保护条目真的留下 | `case_adjust_protect_reprint_toc_entry_keeps_text` |
| `--redact` 下 `ignored` 里回显的用户垃圾串与点名它的 warning 一起换掉 | `case_redact_wipes_adjust_ignored_junk_line`、`..._end_to_end` |

### 与提议的差异（GUI 照实际写）

- 提议里的 `report["protected"] = {...}` → 实际在 **`report["adjust"]["protected"]`**。
  没有做顶层别名：GUI 侧还没写代码，没有兼容负担，同一份信息放两处只会漂移。
- 提议里的 `report["adjust_applied"]` → 实际是 **`report["adjust"]["applied"]`**，
  且多带了 `requested`（用户要了几个）与 `ignored`（哪几个没生效、为什么）。
- 提议里"clean-report.md 加一行「N 处人工调整」" → 实际是一个小节，因为
  保护行、广告/目录的拆分、断开的合并次数是三件不同的事，一行塞不下。

### 为什么必须重跑、不能在产物上直接改

碎行合并是全局行为（`_merge_fragments`），一行该不该并取决于邻居；在章节树上手工并段会绕过
`_plan_toc_drop` / `_plan_reprint_toc_drop` / `_promote_volume_lines` / `_merge_fragments` /
`_mark_verse` 那一串前置判断（`clean.py:3427-3542` 的调用顺序就是这些判断的顺序，
2026-10-26 订正行号；实装 adjust 后行号又往后挪了一百多行，本轮再订正一次），得到的是一本「规则没跑完」的书。重跑保持「决策在规则层、人工只否决」这个顺序。

**保底方案 B**（直接编辑 `book.json`）**不再需要**：A 方案已落地。B 的代价是恢复被删的行
要靠 `Chapter.start_line` 回原文取行、且丢规则可追溯性（下次重跑还得再修一遍）——
这条仍然成立，所以以后也不该退回 B。

---

## 封面：九款程序化版式（Calibre 复刻方案已作废）

> 变更记录：本节最初写的是「照抄 Calibre 的四主题 × 五样式」。实测默认封面观感不合用，
> 方案改为九款自研版式。Calibre 的调研结论仍留在 `backups/_research/`，但**不再作为实现依据**。

### 为什么不做 Calibre 那套

调研把 Calibre 的真实实现摸清了（布局全在 `src/calibre/ebooks/covers.py`；1200×1600 三段
120/80/80px；4 主题各 4 色；5 样式 The Cross / Half and Half / Banner / Ornamental / Blocks；
每次 `random.choice`（:618-619）；超长文字静默丢行（`Block`:168，`max_height = h//3`:622）；
没有可见水印，只有 PNG tEXt :630）。但**照抄它没有意义**，三条理由：

1. **观感**。四主题 × 五样式是「自由组合」，底色和版式互不认识——浅色纸面风压到深色主题上
   就成了一块黑板。新方案改成**版式自带底色约束**（见「自动挑选」一节）。
2. **稳定性**。`random.choice` 让同一本书每次重导都换脸。本项目字节可复现是硬设计
   （`build_epub` 的 `ZIP_TIME=(1980,1,1,0,0,0)`、`modified` 取输入 mtime），随机选版式直接打穿这条。
3. **丢字**。Calibre 放不下就**静默丢弃整行**——等于丢书名。新实现一律逐档降字号（0.94 倍），
   降到底仍放不下才截断。

### 九款版式

| 模板 | 版式 | 底色约束 | 适合 |
|---|---|---|---|
| 章 | 学术横排，双细线收边，右下压一方小印 | 浅 | 通用，什么书都不出错 |
| 简 | 竖排居中，长书名自动分 2–3 栏（右起，中文竖排顺序） | 任意 | 古典、诗词 |
| 框 | 民国出版风：双线内框 + 顶部题签色带 + 红隔线 | 浅 | 公版经典、文集 |
| 对 | 上纸下色块对切，书名压在纸上 | 浅 + 松墨 | 色彩气质强的书 |
| 栏 | 满幅竖界栏，一条白条压住书名 | 浅 | 极简、现代 |
| 碑 | 首字放大成巨淡底纹，900 字重压中，白描方印 | 浅 | 厚重、历史、武侠 |
| 印 | 整张即一方印章，书名竖排为印文 | 底色=强调色 | 气质最独特，挑书 |
| 夜 | 墨底渐变 + 大字距横排，永远深底 | 深 | 悬疑、恐怖 |
| 疏 | 左上角对齐 + 满幅细界栏 + 小印 | 浅 | 最克制 |

### 六套配色（4 浅 2 深，对比度实测，不是凭感觉取的灰）

| 名称 | 底 bg | 字 fg | 强调 ac | 次 mu | 主对比 | 次对比 |
|---|---|---|---|---|---|---|
| 宣纸 | `#F1EFE8` | `#1B1D1E` | `#A83A2E` | `#6B675C` | 14.71 | 4.91 |
| 松墨 | `#15181D` | `#EDEAE2` | `#C24A38` | `#8A93A2` | 14.80 | 5.74 |
| 青瓷 | `#E7EDE8` | `#13302C` | `#2C6C5F` | `#4F6E66` | 11.89 | 4.71 |
| 靛蓝 | `#182338` | `#E9EEF7` | `#C8A02E` | `#8CA0BC` | 13.50 | 5.89 |
| 赭石 | `#EDE2D0` | `#251C14` | `#8E4B26` | `#6B5F4E` | 13.06 | 4.86 |
| 黛青 | `#E4E8EE` | `#1B2430` | `#35577D` | `#5A6674` | 12.73 | 4.76 |

`mu` 是按 4.5:1 反推出来的；改任何一个颜色都必须重跑对比度校验（「硬性约束」一节）。

后两套是补的：只有两套浅色时，8 本书实测出现 5 张青瓷，书架糊成一片。四套浅色现在
分在冷暖两端（宣纸暖白 / 赭石沙黄 / 青瓷冷绿 / 黛青冷蓝），深色两套一暖一冷。

### 自动挑选：模板 × 配色不是自由组合

一键导出必须零决策，但「自由随机组合」会出事故——实测 8 本书跑出来的结果是
《红楼梦》被分到满版金印、《凡人修仙传》的学术纸面压到墨底上成了黑板。所以：

- **先按书名长度筛版式**：≤5 字 `[章 对 框 碑 夜]`；6–9 字 `[章 简 框 碑 疏 夜 对]`；
  ≥10 字 `[简 栏 疏]`。
- **两条池子约束**：`夜` 只进 SHORT/MID（十几个字的大字距横排会糊成一片）；
  `章` 不进 LONG（学术单块版式折成三行就散了）。
- **再按版式筛配色**：纸面五款只配 `宣纸/青瓷/赭石/黛青`；`夜` 只配 `松墨/靛蓝`；
  `对` 配 `宣纸/青瓷/赭石/松墨`（**排除靛蓝**——它的强调色是金色，铺成一整块太张扬）；`简` 任意。
- **`印` 不进自动池**：存在感最强，只作手选的「签名款」。
- 种子：`sha256(书名)` 前 8 位定模板、次 8 位定配色。**同一本书永远同一个样子**。

**边缘分布用 600 个合成书名实测，不拿 8 本书的夹具调参**——8 个样本的抖动会把池子调歪。
实测：章 11.8% 简 17.0% 疏 15.2% 框 12.2% 夜 11.7% 对 11.2% 碑 11.2% 栏 9.8%；
配色 青瓷 22.8% 宣纸 20.2% 赭石 19.2% 黛青 17.5% 松墨 11.2% 靛蓝 9.2%，深色封面合计 20.3%。

第一版有个结构性漏洞：`夜` 一个池都不在，等于「九款版式只有八款可达」，深色封面永远
出不来（浅/深 = 373/27）。把 `夜` 放进 SHORT/MID 后深色占比升到 20%，接近真实书架上
深色封面的比例。

- 已知局限：**单本书的哈希会抖动**。8 本夹具实测 4 本撞上「章」、4 本撞上黛青——
  这是 8 个样本的运气（`sha256` 取模在大样本上均匀，已独立复核）。
  产品侧的出口是「换一个」按钮；**书库级别的均衡不做**，那需要全局状态，
  与「同一本书永远同一个样子」直接冲突。

### 硬性约束（都是实测踩出来的，写进代码注释）

- **确定性**：54 组（9 模板 × 6 配色）连画两次，PNG 字节完全相同。版式里没有 `random`，
  噪点纹理由 `seed` 派生且点数固定。
- **对比度**：绘制时把 `(字号, 文字色, 当时底色)` 记进 `TEXT_LOG`，事后按 WCAG
  大文本（≥24px）3:1 / 正文 4.5:1 断言。**54 组全部通过，最低 4.71:1**。
  早期版本是在成品图上「按众数猜底色、按分位猜文字色」，在「对」上量到的是空白区域，
  报出 1.04:1 的假警报——**审计必须读绘制现场，不能读成品像素**。
- **PIL alpha 陷阱**：RGBA 画布上 `ImageDraw` 画带 alpha 的颜色是**替换像素**不是叠加，
  存 PNG 转 RGB 时按黑底压平，半透明细线会黑成一大块。所以画布一律 RGB，
  `C(hex, a)` 按当前底色预混合成不透明色。
- **竖排必须右起**：`简` 的多列竖排最初写成 `x0 + ci*colw`（左起），两列以上书名会被读成
  「后半段 + 前半段」——《书Y》读成「险屋的夏天我有一座冒」。`印` 一直
  是对的（`x0 - ci*colw`），改 `简` 时对齐它；作者列也放到标题块左侧（右起读序里作者在书名之后）。
- **不丢字**：`fit()` 逐档 0.94 降字号，永不丢行；`wrap()` 带中文禁则
  （`。，、；：？！）』」》·—…` 不许行首，末行单字回收）。
- **量级**：1200×1600（3:4），单张 47–171KB，129ms（含 PNG optimize 与「纸质底纹」一节）。
- **字体**：`fonts.available_fonts()` 的 Noto Serif SC / Noto Sans SC（就是 EPUB 内嵌那两款）。
  取不到时回退系统宋体/黑体**并在结果页记一条警告**——静默回退会让封面和正文不是同一套字。

### `gui/cover.py` 接口

```python
TEMPLATES = ["章", "简", "框", "对", "栏", "碑", "印", "夜", "疏"]   # 索引即对外 id
THEMES    = ["xuanzhi", "songmo", "qingci", "dianlan", "zheshi", "daiqing"]

def auto_pick(title: str) -> tuple[str, str]: ...        # 「自动挑选」的选法

def make_cover(title: str, author: str = "", subtitle: str = "", source: str = "",
               *, template: str | None = None, theme: str | None = None,
               width: int = 1200, height: int = 1600) -> bytes:   # PNG
```

- `template` / `theme` 传 `None` 走 `auto_pick`；传值即手选，非法值直接 `ValueError`（不做修补）。
- Pillow（本机 11.1.0）**只在 GUI 侧引入**：清洗与打包层保持 stdlib（AGENTS.md「M1/M2 只用标准库」）。
  降级范式照 `fonts.py:42-49` 的 `try/except ImportError` 置 None。
- **不新增 `build_epub` 参数**：海报写成产物目录里的 `cover.png`，路径当 `cover_path` 传，
  自然复用 `_load_cover`（`epub.py:1148-1183`）的扩展名 + 魔数校验；打包层零改动，
  也不碰 `tests/test_epub.py:557-569` 的 `case_cover_text_fallback`。
  （反过来：给 `build_epub` 加 `auto_cover=` 会让「无封面」也产出 `Images/cover.png`，那条测试必红。）
- **「换一个」**：`next_choice(title, template, theme, step=1) -> (template, theme)`，先在当前版式的
  允许配色内循环（「自动挑选」的 `ALLOWED`），配色轮完再换池内下一款版式。仍然是确定性的——
  同一个起点连点两次拿到同一个下一个，不引入 `random`。
- 所有失败路径**不抛异常**，按 `EpubResult.warnings` 的中文单行格式记一条并回落文字封面
  （范式：`epub.py:1230-1270` 的 `_plan_embed_fonts` 从不抛）。

### 顺带补掉一个现存缺口：用户自选封面图

实测 `_load_cover` **完全没有缩放与 EXIF 处理**（全仓 grep 无 PIL/ImageMagick 调用），手机拍的
4000×3000 JPEG 会原样进包（几十 MB），且 Orientation 不归一化时部分阅读器会横躺。GUI 在
**导入阶段**用 Pillow 做一次「EXIF 方向归一 + 保比例缩到 1650×2200 以内 + 重编码」，与 Calibre 的
`maximum_cover_size` 对等；清洗/打包层仍然不引 Pillow，纯 CLI 用户行为不变。

### 原型与验证现状（可直接搬进 `gui/cover.py`）

九款版式不是纸面设计，已经在 `backups/cover_proto/cover_proto.py` 跑通并全量验证过：

| 文件 | 作用 |
|---|---|
| `cover_proto.py` | 唯一可执行主文件：工具层（`F`/`C`/`wrap`/`fit`/`draw_h`/`draw_v`/`seal`/`grain`…）+ 九个模板函数 + `auto_pick` |
| `audit.py` | 对比度审计：读 `TEXT_LOG` 的绘制现场，54 组 |
| `det.py` | 确定性：同参数连画两次，比 PNG 字节 |
| `palette.py` | 六套配色自检（主 / 次对比度） |
| `metrics.py` | 墨量、耗时、体积 |
| `newpal.py` `pick.py` `pick2.py` `stress.py` | 评审拼图：模板 × 配色、长书名压力测试 |
| `chart.py` `dist.py` | 600 个书名的边缘分布实测 |

- 产物：`out/` 下 484 张 PNG（8 本书 × 9 模板 × 6 配色 + 评审拼图），单张 32–101KB、141ms。
- 搬迁只需要 `cover_proto.py` 的工具层与模板层；评审脚本不进 `gui/`。
- 工作量：约 700 行纯函数，零外部状态，`gui/` 里不需要为它改任何别的东西。

### 纸质底纹（2026-10-27 实装，自带素材的质感层）

素材是 22 张 PNG，1086×1448（宽高比 0.750，与 1200×1600
画布一致，放大 1.10× 正好铺满）。**这 22 张分成两个族，用途完全不同**：

| 族 | 张数 | 是什么 | 本期怎么用 |
|---|---|---|---|
| A 纹理 | 9 张入库 | paper / grain / ink / metal 各 light+dark，加 cloth_dark | **当质感层铺在底色上**（本小节） |
| B 万能封面预设 | 10 张 | 整幅背景画，景物压在下 1/3 | **不接**（要走"整幅当背景"另一条路径） |
| 图标 | 2 张 | 1254×1254 RGBA | 另见 `docs/design-assets.md` 的「图标」一节（icon_tile 方案） |

**分族的判据不是文件名，是量「上方 60% 横带的标准差」**（书名落在那条带里）：族 A 上带
sd 35–50%，族 B 上带 sd 4.5%–50% 差异极大。质检剔除两张：`cloth_light`（浅底文字带
p05=63，深色字压上去不到 4.5:1）、`light_03`（景物压在上方 60%，与"大字落上方留白"冲突）。

**幅度按 sRGB 色阶步数，不是相对亮度 sd。** 这是本小节最贵的一课：第一版按「相对亮度
sd ≈ 9%」标定，26 个组合全部"合格"，但深底一片死黑 —— 松墨底色 `#15181D` 亮度只有
0.9%，9% 的相对波动换算成 8-bit 色阶不足 1 级。改用色阶步数后 `TEXTURE_AMP = 8` 是
目视标定点：浅底颗粒清晰且大字更实，深底看得见纸的质感但不脏；六套配色下最坏文字对比度
仍 ≥ 11:1（要求 4.5:1）。

**不能只改 `_Canvas.new()`**：九款版式里三款不走它 ——「对」自己建 RGBA 并中途换底两次、
「夜」自己建 RGB 再叠竖向渐变、「印」整张就是强调色底。只改 `new()` 会漏掉这三款
（实测「夜」连调试字段都没被赋值，因为它一次都不调 `new()`）。所以底纹做成独立一步
`paint_base(img, base_rgb=None, region=None) -> bool`，谁建画布谁调；`region` 让「对」的
上下两块各按各自的底色上色。**没有纹理时 `paint_base` 填实色并返回 False** —— 否则
「对」的底部深色块会整块消失（实测过一次 canvas 全白、色块不见）。

**PNG 体积是这一节真正的难点**：平滑纹理与无损压缩天然不兼容。直接铺全分辨率纹理，
同一张封面从 66 KB 涨到 **1035 KB（15 倍）**，`optimize=True` 还要 0.98s/张。逐档实测：

| 纹理处理 | 整张 PNG | 单张耗时 |
|---|---|---|
| 不铺纹理 | 66 KB | 119 ms |
| 全分辨率直接铺 | 1035 KB | 608 ms |
| 缩到 600×800 再放大 | 992 KB | — |
| 缩到 300×400 | 684 KB | — |
| 缩到 150×200 | 438 KB | — |
| **缩到 150×200 → 量化 3 级 → BILINEAR 上采样** | **99 KB** | **129 ms** |

换成 P 模式量化、半调网点都没解决（487 KB / 227 KB，且慢到 2.3s）。真正有效的是
**先量化再放大**：放大后是"大片平坦区 + 少量过渡带"，PNG 才压得下去；先放大再量化是
满屏抖动点，反而压不动。**为什么可以这么狠地降**：纹理只是低频"纸的质感"，高频细节由
`grain()` 程序化噪声负责，素材不必承担高频。

**不用 JPEG**：解码必须跨机器逐字节一致，JPEG 依赖 libjpeg 版本会让成品哈希漂。

**素材入库形态跟着改**：运行时第一步就是缩到工作尺寸，所以入库就存工作尺寸
（150×200 / 3 级）：9 张从 3.09 MB 降到 **19 KB**。原始 1086×1448 在两处有备份
（历史素材目录），随时可重新导出。

**回落链**：「印」映射到 cloth，但 `cloth_light` 被剔除 → 浅底「印」本来一张纹理都拿不到、
就是纯色块（`case_every_template_has_texture` 抓到）。加 `_TEXTURE_FALLBACK`
（grain → paper → ink → metal）按侧回落，映射表不动（深底 `cloth_dark` 是好的，
一张表同时服务明暗两侧，缺哪侧就在哪侧回落）。

验收：54 组全部出图且 `audit=True` 无 `CoverError`；字节确定性「冷缓存 == 热缓存 ==
清缓存后再来」三者逐字节相同（否则用户先点「自动生成」和再点回来会拿到不同的图）。

---

### 整幅背景（族 B 十张预设，实装九张，2026-10-27）

族 B 那十张（`light_03` 质检剔除，实装九张）**不是纹理，是整幅背景画**：画作压在一条边上
（下 1/3、左下角、右上角），其余是大片留白。它们不能走「纸质底纹」那条"给纯色底加质感"的
路 —— 那里文字落在空白中央，这里文字必须落进**画作留出来的那块地方**。

**落点是量出来的，不是猜的。** 把每张图切成 6×6 网格算每格 `mean/sd`，sd 小的格就是
干净留白（笔触会让 sd 跳到 15 以上）。九张全部有干净的上方 50%；只有 `dark_03` 的松枝
伸到右上角（行0列4-5、行1列3-4，sd 20–30.7），所以它 `align=left` 且 `maxw=0.55`。
`light_05` / `dark_05` 通体柔和（sd ≤ 9.4），可用整张，文字居中。

| 素材 | 界面名 | 深底 | 落点 | 对齐 | 宽度上限 |
|---|---|---|---|---|---|
| `light_01` | 远山 | | top | left | 0.62 |
| `light_02` | 海平线 | | top | center | 0.68 |
| `light_04` | 梅枝 | | top | left | 0.60 |
| `light_05` | 云雾 | | center | center | 0.66 |
| `dark_01` | 山影 | ● | top | center | 0.66 |
| `dark_02` | 水波 | ● | top | left | 0.62 |
| `dark_03` | 松枝 | ● | top | left | **0.55** |
| `dark_04` | 夜梅 | ● | top | center | 0.62 |
| `dark_05` | 暗云 | ● | center | center | 0.66 |

`label` 是给界面看的名字：素材文件名（`light_01`）是工程记号，不该出现在用户眼前。
文字色不另配 —— 深底用宣纸白 `#F1EFE8`、浅底用墨 `#1D1E1E`，与六套配色里的"墨/纸"
同一对，跨主题一致。

**位深是目视标定出来的。** 5bit（32 级）与原图肉眼无差；**4bit 不可用** —— `light_01`
的暖奶油色被量化成**偏黄绿**（色相偏移，不只是色带），`dark_05` 出现块状台阶。
JPEG 一律排除（解码依赖 libjpeg 版本会让成品哈希漂，违反「硬性约束」的字节可复现）。

体积逐档实测（同一张 1200×1600 成品）：

| 处理 | `light_01` | `light_02` | `dark_03` |
|---|---|---|---|
| 原始 | 1940 KB | 1911 KB | 1720 KB |
| 5bit | 558 KB | 608 KB | 463 KB |
| blur0.6 + 5bit | 538 KB | 593 KB | 472 KB |
| **blur1.0 + 5bit** | **368 KB** | **453 KB** | **346 KB** |
| blur1.0 + 4bit | 101 KB | 415 KB | 239 KB |

选 **`_BG_BLUR = 1.0` + `_BG_LEVELS = 32`**（按 1200 宽定标）：9 张成品 316–462 KB，
单张 496–830 ms。比程序化封面的 99 KB / 129 ms 慢且大，**所以这是可选模式**，
默认仍是"无封面"。

**入库形态**：600×800 RGB 5bit，9 张合计 1156 KB（单张 107–146 KB）。600×800 正好是
1200×1600 的一半，2× 放大像素边界对齐，不产生 LANCZOS 振铃。

**新素材从哪来。** 这九张**本身就都是 AI 生成的**（族 B 是整套预设背景，
那 22 张也是 AI 出的）。要新底图，用本机的 skill `qwen-image-turbo-t2i` 离线出
（Qwen-Image-2.1-Turbo / sd.cpp / Vulkan，RX 7700 XT 12GB）。
这是常规素材工序，不是例外路径 —— 出来的 PNG 与这九张没有区别，照样要按本节这套量落点、
降位深、写元数据。「目标与边界」里「不做 AI 生图封面」管的是**产品功能**（界面里没有生成按钮），
不管素材怎么来，两件事别混。调用方式与实测数据见 README「开发」章的「素材：本地出图」。

**★ 缓存必须返回副本。** `_load_background` 若直接返回缓存对象，`_draw_background_cover`
会在这张图上画字 —— 第二次画出来是"上一张的字 + 这一张的字"，连画两次字节不同，
第三次直接抛对比度不足（实测）。`case_background_cache_not_polluted` 用「A → B → A」
序列钉住这一条。

**对比度审计量的是文字块区域的实际最坏像素**，不是常数底色：背景画在一块区域里可能有
明暗过渡，深色字怕最暗的像素、浅色字怕最亮的。故意把 `dark=True` 套在亮图上，审计会
正确抛 `CoverError: 150px 文字与底色对比 2.42:1，低于 3.0:1`。

**标题字号先定行数再定字号**：只要求"≤3 行"会挑到 150px，把 "The Great Gatsby"
拆成三行每行一个词（实测）。改成"在所有候选里取行数最少那一档中最大的字号"。

接口（「`gui/cover.py` 接口」的追加）：

| 名字 | 说明 |
|---|---|
| `BACKGROUNDS` | 九张的元数据：`label` / `dark` / `zone` / `align` / `maxw` |
| `background_names()` | 本机真正可用的（素材缺了就少一张） |
| `background_label(name)` | 界面显示名，认不出来回原名 |
| `pick_background(title, step=0)` | 确定性起点（按书名 sha256 取模） |
| `next_background(name, step=1)` | 「换一个」轮转；非法起点回 `names[0]` 不抛错 |
| `make_cover(..., background=...)` | 给了背景就忽略 template/theme |

验收：9 张 × 两遍字节全同；9 条变异（去掉副本、去量化、去平滑、改时间起点、
非法起点抛错、label 透传原名、非法名不报错、有背景仍看 template、正式产物用预览尺寸）
**13/13 全抓住**。

---

## 打包与运行

- 入口 `gui/app.py`：开发期 `python -m gui.app`；发布用 onedir spec。根目录放 `gui.pyw`（双击不弹控制台）。
- **三级入口共用一份逻辑（2026-10-27 实装）**：`python -m gui.app`（最裸，无日志兜底）、
  `gui.pyw`（双击开发版）、`huoban.exe`（发布版）—— 后两者都走 `gui/launcher.py` 的 `main()`，
  这样"开发时好、打包后坏"这类问题只会出现在一处。
- spec 要点：`datas` 收 `gui/ui.html` 与 `huoban` 包；`--collect-data webview`；`webview/__pyinstaller`
  已有 hooks；`hiddenimports` 补 `webview.platforms.edgechromium`。
  **实装补丁：`webview.platforms.winforms` 也要点名** —— webview 的平台层是按 `os.name` 动态 import 的，
  静态分析两个都看不到。
- **`SPECPATH` 是 spec 文件所在目录**（本项目 spec 在 `build/`，所以项目根是 `Path(SPECPATH).parent`，
  只取一次）。写成 `.parent.parent` 会指到上一级目录，报 `script '...\gui\launcher.py' not found`。
- **资源路径先判 `sys._MEIPASS`**，不要写 `__file__` 相对路径（打包后指向临时解压目录）。
  唯一的解析点收在 `gui/app.py:_resource()`，`launcher` 自检也调它，保证两处说的是同一份路径。
- fontTools 缺失时 `plan_fonts` 返回 None → 不内嵌字体 + 一条警告，与 CLI 一致，GUI 不额外报错。
- 有些机器上大量路径被重定向（桌面、TEMP 都可能被搬到别的盘）：默认目录一律用
  `[Environment]`/`Path.home()` 之类的现取方式，禁止硬拼 `%USERPROFILE%` 路径。
  **日志同理不写 TEMP** —— 用户会去 exe 旁边找，`_log_dir()` 在 frozen 时返回 exe 所在目录。
- **`--selftest`（2026-10-27 加）**：`huoban.exe --selftest` 不开窗口，把 version / imports /
  resources / pipeline 四步各跑一遍（pipeline 是真造一本 GBK 脏书走完清洗→打包），
  结果写 `huoban-selftest.json`（exe 旁边）并返回 0/1。
  没有它，`console=False` 的 exe 双击没反应时**没有任何地方**能说明断在哪一层。
  实测打包版：`frozen:true`、四个 import 全 true、`pipeline` 115ms 出 `自检.epub` 9081B / 10 条目、`ok:true`。

---

## 验收

> 状态（2026-10-28 复核）：第 1、3、4、6、7 条已实测通过，第 2 条分项实测通过（未用真鼠标从桌面拖），
> 第 5 条除"文件被占用/输出目录只读"两种 OS 条件外全部覆盖，第 8 条属清洗线（`tests/test_model.py` 覆盖）。

1. **字节一致**：8 本真书回归 —— 相同 title/author/cover 下，GUI 产出的 EPUB 与
   `python -m huoban epub` **逐字节相同**（CLI 已钉 `ZIP_TIME=(1980,1,1,0,0,0)` 且 modified 取输入 mtime，
   这条专测 GUI 有没有偷偷引入不确定性）。
   **实测（3 本真书）**：`probe_byte_identity.py` → sha256 与体积全部相同，`same=3 diff=0`。
   **跨会话复现（3 本）**：同会话两次 + 新 `Api()` 实例再打一次，sha256 全同，`reproducible=3/3`。
2. **拖放**：从桌面各拖一本 UTF-8 与 GBK，两条都拿到绝对路径，且不发生窗口导航。
   **实测**：`probe_dnd.py` 直接量 pywebview 内部 `_dnd_state['num_listeners']` 从 0 → 1（该计数为 0 时
   平台层收到 `FilesDropped` 会直接丢弃，拖进来必然没反应）；`probe_g1.py` 走 `__onDropPath` 真链路出结果页。
   真鼠标拖拽未做（不模拟键鼠），链路的两个必要条件都已单独取证。
3. **保护重跑**：勾 3 条广告「别删」→ 重跑 → 删除行数少 3、`protected.ad` 等于 3、章节数不变；再点一次重跑结果不变。
   **实测**：勾 1 条 → `dropped.ad 1→0`、`protected={ad:1,lines:1}`、章数 3 不变、字数 25→33（保住的那行留下了）；
   撤销后回到原样；重跑回来勾选态保持（`checked=1 protected_rows=1`）。
4. **封面确定性**：同一 `(书名, 模板, 配色)` 两次 `make_cover` 字节相同；`auto_pick` 对同一书名
   永远返回同一对值；54 组（9 模板 × 6 配色）对比度断言全过。
   **实测**：54 组各画两遍字节完全相同（`bad=NONE`），单张 119ms；600 个合成书名分布深色 18.8%。
5. **异常路径**各有明确文案：文件被占用、编码判不出（confidence 低）、封面图魔数不符、输入超过 50 MB、输出目录只读。
   **实测覆盖**：.epub 拖入、文件不存在、整本一行（4 条警告）、行内夹广告、坏 adjust 四类（rc 语义与文案）。
   **2026-10-28 补**：0 字节文件以前一路走完清洗、拿回 0 章 0 字并显示成一次成功（那是上一轮实测六种
   异常路径时唯一的文案缺口），现在入口就拒（判据是"等于 0 字节"这一事实，不是"< 1KB"这种阈值 ——
   后者会挡住真只有几十字的占位文件）；非空但清洗后一个字不剩的走 ② 页顶部提示，
   且与"只有图没有字"（图集/漫画）分成两句话，后者不该被说成拖错了文件。
   真窗口取证 `backups/gui-20261028/probe_empty_states.py` 8/8 + 截图。
   **未覆盖**：文件被占用、输出目录只读（这两个要真造 OS 条件，本轮没造）。
6. adjust 为 None 的路径零回归：`tests/test_*.py` 全部脚本逐个直跑全绿，外加端到端冒烟全绿
   （`pytest tests/` 收集不到这些用例，跑不起来）。**基线与计数以实跑为准、不抄进文档**
   （文档约定：不写会失效的值）：逐个直跑看末行 `N/M passed`，再跑 `python -B tools/smoke_test.py`
   看末行 `9/9 passed`。本条结论「零回归」不变。
7. **EPUB 导入**：5 本真实 EPUB 跑通（含 1 带真插图、1 本 EPUB2、1 本 Calibre 转出、1 本破损）；章数与原书 nav 条目一致；打包出的图片数与 OPF manifest 图片条目一致；装饰图（全书高频引用）0 张进入正文；`--no-fonts` 打包逐字节可复现。
   **已接进界面**（拖 `.epub` 直接走 ② 页）。实测 `死灵之书v1.2.epub`（20 MB，2026-10-28 复测）：
   80 章 / 2 卷 / 4,505 段 / 1,029,636 字；图片带回 47 张、装饰图丢 2、孤立图丢 3；
   1 个文档续到上一章、4 个条目归前言、内嵌字体 1 套、有封面；
   产物目录自动从 `死灵之书v1.2_gui` 改名为 `死灵之书_gui`（书名解析出来才知道），
   `images/` 落 47 张；再打包 → `死灵之书.epub` 6,563,354 B / 135 条目 / **47 张图全在**。
   **样本量已超额达标（2026-10-28）**：闸门跑了 **349 本真 EPUB**（散落在本机各盘上的那些），
   346 本成功、3 本如实报错（2 本 DRM 加密、1 本人造坏包）、**未归类异常 0 本**；
   其中 OPF 3.0 有 178 本、nav-only 44 本 —— 先前记的"缺 EPUB3/nav.xhtml 样本"的缺口就此合上。
   另按解析器分支造了 28 本合成样本（nav-only / 两者都有 / 锚点内切 / 跨文档分片 / 多卷嵌套 /
   装饰图 / CSS 只引用 / URL 编码 href / 根级 OPF / DRM / 固定版式 / junk+mimetype 不在首位 / BOM），
   逐本验"账单=磁盘""引用图必在盘上""回环第 2/3 遍逐段相同""回环不丢段"四条不变量，28/28 过。
   闸门与样本矩阵在 `backups/epub-corpus-20261028/` 与 `backups/epub-samples-20261028/`。
   **这一轮据此修掉两个静默缺陷**（详见「349 本真池跑出来的两个静默缺陷」一节）：`<p>` 写的章标题回声进正文、
   一个文档被多个目录节点共享时文档开头漏进上一章尾巴。
   契约本身由 `tests/test_epubread.py` 25 条覆盖，界面口径由 `tests/test_gui.py` 导入用例覆盖。
8. **旧章节树兼容**：v1 的 `book.json` 仍能被 v2 代码读入并原样重新序列化（`to_dict` 只在 `kind="image"` 时写新字段，字节不变）。
   **注**：由 `tests/test_model.py` 覆盖。

---

## 里程碑

| 步骤 | 内容 | 可独立验证 | 状态 |
|---|---|---|---|
| G1 | `gui/app.py` + `gui/api.py` + `gui/ui.html`：拖放导入 → ② 结果页（直调 `clean_file`） | 拖进来能看到数字与警告 | ✔ `bdd5e9f` |
| G2 | ④⑤：元数据 + `write_epub` + 打开所在目录 | 一键出 EPUB | ✔ `e9d9f51` |
| G3 | `gui/cover.py`（海报 + 预览 + 自选图归一化） | 没有封面图也有像样的封面 | ✔ `2e62025` |
| G3b | 自带素材的纸质底纹接进封面（「纸质底纹」一节） | 深底看得见纸的质感、单张仍 <200KB | ✔ `92cc3ab` |
| G4 | ③ 复核（「adjust 接口」契约已就绪，2026-10-26 落地） | 勾三条别删并重跑 | ✔ `38c48db` |
| G5 | PyInstaller onedir + 产物目录策略 | 双击 exe 能跑 | ✔ `--selftest` 四步全过，62M/308 文件 |
| G6 | `huoban/epubread.py` + 「EPUB 导入」契约 + `reflow` 子命令（**独立于 G1–G5，可并行**） | 死灵之书重排后 45 张插图全在、0 张装饰图 | ✔ `97e869c` |
| G6b | EPUB 导入接进界面（② 页两套账单 + 带图打包） | 拖 .epub 直接出 ② 页，47 张插图原样带回 | ✔ 20 MB 真书实测通过 |
| G2b | AZW3 导出：`huoban/azw3.py` + `epub --azw3` + ④ 页复选框 | 勾上后产物目录多一份 `.azw3` | ✔ 2026-10-27 |
| G3c | 族 B 十张「万能封面预设」接成整幅背景（「整幅背景」一节） | 9 张全部出图、单张 316–462KB、字节确定 | ✔ 2026-10-28 |
| G7 | 空输入不再显示成功（「验收」一节（GUI 那张）第 5 条补）+ 导入侧多样本验证与两处静默缺陷修复（「349 本真池跑出来的两个静默缺陷」一节）+ 打包图片逐张读 | 0 字节给"这个文件不能处理"；349 本真 EPUB 闸门 0 未归类异常；峰值降 45% 而产物字节不变 | ✔ 2026-10-28 |

G1 → G5 全程不碰 `clean.py` / `epub.py` / `model.py`。**实证方式**：每个 G 提交后跑
`git diff --name-only HEAD~1 HEAD -- huoban tests tools docs | wc -l`，全部为 **0**。

G4 不比预想复杂 —— 「adjust 接口」契约（2026-10-26）已实现，G4 只是把 `adjust` 传下去、
把 `dropped_lines` 画成勾选列表。

封面（G3）**不是从零写**：「原型与验证现状」的原型已跑通，54 组对比度与字节级确定性都验过，
G3 只剩「搬进 `gui/cover.py` + 接预览 UI + 自选图 EXIF 归一化」。

### G5 之后仍未做的（2026-10-27 如实记录）

- ~~**族 B 十张「万能封面预设」未接**~~ → **已接（G3c，「整幅背景」一节）**：9 张全部出图，
  单张 316–462 KB、字节确定、对比度审计逐张过。`light_03` 质检不合格从未入库。
- **真实阅读器观感未人工验**：EPUB 只在代码层验过（条目数、字节确定性、截图），
  没在 Kindle / Apple Books / 微信读书里真读过。
- **AZW3 不可逐字节复现**（Calibre 内部行为，实测差 2182 字节）：所以 AZW3 只做输出，
  不做回归比对；要比对请比 EPUB。字体在 AZW3 里按 KF8 标准加密，单向格式。
- **「三类图片判定」的装饰图阈值仍是"暂定 5"**；「三个实现陷阱」里多文件同名 basename 仍只接一个文件。
- 应用图标在浅色任务栏上 tile 外缘几乎消失（实测 1.11:1），内部书形清晰 —— 可接受，未再优化。

---

## EPUB 导入（L1：保留插图）

> 2026-10-25 追加。样本：`死灵之书v1.2.epub`（多看出品，45 张真插图，每张只被引用 1 次）。
> 四个岔路已定：**插图四档分流** / **新增 `caption` 字段** / **多看式排版做成预设** / **分片按「相邻 + 同主干」合并**。

### 定位：重建结构，不是换皮

| 做法 | 代价 | 结论 |
|---|---|---|
| 换皮：只替换 `main.css` 与字体 | 零信息损失，约 200 行 | 否 |
| 重排：走章节树重新决定每段是什么 | 丢字符级格式（加粗/斜体/字号），注音另存 | **是** |

真正的收益不是「多支持一个格式」，而是**多一个进料口，共用同一条产线**：产物仍是章节树 JSON，
之后的排版、字体子集、封面、元数据、字节可复现全部免费复用。
GUI **不用为导入新增视图**（2026-11-06 订正：原文写「五个视图一个都不用新增」，视图数后来长到 8 个；
结论不变 —— 导入这条线确实一屏都没加）。

**明确不支持**：带 DRM 的 EPUB（直接报错）；固定版式 pre-paginated（本机 351 本实测 0 本，
遇到报「这本是固定版式，无法重排」）。

### 插图排版：四档分流（Q1 定案）

死灵之书 45 张插图宽高比从 **0.69 到 4.08**，跨度六倍。照抄它那个一刀切的 `width:50%`，
`32.jpg`（864×212）、`43.jpg`（1156×376）会变成很细的横条，图上的字全糊。实测分布与对策：

| 宽高比 | 张数 | 容器宽 | 理由 |
|---|---|---|---|
| < 0.85 竖图 | 22（49%） | 60% | 画册类插图，比正文半栏略宽就有存在感 |
| 0.85 – 1.6 方图 | 17（38%） | 70% | 方图在半栏里显小 |
| 1.6 – 2.5 宽横 | 3（7%） | 90% | 横向构图，宽度不够细节就糊 |
| > 2.5 极端横条 | 3（7%） | 100% | 塞 50% 会变成一条线 |

配套两条硬约束：

1. 图片一律 `max-width:100%` + `max-height:95vh`，竖长图不会顶破一屏。
2. **图片位置原样保留，不搬去章末。** 死灵之书那 43 张在故事末尾是原书编排（距文末 233–941 字符，
   多数约 245），不是通例；`Section01-052.html` 的符咒图就在长文中段（距文末 27,689）。

图说的样式照它：楷体 `0.9em`、居中、上间距 `1em`、无边框无底色 —— 只靠字体和正文拉开。

### 数据契约 v2（Q2 定案：新增 `caption`）

```json
{
  "kind": "image",
  "text": "img003.jpg",
  "caption": "《书甲》的手稿。",
  "width": 927,
  "height": 1265
}
```

| 字段 | 说明 | 何时写 |
|---|---|---|
| `text` | 图片文件名；白名单扩展名，不许含 `/` 与 `..` | 必有 |
| `caption` | 图说，可空 | 原文有图说才写（死灵之书 45 张里 41 张有） |
| `width` / `height` | 像素尺寸，四档分流靠它算宽高比 | 必有 |

**兼容代价**：`SCHEMA_VERSION` 1 → 2；`model.py` 的 `from_dict` 版本检查现在只比主段
（`version.split(".")[0]`，不等就 `raise ValueError`），必须同时改成接受 `{1, 2}`，
否则所有旧 `book.json` 读不进来。`to_dict` 只在 `kind="image"` 时写这三个新字段，
旧章节树重新序列化后字节不变。`validate()` 补一条：`kind="image"` 时 `text` 必须是白名单扩展名；
`caption` 非空但 `kind` 不是 `image` 时报警告。`stats()` 跳过 `image` 段（现在会把文件名当字数算）。

### 数据契约 v2 追加：`anchor` 与 `refs`（弹注）

```json
{
  "kind": "body",
  "text": "正文开始继续。",
  "anchor": "noteref_1",
  "refs": [{"at": 4, "note": "rearnote_1", "label": "[1]"}]
}
```

| 字段 | 说明 | 何时写 |
|---|---|---|
| `anchor` | 本段在原书里的 HTML id（注释段靠它被正文指到） | 原书有 id 才写 |
| `refs[].at` | "插在第 at 个字符之前"（0 基，`text` 里**不含** `label`） | — |
| `refs[].note` | 目标段的 `anchor` | — |
| `refs[].label` | 显示文字（`[1]` 这类） | — |

两个字段都只在非空时写进 JSON，理由与 `caption` 相同：v1 旧文件重新序列化必须逐字节不变。
`validate()` 补四条：`anchor` / `refs[].note` 必须是安全 id（白名单 `^[A-Za-z0-9_.:-]+$`，
因为它们会原样拼进 xhtml 属性）、`at` 必须是非负整数且不超过本段长度。

`at == len(text)` 是合法值，意思是"段末"—— 列表式段落 `…台北：裕泰 [21]` 的注码就在
行尾空白之后。渲染时行首行尾的空白会被 strip、段内的裸换行会被拆成多个 `<p>`，偏移
由 `epub._para_lines` 统一换算到行内；换算不进去的引用不渲染，也**不会**把它指向的
注文搬走（搬走就等于把那句注释删掉）。

### 尺寸必须在解析时拿到，不能让打包层读图

Pillow 在本项目里是**可选依赖**（照 `fonts.py:42-49` 的 `try/except ImportError` 降级范式），
而 `build_epub` 是纯函数、不写盘。让它依赖 Pillow 会把「没装 Pillow 也能出 EPUB」这条破掉。

所以解析时用**标准库**读图头拿宽高，几十行：PNG 读 IHDR（偏移 16–23 的 big-endian 两段），
JPEG 扫 SOF0/SOF2 段。GIF 同理（逻辑屏幕描述符 6–9 字节）。读不出来的（损坏、格式不认）
记 `width=height=0`，排版时按「方图 70%」兜底并记一条警告。

### 三类图片判定（都是实测踩出来的）

**① 装饰图 —— 必须丢弃。** 宰执天下 2241 个章节文件每个顶部都有一张 `logo.png`（823 KB）；
死灵之书 `logo2.png` 引用 79 次、`note.png` 引用 120 次。若按「保留所有 `<img>`」实现，
重排后每章开头都会多一张装饰图。判据：**同一图全书引用次数 > 阈值**判装饰，丢弃并记报告。

阈值 = **10**（2026-10-28 实测定标，原来是"暂定 5"）。定标样本：349 本真 EPUB 里 91 本带图，
共 3,157 张图次引用 —— 引用 1 次 2,951 张（93.5%）、2 次 107 张、3–8 次合计仅 35 张、
**9 与 10 是空的**、家具图从 11 次起跳（11/15/16/18 … 直到 2,241 与 3,386）。
原来说"装饰图 79~2241 次而插图 1 次，5 是很宽的缝"，这批数据把它证伪了：家具图下限低到 11 次，
5 落在 3–10 这条分不清的带子里。取 10 是为了落在真空中性带上 ——
观察到的每一张家具图都还丢得掉，而 3–8 次那一小撮按"是内容"处理。
**方向性理由**：留下装饰图只是一本书里多几张废图，误删插图是内容没了，两者不对等。
定标脚本 `backups/epub-corpus-20261028/measure_decorative.py`（口径与解析器交叉校验，91/91 一致）。

**② 孤儿图 —— 只报告不打包，但判定必须连 CSS 一起扫。**
死灵之书 `kuang.png`（660×1121，8.5 KB）在 HTML 里**出现 0 次**，看着像垃圾，
可它是 `main.css` 里 `.bjs { background-image: url(../Images/kuang.png) }` —— 篇分隔页的边框纹样。
只扫 `<img src>` 会把它扔掉。判定必须把 CSS 的 `url()` 一起扫进引用表。
（这本书真正的孤儿是 `covern.jpg`、`cover~slim.png`、`page~slim.png` 三张。）

**③ 封面 —— 单独识别。** OPF 的 `<meta name="cover" content="..."/>` 指向的那张；
老书常见 SVG 包位图写法：`<svg viewBox="0 0 2480 3508"><image xlink:href="../Images/cover.jpg"/></svg>`，
要剥壳取位图。

### 脚注

多看私有扩展（宰执天下 114 个文件 503 处，死灵之书 120 处）：

```html
<!-- 引用处：图标不是数字 -->
<sup><a class="duokan-footnote" href="#fn12" id="fnref12"><img src="../Images/note.png"/></a></sup>
<!-- 章末正文 -->
<ol class="duokan-footnote-content"><li class="duokan-footnote-item" id="fn12">此是史实。</li></ol>
```

对策：`li.duokan-footnote-item` 的文字 → 已有的 `kind="note"`；引用处图标丢弃。
通用写法 `epub:type="footnote|endnote|rearnote"` 的 `aside` 同样映射 `kind="note"`。

**Calibre 的写法没有 `epub:` 前缀**（实测样本：`noteref` 7104 次，`footnote` 与
`epub:type` 全 0）：

```html
<!-- 正文处 -->
<p>……正文<a id="noteref_1" type="noteref" href="part0178_split_000.html#rearnote_1">[1]</a>继续。</p>
<!-- 注释集中在一章 -->
<section type="rearnotes"><aside id="rearnote_1" type="rearnote">
  <p><a type="noteref" href="part0007.html#noteref_1">[1]</a>祖斩白蛇。</p></aside></section>
```

前两层在导入侧，第三层在输出侧，两边对的是同一套标记：

1. **认类型**：判据统一走 `_type_words`（`epub:type` 与无前缀 `type` 拼起来看）。
   **注释语义常写在容器上、文字在子元素里** —— `<div type="footnote"><p>注文</p></div>`
   里那个 `p` 自己什么标记都没有，只看本帧属性会整批漏掉，所以帧上带 `is_note_box`，
   收帧时只要祖先帧（含本帧）是注释容器，文字就按 `note` 算。
2. **保关系**：解析期用哨兵 `\x01N\x02` 占位（解析时还不知道清洗后字符偏移会变），
   整篇解析完再算真实偏移 → `Paragraph.refs`。`<a>` 的 `href` 片段存成 `note`。
   **跨文件的落点先保留**：Calibre 把全书注释集中到"注释"一章，引用和落点在两个
   xhtml 里；单篇解析看不见对方，只有全书锚点表建好才能裁决 → `_finalize_refs()`
   在 `read_epub` 组装完 Book 后跑一遍，找不到落点的把 `label` 还原回正文（不留死链接）。
   例外：`note` 段开头（偏移 0）的那条反向链接直接丢掉 —— 它是注释自己的编号，
   正文那边已有指过来的链接，留着就是注释开头的多余 `[1]`。
3. **渲出去（掌阅弹注）**：注文写进注标图的属性，不再排成注释段落。

   ```html
   <img class="zhangyue-footnote" src="../Images/note.png" alt="注" zy-footnote="注文"/>
   ```

   尺寸只写在样式表 `img.zhangyue-footnote` 里，标签上不挂 `style`、也不写
   `width` / `height` 属性：几百个注标各带一份内联值，改一次要重排全文，两份值还
   会漂。盒子不带 `padding` —— 圆牌周围那圈字面空白已经够，套一层内边距只会把图
   缩小、把占位加宽。
   掌阅只认这套私有标记 —— 它不认 `epub:type`，标准写法的 `<a epub:type="noteref">`
   在它手里只是一条普通跳转。而它给的正好是这本书要的效果：注文在属性里，
   正文里一个字都不留，不必指望阅读器去"隐藏"注释块。三条代价，选它之前都认过：
   注标必须是图片（跟着包走的是 `huoban/assets/note.png`，见 `docs/design-assets.md`）；
   注文只能纯文本、不分段（掌阅弹窗只显示第一段）；除掌阅系之外点了没反应。
   另外 `zy-footnote` 不在 HTML5 属性表里，EPUBCheck 会判它不合法 —— 掌阅自家的书
   同样如此，这不是写错了。

   **注文从哪儿来**：渲之前先建全书的"锚点 → 注文"表，跨章的注释照样取得到；
   被注码指到的注释段随之从正文里拿掉，否则同一段注文会印两遍。没有注码指到的
   （TXT 清洗出来的按语、丢了注码的孤儿注）照旧成组排在章末 —— 藏起一段没人能
   打开的文字等于删字。注标图读不到或 PNG 签名无效时，整条路退回旧做法（`<a class="noteref">` +
   `<p class="note" epub:type="footnote">`），既不藏也不丢，并报一条警告。

   **重排读回来**时认 `img.zhangyue-footnote[zy-footnote]`，把注文存进 `refs[].text`
   （这类引用没有落点，文字跟着引用走）；再打包又是一张注标，回环是个不动点。

   **注标写在章标题里**（`<h1>作者生平述要<img class="zhangyue-footnote" …></h1>`）
   是另一种位置：标题块因为"与目录同名"被剔掉时，注码跟着整块消失。因此 schema v5
   给 `Chapter` 加了 `refs`（格式同 `Paragraph.refs`，偏移相对 `title`），导入时把
   被剔标题块上的引用存进去，打包时按同一偏移写回 `<h1>` —— 位置与源书一致。
   标题不是段落，遍历段落的那几处（注释账、锚点清理、死链裁决）都要单独算上它：
   `_iter_book_refs` 一并产出正文与标题的引用，`_finalize_refs` / `_drop_unreferenced_anchors`
   也对 `Chapter.refs` 走一遍。偏移存进 JSON 前用 `model.fit_refs` 收进标题长度 ——
   目录标题常比正文标题短（「第一章」对「第一章　劫后梦醒」），不收就会渲不出来，
   而注文已经搬走，等于丢注。前言没有章节实体可挂，退化成把注码挪进正文第一段。

**导入收尾：清理未被 `refs` 指向的 id。** Kobo / Calibre 出的书常在段落外套一层
`<span id="kobo.12.3">`（记阅读位置用），版式容器上还可能挂着 `book-columns`。
解析器会把这些 id 收为 `Paragraph.anchor`，一本 820 KB 的书能攒下 2500 多个。
当前章节树只有 `refs` 消费锚点，本项目生成的 nav / ncx 也只指向文件，因此在
`_finalize_refs()` 完成引用筛选后调用 `_drop_unreferenced_anchors()`，清除未被保留的
`Paragraph.refs` 或单元格 `refs` 指向的锚点；已展平为普通文字的其他 `<a>` 不算保留依据。
这样能避免合并分片时产生同文件重复 id（Kobo 按源文件重新编号，合并后 3 个
`kobo.2.1` 会触发 EPUBCheck 的 RSC-005），样本正文也减少 37 KB。判据与 id 的命名无关：
注释段的 id 自己不带 href，但只要正文注码的 `refs` 指向它，就必须保留。
表格段自己的 id 也要渲到 `<table>` 上，否则"见表三"这类引用会在打包后落空。

**为什么 note 段落渲成 `<p class="note">` 而不是 `<note>`**：`_ELEMENT_BY_KIND` 的第二项
才是 class，tag 必须是合法 xhtml 元素。同一类错误曾出现在书名页短行上
（渲成 `<front-title>`，回读时被当成行内文本吞进相邻段落，死灵之书回环 4505→4491 段），
已修正为 `<p class="front-title">`。

### 章节切分

- **章节边界的权威来源是 NCX / nav**，不是正文里的标题文字。
- **目录深度与标题样式分开保存**：有目录的 EPUB 将原目录深度写进章节树的可选字段
  `Chapter.toc_depth`，存盘和重新打包后仍保留父子关系；`level` 继续决定卷章排版。
  嵌套分组结束后，独立条目可以回到顶层，多层子目录也照原结构输出到 nav 与 NCX。
  没有该字段的旧章节树和 TXT，仍按卷章约定生成目录；重新序列化旧树不补写目录深度。
- **缺失锚点的定位**：有效锚点优先。目录项没写片段、或片段在文档里找不到时，先在相邻
  两个已知位置之间找唯一的同名标题块；找不到或有重名才退回均分，且不越过这段区间。
- 宰执天下：2250 个 navPoint，深度分布 `{0:1, 1:10, 2:2240}` —— 第 1 层 10 个是「制作说明 / 代序 /
  内容简介 + 7 个卷标题」，第 2 层 2240 个是章。映射：卷 → `Chapter.level=2`，章 → `level=1`。
- **分片合并（Q4 定案：合并，按「相邻 + 同主干」）**。宰执天下实测：2250 个 navPoint 里 2240 个是章，
  七卷 —— 前六卷每卷只有 48 个章号但条目 136~613 条（每章被切成 2~80 片，最多的一章「第四十八章
  时来忽睹红日低」切了 80 片），第七卷 329 章几乎不切片。**两种编排并存**，所以任何全局规则都不成立：

  | 做法 | 结果 | 判定 |
  |---|---|---|
  | 不合并 | 2240 章 | 目录满屏（上）（下）（一）（二） |
  | 按章号合并 | 617 章 | **错**：同一卷「第四十八章」出现 14 次但标题全不同，按号会把无关内容粘一起 |
  | 按「相邻 + 同主干」合并 | **620 章** | 对。285 组被合并，620 个主干无一重名，零歧义 |

  主干判据：去掉尾部 `（上）（中）（下）（全）（续）（一）…（十一）` 后相等，**且必须相邻**；
  有显式目录深度时还必须深度相同，不能把分组内的末项与分组外的同名独立条目合并。
  不相邻的同名不合并（实测主干重复数 0）。合并后章节树是 620 章，正文里不留分片标记。
  报告里必须报一行「合并 285 组：2240 片 → 620 章」（改了什么要看得见）。

  这条不是宰执天下独有：**多看/掌阅系的制作工具普遍这么切片**，所以它是导入器的默认行为，不做开关。
- **隐藏标题**：`<h1 style="display:none">内容简介</h1>` 不识别就会把「内容简介」当章节名。
- 标题有四种形态，含 `<h2 class="head"><b>第一章</b><br/> 劫后梦醒世事更</h2>`；
  卷标题把完整标题存在 `title` 属性里、内部用 `div`+`span` 拆行：
  `<h1 class="vol-title" title="第一卷 初六之卷——塞上枕戈"><div><span>初六之卷</span><br/> 塞上枕戈</div></h1>`。
- 前附（版权页、扉页、序、译序、制作说明）收在一条「前附（卷）」下；原目录里的每个条目
  是它的子章，保留原标题与目录入口。只有目录之外、位于首章前的零散内容才留在
  `front_matter`，打包时作为前附卷的卷首页内容。目录页丢弃。
  「序」按两族分开判：**结构标记**（序章、序篇、序卷、序部、序幕、序曲、序诗、序歌、序场、序回、
  序奏、序乐、序集，以及序列、序号、序数、序盘、序战、序论、序说）是正文章节；**序跋**
  （序、序一、序言、自序、代序、译序、推荐序、总序、小序、第二版序一类）才是前附。
  判字数不行：序曲比序言还短，按长度挡会把整首序曲吞进前附（记在 `todo/0.3.1.md`）。
  反方向同样只认列举：秩序、失序、乱序、程序 是两字的正文标题，不能按「以序结尾」一刀切。
  只判主干，冒号、破折号之后的副标题不参与（「自序：我为什么写这本书」）。

### 排版预设：多看式（Q3 定案）

死灵之书那套是一整本书的设计，做成预设 `duokan`，靠 CSS 变量与现有预设并存：

| 元素 | 值 |
|---|---|
| 正文 | 宋体，首行缩进 2em，行高 1.5，段距 0.6em，`text-justify: inter-ideograph` |
| 章标题 | 方正大标宋 1.15rem，居中，上下 2em，深红棕 `#591c14` |
| 英文副题 | 紧跟章标题下方，上边距 **-1.5em**（贴上去） |
| 引文 | 仿宋 0.96em，行高 1.6，左缩进 1em |
| 译者署名 | 右对齐，楷体 0.96em |
| 创作背景 | 左对齐，仿宋 0.96em，前面一条 1px 灰线 |
| 脚注 | 楷体 0.95em，行高 1.6 |
| 篇分隔页 | 深红棕 `#591c14` 满版 + 边框纹样，标题金色 `#ecb957`，上边距 30% |

注意 `-1.5em` 这个负边距：多看的英文副题是「贴」在中文标题下沿的，不是另起一段。
纯 CSS 能做到，但顺序必须保证 `h2` 紧跟 `p.sub`。

### 改动清单

| 文件 | 改动 |
|---|---|
| `huoban/epubread.py` | **新增约 800 行**：`read_epub(path, image_dir=...)` → `Book` + 图片落盘 |
| `huoban/model.py:39` | `PARAGRAPH_KINDS` 加 `"image"` |
| `huoban/model.py:42-52` | `Paragraph` 加 `caption`/`width`/`height` 三个带默认值的字段 |
| `huoban/model.py:34` `:298-332` | `SCHEMA_VERSION` 1→2；`from_dict` 接受 `{1,2}` |
| `huoban/model.py:448` | `validate()` 加图片文件名白名单与 caption 归属检查 |
| `huoban/model.py:506` | `stats()` 跳过 `image` 段 |
| `huoban/epub.py:218` | `_render_paragraphs` 输出 `<figure><img/><figcaption/></figure>`，按宽高比出档位 class |
| `huoban/epub.py:733-755` | `_opf_doc` 加章节内图片的 manifest 条目 |
| `huoban/epub.py:1276` | `build_epub` 新增 `image_dir=` 参数 |
| `huoban/epub.py:1384-1406` | entries 顺序里插图片（deflate，跟在封面图之后） |
| `huoban/epub.py` `_load_chapter_images`/`_zip_bytes` | 2026-10-28：图片**只验文件头**就登记路径，真正读整张推迟到拼包时逐张进行 |
| `huoban/cli.py` | 新增 `reflow` 子命令（约 60 行） |

技术选择（已定，不再讨论）：用 `html.parser.HTMLParser` 而非 ElementTree —— 真实 EPUB 大量不规范，
ElementTree 遇错整棵树炸掉；且 HTMLParser 是标准库。图片落盘不落内存 —— 200 MB 的书不能撑爆内存。
同一条原则 2026-10-28 也落到了打包侧：章节插图不再一次性读进 dict，而是拼包时逐张读、写完即放手，
30 MB 不可压缩图片包的 tracemalloc 峰值 65.1 MB → 36.1 MB，产物 sha256 一字节没变
（分块喂 deflate 与一次性喂产出同一条流）；剩余峰值是 zip 缓冲 + `getvalue()` 的整份复制，
那是 `EpubResult.data: bytes` 这条契约的固有代价。

### 验收

5 本真实 EPUB 跑通（含 1 本带真插图、1 本 EPUB2、1 本 Calibre 转出、1 本破损）；
章数与原书 nav 条目一致；打包出的图片数与 OPF manifest 图片条目一致；
装饰图 0 张进入正文；`--no-fonts` 打包逐字节可复现；旧 v1 章节树读入后重新序列化字节不变。

工作量约 900–1000 行，大头在容错解析与 HTML 块级 → 段落映射。

### 349 本真池跑出来的两个静默缺陷（2026-10-28）

两条都不是"导入会失败"，而是"导入成功但结果不对" —— 这类问题只有把样本量从
1 本提到几百本才会现形，所以这一节记的是**判据**，不是代码。

**缺陷 A：`<p>` 写的章标题回声进正文。**
TXT 改出来的 EPUB 十有八九把章标题写成 `<p>` 而不是 `<h1>`。
`_drop_duplicate_heading` 原来只检查 heading 块，于是每一章正文里都自带一段与目录
逐字相同的标题，成品就是"h1 章标题 + 一模一样的正文段"上下贴着（合成样本里 28 本
全中；真池 346 本里命中 **21 本**，最多一本 177 段）。
修法是在原规则前面加一条更严的：**章首第一个非空文本块，强归一后完全等于目录标题 → 删**。
只认章首、只认完全相等，所以吃不掉正常句子。
取证：逐段核对 21 本里被删的每一段是否等于该章标题 —— **454 段全部等于，0 段例外**
（`backups/epub-corpus-20261028/verify_dedup.py`）。字数最多的一本掉 2.98%，是标题行的长度 × 章数。

**缺陷 B：一个文档被多个目录节点共享时，文档开头漏进上一章。**
`_split_positions` 的均分兜底按 `run+1` 段切，第一个节点从"让出开头一段"开始算。
那一段不掉进本节点、也不掉进前言，而是由 `_emit(items[:positions[0]])` 掉进
**上一章的尾巴**。真池 194 本里命中 **414 次**，绝大多数只漏 1 段（通常就是章标题那一行）。
改成：这一段是文档开头（前面没有已知锚点）时按 `run` 段切，首节点从 0 算起。
命中数 414 → **0**（`probe_split_leak.py`，只给 `_split_positions` 装只读探针，不改产物）。

**已知代价（如实记，没修）**：B 修好后，"这条目录条目是目录页、整段丢弃"那条**老**分支
会连带吞掉它所在文档的第一段——真池 8 本技术文档共 28 段（1–23 字的节标题）。
`toc_dropped` 计数前后一致，说明这是既有行为被放宽一格，不是新缺陷：这些书本来就是
整本塞在一个 xhtml 里、锚点大面积丢失的形态。要修得先回答"目录页节点该不该吞掉文档开头"，
本轮没定这个判据，所以不动。

**判据小结**：导入这条线的验收不能只看"跑通了没"。要同时看
①账单数 = 磁盘文件数、②章节树引用的图必然在盘上、③回环第 2/3 遍逐段相同、
④回环不丢段、⑤**每一段的删除都能说出它等于什么** —— ⑤ 是这一轮新加的，
因为 A、B 两个缺陷都恰好满足前四条却把内容放错了地方。
