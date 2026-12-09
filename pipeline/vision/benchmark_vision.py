"""
Mini benchmark de non-régression pour évaluer detect_cover_characters et detect_cover_artist
sur des couvertures/planches de référence avec vérité terrain connue.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import zipfile
from pathlib import Path
from typing import List, Tuple

VISION_DIR = Path(__file__).resolve().parent
DEFAULT_CASES = VISION_DIR / "benchmark_cases.json"


def _load_page_bytes(case: dict) -> bytes | None:
    if case.get("image"):
        p = Path(case["image"])
        return p.read_bytes() if p.exists() else None
    if case.get("archive"):
        ar_path = Path(case["archive"])
        if not ar_path.exists():
            return None
        page_idx = int(case.get("page_index", 0))
        if ar_path.suffix.lower() == ".cbz":
            with zipfile.ZipFile(ar_path, "r") as zf:
                imgs = sorted(n for n in zf.namelist() if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp")))
                if page_idx < len(imgs):
                    return zf.read(imgs[page_idx])
    return None


def _f1_scores(pred: List[str], truth: List[str]) -> Tuple[float, float, float]:
    p_set, t_set = set(pred), set(truth)
    if not p_set and not t_set:
        return 1.0, 1.0, 1.0
    if not p_set or not t_set:
        return 0.0, 0.0, 0.0
    tp = len(p_set & t_set)
    prec = tp / len(p_set)
    rec = tp / len(t_set)
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    return prec, rec, f1


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark de non-régression vision (xapp & artiste)")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES, help="Fichier JSON des cas de test")
    parser.add_argument("--min-score", type=float, default=0.65, help="Seuil min_score pour detect_cover_characters")
    args = parser.parse_args()

    from inducks_dbi.vision import detect_cover_artist, detect_cover_characters

    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    f1_list: list[float] = []
    for case in cases:
        name = case.get("name", "?")
        img_bytes = _load_page_bytes(case)
        if not img_bytes:
            print(f"[SKIP] {name}: fichier introuvable")
            continue
        t0 = time.perf_counter()
        pred_xapp = detect_cover_characters(img_bytes, min_score=args.min_score)
        pred_art = detect_cover_artist(img_bytes)
        dt = time.perf_counter() - t0

        truth_xapp = case.get("expected_xapp", [])
        prec, rec, f1 = _f1_scores(pred_xapp, truth_xapp)
        f1_list.append(f1)
        print(
            f"[{name}] {dt:.2f}s | xapp pred={pred_xapp} vs expected={truth_xapp} "
            f"(P={prec:.2f} R={rec:.2f} F1={f1:.2f})"
        )
        if pred_art.get("artists") or pred_art.get("origins"):
            print(f"   style -> artists={pred_art['artists']} origins={pred_art['origins']}")

    if f1_list:
        print(f"\nScore F1 moyen ({len(f1_list)} cas) : {sum(f1_list) / len(f1_list):.3f}")
    else:
        print("Aucun cas exécuté.", file=sys.stderr)


if __name__ == "__main__":
    main()
