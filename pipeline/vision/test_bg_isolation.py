"""
Prototype isolé de détourage / isolation du personnage principal sur un petit échantillon
d'images (avant toute application sur l'ensemble du dataset).

Utilise rembg s'il est installé, sinon OpenCV GrabCut centré + détection de contours.
Enregistre les résultats (image isolée + crop englobant + comparaison côte à côte) dans
pipeline/vision/data/debug_isolated/ pour inspection visuelle.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import List, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw

VISION_DIR = Path(__file__).resolve().parent
DEFAULT_REF_DIR = VISION_DIR / "data" / "references_inducks"
DEFAULT_DEBUG_DIR = VISION_DIR / "data" / "debug_isolated"


def isolate_subject_rembg(img: Image.Image) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
    from rembg import remove

    rgba = remove(img.convert("RGBA"))
    arr = np.array(rgba)
    alpha = arr[:, :, 3]
    ys, xs = np.where(alpha > 20)
    h, w = alpha.shape
    if len(xs) == 0 or len(ys) == 0:
        return img.convert("RGB"), (0, 0, w, h)
    x1, y1, x2, y2 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    white = Image.new("RGB", rgba.size, (255, 255, 255))
    white.paste(rgba, mask=rgba.split()[3])
    return white.crop((x1, y1, x2, y2)), (x1, y1, x2, y2)


def isolate_subject_grabcut(img: Image.Image) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
    rgb = np.array(img.convert("RGB"))
    h, w = rgb.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    # Initialiser le rectangle central (marge 8 % sur les côtés, 10 % haut/bas)
    rect = (max(1, int(w * 0.08)), max(1, int(h * 0.10)), max(10, int(w * 0.84)), max(10, int(h * 0.80)))
    bgd_model = np.zeros((1, 65), np.float64)
    fgd_model = np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(rgb, mask, rect, bgd_model, fgd_model, 4, cv2.GC_INIT_WITH_RECT)
    except Exception:
        return img.convert("RGB"), (0, 0, w, h)

    fg_mask = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 1, 0).astype("uint8")
    ys, xs = np.where(fg_mask > 0)
    if len(xs) < (w * h * 0.03):
        return img.convert("RGB"), (0, 0, w, h)

    x1, y1, x2, y2 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    out = np.where(fg_mask[:, :, None] == 1, rgb, 255).astype("uint8")
    cropped = Image.fromarray(out).crop((x1, y1, x2, y2))
    return cropped, (x1, y1, x2, y2)


def isolate_subject(img: Image.Image) -> Tuple[Image.Image, Tuple[int, int, int, int], str]:
    try:
        import rembg  # noqa: F401
        isolated, box = isolate_subject_rembg(img)
        return isolated, box, "rembg"
    except ImportError:
        isolated, box = isolate_subject_grabcut(img)
        return isolated, box, "grabcut"


def main() -> None:
    parser = argparse.ArgumentParser(description="Test isolé de détourage sur échantillon d'images")
    parser.add_argument("--ref-dir", type=Path, default=DEFAULT_REF_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_DEBUG_DIR)
    parser.add_argument("--heroes", nargs="+", default=["DD", "MM", "US", "HDL", "FE"])
    parser.add_argument("--per-hero", type=int, default=3)
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    samples: List[Tuple[str, Path]] = []
    for hero in args.heroes:
        hd = args.ref_dir / hero
        if not hd.exists():
            continue
        for p in sorted(hd.glob("*.jpg"))[: args.per_hero]:
            samples.append((hero, p))

    if not samples:
        print(f"Aucune image trouvée dans {args.ref_dir}")
        return

    for hero, img_path in samples:
        orig = Image.open(img_path).convert("RGB")
        isolated, box, method = isolate_subject(orig)
        boxed = orig.copy()
        ImageDraw.Draw(boxed).rectangle(box, outline=(255, 0, 0), width=3)

        # Assembler [Original + Boîte | Détouré]
        h_max = max(boxed.height, isolated.height)
        canvas = Image.new("RGB", (boxed.width + isolated.width + 10, h_max), (240, 240, 240))
        canvas.paste(boxed, (0, 0))
        canvas.paste(isolated, (boxed.width + 10, 0))
        out_path = args.out_dir / f"{hero}_{img_path.stem}_{method}.jpg"
        canvas.save(out_path, format="JPEG", quality=90)
        print(f"  [{method}] {hero}/{img_path.name} -> {out_path.name} (box={box})")


if __name__ == "__main__":
    main()
