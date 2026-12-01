"""'Start with Windows': a shortcut in the user's Startup folder.

It runs the tray app (Glowbo.exe --hidden) when it's been built, since the tray starts
and watches the engine; otherwise the engine directly under pythonw (no console).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# Packaged build: <root>/engine/glowbo-engine.exe next to <root>/Glowbo.exe. Source checkout: the repo root.
FROZEN = bool(getattr(sys, "frozen", False))
ROOT = Path(sys.executable).resolve().parent.parent if FROZEN else Path(__file__).resolve().parent.parent
TRAY = ROOT / "Glowbo.exe"
LINK = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Glowbo.lnk"


def enabled() -> bool:
    return LINK.exists()


def enable() -> None:
    if TRAY.exists():
        target, args = TRAY, "--hidden"
    elif FROZEN:
        target, args = Path(sys.executable), "--no-browser"
    else:
        target = Path(sys.executable).with_name("pythonw.exe")
        if not target.exists():
            target = Path(sys.executable)
        args = "-m glowbo --no-browser"
    script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:NH_LINK);"
        "$s.TargetPath=$env:NH_TARGET;$s.Arguments=$env:NH_ARGS;"
        "$s.WorkingDirectory=$env:NH_ROOT;$s.Description='Glowbo lights';$s.Save()"
    )
    env = {**os.environ, "NH_LINK": str(LINK), "NH_TARGET": str(target), "NH_ARGS": args, "NH_ROOT": str(ROOT)}
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-Command", script], env=env, check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)


def disable() -> None:
    LINK.unlink(missing_ok=True)
