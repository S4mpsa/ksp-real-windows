#!/usr/bin/env python3
"""Compile src/*.cs into GameData/RealWindows/Plugins/RealWindows.dll.

    python3 tools/build.py [--ksp PATH] [--csc PATH] [--retooled]

Needs a KSP 1.12.5 install (its Managed assemblies are the only references, the
base class libraries included) and a C# compiler: the .NET SDK's Roslyn
(found through `dotnet`), or a `csc` on PATH (Mono). Python 3.8+, standard
library only; runs on Windows, macOS and Linux.

Builds against KSP 1.12.5 by default. That one DLL is the release: KSP 1.12.x
loads it, and so does KSP Retooled 1.13 (its ModRelinker rewrites mods built for
1.12 at load). Retooled installs are left out of the search, and refused with
--ksp or KSPDIR, unless --retooled is given; a 1.12.x other than 1.12.5 only
gets a warning. --retooled builds against a Retooled install instead, for
checking that the code still compiles there; such a DLL is not for release.

Where the KSP install comes from, first found wins:
  --ksp PATH, the KSPDIR environment variable, the path in tools/ksp-path.txt
  (one line, not in git: for a 1.12.5 install outside Steam), then every Steam
  library (Steam's libraryfolders.vdf) holding "Kerbal Space Program".
The compiler: --csc PATH (csc.dll or a csc executable), the CSC environment
variable, the newest .NET SDK, then csc on PATH.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "GameData" / "RealWindows" / "Plugins" / "RealWindows.dll"
RSP = ROOT / "tools" / "build.rsp"
GAME_FOLDER = "Kerbal Space Program"
LOCAL_PATH = ROOT / "tools" / "ksp-path.txt"
RELEASE_VERSION = "1.12.5"

# Where the managed assemblies sit inside a KSP install, per platform.
MANAGED = [
    "KSP_x64_Data/Managed",                       # Windows
    "KSP_Data/Managed",                           # Linux
    "KSP.app/Contents/Resources/Data/Managed",    # macOS
    "Contents/Resources/Data/Managed",            # macOS, --ksp pointing at KSP.app
]


def fail(msg):
    print("BUILD FAILED: " + msg)
    sys.exit(1)


# ---------------------------------------------------------------- KSP

def steam_roots():
    roots = []
    if sys.platform == "win32":
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for key in (r"Software\Valve\Steam", r"Software\WOW6432Node\Valve\Steam"):
                    try:
                        with winreg.OpenKey(hive, key) as k:
                            for name in ("SteamPath", "InstallPath"):
                                try:
                                    roots.append(Path(winreg.QueryValueEx(k, name)[0]))
                                except OSError:
                                    pass
                    except OSError:
                        pass
        except ImportError:
            pass
        roots.append(Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam")
    elif sys.platform == "darwin":
        roots.append(Path.home() / "Library/Application Support/Steam")
    else:
        roots += [Path.home() / ".steam/steam", Path.home() / ".local/share/Steam",
                  Path.home() / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]
    return roots


def steam_libraries():
    libs = []
    for root in steam_roots():
        if not root.is_dir():
            continue
        libs.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            text = vdf.read_text(encoding="utf-8", errors="replace")
            # new format: "path" "D:\\SteamLibrary"; old format: "1" "D:\\SteamLibrary".
            # The new format also has "<app id>" "<size>" pairs, so numbered keys
            # count only in a file without "path" keys, and only with a path value.
            found = re.findall(r'"path"\s+"([^"]+)"', text)
            if not found:
                found = re.findall(r'"\d+"\s+"([^"]*[/\\:][^"]*)"', text)
            for value in found:
                libs.append(Path(value.replace("\\\\", "\\")))
    seen, out = set(), []
    for lib in libs:
        key = str(lib).lower()
        if key not in seen:
            seen.add(key)
            out.append(lib)
    return out


def managed_dir(ksp):
    for rel in MANAGED:
        d = Path(ksp) / rel
        if (d / "Assembly-CSharp.dll").is_file():
            return d
    return None


def game_info(ksp):
    """(retooled, version, how it was told): what game this install is."""
    ksp = Path(ksp)
    marks = []
    if (ksp / ".retooled").exists():
        marks.append(".retooled file")
    m = managed_dir(ksp)
    if m is not None and (m / "UnityEngine.ManagedKernelModule.dll").is_file():
        marks.append("Unity 6 assemblies")
    branch = None
    build_id = ksp / "buildID64.txt"
    if not build_id.is_file():
        build_id = ksp / "buildID.txt"
    if build_id.is_file():
        bm = re.search(r"^Branch:\s*(\S+)", build_id.read_text(encoding="utf-8", errors="replace"), re.M)
        if bm:
            branch = bm.group(1)
            if branch.startswith("1.13"):
                marks.append("branch " + branch)
    version = None
    readme = ksp / "readme.txt"
    if readme.is_file():
        vm = re.search(r"^\s*Version\s+(\d+\.\d+\.\d+)", readme.read_text(encoding="utf-8", errors="replace"), re.M)
        if vm:
            version = vm.group(1)
    if marks:
        return True, branch or version, ", ".join(marks)
    return False, version, "readme.txt" if version else "no version found"


def accept(ksp, retooled, source):
    """True if the install suits this build; prints why not."""
    is_retooled, version, how = game_info(ksp)
    if is_retooled != retooled:
        if is_retooled:
            print("note: %s %s is KSP Retooled (%s): a release build needs KSP %s (or pass --retooled)"
                  % (source, ksp, how, RELEASE_VERSION))
        else:
            print("note: %s %s is not KSP Retooled (%s), but --retooled was given" % (source, ksp, how))
        return False
    if not retooled and version != RELEASE_VERSION:
        if version is None or not version.startswith("1.12."):
            print("note: %s %s is KSP %s, not %s" % (source, ksp, version or "of unknown version", RELEASE_VERSION))
            return False
        print("WARNING: %s %s is KSP %s; releases are built against %s" % (source, ksp, version, RELEASE_VERSION))
    return True


def find_ksp(arg, retooled):
    # given explicitly: that one or nothing
    for source, path in (("--ksp", arg), ("KSPDIR", os.environ.get("KSPDIR"))):
        if not path:
            continue
        if not managed_dir(path):
            fail("no KSP Managed folder under %s %s" % (source, path))
        if not accept(path, retooled, source):
            fail("%s points at the wrong game" % source)
        return Path(path)
    tried = []
    cands = []
    if LOCAL_PATH.is_file():
        line = LOCAL_PATH.read_text(encoding="utf-8", errors="replace").strip()
        if line:
            cands.append(("tools/ksp-path.txt", Path(line)))
    for lib in steam_libraries():
        cands.append(("Steam library", lib / "steamapps" / "common" / GAME_FOLDER))
    for source, cand in cands:
        tried.append(str(cand))
        if managed_dir(cand) and accept(cand, retooled, source):
            return cand
    want = "a KSP Retooled install" if retooled else "a KSP %s install" % RELEASE_VERSION
    fail("%s not found (looked in: %s). Pass --ksp PATH, set KSPDIR, or put the path in tools/ksp-path.txt."
         % (want, ", ".join(tried) or "no Steam libraries found"))


# ---------------------------------------------------------------- compiler

def version_key(v):
    return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v)]


def compiler_command(path):
    p = Path(path)
    if p.suffix.lower() == ".dll":
        dotnet = shutil.which("dotnet")
        if not dotnet:
            fail("csc.dll needs `dotnet` on PATH: " + path)
        return [dotnet, "exec", str(p)]
    return [str(p)]


def find_compiler(arg):
    for cand in [arg, os.environ.get("CSC")]:
        if cand:
            if not Path(cand).exists() and not shutil.which(cand):
                fail("compiler not found: " + cand)
            return compiler_command(shutil.which(cand) or cand)
    dotnet = shutil.which("dotnet")
    if dotnet:
        try:
            out = subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True).stdout
        except OSError:
            out = ""
        sdks = []
        for line in out.splitlines():
            m = re.match(r"\s*(\S+)\s+\[(.+)\]", line)
            if m:
                csc = Path(m.group(2)) / m.group(1) / "Roslyn" / "bincore" / "csc.dll"
                if csc.is_file():
                    sdks.append((version_key(m.group(1)), csc))
        if sdks:
            sdks.sort()
            return [dotnet, "exec", str(sdks[-1][1])]
    for name in ("csc", "csc.exe"):
        found = shutil.which(name)
        if found:
            return [found]
    fail("no C# compiler: install the .NET SDK (https://dotnet.microsoft.com) or Mono, or pass --csc")


# ---------------------------------------------------------------- build

def main():
    ap = argparse.ArgumentParser(description="Build RealWindows.dll")
    ap.add_argument("--ksp", help="KSP install folder (default: KSPDIR, tools/ksp-path.txt, then the Steam libraries)")
    ap.add_argument("--retooled", action="store_true",
                    help="build against a KSP Retooled 1.13 install (a compile check, not for release)")
    ap.add_argument("--csc", help="csc.dll or a csc executable (default: CSC, then the newest .NET SDK)")
    a = ap.parse_args()

    ksp = find_ksp(a.ksp, a.retooled)
    is_retooled, version, _ = game_info(ksp)
    managed = managed_dir(ksp)
    compiler = find_compiler(a.csc)
    sources = sorted((ROOT / "src").glob("*.cs"))
    if not sources:
        fail("no sources in src/")
    # Every managed assembly of the game, its own base class libraries included:
    # the code is compiled against exactly what it runs on.
    refs = sorted(managed.glob("*.dll"))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    opts = ["/nologo", "/target:library", "/langversion:7.3", "/nostdlib+",
            "/nowarn:CS0612,CS0618,CS1701,CS1702", "/optimize+", "/debug-", "/out:" + str(OUT)]
    lines = ['"%s"' % o for o in opts]
    lines += ['"/reference:%s"' % r for r in refs]
    lines += ['"%s"' % s for s in sources]
    RSP.write_text("\n".join(lines) + "\n", encoding="ascii")

    print("KSP:      %s (%s)" % (ksp, ("Retooled " if is_retooled else "") + (version or "version unknown")))
    print("compiler: " + " ".join(compiler))
    res = subprocess.run(compiler + ["@" + str(RSP)], capture_output=True, text=True)
    output = (res.stdout + res.stderr).strip().splitlines()
    for line in output[:80]:
        print(line)
    if res.returncode != 0:
        fail("compiler exit %d" % res.returncode)
    print("BUILD OK: %s (%d bytes)" % (OUT, OUT.stat().st_size))
    if is_retooled:
        print("WARNING: built against KSP Retooled: not for release. Rebuild without --retooled before packaging.")


if __name__ == "__main__":
    main()
