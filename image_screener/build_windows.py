"""Build a clean offline Windows bundle; never copy user data into a release."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import uuid
import zipfile


ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "image_screener"
PRODUCT_NAME = "拾图 · 绵绵有方"
AUTHOR = "李绵博"
TAGLINE = "绵绵用心，事事有方。"


def write_version_resource(destination: Path, version: str):
    """Create the Windows executable's version details from the release version."""
    numbers = tuple(int(part) for part in version.split(".")) + (0,)
    if any(part > 65535 for part in numbers):
        raise ValueError("Windows version components must be between 0 and 65535")
    details = {
        "CompanyName": AUTHOR,
        "FileDescription": PRODUCT_NAME + " · 本地图片筛选工具",
        "FileVersion": version,
        "InternalName": "ImageScreener",
        "LegalCopyright": "Copyright © " + AUTHOR,
        "OriginalFilename": "ImageScreener.exe",
        "ProductName": PRODUCT_NAME,
        "ProductVersion": version,
        "Comments": TAGLINE,
    }
    strings = ",\n".join(f"                    StringStruct({key!r}, {value!r})"
                          for key, value in details.items())
    destination.write_text(
        "# UTF-8\nVSVersionInfo(\n"
        f"  ffi=FixedFileInfo(filevers={numbers!r}, prodvers={numbers!r},\n"
        "    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),\n"
        "  kids=[StringFileInfo([StringTable('080404B0', [\n"
        + strings + "\n  ])]), VarFileInfo([VarStruct('Translation', [2052, 1200])])]\n)\n",
        encoding="utf-8")


def collect_licenses(destination: Path):
    destination.mkdir(parents=True)
    for name in ("Pillow", "PyInstaller"):
        distribution = metadata.distribution(name)
        for entry in distribution.files or []:
            path = distribution.locate_file(entry)
            if path.is_file() and ("license" in str(entry).lower() or path.name.lower().startswith(("copying", "notice"))):
                relative = Path(*[part for part in entry.parts if part not in ("..", ".")])
                target = destination / name / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
    base = Path(sys.base_prefix)
    python_license = base / "LICENSE.txt"
    if not python_license.is_file():
        raise RuntimeError("Python license file was not found")
    shutil.copy2(python_license, destination / "Python-LICENSE.txt")
    for name in ("tcl8.6", "tk8.6"):
        path = base / "tcl" / name / "license.terms"
        if not path.is_file():
            path = base / "tcl" / name / "license"
        if path.is_file():
            shutil.copy2(path, destination / (name + "-LICENSE.txt"))


def build(version="1.0.10"):
    if sys.platform != "win32" or platform.architecture()[0] != "64bit":
        raise RuntimeError("Build this release using 64-bit Python on Windows")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Use a numeric semantic version such as 1.0.0")
    for name in ("PyInstaller", "Pillow"):
        metadata.version(name)
    release_name = f"拾图_Windows免安装_v{version}"
    build_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    work = ROOT / ".build" / build_id
    raw = work / "raw"
    package = work / "package" / release_name
    output = ROOT / "releases" / f"Shitu_Windows_Portable_v{version}.zip"
    if output.exists():
        raise FileExistsError(f"Release already exists; choose a new version: {output}")
    work.mkdir(parents=True)
    icon = SOURCE / "static" / "brand" / "app-icon.ico"
    if not icon.is_file():
        raise FileNotFoundError(f"Application icon was not found: {icon}")
    version_resource = work / "windows-version.txt"
    write_version_resource(version_resource, version)
    environment = dict(os.environ)
    environment["PYINSTALLER_CONFIG_DIR"] = str(ROOT / ".build" / "cache")
    command = [sys.executable, "-m", "PyInstaller", "--onedir", "--console", "--noupx",
               "--name", "ImageScreener", "--distpath", str(raw),
               "--icon", str(icon), "--version-file", str(version_resource),
               "--workpath", str(work / "analysis"), "--specpath", str(work),
               "--add-data", f"{SOURCE / 'static'}:static", str(SOURCE / "server.py")]
    subprocess.run(command, cwd=ROOT, env=environment, check=True)
    shutil.copytree(raw / "ImageScreener", package)
    (package / "_internal" / "static" / "app-info.json").write_text(
        json.dumps({"version": version}, ensure_ascii=False, indent=2), encoding="utf-8")
    collect_licenses(package / "_internal" / "third_party_licenses")
    shutil.copy2(SOURCE / "交付使用说明.txt", package / "使用说明.txt")
    (package / "启动筛图工具.cmd").write_bytes(
        b'@echo off\r\ncd /d "%~dp0"\r\n"%~dp0ImageScreener.exe" %*\r\n'
        b'if errorlevel 1 (\r\n echo.\r\n echo Startup failed. See the message above.\r\n pause\r\n)\r\n')
    (package / "THIRD_PARTY_NOTICES.txt").write_text(
        "Image Screener bundles Python, Pillow, Tcl/Tk, and the PyInstaller bootloader.\n"
        "Full license and third-party notices are in _internal/third_party_licenses.\n"
        "Pillow third-party notices cover the bundled image libraries.\n"
        "PyInstaller includes an exception permitting distribution of bundled applications.\n"
        "No original image dataset, review database, or archived images are included.\n",
        encoding="utf-8")
    build_info = {"app_version": version, "product_name": PRODUCT_NAME,
                  "brand": "绵绵有方", "author": AUTHOR, "tagline": TAGLINE,
                  "platform": "Windows x64",
                  "python": platform.python_version(), "pillow": metadata.version("Pillow"),
                  "pyinstaller": metadata.version("PyInstaller"), "build_id": build_id}
    (package / "VERSION.json").write_text(json.dumps(build_info, ensure_ascii=False, indent=2), "utf-8")
    files = sorted(path for path in package.rglob("*") if path.is_file())
    forbidden = {"screener_data", "screened_out", "needs_review", "test_results", ".build-venv"}
    if any(forbidden.intersection(path.relative_to(package).parts) or path.suffix in {".sqlite3", ".db"} for path in files):
        raise RuntimeError("Unexpected user data found in release staging")
    output.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in files:
            archive.write(path, path.relative_to(package.parent))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix(".zip.sha256").write_text(digest + "  " + output.name + "\n", "utf-8")
    manifest = dict(build_info, zip=str(output), zip_bytes=output.stat().st_size,
                    sha256=digest, files=len(files), package=str(package))
    (work / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps(manifest, ensure_ascii=True), flush=True)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", default="1.0.10")
    build(parser.parse_args().version)
