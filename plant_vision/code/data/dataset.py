"""数据集检查与 YOLO 配置生成。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from common.config import CLASSES

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


@dataclass
class SplitStats:
    split: str
    images: int = 0
    labels: int = 0
    boxes: int = 0
    per_class: Counter = field(default_factory=Counter)
    missing_labels: list[str] = field(default_factory=list)
    extra_labels: list[str] = field(default_factory=list)
    invalid_lines: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "split": self.split,
            "images": self.images,
            "labels": self.labels,
            "boxes": self.boxes,
            "per_class": {CLASSES[i]: self.per_class.get(i, 0) for i in range(len(CLASSES))},
            "missing_labels": self.missing_labels,
            "extra_labels": self.extra_labels,
            "invalid_lines": self.invalid_lines,
        }


def inspect_split(dataset_dir: Path, split: str) -> SplitStats:
    stats = SplitStats(split)
    image_dir, label_dir = dataset_dir / split / "images", dataset_dir / split / "labels"
    images = {p.stem for p in image_dir.glob("*") if p.suffix.lower() in IMAGE_SUFFIXES} if image_dir.is_dir() else set()
    labels = {p.stem for p in label_dir.glob("*.txt")} if label_dir.is_dir() else set()
    stats.images, stats.labels = len(images), len(labels)
    stats.missing_labels = sorted(images - labels)
    stats.extra_labels = sorted(labels - images)

    for path in sorted(label_dir.glob("*.txt")) if label_dir.is_dir() else []:
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            try:
                class_id = int(parts[0])
                values = [float(value) for value in parts[1:]]
            except (ValueError, IndexError):
                stats.invalid_lines.append(f"{path.name}:{line_no}")
                continue
            if len(values) != 4 or class_id not in range(len(CLASSES)):
                stats.invalid_lines.append(f"{path.name}:{line_no}")
                continue
            stats.per_class[class_id] += 1
            stats.boxes += 1
    return stats


def inspect_dataset(dataset_dir: Path, splits: tuple[str, ...] = ("train", "val", "test")) -> dict[str, SplitStats]:
    return {split: inspect_split(dataset_dir, split) for split in splits}


def write_dataset_yaml(dataset_dir: Path, out_path: Path) -> Path:
    """生成使用绝对路径的运行时配置，避免相对路径随工作目录漂移。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    names = "\n".join(f"  {index}: {name}" for index, name in enumerate(CLASSES))
    content = (
        "# 由 data/dataset.py 自动生成（绝对路径，便于在任意工作目录运行）\n"
        f"path: {dataset_dir.resolve().as_posix()}\n"
        "train: train/images\n"
        "val: val/images\n"
        "test: test/images\n\n"
        f"names:\n{names}\n"
    )
    out_path.write_text(content, encoding="utf-8")
    return out_path
