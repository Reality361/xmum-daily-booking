# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

project = Path(SPECPATH)

analysis = Analysis(
    [str(project / "simple_gui_booking.py")],
    datas=[(str(project / "rooms.json"), ".")],
)
pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="XMUMSuperFastBook-3.8",
    console=False,
)
