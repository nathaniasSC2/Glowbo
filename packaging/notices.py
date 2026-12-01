"""Write THIRD-PARTY-NOTICES.txt for a release: every Python package frozen into the engine
and every Rust crate in the tray, with its license text.

    python packaging/notices.py <out file>     (run with the build venv's Python)
"""

from __future__ import annotations

import importlib.metadata as md
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_ONLY = {"pip", "setuptools", "wheel", "pyinstaller", "pyinstaller-hooks-contrib", "altgraph", "pefile",
              "packaging", "pywin32-ctypes"}  # tools that build the engine but don't ship in it
LICENSE_NAMES = ("LICENSE", "LICENCE", "COPYING", "NOTICE", "AUTHORS")


def _texts(paths) -> list[str]:
    out = []
    for p in paths:
        try:
            out.append(Path(p).read_text("utf-8", errors="replace").strip())
        except OSError:
            pass
    return out


def python_parts() -> list[tuple[str, str, list[str]]]:
    v = sys.version_info
    parts = [(f"Python {v.major}.{v.minor}.{v.micro} (the runtime)", "PSF-2.0",
              _texts([Path(sys.base_prefix) / "LICENSE.txt"])),
             ("PyInstaller bootloader", "GPL-2.0 with the bootloader exception, which allows any license for the "
              "frozen program", [])]
    for d in sorted(md.distributions(), key=lambda d: d.metadata["Name"].lower()):
        name = d.metadata["Name"]
        if name.lower() in BUILD_ONLY:
            continue
        lic = d.metadata.get("License-Expression") or next(
            (c.split(" :: ")[-1] for c in d.metadata.get_all("Classifier") or [] if c.startswith("License")),
            (d.metadata.get("License") or "see below").splitlines()[0])
        files = [d.locate_file(f) for f in d.files or [] if any(k in f.name.upper() for k in LICENSE_NAMES)]
        parts.append((f"{name} {d.version} (Python)", lic, _texts(files)))
    return parts


def rust_parts() -> list[tuple[str, str, list[str]]]:
    meta = json.loads(subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked", "--manifest-path", str(ROOT / "tray/Cargo.toml"),
         "--filter-platform", "x86_64-pc-windows-msvc"],
        check=True, capture_output=True, text=True).stdout)
    used = {n["id"] for n in meta["resolve"]["nodes"]}
    parts = []
    for p in sorted(meta["packages"], key=lambda p: p["name"]):
        if p["id"] not in used or p["source"] is None:  # the tray itself is Glowbo
            continue
        folder = Path(p["manifest_path"]).parent
        files = sorted(f for f in folder.iterdir() if f.is_file() and f.name.upper().startswith(LICENSE_NAMES))
        parts.append((f"{p['name']} {p['version']} (Rust)", p.get("license") or "see below", _texts(files)))
    return parts


def main() -> None:
    out = Path(sys.argv[1])
    parts = python_parts() + rust_parts()
    lines = ["Glowbo is MIT licensed (see LICENSE). It includes the following third-party software.", ""]
    lines += [f"  {name}: {lic}" for name, lic, _ in parts]
    for name, lic, texts in parts:
        lines += ["", "=" * 78, f"{name}: {lic}", "=" * 78]
        lines += texts or ["(no license file shipped with the package; see its license above)"]
    out.write_text("\n".join(lines) + "\n", "utf-8")
    print(f"wrote {out} ({len(parts)} components)")


if __name__ == "__main__":
    main()
