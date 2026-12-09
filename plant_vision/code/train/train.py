"""第 4 步：基于 pitaya 数据集微调 YOLO11n。

默认参数针对 RTX 3050 Laptop（4GB 显存）保守设置：
imgsz=640、batch=8、close_mosaic=10、patience=20。
若显存不足会自动减半 batch 重试。
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import (  # noqa: E402
    DEFAULT_BATCH,
    DEFAULT_CLOSE_MOSAIC,
    DEFAULT_EPOCHS,
    DEFAULT_IMGSZ,
    DEFAULT_PATIENCE,
    get_paths,
)
from common.utils import (  # noqa: E402
    ensure_utf8_console,
    human_seconds,
    markdown_table,
    write_csv,
    write_json,
)
from data.dataset import inspect_dataset, write_dataset_yaml  # noqa: E402

TRAIN_ARTIFACTS = ("results.png", "results.csv", "confusion_matrix.png", "confusion_matrix_normalized.png",
                   "PR_curve.png", "BoxPR_curve.png", "P_curve.png", "BoxP_curve.png",
                   "R_curve.png", "BoxR_curve.png", "F1_curve.png", "BoxF1_curve.png",
                   "labels.jpg", "val_batch0_pred.jpg")


def parse_args() -> argparse.Namespace:
    paths = get_paths()
    parser = argparse.ArgumentParser(description="火龙果生长阶段 YOLO11n 训练")
    parser.add_argument("--model", default=str(paths.weights))
    parser.add_argument("--data", default=None, help="数据集 yaml；缺省时自动生成绝对路径配置")
    parser.add_argument("--epochs", type=int, default=DEFAULT_EPOCHS)
    parser.add_argument("--imgsz", type=int, default=DEFAULT_IMGSZ)
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH)
    parser.add_argument("--patience", type=int, default=DEFAULT_PATIENCE)
    parser.add_argument("--close-mosaic", type=int, default=DEFAULT_CLOSE_MOSAIC)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--device", default="auto", help="auto / 0 / cpu")
    parser.add_argument("--project", default=None, help="默认工作区 runs/detect")
    parser.add_argument("--name", default="pitaya_yolo11n")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    return parser.parse_args()


def resolve_device(device: str):
    if device != "auto":
        return device
    import torch

    return 0 if torch.cuda.is_available() else "cpu"


def train_once(args: argparse.Namespace, data_yaml: Path, device, batch: int):
    from ultralytics import YOLO

    paths = get_paths()
    model = YOLO(str(Path(args.model).expanduser().resolve()))
    project = Path(args.project).expanduser().resolve() if args.project else paths.runs_dir
    print(f"[信息] 训练设备={device} batch={batch} imgsz={args.imgsz} epochs={args.epochs}")
    model.train(
        data=str(data_yaml),
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=batch,
        patience=args.patience,
        close_mosaic=args.close_mosaic,
        device=device,
        workers=args.workers,
        project=str(project),
        name=args.name,
        seed=args.seed,
        pretrained=True,
        cos_lr=True,
        plots=True,
        val=True,
        resume=args.resume,
        exist_ok=True,
        verbose=True,
    )
    return model


def main() -> int:
    ensure_utf8_console()
    args = parse_args()
    paths = get_paths()

    if not paths.dataset_dir.is_dir():
        print(f"[错误] 数据集不存在：{paths.dataset_dir}")
        return 2
    if not Path(args.model).is_file():
        print(f"[错误] 预训练权重不存在：{args.model}")
        return 2

    splits = inspect_dataset(paths.dataset_dir)
    print("[信息] 数据集检查：")
    for split, stats in splits.items():
        print(f"  {split:<5} images={stats.images:<4} labels={stats.labels:<4} boxes={stats.boxes:<4} "
              f"missing_labels={len(stats.missing_labels)} invalid={len(stats.invalid_lines)}")
    if splits["train"].images == 0:
        print("[错误] 训练集为空，终止。")
        return 2

    data_yaml = Path(args.data).expanduser().resolve() if args.data else (
        paths.work_dir / "dataset" / "pitaya_runtime.yaml"
    )
    write_dataset_yaml(paths.dataset_dir, data_yaml)
    print(f"[信息] 数据集配置：{data_yaml}")

    device = resolve_device(args.device)
    batch = args.batch
    started = time.perf_counter()
    while True:
        try:
            model = train_once(args, data_yaml, device, batch)
            break
        except RuntimeError as exc:
            message = str(exc).lower()
            if "out of memory" in message and batch > 2:
                batch = max(2, batch // 2)
                print(f"[警告] 显存不足，batch 降为 {batch} 重试……")
                continue
            raise

    elapsed = time.perf_counter() - started
    trainer = getattr(model, "trainer", None)
    save_dir = Path(trainer.save_dir) if trainer is not None else paths.runs_dir / args.name
    print(f"\n[完成] 训练耗时 {human_seconds(elapsed)}，产物目录：{save_dir}")

    metrics = dict(getattr(trainer, "metrics", None) or {}) if trainer is not None else {}
    summary = {
        "save_dir": str(save_dir),
        "elapsed_seconds": round(elapsed, 1),
        "epochs": args.epochs,
        "imgsz": args.imgsz,
        "batch": batch,
        "device": str(device),
        "close_mosaic": args.close_mosaic,
        "patience": args.patience,
        "data_yaml": str(data_yaml),
        "weights": str(save_dir / "weights" / "best.pt"),
        "metrics": {key: round(float(value), 5) for key, value in metrics.items() if isinstance(value, (int, float))},
        "dataset": {split: stats.as_dict() for split, stats in splits.items()},
    }
    report_dir = paths.outputs_dir / "03_training"
    report_dir.mkdir(parents=True, exist_ok=True)
    write_json(report_dir / "train_summary.json", summary)

    for name in TRAIN_ARTIFACTS:
        source = save_dir / name
        if source.is_file():
            shutil.copy2(source, report_dir / name)

    rows = [[key, f"{float(value):.5f}"] for key, value in summary["metrics"].items()]
    lines = [
        "# 训练结果汇总",
        "",
        f"- 训练产物：`{save_dir}`",
        f"- 最优权重：`{save_dir / 'weights' / 'best.pt'}`",
        f"- epochs={args.epochs}，imgsz={args.imgsz}，batch={batch}，device={device}，close_mosaic={args.close_mosaic}，patience={args.patience}",
        f"- 总耗时：{human_seconds(elapsed)}",
        "",
        markdown_table(["指标", "数值"], rows),
        "",
        "数据集划分：",
        "",
        markdown_table(
            ["split", "images", "labels", "boxes", "missing_labels"],
            [[split, s.images, s.labels, s.boxes, len(s.missing_labels)] for split, s in splits.items()],
        ),
        "",
    ]
    (report_dir / "train_summary.md").write_text("\n".join(lines), encoding="utf-8")
    write_csv(report_dir / "train_metrics.csv", ["metric", "value"], rows)
    print(f"[完成] 训练摘要：{report_dir / 'train_summary.md'}")

    import torch

    if torch.cuda.is_available():
        print(f"[信息] 峰值显存：{torch.cuda.max_memory_allocated() / 1024 ** 3:.2f} GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
