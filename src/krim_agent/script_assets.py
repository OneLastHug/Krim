"""按构建清单逐名注册按需加载脚本与样式，不公开资源目录。"""
from __future__ import annotations

import hashlib
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from krim_agent.contracts import parse_json

SCRIPT_MANIFEST_FILENAME = "script-manifest.json"
STYLE_MANIFEST_FILENAME = "style-manifest.json"
_SCRIPT_PATH = re.compile(r"assets/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.js\Z")
_STYLE_PATH = re.compile(r"assets/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.css\Z")
_HASHED_ASSET = re.compile(
    r"assets/(?:fonts/)?[A-Za-z0-9][A-Za-z0-9._-]*-[A-Za-z0-9_-]{6,64}\.(?:js|css|woff2)\Z"
)
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_MANIFEST = 65536
_MAX_SCRIPT = 32 * 1024 * 1024
_MAX_STYLE = 16 * 1024 * 1024


@dataclass(frozen=True)
class ScriptAsset:
    path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class StyleAsset:
    path: str
    size_bytes: int
    sha256: str


def is_content_hashed_asset(path: str) -> bool:
    """Return True when a manifest-verified asset filename carries a content hash."""
    return bool(_HASHED_ASSET.fullmatch(path))


def _regular(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if stat.S_ISLNK(info.st_mode) or not kind(info.st_mode):
        raise ValueError("静态资源必须是实际目录中的普通文件")


def _load_manifest_entries(
    root: Path,
    *,
    filename: str,
    field: str,
    path_pattern: re.Pattern[str],
    max_entries: int,
    max_bytes: int,
    label: str,
) -> tuple[tuple[str, int, str], ...]:
    root = Path(root)
    _regular(root, directory=True)
    manifest = root / filename
    try:
        info = manifest.lstat()
    except FileNotFoundError:
        return ()
    _regular(manifest)
    if info.st_size > _MAX_MANIFEST:
        raise ValueError(f"{label}清单过大")
    value = parse_json(manifest.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or set(value) != {"version", field}
        or type(value["version"]) is not int
        or value["version"] != 1
    ):
        raise ValueError(f"{label}清单版本或字段无效")
    rows = value[field]
    if not isinstance(rows, list) or len(rows) > max_entries:
        raise ValueError(f"{label}清单必须为有限列表")
    if rows:
        _regular(root / "assets", directory=True)
    entries: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "size_bytes", "sha256"}:
            raise ValueError(f"{label}清单条目字段无效")
        path, size, digest = row["path"], row["size_bytes"], row["sha256"]
        if (
            not isinstance(path, str)
            or not path_pattern.fullmatch(path)
            or ".." in path
            or path.casefold() in seen
            or type(size) is not int
            or not 0 < size <= max_bytes
            or not isinstance(digest, str)
            or not _DIGEST.fullmatch(digest)
        ):
            raise ValueError(f"{label}清单条目无效")
        seen.add(path.casefold())
        file = root / path
        _regular(file)
        if file.stat().st_size != size or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError(f"{label}资产与构建清单不符")
        entries.append((path, size, digest))
    return tuple(entries)


def load_script_assets(root: Path) -> tuple[ScriptAsset, ...]:
    """旧单bundle发行版可无清单；有清单时验证路径、长度、摘要。"""
    return tuple(
        ScriptAsset(path, size, digest)
        for path, size, digest in _load_manifest_entries(
            root,
            filename=SCRIPT_MANIFEST_FILENAME,
            field="scripts",
            path_pattern=_SCRIPT_PATH,
            max_entries=64,
            max_bytes=_MAX_SCRIPT,
            label="脚本",
        )
    )


def load_style_assets(root: Path) -> tuple[StyleAsset, ...]:
    """旧单bundle发行版可无清单；有清单时验证样式路径、长度、摘要。"""
    return tuple(
        StyleAsset(path, size, digest)
        for path, size, digest in _load_manifest_entries(
            root,
            filename=STYLE_MANIFEST_FILENAME,
            field="styles",
            path_pattern=_STYLE_PATH,
            max_entries=16,
            max_bytes=_MAX_STYLE,
            label="样式",
        )
    )
