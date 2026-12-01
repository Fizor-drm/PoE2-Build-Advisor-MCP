"""Explicit installation of the matching PoB2 data, LuaJIT and headless wrapper."""

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

COMMIT = "7d6f530cbdab20389ff8bc6ba97a37ac27f74e41"
REPO = "PathOfBuildingCommunity/PathOfBuilding-PoE2"
ZIP_URL = f"https://github.com/{REPO}/releases/download/v0.23.1/PathOfBuildingCommunity-PoE2-Portable.zip"
ZIP_SHA = "7e190d3b66191b09416a9cd4d12394d37df374d6d6e59ab4f2366f3d9e81baf7"
WRAPPER_URL = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/src/HeadlessWrapper.lua"
WRAPPER_SHA = "39b47bc372ae2a96e8d719b1ae2a0c778218f2144b5225253cab0a1c0d9dfc63".lower()


def runtime_dir() -> Path:
    override = os.getenv("POE2_ADVISOR_POB2")
    return Path(override).resolve() if override else Path.home() / ".cache" / "poe2-advisor" / "pob2" / COMMIT


def download(url: str, path: Path) -> None:
    with urlopen(url, timeout=60) as source, path.open("wb") as dest:
        shutil.copyfileobj(source, dest)


def verify(path: Path, expected: str) -> None:
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected:
            raise ValueError(f"Checksum mismatch for {path.name}")


def install(archive: Path | None) -> Path:
    dest = runtime_dir()
    marker = dest / "advisor-runtime.txt"
    if marker.is_file() and marker.read_text().strip() == COMMIT:
        return dest
    if dest.exists():
        raise ValueError(f"Target already exists: {dest}. Choose an empty POE2_ADVISOR_POB2 path.")
    if sys.platform != "win32":
        raise ValueError(
            "Set POE2_ADVISOR_POB2 to the pinned checkout's src directory and install LuaJIT 2.1 and lua-utf8."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as staging:
        temp = Path(staging)
        if archive is None:
            archive = temp / "portable.zip"
            download(ZIP_URL, archive)
        verify(archive, ZIP_SHA)
        files = temp / "runtime"
        with ZipFile(archive) as package:
            package.extractall(files)
        wrapper = files / "HeadlessWrapper.lua"
        download(WRAPPER_URL, wrapper)
        verify(wrapper, WRAPPER_SHA)
        (files / "advisor-runtime.txt").write_text(COMMIT, encoding="ascii")
        files.rename(dest)
    return dest


def setup_cli() -> None:
    parser = argparse.ArgumentParser(prog="poe2-advisor setup")
    parser.add_argument("runtime", choices=["pob2"])
    parser.add_argument("--archive", type=Path, help="Use a local copy of the official v0.23.1 portable ZIP.")
    args = parser.parse_args(sys.argv[2:])
    try:
        print(install(args.archive))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
