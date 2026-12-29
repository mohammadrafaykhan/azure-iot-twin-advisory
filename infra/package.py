"""Zip the function app for a Flex Consumption remote build: ``python infra/package.py <repo> out.zip``.

The zip holds ``functions/`` at its root plus the shared ``twinloop`` package and the
DTDL ``models`` beside it, so the app imports the same code linectl uses. Entries use
forward slashes (Compress-Archive on Windows PowerShell 5.1 writes backslashes, which
Linux hosts do not treat as directories) and exclude caches and local settings.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

EXCLUDED_DIRS = {"__pycache__", ".venv", ".python_packages", ".pytest_cache"}
EXCLUDED_FILES = {"local.settings.json"}
EXCLUDED_SUFFIXES = {".pyc"}
REQUIRED = ("function_app.py", "host.json", "requirements.txt")
SHARED = ("twinloop", "models")


def _files(source: Path) -> list[Path]:
    return [
        path
        for path in sorted(source.rglob("*"))
        if path.is_file()
        and not EXCLUDED_DIRS.intersection(path.relative_to(source).parts)
        and path.name not in EXCLUDED_FILES
        and path.suffix not in EXCLUDED_SUFFIXES
    ]


def package(repo: Path, target: Path) -> list[str]:
    functions = repo / "functions"
    missing = [name for name in REQUIRED if not (functions / name).is_file()]
    missing += [name for name in SHARED if not (repo / name).is_dir()]
    if missing:
        raise FileNotFoundError(f"{repo} is missing {', '.join(missing)}")
    names: list[str] = []
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in _files(functions):
            name = path.relative_to(functions).as_posix()
            archive.write(path, name)
            names.append(name)
        for shared in SHARED:
            for path in _files(repo / shared):
                name = path.relative_to(repo).as_posix()
                archive.write(path, name)
                names.append(name)
    return names


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: python infra/package.py <repo-root> <output.zip>")
    files = package(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f"packaged {len(files)} files into {sys.argv[2]}")
