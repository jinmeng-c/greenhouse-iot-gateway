"""第 1 步：预训练模型功能测试。

用 yolo11n.pt 对 bus_person.jpg 做 conf=0.25 推理，输出带框图、
检测明细 CSV/JSON 与报告用统计表，用于验证 GPU 环境与模型链路可用。
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import get_paths
from common.utils import (  # noqa: E402
    ensure_utf8_console,
    imread_unicode,
    imwrite_unicode,
    markdown_table,
    write_csv,
    write_json,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YOLO11 预训练模型推理测试")
    parser.add_argument("--weights", default=None, help="预训练权重，默认工作区 yolo11n.pt")
    parser.add_argument("--source", default=None, help="测试图片，默认工作区 bus_person.jpg")
    parser.add_argument("--conf", type=float, default=0.25, help="置信度阈值")
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--device", default="auto", help="auto / cpu / 0")
    parser.add_argument("--output-dir", default=None, help="结果输出目录")
    parser.add_argument("--benchmark", type=int, default=0, help="计时推理次数（>0 时启用耗时实测）")
    parser.add_argument("--warmup", type=int, default=3, help="计时前预热次数")
    return parser.parse_args()


def _resolve_device(device: str):
    import torch

    if device == "auto":
        return 0 if torch.cuda.is_available() else "cpu"
    return device


def detect_once(weights: Path, source: Path, conf: float, imgsz: int, device) -> tuple[object, dict]:
    from ultralytics import YOLO

    model = YOLO(str(weights))
    results = model.predict(source=str(source), conf=conf, imgsz=imgsz, device=device, save=False, verbose=False)
    result = results[0]
    names = result.names

    detections: list[dict] = []
    boxes = result.boxes
    if boxes is not None and len(boxes):
        cls_list = boxes.cls.tolist()
        conf_list = boxes.conf.tolist()
        xyxy_list = boxes.xyxy.tolist()
        for cls_id, score, xyxy in zip(cls_list, conf_list, xyxy_list):
            detections.append(
                {
                    "class_id": int(cls_id),
                    "class_name": names[int(cls_id)],
                    "confidence": round(float(score), 4),
                    "x1": round(float(xyxy[0]), 2),
                    "y1": round(float(xyxy[1]), 2),
                    "x2": round(float(xyxy[2]), 2),
                    "y2": round(float(xyxy[3]), 2),
                }
            )

    summary: dict = {
        "image": str(source),
        "image_size": list(result.orig_shape),
        "weights": str(weights),
        "conf_threshold": conf,
        "imgsz": imgsz,
        "device": str(device),
        "detections": detections,
        "total": len(detections),
        "per_class": {},
    }
    grouped: dict[str, list[float]] = defaultdict(list)
    for item in detections:
        grouped[item["class_name"]].append(item["confidence"])
    for name, scores in sorted(grouped.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        summary["per_class"][name] = {
            "count": len(scores),
            "mean_conf": round(sum(scores) / len(scores), 4),
            "max_conf": round(max(scores), 4),
            "min_conf": round(min(scores), 4),
        }
    return result, summary


def run_benchmark(weights: Path, source: Path, conf: float, imgsz: int, device, runs: int, warmup: int = 3) -> dict:
    """在单张图片上重复推理，统计端到端耗时（含预处理/后处理）。"""
    import statistics
    import time

    import torch
    from ultralytics import YOLO

    model = YOLO(str(weights))
    kwargs = dict(source=str(source), conf=conf, imgsz=imgsz, device=device, save=False, verbose=False)
    on_gpu = str(device) != "cpu" and torch.cuda.is_available()
    for _ in range(warmup):
        model.predict(**kwargs)
    if on_gpu:
        torch.cuda.synchronize()

    times: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        model.predict(**kwargs)
        if on_gpu:
            torch.cuda.synchronize()
        times.append((time.perf_counter() - started) * 1000)

    ordered = sorted(times)
    p95_index = min(len(ordered) - 1, max(0, round(0.95 * len(ordered)) - 1))
    payload = {
        "weights": str(weights),
        "image": str(source),
        "imgsz": imgsz,
        "conf": conf,
        "device": torch.cuda.get_device_name(0) if on_gpu else "cpu",
        "runs": runs,
        "warmup": warmup,
        "mean_ms": round(statistics.fmean(times), 2),
        "median_ms": round(statistics.median(times), 2),
        "min_ms": round(ordered[0], 2),
        "max_ms": round(ordered[-1], 2),
        "p95_ms": round(ordered[p95_index], 2),
    }
    if on_gpu:
        payload["peak_memory_mb"] = round(torch.cuda.max_memory_allocated() / 1024 ** 2, 1)
    return payload


def write_benchmark(payload: dict, output_dir: Path) -> Path:
    write_json(output_dir / "benchmark.json", payload)
    lines = [
        "# 单张图片推理耗时实测",
        "",
        f"- 权重：`{payload['weights']}`",
        f"- 图片：`{payload['image']}`（imgsz={payload['imgsz']}，conf={payload['conf']}）",
        f"- 设备：{payload['device']}；预热 {payload['warmup']} 次，计时 {payload['runs']} 次",
        "",
        markdown_table(
            ["指标", "数值(ms)"],
            [["平均", payload["mean_ms"]], ["中位数", payload["median_ms"]], ["最小", payload["min_ms"]],
             ["最大", payload["max_ms"]], ["P95", payload["p95_ms"]]],
        ),
    ]
    if "peak_memory_mb" in payload:
        lines += ["", f"- 推理峰值显存：{payload['peak_memory_mb']} MB"]
    report_path = output_dir / "benchmark.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def render_report(summary: dict, output_dir: Path, annotated_path: Path) -> Path:
    rows = []
    for name, stat in summary["per_class"].items():
        rows.append([name, stat["count"], f"{stat['mean_conf']:.4f}", f"{stat['max_conf']:.4f}", f"{stat['min_conf']:.4f}"])
    rows.append(["合计", summary["total"], "-", "-", "-"])
    table = markdown_table(["类别", "数量", "平均置信度", "最高", "最低"], rows)
    lines = [
        "# 第 1 步：YOLO11 预训练模型功能测试",
        "",
        f"- 权重：`{summary['weights']}`",
        f"- 测试图片：`{summary['image']}`（{summary['image_size'][0]}×{summary['image_size'][1]}）",
        f"- 置信度阈值：{summary['conf_threshold']}；输入尺寸：{summary['imgsz']}；设备：{summary['device']}",
        f"- 检测目标总数：**{summary['total']}**",
        "",
        "## 检测统计",
        "",
        table,
        "",
        f"带框图：`{annotated_path.name}`；检测明细：`detections.csv`。",
        "",
    ]
    report_path = output_dir / "summary.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


def main() -> int:
    ensure_utf8_console()
    args = parse_args()
    paths = get_paths()
    weights = Path(args.weights).expanduser().resolve() if args.weights else paths.weights
    source = Path(args.source).expanduser().resolve() if args.source else paths.test_image
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else paths.outputs_dir / "01_model_test"
    output_dir.mkdir(parents=True, exist_ok=True)

    if not weights.is_file():
        print(f"[错误] 找不到权重：{weights}")
        return 2
    if not source.is_file():
        print(f"[错误] 找不到测试图片：{source}")
        return 2

    device = _resolve_device(args.device)
    print(f"[信息] 权重={weights}\n[信息] 图片={source}\n[信息] 设备={device}")
    result, summary = detect_once(weights, source, args.conf, args.imgsz, device)

    annotated_path = output_dir / f"{source.stem}_pred.jpg"
    annotated = result.plot(line_width=2, font_size=12)
    imwrite_unicode(annotated_path, annotated)

    # 另存一份原始图像，便于报告对比
    original = imread_unicode(source)
    if original is not None:
        imwrite_unicode(output_dir / f"{source.stem}_original.jpg", original)

    write_json(output_dir / "detections.json", summary)
    write_csv(
        output_dir / "detections.csv",
        ["class_id", "class_name", "confidence", "x1", "y1", "x2", "y2"],
        ([d["class_id"], d["class_name"], d["confidence"], d["x1"], d["y1"], d["x2"], d["y2"]] for d in summary["detections"]),
    )
    report_path = render_report(summary, output_dir, annotated_path)

    print(f"\n检测到 {summary['total']} 个目标：")
    for name, stat in summary["per_class"].items():
        print(f"  {name:<14} 数量={stat['count']:<3} 平均置信度={stat['mean_conf']:.4f}")
    print(f"\n[完成] 带框图：{annotated_path}")
    print(f"[完成] 统计报告：{report_path}")

    if args.benchmark > 0:
        bench = run_benchmark(weights, source, args.conf, args.imgsz, device, args.benchmark, args.warmup)
        bench_path = write_benchmark(bench, output_dir)
        print(f"[完成] 耗时实测：平均 {bench['mean_ms']} ms / 中位数 {bench['median_ms']} ms / P95 {bench['p95_ms']} ms")
        print(f"[完成] 耗时报告：{bench_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
