# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec：huoban 桌面版（onedir）。

为什么 onedir 不用 onefile（见 `docs/gui-design.md` 的「目标与边界」一节那张决策表）：onefile 每次启动都要把几十 MB 解压到
`%TEMP%`（很多人那儿的 TEMP 还在慢盘或内存盘上），解压慢、还多一份重复占用。
onedir 首次启动直接把 exe 交给用户，启动快、目录里能看到 `_internal` 是什么。

构建（在项目根下）：

    python -m PyInstaller build/gui.spec --noconfirm --clean

产物：`dist/huoban/huoban.exe`（GUI 无控制台）+ 同目录 `_internal/`。
"""

from pathlib import Path
import sys

from PyInstaller.utils.hooks import collect_data_files

# SPECPATH 是 spec 文件所在目录（即 build/），项目根是它的上一级。
# 踩过：这里多写一层 `.parent` 会指到项目的上一级，
# PyInstaller 随之报 script '<上一级>/gui/launcher.py' not found。
ROOT = Path(SPECPATH).resolve().parent         # 项目根
sys.path.insert(0, str(Path(SPECPATH).resolve()))
from release_assets import require_release_assets  # noqa: E402

require_release_assets(ROOT)

GUI = ROOT / "gui"
PKG = ROOT / "huoban"

# 方案把 gui/ 与 huoban/ 都按"包"收进去，而不是只收 ui.html：
# app.py 用 `_resource()` 在 `sys._MEIPASS/gui/assets` 下找图标，ui.html 也从
# 同一处读。整包收进来最省心，代价只多几十 KB（assets 的 4 个图标 ~930KB）。
datas = [
    (str(ROOT / "LICENSE"), "."),
    (str(ROOT / "build" / "licenses"), "licenses"),
    (str(GUI / "ui.html"), "gui"),
    (str(GUI / "assets"), "gui/assets"),
]

# 打包进电子书的资产（huoban/assets/）：epub.py 用 `__file__` 找同目录的
# assets/，冻结后在 `_MEIPASS/huoban/assets` —— 正是这里的 target。缺了它，
# exe 里打出来的书注码处是裂图（库层会报警告并退回注释排在正文里的老做法）。
_PKG_ASSETS = PKG / "assets"
if _PKG_ASSETS.is_dir():
    datas.append((str(_PKG_ASSETS), "huoban/assets"))

# 发行包必须带齐三份字库；缺一份就在 spec 阶段失败，不能悄悄退回系统字体。
# 源码运行仍由 huoban/fonts.py 自行回退，不受这里影响。
_FONTS = ROOT / "fonts"
datas.append((str(_FONTS), "fonts"))

# 字体许可证原文必须跟字库一起进 _internal/fonts/。README.md 是地图，不进包。
_LICENSES = ROOT / "docs" / "licenses"
datas.append((str(_LICENSES / "*.txt"), "fonts"))

# webview 的 WebView2 平台层是**动态导入**的（webview/platforms/__init__.py 里
# 按 os.name 挑），静态分析看不到，必须显式点名，否则打出来的 exe 一启动就
# 报 `platforms not found`。
hiddenimports = [
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
]

# PyInstaller 自带 webview 的 hook（webview/__pyinstaller），但不同版本覆盖
# 面不一样，这里再显式收一份 js 资源兜底 —— 缺了它窗口能开但 API 桥不工作。
datas += collect_data_files("webview")

# Pillow 的插件会拖进一堆 Tk/Qt 相关的东西。封面只用 PNG/JPEG 编解码，
# 明确排除加速包不会影响功能，但能把打包体积砍下来一大截。
excludes = [
    "tkinter",
    "unittest",
    "pydoc_data",
    "PyQt5",
    "PySide2",
    "PySide6",
    "matplotlib",
    "numpy",
    "pytest",
    # 本项目不用 pkg_resources / setuptools。新版 setuptools（>=71）不再把
    # jaraco 等 vendored 包塞进 pkg_resources，而 PyInstaller 的运行时钩子
    # pyi_rth_pkgres 仍会导入它 —— 打出来的 exe 一启动就 ImportError；
    # 窗口版会因此弹一个错误对话框、看起来像卡死（0.4.1 CI 就挂在这）。
    # 排除掉：既去掉了这个启动依赖，也让包小一点。
    "pkg_resources",
    "pkg_resources.extern",
    "setuptools",
]

block_cipher = None

a = Analysis(
    [str(ROOT / "gui" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="huoban",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # UPX 会把 exe 报成可疑文件，个人自用也犯不上
    console=False,      # 双击不弹黑框；调错看 build/dist 里的日志
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(GUI / "assets" / "huoban.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="huoban",
)

