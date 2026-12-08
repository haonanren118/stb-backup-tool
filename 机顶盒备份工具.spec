# -*- mode: python ; coding: utf-8 -*-
# 打包配置：在仓库根目录执行
#   pyinstaller --noconfirm "机顶盒备份工具.spec"
import os

ROOT = os.path.abspath(SPECPATH)
BIN = os.path.join(ROOT, 'bin')

datas = [('app.ico', '.')]
if os.path.isdir(BIN):
    datas.append(('bin', 'bin'))

a = Analysis(
    [os.path.join(ROOT, 'stb_gui.py')],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=['winutil', 'stb_mcp', 'serial', 'serial.tools',
                   'serial.tools.list_ports', 'serial.serialwin32',
                   'serial.urlhandler', 'serial.urlhandler.protocol_hwgrep'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='机顶盒备份工具',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(ROOT, 'app.ico')] if os.path.exists(os.path.join(ROOT, 'app.ico')) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='机顶盒备份工具',
)