"""Owner-selected deliveries only. Observe metadata without opening a document."""

import json
from pathlib import Path
import stat
import unicodedata

from .graph import _check, _directory, _ids


def _folder(home: Path, project: str, scope: str) -> Path:
    _ids(project, scope)
    root = Path(home)
    if ".." in root.parts:
        raise ValueError("运行目录不可包含上级路径。")
    return root.absolute() / "graph" / "projects" / project / "cases" / scope / "deliveries"


def prepare_folder(home: Path, project: str, scope: str) -> Path:
    """Explicit setup only. A missing folder during observation must stay missing."""
    path = _folder(home, project, scope)
    _directory(path)
    return path


def validate(names: list[str]) -> list[str]:
    """Keep exact spelling but reject ambiguous aliases across supported filesystems."""
    if type(names) is not list or not 1 <= len(names) <= 100:
        raise ValueError("请指定 1 到 100 个交付文件名。")
    seen = set()
    for name in names:
        if (type(name) is not str or not name or name[0] in ". " or name[-1] in ". "
                or ".." in name or any(not c.isalnum() and c not in " ._+-()（）" for c in name)
                or len(name.encode("utf-8")) > 255):
            raise ValueError("文件名须为单个普通名称，不能含路径、控制符或不支持的字符。")
        # Full-width spellings and superscript digits can alias Windows device names.
        normalized = unicodedata.normalize("NFKC", name).casefold()
        stem = normalized.partition(".")[0].rstrip()
        if stem in {"con", "prn", "aux", "nul"} or (
            len(stem) == 4 and stem[:3] in {"com", "lpt"} and stem[-1].isdigit()
        ):
            raise ValueError("交付文件名不能使用设备保留名。")
        if normalized in seen:
            raise ValueError("文件名重复或仅大小写、兼容字形不同。")
        seen.add(normalized)
    return names.copy()


def _require_folder(path: Path) -> tuple[int, int]:
    for part in (*reversed(path.parents), path):
        if not _check(part, directory=True):
            raise FileNotFoundError("交付目录缺失，无法判断交付状态。")
    info = path.lstat()
    return info.st_dev, info.st_ino


def snapshot(home: Path, project: str, scope: str, names: list[str]) -> str:
    """Only missing and zero-byte regular files count as absent."""
    allowed = validate(names)
    folder = _folder(home, project, scope)
    identity = _require_folder(folder)
    result = {}
    for name in allowed:
        try:
            info = (folder / name).lstat()
        except FileNotFoundError:
            result[name] = None
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError("交付物必须是独立普通文件，禁止链接、重解析点和特殊文件。")
        result[name] = [info.st_size, info.st_mtime_ns] if info.st_size else None
    if _require_folder(folder) != identity:
        raise ValueError("观测期间交付目录已更换，请重新核验。")
    return json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
