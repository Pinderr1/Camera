"""Selective fine-tuning: plan and dataset checks only (stdlib). No training runs here.

`plan` reads an exported example set (examples.collect, purpose="training") and
writes plan.md + plan.json: what data is usable, per split and class, which
recipe fits, and what is blocked. Training itself is a separate, approved step
in its own environment (PyTorch is not a Sentinel dependency): the official
YOLOX training code (Apache-2.0) from the shipped COCO weights, with the
backbone frozen, a few epochs, and the replay of COCO-like data to avoid
forgetting. The result is exported to ONNX and enters Sentinel only through
`python -m sentinel.training register` + `compare` on the test split.

`check` validates an export: standard COCO that the YOLOX loader reads as is
(image sizes matching the files, pixel boxes inside the image, area, iscrowd,
official COCO category ids), every image file exists, no clip appears in two
splits, no test-split data. Exports from before 2026-10-18 (normalised boxes
only) fail the check and must be re-exported."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

MIN_IMAGES_PER_CLASS = 200  # below this, fine-tuning mostly memorises a handful of scenes

RECIPE = {
    "base": "YOLOX-s COCO weights (Apache-2.0, Megvii-BaseDetection/YOLOX)",
    "code": "https://github.com/Megvii-BaseDetection/YOLOX (Apache-2.0); never Ultralytics (AGPL)",
    "dataset": "COCODataset(data_dir=<export folder>, json_file='coco_<split>.json', name='') reads annotations/coco_<split>.json "
               "and the images/ it names; category ids are official COCO ids, so class indices match the 80-class head",
    "method": "freeze backbone (FPN/head trainable), 10-30 epochs, lr 1e-4 cosine, mosaic off for small sets, "
              "mix 1:1 with COCO person/vehicle/animal images to avoid forgetting",
    "export": "tools/export_onnx.py --dynamic, then register with family=yolox labels=coco80",
    "hardware": "a CUDA GPU (the GTX 1070 machine); the Iris Xe laptop is too slow for training",
    "gate": "python -m sentinel.training compare --candidate NEW --split test must say better or no_worse before promote",
}


def check(export_dir: str | Path) -> dict[str, Any]:
    root = Path(export_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    problems: list[str] = []
    counts: dict[str, Any] = {}
    clip_split: dict[str, str] = {}
    for example in (json.loads(line) for line in (root / "examples.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()):
        previous = clip_split.setdefault(example["clip"], example["split"])
        if previous != example["split"]:
            problems.append(f"clip {example['clip']} appears in {previous} and {example['split']}")
        if manifest["purpose"] == "training" and example["split"] == "test":
            problems.append(f"test-split example from {example['clip']} in a training export")
    for path in sorted(root.glob("coco_*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        per_class: Counter = Counter()
        problems += coco_problems(data, root, path.name)
        names = {c.get("id"): c.get("name") for c in data.get("categories", [])}
        for annotation in data.get("annotations", []):
            per_class[names.get(annotation.get("category_id"), "?")] += 1
        counts[path.stem.removeprefix("coco_")] = {"images": len(data.get("images", [])), "boxes": dict(per_class)}
        if not (root / "annotations" / path.name).is_file():
            problems.append(f"{path.name}: annotations/{path.name} is missing (where YOLOX's COCODataset reads it); re-export")
    return {"ok": not problems, "problems": problems[:50], "splits": counts, "purpose": manifest["purpose"]}


def coco_problems(data: dict[str, Any], root: Path, name: str) -> list[str]:
    """What the official YOLOX COCO loader (yolox/data/datasets/coco.py, via pycocotools) needs:
    images with id, file_name and the real width/height of the file; annotations with a pixel
    `bbox` inside the image, a positive `area`, `iscrowd`, and a known category; categories
    with official COCO ids and names. Anything else would fail there or train on wrong boxes."""
    from ..coco import COCO91
    from .examples import jpeg_size

    problems: list[str] = []
    for key in ("images", "annotations", "categories"):
        if not isinstance(data.get(key), list):
            problems.append(f"{name}: '{key}' list missing")
    if problems:
        return problems
    categories = {c.get("id"): c.get("name") for c in data["categories"]}
    for category_id, category in categories.items():
        if COCO91.get(category_id) != category:
            problems.append(f"{name}: category {category_id} {category!r} is not the COCO category with that id")
    images = {}
    for image in data["images"]:
        image_id, file_name, width, height = image.get("id"), image.get("file_name"), image.get("width"), image.get("height")
        if not isinstance(image_id, int) or image_id in images or not file_name:
            problems.append(f"{name}: image record {image_id!r} needs a unique integer id and a file_name")
            continue
        if not (isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0):
            problems.append(f"{name}: image {image_id} has no pixel width/height (an export from before 2026-10-18: re-export)")
            continue
        images[image_id] = (width, height)
        actual = jpeg_size(root / file_name)
        if actual is None:
            problems.append(f"{name}: missing or unreadable {file_name}")
        elif actual != (width, height):
            problems.append(f"{name}: {file_name} is {actual[0]}x{actual[1]}, not {width}x{height} as recorded")
    seen: set[Any] = set()
    for annotation in data["annotations"]:
        ident = annotation.get("id")
        where = f"{name}: box {ident}"
        if not isinstance(ident, int) or ident in seen:
            problems.append(f"{where}: needs a unique integer id")
        seen.add(ident)
        if "bbox" not in annotation:
            problems.append(f"{where}: no pixel bbox (only {sorted(k for k in annotation if k.startswith('bbox'))}; re-export)")
            continue
        if annotation.get("image_id") not in images:
            problems.append(f"{where}: unknown image {annotation.get('image_id')}")
            continue
        if annotation.get("category_id") not in categories:
            problems.append(f"{where}: unknown category {annotation.get('category_id')}")
        if annotation.get("iscrowd") not in (0, 1):
            problems.append(f"{where}: iscrowd must be 0 or 1")
        bbox = annotation["bbox"]
        if not (isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox)):
            problems.append(f"{where}: bbox must be [x, y, width, height] in pixels")
            continue
        x, y, w, h = bbox
        width, height = images[annotation["image_id"]]
        if w <= 0 or h <= 0 or x < -0.5 or y < -0.5 or x + w > width + 0.5 or y + h > height + 0.5:
            problems.append(f"{where}: outside the {width}x{height} image")
        area = annotation.get("area")
        if not isinstance(area, (int, float)) or area <= 0 or abs(area - w * h) > max(1.0, 0.01 * w * h):
            problems.append(f"{where}: area must be width x height in pixels")
    return problems


def plan(export_dir: str | Path) -> dict[str, Any]:
    root = Path(export_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    checked = check(root)
    train_like = {split: info for split, info in checked["splits"].items() if split != "test"}
    images = sum(info["images"] for info in train_like.values())
    per_class: Counter = Counter()
    for info in train_like.values():
        per_class.update(info["boxes"])
    blocked = []
    if manifest["purpose"] != "training":
        blocked.append("export was made for evaluation; re-export with --purpose training")
    if not checked["ok"]:
        blocked.append("dataset check failed: " + "; ".join(checked["problems"][:3]))
    thin = [name for name, count in per_class.items() if count < MIN_IMAGES_PER_CLASS]
    if not per_class:
        blocked.append("no reviewed frames yet: mark detections in the Test Lab first")
    elif thin:
        blocked.append(f"too few boxes for {', '.join(sorted(thin))} (fewer than {MIN_IMAGES_PER_CLASS} each)")
    result = {"images": images, "boxes_per_class": dict(per_class), "splits": checked["splits"], "recipe": RECIPE,
              "ready": not blocked, "blocked": blocked, "excluded_runs": manifest.get("excluded_runs", {}),
              "approval": "Training is not started by Sentinel. It needs the owner's approval and a GPU machine."}
    (root / "plan.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    lines = ["# Fine-tuning plan", "", f"Ready: **{'yes' if result['ready'] else 'no'}**", ""]
    lines += [f"- blocked: {item}" for item in blocked] or ["- nothing blocks preparation; training still needs approval"]
    lines += ["", f"Reviewed training images: {images}", "", "| Class | Boxes |", "| --- | --- |"]
    lines += [f"| {name} | {count} |" for name, count in sorted(per_class.items())]
    lines += ["", "## Recipe", ""] + [f"- **{key}**: {value}" for key, value in RECIPE.items()]
    (root / "plan.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return result
