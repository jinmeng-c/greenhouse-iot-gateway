"""第 4 步：独立测试集评估与指标汇总。

加载训练得到的最优权重，在 pitaya/test 上执行 model.val，
输出 mAP50 / mAP50-95 / Precision / Recall、逐类指标、混淆矩阵与 PR 曲线，
并汇总为 json/csv/md 三种格式，便于直接写入实验报告。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import CLASSES, get_paths  # noqa: E402
from common.utils import ensure_utf8_console, markdown_table, write_csv, write_json  # noqa: E402
from data.dataset import inspect_split, write_dataset_yaml  # noqa: E402

# 目标文件名 -> 可能的源文件名（ultralytics 8.4 检测任务曲线带 Box 前缀）
PLOT_FILES = {
    "confusion_matrix.png": ("confusion_matrix.png",),
    "confusion_matrix_normalized.png": ("confusion_matrix_normalized.png",),
    "PR_curve.png": ("PR_curve.png", "BoxPR_curve.png"),
    "P_curve.png": ("P_curve.png", "BoxP_curve.png"),
    "R_curve.png": ("R_curve.png", "BoxR_curve.png"),
    "F1_curve.png": ("F1_curve.png", "BoxF1_curve.png"),
    "val_batch0_pred.jpg": ("val_batch0_pred.jpg",),
    "val_batch0_labels.jpg": ("val_batch0_labels.jpg",),
}


def parse_args() -> argparse.Namespace:
    paths = get_paths()
    parser = argparse.ArgumentParser(description="火龙果生长阶段模型测试集评估")
    parser.add_argument("--weights", default=None, help="默认取 runs/detect/pitaya_yolo11n/weights/best.pt")
    parser.add_argument("--data", default=None, help="数据集 yaml；缺省自动生成")
    parser.add_argument("--split", default="test", choices=("test", "val", "train"))
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--conf", type=float, default=0.001, help="评估用置信度阈值（mAP 计算建议 0.001）")
    parser.add_argument("--iou", type=float, default=0.6, help="NMS IoU 阈值")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--train-run", default=None, help="训练产物目录，用于复制 results.png")
    parser.add_argument("--output-dir", default=None)
    return parser.parse_args()


def resolve_device(device: str):
    if device != "auto":
        return device
    import torch

    return 0 if torch.cuda.is_available() else "cpu"


def _as_list(value) -> list[float]:
    if value is None:
        return []
    try:
        return [float(item) for item in value]
    except TypeError:
        return [float(value)]


def collect_metrics(metrics) -> dict:
    box = metrics.box
    names = metrics.names if isinstance(metrics.names, dict) else {i: n for i, n in enumerate(metrics.names)}
    class_indices = [int(index) for index in getattr(box, "ap_class_index", range(len(CLASSES)))]
    maps = _as_list(getattr(box, "maps", None))
    ap50 = _as_list(getattr(box, "ap50", None))
    all_ap = getattr(box, "all_ap", None)
    if not ap50 and all_ap is not None:
        ap50 = [float(row[0]) for row in all_ap]
    if not maps and all_ap is not None:
        maps = [float(sum(row) / len(row)) for row in all_ap]
    precisions = _as_list(getattr(box, "p", None))
    recalls = _as_list(getattr(box, "r", None))

    per_class = []
    for position, class_id in enumerate(class_indices):
        per_class.append(
            {
                "class_id": class_id,
                "class_name": names.get(class_id, str(class_id)),
                "precision": round(precisions[position], 4) if position < len(precisions) else None,
                "recall": round(recalls[position], 4) if position < len(recalls) else None,
                "mAP50": round(ap50[position], 4) if position < len(ap50) else None,
                "mAP50-95": round(maps[position], 4) if position < len(maps) else None,
            }
        )

    results = {key: float(value) for key, value in (metrics.results_dict or {}).items()
               if isinstance(value, (int, float))}
    return {
        "overall": {
            "precision": round(float(getattr(box, "mp", 0.0)), 4),
            "recall": round(float(getattr(box, "mr", 0.0)), 4),
            "mAP50": round(float(getattr(box, "map50", 0.0)), 4),
            "mAP50-95": round(float(getattr(box, "map", 0.0)), 4),
        },
        "per_class": per_class,
        "raw": {key: round(value, 5) for key, value in results.items()},
    }


def _fmt(value, digits: int = 4) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def main() -> int:
    ensure_utf8_console()
    args = parse_args()
    paths = get_paths()
    weights = Path(args.weights).expanduser().resolve() if args.weights else (
        paths.runs_dir / "pitaya_yolo11n" / "weights" / "best.pt"
    )
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else paths.outputs_dir / "04_evaluation"
    output_dir.mkdir(parents=True, exist_ok=True)

    if not weights.is_file():
        print(f"[错误] 找不到权重：{weights}")
        return 2

    data_yaml = Path(args.data).expanduser().resolve() if args.data else paths.work_dir / "dataset" / "pitaya_runtime.yaml"
    write_dataset_yaml(paths.dataset_dir, data_yaml)
    split_stats = inspect_split(paths.dataset_dir, args.split)
    device = resolve_device(args.device)

    from ultralytics import YOLO

    print(f"[信息] 权重={weights}\n[信息] 评估集={args.split}（{split_stats.images} 张）\n[信息] 设备={device}")
    model = YOLO(str(weights))
    metrics = model.val(
        data=str(data_yaml),
        split=args.split,
        imgsz=args.imgsz,
        batch=args.batch,
        conf=args.conf,
        iou=args.iou,
        device=device,
        plots=True,
        project=str(paths.runs_dir),
        name=f"eval_{args.split}",
        exist_ok=True,
    )

    collected = collect_metrics(metrics)
    payload = {
        "weights": str(weights),
        "split": args.split,
        "split_images": split_stats.images,
        "split_labels": split_stats.labels,
        "split_boxes": split_stats.boxes,
        "conf": args.conf,
        "iou": args.iou,
        "imgsz": args.imgsz,
        "device": str(device),
        **collected,
    }
    write_json(output_dir / f"{args.split}_metrics.json", payload)

    class_rows = [[item["class_id"], item["class_name"], _fmt(item["precision"]), _fmt(item["recall"]),
                   _fmt(item["mAP50"]), _fmt(item["mAP50-95"])] for item in collected["per_class"]]
    overall_rows = [["Precision", _fmt(collected["overall"]["precision"])],
                    ["Recall", _fmt(collected["overall"]["recall"])],
                    ["mAP@0.5", _fmt(collected["overall"]["mAP50"])],
                    ["mAP@0.5:0.95", _fmt(collected["overall"]["mAP50-95"])]]
    write_csv(output_dir / f"{args.split}_metrics.csv", ["metric", "value"], overall_rows)
    write_csv(output_dir / f"{args.split}_per_class.csv",
              ["class_id", "class_name", "precision", "recall", "mAP50", "mAP50-95"], class_rows)

    eval_save_dir = Path(getattr(metrics, "save_dir", "") or "") if getattr(metrics, "save_dir", None) else None
    if eval_save_dir is None or not eval_save_dir.is_dir():
        eval_save_dir = paths.runs_dir / f"eval_{args.split}"
    copied, missing = [], []
    for target, candidates in PLOT_FILES.items():
        source = next((eval_save_dir / name for name in candidates if (eval_save_dir / name).is_file()), None)
        if source is None:
            missing.append(target)
            continue
        shutil.copy2(source, output_dir / target)
        copied.append(target)

    if args.train_run:
        train_run = Path(args.train_run).expanduser().resolve()
    else:
        candidates = sorted(paths.runs_dir.glob("pitaya_yolo11n*"), key=lambda p: p.stat().st_mtime, reverse=True)
        train_run = next((p for p in candidates if (p / "results.png").is_file()), None)
        if train_run is None:
            train_run = next((p for p in candidates if (p / "results.csv").is_file()), None)
    results_png = train_run / "results.png" if train_run else None
    if results_png is not None and not results_png.is_file() and (train_run / "results.csv").is_file():
        # 训练被中断时 ultralytics 不会写 results.png，这里从 results.csv 补画
        from ultralytics.utils.plotting import plot_results

        plot_results(file=train_run / "results.csv")
    if results_png is not None and results_png.is_file():
        shutil.copy2(results_png, output_dir / "results.png")
        copied.append("results.png")
    else:
        missing.append("results.png")

    overall = collected["overall"]
    lines = [
        f"# 第 4 步：{args.split} 集独立评估",
        "",
        f"- 权重：`{weights}`",
        f"- 评估集：`{args.split}`，{split_stats.images} 张图片 / {split_stats.boxes} 个目标框",
        f"- 参数：imgsz={args.imgsz}，conf={args.conf}，iou={args.iou}，device={device}",
        "",
        "## 总体指标",
        "",
        markdown_table(["指标", "数值"], overall_rows),
        "",
        "## 逐类指标",
        "",
        markdown_table(["ID", "类别", "Precision", "Recall", "mAP@0.5", "mAP@0.5:0.95"], class_rows),
        "",
        "## 图表清单",
        "",
        f"- 已生成：{', '.join(f'`{name}`' for name in copied) if copied else '无'}",
        f"- 未找到：{', '.join(f'`{name}`' for name in missing) if missing else '无'}",
        "",
        f"图表目录：`{output_dir}`",
        "",
    ]
    report_path = output_dir / f"{args.split}_metrics.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")

    print(f"\n总体：P={overall['precision']:.4f} R={overall['recall']:.4f} "
          f"mAP50={overall['mAP50']:.4f} mAP50-95={overall['mAP50-95']:.4f}")
    for item in collected["per_class"]:
        print(f"  {item['class_name']:<14} P={_fmt(item['precision'])} R={_fmt(item['recall'])} "
              f"mAP50={_fmt(item['mAP50'])} mAP50-95={_fmt(item['mAP50-95'])}")
    print(f"[完成] 评估报告：{report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
