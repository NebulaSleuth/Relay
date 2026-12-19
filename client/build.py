#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""Build RELAYMGR.PRG, the relay manager on its own (relaymgr.s, which
includes relaymgr.inc), into build/.

    python build.py

Needs cc65's ca65 and ld65: on the PATH, or in the folder VICX_CC65 names
(as the VIC-X games' builds), default D:\\Repos\\TimeWarrior\\tools\\cc65\\bin.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILD = HERE / "build"
DEFAULT_CC65 = r"D:\Repos\TimeWarrior\tools\cc65\bin"


def tool(name):
    """The path of ca65 or ld65, or None."""
    folder = os.environ.get("VICX_CC65", DEFAULT_CC65)
    for cand in (Path(folder) / (name + ".exe"), Path(folder) / name):
        if cand.is_file():
            return str(cand)
    return shutil.which(name)


def build(defs=()):
    """build/relaymgr.prg (and its labels, relaymgr.lbl); returns the PRG's
    path. defs: extra ca65 symbols (NAME=VALUE)."""
    ca65, ld65 = tool("ca65"), tool("ld65")
    if not ca65 or not ld65:
        raise FileNotFoundError("ca65 and ld65 not found: set VICX_CC65 to cc65's bin folder")
    BUILD.mkdir(exist_ok=True)
    obj, prg = BUILD / "relaymgr.o", BUILD / "relaymgr.prg"
    args = [ca65, "-g", "-t", "none", "-I", str(HERE), "-o", str(obj), str(HERE / "relaymgr.s")]
    for d in defs:
        args[1:1] = ["-D", d]
    subprocess.run(args, check=True)
    subprocess.run([ld65, "-C", str(HERE / "prg.cfg"), "-o", str(prg), "-Ln", str(BUILD / "relaymgr.lbl"),
                    str(obj)], check=True)
    return prg


if __name__ == "__main__":
    try:
        p = build()
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        sys.exit(str(e))
    print(f"{p} ({p.stat().st_size} bytes)")
