# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包脚本：onedir 绿色版，产出 dist/yeccsh/yeccsh.exe。

在仓库根目录执行：
    pyinstaller build/yeccsh.spec --noconfirm --clean

SPECPATH 是 PyInstaller 注入的变量（spec 文件所在目录），因此无论在哪个目录
调用，源码与资源都按仓库根相对定位。
"""
import importlib.util
import os

SPEC_DIR = SPECPATH  # noqa: F821  (PyInstaller 注入)
ROOT = os.path.dirname(SPEC_DIR)

# 运行时按需导入、静态分析容易漏掉的模块。用 find_spec 过滤，缺了可选依赖
# （例如没装 pywin32）也不会让构建失败，只会少收集对应模块。
_OPTIONAL_HIDDEN_IMPORTS = (
    # Telegram（MTProto）
    "telethon",
    "telethon.sync",
    "telethon.tl",
    "telethon.tl.functions",
    "telethon.tl.types",
    "telethon.extensions",
    # 知识库正文解析
    "pypdf",
    "pypdf._crypt_providers",
    "docx",
    "openpyxl",
    "openpyxl.cell._writer",
    "pptx",
    # Telegram 登录凭据加密（Windows DPAPI）
    "win32crypt",
    # 代理支持
    "python_socks",
    "python_socks.sync",
    "python_socks.async_",
    "socks",
)

hiddenimports = [
    name for name in _OPTIONAL_HIDDEN_IMPORTS
    if importlib.util.find_spec(name) is not None
]

# 测试代码不进发行版；wxauto/wxautox4 是可选组件（Plus 版商业授权，不能随包分发）
excludes = ["tests", "pytest", "pytest_qt", "_pytest",
            "wxauto", "wxauto4", "wxautox4"]

a = Analysis(
    [os.path.join(ROOT, "app.py")],
    pathex=[ROOT],
    binaries=[],
    datas=[
        (os.path.join(ROOT, "assets", "yeccsh.ico"), "assets"),
        # 首次运行提醒窗口里的 wxauto 授权说明图（原尺寸显示，不缩放）
        (os.path.join(ROOT, "assets", "wxauto_main_web.webp"), "assets"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="yeccsh",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ROOT, "assets", "yeccsh.ico"),
    version=os.path.join(SPEC_DIR, "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="yeccsh",
)
