"""第 2-3 步：Pascal VOC / 精灵标注助手 XML 转 YOLO TXT。

特性：
- 路径无关：默认路径由 common.config 推导，也可用命令行参数覆盖；
- 支持 png/jpg/jpeg/bmp 混存，按文件名主干匹配标签；
- 越界框裁剪到图像边界，退化框（宽或高 < 1px）跳过并计数；
- 无目标图片也会生成空 txt（YOLO 合法负样本）；
- 中文路径读写安全；
- 输出逐类框数统计表与逐文件转换明细，便于写进实验报告。

兼容两种 XML 布局：
1. 标准 Pascal VOC：``annotation/object/bndbox``
2. 精灵标注助手：``annotation/outputs/object/item/bndbox``
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import get_paths, read_classes  # noqa: E402
from common.utils import (  # noqa: E402
    ensure_utf8_console,
    imread_unicode,
    markdown_table,
    progress,
    write_csv,
    write_json,
)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


@dataclass
class ConversionStats:
    total_xml: int = 0
    converted: int = 0
    empty_labels: int = 0
    total_boxes: int = 0
    clipped_boxes: int = 0
    skipped_boxes: int = 0
    missing_images: int = 0
    per_class: Counter = field(default_factory=Counter)
    unknown_classes: Counter = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    details: list[dict] = field(default_factory=list)


def _find_text(node: ET.Element | None, *names: str) -> str | None:
    if node is None:
        return None
    for name in names:
        child = node.find(name)
        if child is not None and child.text and child.text.strip():
            return child.text.strip()
    return None


def _read_image_size(image_path: Path | None) -> tuple[float, float] | None:
    if image_path is None:
        return None
    image = imread_unicode(image_path)
    if image is None:
        return None
    height, width = image.shape[:2]
    return float(width), float(height)


def _extract_objects(root: ET.Element) -> list[tuple[str, ET.Element]]:
    """返回 (类别名, bndbox 节点) 列表，兼容两种 XML 布局。"""
    items: list[tuple[str, ET.Element]] = []
    for obj in root.iter("object"):
        item = obj.find("item")
        node = item if item is not None else obj
        name = _find_text(node, "name") or _find_text(obj, "name") or node.get("name") or ""
        bndbox = node.find("bndbox")
        if bndbox is None:
            bndbox = obj.find("bndbox")
        if bndbox is not None:
            items.append((name.strip(), bndbox))
    if not items:  # 少数导出工具省略 object 外层
        for item in root.iter("item"):
            name = _find_text(item, "name") or item.get("name") or ""
            bndbox = item.find("bndbox")
            if bndbox is not None:
                items.append((name.strip(), bndbox))
    return items


def parse_xml(xml_path: Path, classes: list[str], image_path: Path | None) -> tuple[list[tuple[int, float, float, float, float]], dict]:
    """解析单个 XML，返回 YOLO 行与统计信息。"""
    result = {"clipped": 0, "skipped": 0, "unknown": Counter(), "size_source": "xml"}
    rows: list[tuple[int, float, float, float, float]] = []

    root = ET.parse(xml_path).getroot()
    width = height = 0.0
    size_node = root.find("size")
    if size_node is not None:
        try:
            width = float(_find_text(size_node, "width") or 0)
            height = float(_find_text(size_node, "height") or 0)
        except ValueError:
            width = height = 0.0
    if width <= 0 or height <= 0:
        fallback = _read_image_size(image_path)
        if fallback is None:
            raise ValueError("XML 缺少有效 size，且无法从图片读取尺寸")
        width, height = fallback
        result["size_source"] = "image"

    for name, bndbox in _extract_objects(root):
        if name not in classes:
            result["unknown"][name or "<空类别>"] += 1
            result["skipped"] += 1
            continue
        try:
            xmin = float(_find_text(bndbox, "xmin") or 0)
            ymin = float(_find_text(bndbox, "ymin") or 0)
            xmax = float(_find_text(bndbox, "xmax") or width)
            ymax = float(_find_text(bndbox, "ymax") or height)
        except ValueError:
            result["skipped"] += 1
            continue

        if xmin > xmax:
            xmin, xmax = xmax, xmin
        if ymin > ymax:
            ymin, ymax = ymax, ymin

        # 越界裁剪
        cx1, cy1 = max(0.0, min(xmin, width)), max(0.0, min(ymin, height))
        cx2, cy2 = max(0.0, min(xmax, width)), max(0.0, min(ymax, height))
        if (cx1, cy1, cx2, cy2) != (xmin, ymin, xmax, ymax):
            result["clipped"] += 1

        box_w, box_h = cx2 - cx1, cy2 - cy1
        if box_w < 1 or box_h < 1:
            result["skipped"] += 1
            continue

        class_id = classes.index(name)
        rows.append(
            (
                class_id,
                (cx1 + cx2) / 2 / width,
                (cy1 + cy2) / 2 / height,
                box_w / width,
                box_h / height,
            )
        )
    return rows, result


def convert(
    images_dir: Path,
    xml_dir: Path,
    labels_out: Path,
    report_dir: Path,
    classes: list[str],
    show_progress: bool = True,
) -> ConversionStats:
    stats = ConversionStats()
    xml_files = sorted(xml_dir.rglob("*.xml"))
    if not xml_files and xml_dir != images_dir:
        # 兼容把 XML 直接放在图片目录的情况
        xml_files = sorted(images_dir.rglob("*.xml"))
    stats.total_xml = len(xml_files)
    labels_out.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)

    image_map: dict[str, Path] = {}
    for path in images_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            image_map.setdefault(path.stem, path)

    for xml_path in progress(xml_files, desc="XML→YOLO", enabled=show_progress):
        image_path = image_map.get(xml_path.stem)
        detail = {"xml": xml_path.name, "image": image_path.name if image_path else "", "boxes": 0,
                  "clipped": 0, "skipped": 0, "status": "ok"}
        if image_path is None:
            stats.missing_images += 1
            detail["status"] = "缺少同名图片"
        try:
            rows, info = parse_xml(xml_path, classes, image_path)
        except (ET.ParseError, ValueError, OSError) as exc:
            stats.errors.append(f"{xml_path.name}: {exc}")
            detail["status"] = f"失败: {exc}"
            stats.details.append(detail)
            continue

        text = "\n".join(
            f"{class_id} {xc:.6f} {yc:.6f} {bw:.6f} {bh:.6f}" for class_id, xc, yc, bw, bh in rows
        )
        (labels_out / f"{xml_path.stem}.txt").write_text(text, encoding="utf-8")

        stats.converted += 1
        if not rows:
            stats.empty_labels += 1
        stats.total_boxes += len(rows)
        stats.clipped_boxes += info["clipped"]
        stats.skipped_boxes += info["skipped"]
        stats.unknown_classes.update(info["unknown"])
        for class_id, *_ in rows:
            stats.per_class[classes[class_id]] += 1
        detail.update(boxes=len(rows), clipped=info["clipped"], skipped=info["skipped"])
        stats.details.append(detail)

    write_reports(images_dir, xml_dir, labels_out, report_dir, classes, stats)
    return stats


def write_reports(images_dir: Path, xml_dir: Path, labels_out: Path, report_dir: Path, classes: list[str], stats: ConversionStats) -> None:
    payload = {
        "images_dir": str(images_dir),
        "xml_dir": str(xml_dir),
        "labels_out": str(labels_out),
        "total_xml": stats.total_xml,
        "converted": stats.converted,
        "empty_labels": stats.empty_labels,
        "total_boxes": stats.total_boxes,
        "clipped_boxes": stats.clipped_boxes,
        "skipped_boxes": stats.skipped_boxes,
        "missing_images": stats.missing_images,
        "per_class": {name: stats.per_class.get(name, 0) for name in classes},
        "unknown_classes": dict(stats.unknown_classes),
        "errors": stats.errors,
    }
    write_json(report_dir / "conversion_summary.json", payload)
    write_csv(
        report_dir / "per_class_counts.csv",
        ["class_id", "class_name", "boxes"],
        ((index, name, stats.per_class.get(name, 0)) for index, name in enumerate(classes)),
    )
    write_csv(
        report_dir / "conversion_details.csv",
        ["xml", "image", "boxes", "clipped", "skipped", "status"],
        ([d["xml"], d["image"], d["boxes"], d["clipped"], d["skipped"], d["status"]] for d in stats.details),
    )

    rows = [[index, name, stats.per_class.get(name, 0)] for index, name in enumerate(classes)]
    rows.append(["合计", "-", stats.total_boxes])
    lines = [
        "# XML → YOLO 转换统计",
        "",
        f"- 图片目录：`{images_dir}`",
        f"- XML 目录：`{xml_dir}`",
        f"- 标签输出：`{labels_out}`",
        f"- XML 文件数：{stats.total_xml}；成功转换：{stats.converted}；其中空标注：{stats.empty_labels}",
        f"- 目标框总数：{stats.total_boxes}；越界裁剪：{stats.clipped_boxes}；跳过：{stats.skipped_boxes}",
        f"- 缺少同名图片的 XML：{stats.missing_images}；失败：{len(stats.errors)}",
        "",
        markdown_table(["类别 ID", "类别", "框数"], rows),
        "",
    ]
    if stats.unknown_classes:
        lines += ["## 未识别类别", "", markdown_table(["类别名", "次数"], stats.unknown_classes.items()), ""]
    if stats.errors:
        lines += ["## 失败文件", ""] + [f"- {item}" for item in stats.errors] + [""]
    if stats.total_xml == 0:
        lines += [
            "> **未发现任何 XML 标注文件。** 当前目录只有图片，无法执行真实标注转换。",
            "> 请先按 `annotation_spec.md` 完成标注并导出 XML 到 `images_original/outputs/`，再重新运行本脚本。",
            "",
        ]
    (report_dir / "conversion_summary.md").write_text("\n".join(lines), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    paths = get_paths()
    parser = argparse.ArgumentParser(description="Pascal VOC / 精灵标注助手 XML 转 YOLO TXT")
    parser.add_argument("--images-dir", default=str(paths.original_dir))
    parser.add_argument("--xml-dir", default=str(paths.original_dir / "outputs"))
    parser.add_argument("--labels-out", default=str(paths.outputs_dir / "02_annotation" / "labels"))
    parser.add_argument("--report-dir", default=str(paths.outputs_dir / "02_annotation"))
    parser.add_argument("--classes-file", default=str(paths.data_root / "classes.txt"))
    parser.add_argument("--no-progress", action="store_true")
    return parser.parse_args()


def main() -> int:
    ensure_utf8_console()
    args = parse_args()
    images_dir = Path(args.images_dir).expanduser().resolve()
    xml_dir = Path(args.xml_dir).expanduser().resolve()
    labels_out = Path(args.labels_out).expanduser().resolve()
    report_dir = Path(args.report_dir).expanduser().resolve()
    classes = read_classes(Path(args.classes_file))

    if not images_dir.is_dir():
        print(f"[错误] 图片目录不存在：{images_dir}")
        return 2
    print(f"[信息] 类别（按 classes.txt 顺序）：{classes}")
    print(f"[信息] 图片目录：{images_dir}\n[信息] XML 目录：{xml_dir}")

    stats = convert(images_dir, xml_dir, labels_out, report_dir, classes, show_progress=not args.no_progress)

    print(f"\nXML 文件：{stats.total_xml}；成功转换：{stats.converted}；空标注：{stats.empty_labels}")
    print(f"框总数：{stats.total_boxes}；裁剪：{stats.clipped_boxes}；跳过：{stats.skipped_boxes}；缺图：{stats.missing_images}")
    for name in classes:
        print(f"  {name:<14} {stats.per_class.get(name, 0)}")
    print(f"[完成] 统计报告：{report_dir / 'conversion_summary.md'}")
    if stats.total_xml == 0:
        print("[警告] 未发现 XML 标注文件，已输出缺口说明，未生成任何伪造标签。")
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
