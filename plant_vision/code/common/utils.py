"""通用工具：中文路径读写、控制台编码、报告与统计输出。"""

from __future__ import annotations

import csv
import json
import sys
import time
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np


def ensure_utf8_console() -> None:
    """Windows 控制台默认 GBK，统一切到 UTF-8 避免中文路径/表头乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def imread_unicode(path: str | Path) -> np.ndarray | None:
    """支持中文/空格路径的图片读取（cv2.imread 在 Windows 下不支持非 ASCII 路径）。"""
    import cv2

    file_path = Path(path)
    try:
        data = np.fromfile(str(file_path), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def imwrite_unicode(path: str | Path, image: np.ndarray) -> bool:
    """支持中文/空格路径的图片写入。"""
    import cv2

    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = file_path.suffix or ".jpg"
    ok, buffer = cv2.imencode(suffix, image)
    if not ok:
        return False
    buffer.tofile(str(file_path))
    return True


def write_json(path: str | Path, payload: object) -> Path:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return file_path


def write_csv(path: str | Path, header: Sequence[str], rows: Iterable[Sequence[object]]) -> Path:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for row in rows:
            writer.writerow(list(row))
    return file_path


def markdown_table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    lines = ["| " + " | ".join(str(item) for item in headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(item) for item in row) + " |")
    return "\n".join(lines)


def progress(items: Sequence, desc: str = "", enabled: bool = True):
    """优先使用 tqdm，未安装时退化为简单计数输出。"""
    if not enabled:
        return items
    try:
        from tqdm import tqdm
    except ImportError:
        return items

    return tqdm(items, desc=desc, unit="file", ncols=90)


def human_seconds(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


class Stopwatch:
    def __init__(self) -> None:
        self._start = time.perf_counter()

    @property
    def elapsed(self) -> float:
        return time.perf_counter() - self._start

    def reset(self) -> None:
        self._start = time.perf_counter()
