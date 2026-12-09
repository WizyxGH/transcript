"""
Construit un dataset visuel propre de personnages Disney à partir des scans Inducks :
- uniquement des entrées mono-personnage (appsummary = ',CODE,')
- uniquement <= 1 page (entirepages <= 1)
- illustrations (kind='i') et couvertures (kind='c', bandeau titre du haut recadré)

Permet ensuite de reconstruire pipeline/models/character_embeddings.npz via embeddings_builder.py.
"""
from __future__ import annotations

import argparse
import io
import os
import shutil
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from PIL import Image, ImageStat

VISION_DIR = Path(__file__).resolve().parent
PIPELINE_DIR = VISION_DIR.parent
DEFAULT_REF_DIR = VISION_DIR / "data" / "references_inducks"
DEFAULT_OUT_NPZ = PIPELINE_DIR / "models" / "character_embeddings.npz"

DEFAULT_HEROES = [
    "DD", "US", "HDL", "DA", "FE", "GL", "GY", "MM", "GO", "PL",
    "MI", "CL", "HH", "PE", "PB", "PK", "BB", "MDS", "RKD", "LVD",
    "GD", "GU", "Battista", "Lusky", "FZ", "IP", "CAS", "OH", "TR", "RS",
]


def find_default_db() -> Optional[Path]:
    """Localise inducks_cache.db dans l'écosystème DisneyComicsHub."""
    apps_dir = PIPELINE_DIR.parents[1]
    candidates = [
        apps_dir / "Archiving-Helper" / "tools" / "dbi-generator" / "inducks_cache.db",
        apps_dir / "DisneyComicsWatcher" / "inducks.db",
        PIPELINE_DIR / "data" / "inducks_cache.db",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def resolve_inducks_scan_url(sitecode: str, raw_url: str) -> str:
    """Construit l'URL de téléchargement Inducks/outducks à partir de inducks_entryurl."""
    path = (raw_url or "").strip().lstrip("/")
    if not path:
        return ""
    if sitecode == "webusers":
        return f"https://inducks.org/hr.php?image=https://outducks.org/webusers/webusers/{path}&normalsize=1"
    return f"https://outducks.org/{sitecode}/{path}"


def is_mostly_grayscale(img: Image.Image, threshold: float = 8.0) -> bool:
    """Détecte les scans noir et blanc pour privilégier les références couleur."""
    rgb = img.convert("RGB").resize((64, 64))
    r, g, b = rgb.split()
    diff_rg = ImageStat.Stat(Image.eval(r, lambda x: x)).mean[0] - ImageStat.Stat(g).mean[0]
    # Mesure pixel à pixel de l'écart max entre canaux
    px = list(rgb.getdata())
    chroma = sum(max(abs(c[0] - c[1]), abs(c[1] - c[2]), abs(c[0] - c[2])) for c in px) / max(1, len(px))
    return chroma < threshold and abs(diff_rg) < threshold


def discover_all_mono_heroes(conn: sqlite3.Connection, min_scans: int = 3) -> List[str]:
    """Découvre tous les codes personnages Inducks ayant au moins `min_scans` scans mono-personnage (c/i <= 1p)."""
    rows = conn.execute(
        """
        SELECT TRIM(sv.appsummary, ',') AS hero, COUNT(DISTINCT sv.storycode) AS cnt
        FROM storyversions sv
        JOIN inducks_entry e ON e.storyversioncode = sv.storyversioncode
        JOIN inducks_entryurl eu ON eu.entrycode = e.entrycode
        WHERE sv.entirepages <= 1
          AND sv.kind IN ('c', 'i')
          AND sv.appsummary LIKE ',%,'
          AND sv.appsummary NOT LIKE ',%,%,'
          AND LENGTH(TRIM(sv.appsummary, ',')) >= 1
          AND eu.url IS NOT NULL AND eu.url != ''
        GROUP BY hero
        HAVING cnt >= ?
        ORDER BY cnt DESC
        """,
        (min_scans,),
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def query_mono_character_scans(
    conn: sqlite3.Connection,
    hero: str,
    per_hero: int,
    illu_ratio: float = 0.6,
) -> List[Tuple[str, str, str, str]]:
    """
    Retourne jusqu'à `per_hero` scans uniques (storycode, kind, sitecode, url)
    pour `hero` en équilibrant illustrations ('i') et couvertures ('c').
    Si `per_hero <= 0`, retourne tous les scans disponibles sans limite.
    """
    app_exact = f",{hero},"

    def _fetch(kind: str, limit: int) -> List[Tuple[str, str, str, str]]:
        if limit == 0:
            return []
        sql = """
            SELECT sv.storycode, sv.kind, eu.sitecode, eu.url
            FROM storyversions sv
            JOIN inducks_entry e ON e.storyversioncode = sv.storyversioncode
            JOIN inducks_entryurl eu ON eu.entrycode = e.entrycode
            WHERE sv.entirepages <= 1
              AND sv.kind = ?
              AND sv.appsummary = ?
              AND eu.url IS NOT NULL AND eu.url != ''
            GROUP BY sv.storycode
            ORDER BY CASE WHEN eu.sitecode = 'webusers' THEN 0 ELSE 1 END, eu.url DESC
        """
        if limit > 0:
            rows = conn.execute(sql + " LIMIT ?", (kind, app_exact, limit)).fetchall()
        else:
            rows = conn.execute(sql, (kind, app_exact)).fetchall()
        return [(r[0], r[1], r[2], r[3]) for r in rows]

    if per_hero <= 0:
        return _fetch("i", -1) + _fetch("c", -1)

    target_i = int(per_hero * illu_ratio)
    illu_rows = _fetch("i", target_i)
    # Si moins d'illustrations que prévu, compléter avec des couvertures
    cov_rows = _fetch("c", per_hero - len(illu_rows))
    if len(illu_rows) + len(cov_rows) < per_hero:
        extra_i = _fetch("i", per_hero - len(cov_rows))
        seen = {(r[0], r[3]) for r in illu_rows + cov_rows}
        for r in extra_i:
            if (r[0], r[3]) not in seen:
                illu_rows.append(r)
                seen.add((r[0], r[3]))
    return (illu_rows + cov_rows)[:per_hero]


def download_and_prepare(
    url: str,
    dest_path: Path,
    kind: str,
    color_only: bool = True,
    cover_top_crop: float = 0.0,
    timeout: float = 12.0,
) -> str:
    """Télécharge un scan et l'enregistre en JPEG (recadrage haut optionnel via --cover-top-crop)."""
    if dest_path.exists():
        return "cached"
    req = urllib.request.Request(url, headers={"User-Agent": "DisneyComicsHub-VisionDataset/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    if color_only and is_mostly_grayscale(img):
        return "skipped_bw"
    w, h = img.size
    if w < 100 or h < 100:
        return "skipped_small"
    if kind == "c" and cover_top_crop > 0.0:
        img = img.crop((0, int(h * cover_top_crop), w, h))
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest_path, format="JPEG", quality=92)
    return "downloaded"


def build_dataset(
    db_path: Path,
    ref_dir: Path,
    heroes: Iterable[str],
    per_hero: int = 200,
    color_only: bool = True,
    cover_top_crop: float = 0.0,
    delay: float = 0.05,
    dry_run: bool = False,
) -> dict:
    """Collecte les scans mono-personnage (c + i <= 1 page) depuis Inducks."""
    conn = sqlite3.connect(str(db_path))
    stats = {"downloaded": 0, "cached": 0, "skipped_bw": 0, "errors": 0, "planned": 0}
    try:
        for hero in heroes:
            rows = query_mono_character_scans(conn, hero, per_hero=per_hero)
            stats["planned"] += len(rows)
            if dry_run:
                n_i = sum(1 for r in rows if r[1] == "i")
                n_c = sum(1 for r in rows if r[1] == "c")
                print(f"  [dry-run] {hero:10s}: {len(rows):4d} scans ({n_i} illustrations, {n_c} couvertures)")
                continue

            hero_dir = ref_dir / hero
            for idx, (sc, kind, sitecode, raw_url) in enumerate(rows):
                url = resolve_inducks_scan_url(sitecode, raw_url)
                if not url:
                    continue
                safe_sc = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in sc)
                dest = hero_dir / f"{kind}_{safe_sc}_{idx:03d}.jpg"
                try:
                    status = download_and_prepare(url, dest, kind=kind, color_only=color_only, cover_top_crop=cover_top_crop)
                    stats[status] = stats.get(status, 0) + 1
                    if status == "downloaded" and delay > 0:
                        time.sleep(delay)
                except Exception:
                    stats["errors"] += 1
            print(f"  [OK] {hero}: {len(rows)} candidats traités (total dl={stats['downloaded']}, cache={stats['cached']}, err={stats['errors']})")
    finally:
        conn.close()
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Construit le dataset visuel Inducks (couvertures + illustrations <= 1 page mono-personnage)."
    )
    parser.add_argument("--db", type=Path, default=find_default_db(), help="Chemin vers inducks_cache.db")
    parser.add_argument("--ref-dir", type=Path, default=DEFAULT_REF_DIR, help="Dossier de sortie des images")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_NPZ, help="Index .npz de sortie")
    parser.add_argument("--heroes", nargs="+", default=DEFAULT_HEROES, help="Codes personnages Inducks à collecter")
    parser.add_argument("--all-heroes", action="store_true", help="Collecter tous les personnages Inducks ayant des scans mono-personnage")
    parser.add_argument("--min-scans", type=int, default=3, help="Seuil min de scans avec --all-heroes (défaut: 3)")
    parser.add_argument("--per-hero", type=int, default=0, help="Nombre max d'images par personnage (0 = sans limite, défaut: 0)")
    parser.add_argument("--include-bw", action="store_true", help="Inclure aussi les scans noir et blanc")
    parser.add_argument("--cover-top-crop", type=float, default=0.0, help="Fraction du haut à couper sur les couvertures (défaut: 0.0 pour ne pas couper la tête/chapeau)")
    parser.add_argument("--delay", type=float, default=0.05, help="Pause entre téléchargements (sec)")
    parser.add_argument("--dry-run", action="store_true", help="Afficher uniquement les comptages sans télécharger")
    parser.add_argument("--build-index", action="store_true", help="Reconstruire character_embeddings.npz après collecte")
    args = parser.parse_args()

    if not args.db or not args.db.exists():
        print(f"Erreur : base Inducks introuvable ({args.db}). Précisez --db.", file=sys.stderr)
        sys.exit(1)

    heroes_list = args.heroes
    if args.all_heroes:
        c_tmp = sqlite3.connect(str(args.db))
        try:
            heroes_list = discover_all_mono_heroes(c_tmp, min_scans=args.min_scans)
        finally:
            c_tmp.close()
        print(f"Personnages découverts (>= {args.min_scans} scans) : {len(heroes_list)}")

    print(f"Base Inducks : {args.db}")
    print(f"Dossier références : {args.ref_dir}")
    stats = build_dataset(
        db_path=args.db,
        ref_dir=args.ref_dir,
        heroes=heroes_list,
        per_hero=args.per_hero,
        color_only=not args.include_bw,
        cover_top_crop=args.cover_top_crop,
        delay=args.delay,
        dry_run=args.dry_run,
    )
    print(f"Résumé collecte : {stats}")

    if args.build_index and not args.dry_run:
        if args.out.exists():
            backup = args.out.with_suffix(".npz.bak")
            shutil.copy2(args.out, backup)
            print(f"Sauvegarde de l'index précédent : {backup}")
        sys.argv = [
            "embeddings_builder.py",
            "--ref-dir", str(args.ref_dir),
            "--out", str(args.out),
        ]
        import embeddings_builder
        embeddings_builder.main()


if __name__ == "__main__":
    main()
