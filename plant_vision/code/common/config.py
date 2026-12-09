"""项目级配置：路径、类别与默认训练参数。

设计原则：
1. 路径不写死在代码里，优先通过环境变量 ``PITAYA_WORKSPACE`` 指定工作区，
   否则自动向上查找包含 ``yolo11n.pt`` 或数据集目录的父目录。
2. 类别顺序以 ``火龙果生长各阶段图片/classes.txt`` 为唯一来源，同时保留
   内置默认值，保证脚本单独拷贝到其他目录时仍可运行。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# 与 classes.txt 及 pitaya 数据集 labels 中的类别 ID 保持一致
CLASSES: tuple[str, ...] = ("squaring", "blooming", "fruiting", "fructescence")
CLASS_CN: dict[str, str] = {
    "squaring": "花蕾期",
    "blooming": "开花期",
    "fruiting": "结果期",
    "fructescence": "成熟期",
}
CLASS_COLORS: dict[str, str] = {
    "squaring": "#4C9AFF",
    "blooming": "#FF7A45",
    "fruiting": "#36CFC9",
    "fructescence": "#F5222D",
}

DATASET_DIR_NAME = "火龙果生长各阶段图片"
ORIGINAL_DIR_NAME = "images_original"

# 训练默认参数（RTX 3050 Laptop 4GB 显存下的保守取值）
DEFAULT_EPOCHS = 80
DEFAULT_IMGSZ = 640
DEFAULT_BATCH = 8
DEFAULT_PATIENCE = 20
DEFAULT_CLOSE_MOSAIC = 10


def _looks_like_workspace(path: Path) -> bool:
    return (path / DATASET_DIR_NAME).is_dir() or (path / "yolo11n.pt").is_file()


def find_workspace(explicit: str | Path | None = None) -> Path:
    """定位工作区根目录，支持命令行参数、环境变量与自动向上查找。"""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_value = os.environ.get("PITAYA_WORKSPACE")
    if env_value:
        return Path(env_value).expanduser().resolve()

    here = Path(__file__).resolve()
    for parent in here.parents:
        if _looks_like_workspace(parent):
            return parent
    # 兜底：outputs/code/common/config.py -> 工作区根目录
    return here.parents[5] if len(here.parents) > 5 else here.parent


def read_classes(classes_file: Path | None = None) -> list[str]:
    """读取 classes.txt（支持逗号或换行分隔），失败时退回内置类别。"""
    path = classes_file or (find_workspace() / DATASET_DIR_NAME / "classes.txt")
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return list(CLASSES)
    names = [item.strip() for chunk in raw.replace("\n", ",").split(",") for item in chunk.split(",")]
    names = [name for name in names if name]
    if not names:
        return list(CLASSES)
    if tuple(names) != CLASSES:
        print(f"[警告] classes.txt 顺序与内置类别不一致，以文件为准：{names}")
    return names


@dataclass(frozen=True)
class ProjectPaths:
    """集中管理全部输入/输出路径，避免各脚本各自拼接。"""

    workspace: Path
    deliverable_root: Path
    data_root: Path
    original_dir: Path
    dataset_dir: Path
    outputs_dir: Path
    work_dir: Path
    weights: Path
    test_image: Path
    runs_dir: Path
    code_dir: Path

    @classmethod
    def build(cls, workspace: str | Path | None = None) -> "ProjectPaths":
        ws = find_workspace(workspace)
        deliverable = Path(__file__).resolve().parents[3]  # .../pitaya-vision
        data_root = ws / DATASET_DIR_NAME
        return cls(
            workspace=ws,
            deliverable_root=deliverable,
            data_root=data_root,
            original_dir=data_root / ORIGINAL_DIR_NAME,
            dataset_dir=data_root / "pitaya",
            outputs_dir=deliverable / "outputs",
            work_dir=deliverable / "work",
            weights=ws / "yolo11n.pt",
            test_image=ws / "bus_person.jpg",
            runs_dir=ws / "runs" / "detect",
            code_dir=deliverable / "outputs" / "code",
        )

    def ensure(self, *dirs: Path) -> None:
        for directory in dirs:
            directory.mkdir(parents=True, exist_ok=True)


def get_paths(workspace: str | Path | None = None) -> ProjectPaths:
    return ProjectPaths.build(workspace)
