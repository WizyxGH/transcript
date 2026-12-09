"""
Construit un dataset visuel propre de personnages Disney à partir des scans Inducks :
- uniquement des entrées mono-personnage (appsummary = ',CODE,')
- uniquement <= 1 page (entirepages <= 1)
- illustrations (kind='i') et couvertures (kind='c', bandeau titre du haut recadré)

Permet ensuite de reconstruire pipeline/models/character_embeddings.npz via embeddings_builder.py.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import shutil
import sqlite3
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    r, g, _ = rgb.split()
    diff_rg = ImageStat.Stat(r).mean[0] - ImageStat.Stat(g).mean[0]
    px = list(rgb.get_flattened_data() if hasattr(rgb, "get_flattened_data") else rgb.getdata())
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
          AND TRIM(sv.appsummary, ',') NOT IN ('--', '-', '?')
          AND eu.url IS NOT NULL AND eu.url != ''
        GROUP BY hero
        HAVING cnt >= ?
        ORDER BY cnt DESC
        """,
        (min_scans,),
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def query_all_mono_character_scans(
    conn: sqlite3.Connection,
    heroes: Iterable[str],
    per_hero: int = 0,
    illu_ratio: float = 0.6,
) -> dict[str, List[Tuple[str, str, str, str]]]:
    """Charge en une seule requête SQLite tous les scans mono-personnage groupés par héros."""
    wanted = {h for h in heroes if h and h not in ("--", "-", "?")}
    by_hero_i: dict[str, list[Tuple[str, str, str, str]]] = {}
    by_hero_c: dict[str, list[Tuple[str, str, str, str]]] = {}
    seen_sc: dict[str, set[Tuple[str, str]]] = {}
    sql = """
        SELECT TRIM(sv.appsummary, ',') AS hero, sv.storycode, sv.kind, eu.sitecode, eu.url
        FROM storyversions sv
        JOIN inducks_entry e ON e.storyversioncode = sv.storyversioncode
        JOIN inducks_entryurl eu ON eu.entrycode = e.entrycode
        WHERE sv.entirepages <= 1
          AND sv.kind IN ('c', 'i')
          AND sv.appsummary LIKE ',%,'
          AND sv.appsummary NOT LIKE ',%,%,'
          AND eu.url IS NOT NULL AND eu.url != ''
        ORDER BY CASE WHEN eu.sitecode = 'webusers' THEN 0 ELSE 1 END, eu.url DESC
    """
    for hero, sc, kind, sitecode, url in conn.execute(sql):
        if hero not in wanted:
            continue
        key = (kind, sc)
        s = seen_sc.setdefault(hero, set())
        if key in s:
            continue
        s.add(key)
        target = by_hero_i if kind == "i" else by_hero_c
        target.setdefault(hero, []).append((sc, kind, sitecode, url))

    out: dict[str, List[Tuple[str, str, str, str]]] = {}
    for hero in wanted:
        i_list = by_hero_i.get(hero, [])
        c_list = by_hero_c.get(hero, [])
        if per_hero <= 0:
            out[hero] = i_list + c_list
        else:
            target_i = int(per_hero * illu_ratio)
            picked_i = i_list[:target_i]
            picked_c = c_list[: max(0, per_hero - len(picked_i))]
            if len(picked_i) + len(picked_c) < per_hero:
                picked_i = i_list[: per_hero - len(picked_c)]
            out[hero] = (picked_i + picked_c)[:per_hero]
    return out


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
    per_hero: int = 0,
    color_only: bool = True,
    cover_top_crop: float = 0.0,
    delay: float = 0.0,
    workers: int = 8,
    dry_run: bool = False,
) -> dict:
    """Collecte les scans mono-personnage (c + i <= 1 page) depuis Inducks en parallèle et incrémentalement."""
    conn = sqlite3.connect(str(db_path))
    stats = {"downloaded": 0, "cached": 0, "skipped_bw": 0, "pruned": 0, "errors": 0, "planned": 0}
    bw_cache_path = ref_dir / ".skipped_bw.txt"
    err_log_path = ref_dir / ".errors.log"
    seen_bw: set[str] = set()
    if bw_cache_path.exists():
        seen_bw = set(bw_cache_path.read_text(encoding="utf-8", errors="ignore").splitlines())
    new_bw: list[str] = []
    err_lines: list[str] = []
    heroes_list = list(heroes)
    lock = threading.Lock()

    try:
        print("Chargement de l'index SQLite des scans Inducks (1 requête)...", flush=True)
        scans_by_hero = query_all_mono_character_scans(conn, heroes_list, per_hero=per_hero)
        for h_idx, hero in enumerate(heroes_list, 1):
            if not hero or hero in ("--", "-", "?"):
                continue
            rows = scans_by_hero.get(hero, [])
            stats["planned"] += len(rows)
            if dry_run:
                n_i = sum(1 for r in rows if r[1] == "i")
                n_c = sum(1 for r in rows if r[1] == "c")
                print(f"  [dry-run] {hero:10s}: {len(rows):4d} scans ({n_i} illustrations, {n_c} couvertures)")
                continue

            hero_dir = ref_dir / hero
            seen_urls: set[str] = set()
            expected_fnames: set[str] = set()
            tasks: list[Tuple[str, str, str, Path, str]] = []
            for sc, kind, sitecode, raw_url in rows:
                url = resolve_inducks_scan_url(sitecode, raw_url)
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                safe_sc = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (sc or "")).strip("_")
                if not safe_sc:
                    safe_sc = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
                key_id = f"{hero}/{kind}_{safe_sc}"
                fname = f"{safe_sc}.jpg"
                expected_fnames.add(fname)
                if color_only and key_id in seen_bw:
                    stats["skipped_bw"] += 1
                    continue
                dest = hero_dir / fname
                if dest.exists():
                    stats["cached"] += 1
                    continue
                tasks.append((sc, kind, url, dest, key_id))

            # Purge des scans qui ne sont plus mono-personnage pour ce héros (xapp corrigé sur Inducks)
            if per_hero <= 0 and hero_dir.exists():
                for existing_f in hero_dir.glob("*.jpg"):
                    if existing_f.name not in expected_fnames:
                        existing_f.unlink(missing_ok=True)
                        stats["pruned"] += 1

            total_t = len(tasks)
            if not tasks:
                print(f"  [{h_idx}/{len(heroes_list)} {hero}] 0 à télécharger (cache={stats['cached']} bw={stats['skipped_bw']})", flush=True)
                continue

            def _job(item: Tuple[str, str, str, Path, str]) -> Tuple[str, str, str, str, str]:
                sc_i, kind_i, url_i, dest_i, key_i = item
                try:
                    st = download_and_prepare(url_i, dest_i, kind=kind_i, color_only=color_only, cover_top_crop=cover_top_crop)
                    if st == "downloaded" and delay > 0:
                        time.sleep(delay)
                    return st, sc_i, url_i, key_i, ""
                except Exception as exc:
                    return "error", sc_i, url_i, key_i, f"{type(exc).__name__}: {exc}"

            done_t = 0
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futs = [pool.submit(_job, t) for t in tasks]
                for fut in as_completed(futs):
                    done_t += 1
                    st, sc_i, url_i, key_i, err_msg = fut.result()
                    with lock:
                        if st == "error":
                            stats["errors"] += 1
                            err_lines.append(f"{hero}\t{sc_i}\t{url_i}\t{err_msg}")
                            if stats["errors"] <= 5:
                                print(f"\n  [!] Erreur {hero} {sc_i}: {err_msg}", flush=True)
                        else:
                            stats[st] = stats.get(st, 0) + 1
                            if st == "skipped_bw":
                                seen_bw.add(key_i)
                                new_bw.append(key_i)
                        if done_t == 1 or done_t % 20 == 0 or done_t == total_t:
                            print(
                                f"\r  [{h_idx}/{len(heroes_list)} {hero}] {done_t}/{total_t} "
                                f"| dl={stats['downloaded']} cache={stats['cached']} bw={stats['skipped_bw']} err={stats['errors']}   ",
                                end="",
                                flush=True,
                            )
            print(flush=True)
    finally:
        conn.close()
        if new_bw:
            ref_dir.mkdir(parents=True, exist_ok=True)
            with bw_cache_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(new_bw) + "\n")
        if err_lines:
            ref_dir.mkdir(parents=True, exist_ok=True)
            with err_log_path.open("w", encoding="utf-8") as fh:
                fh.write("\n".join(err_lines) + "\n")
            print(f"  [!] Détail des {len(err_lines)} erreur(s) enregistré dans : {err_log_path}", flush=True)
    return stats


def update_embeddings_incremental(ref_dir: Path, out_npz: Path) -> None:
    """Met à jour character_embeddings.npz en ne recalculant que les nouvelles images."""
    import json
    import numpy as np
    import torch
    import embeddings_builder as eb

    all_items = eb.scan_reference_images(str(ref_dir))
    if not all_items:
        print("Aucune image trouvée.")
        return

    if out_npz.exists():
        data = np.load(str(out_npz), allow_pickle=True)
        old_embs = data["embeddings"]
        raw_meta = data["metadata"].tolist()
        old_meta = json.loads(raw_meta) if isinstance(raw_meta, str) else list(raw_meta)
        base_dir = Path(os.path.dirname(eb.__file__))
        keep_idx = [i for i, m in enumerate(old_meta) if m.get("filepath") and (base_dir / m["filepath"]).exists()]
        pruned_count = len(old_meta) - len(keep_idx)
        if pruned_count:
            old_embs = old_embs[keep_idx]
            old_meta = [old_meta[i] for i in keep_idx]
            print(f"Purge incrémentale : {pruned_count} vecteur(s) obsolète(s) retiré(s) (xapp corrigé).")

        known_paths = {m.get("filepath", "") for m in old_meta}
        new_items = [
            it for it in all_items
            if os.path.relpath(it["filepath"], os.path.dirname(eb.__file__)) not in known_paths
        ]
        if not new_items and not pruned_count:
            print("Index déjà à jour (0 nouvelle image, 0 purge).")
            return
        if new_items:
            print(f"Mise à jour incrémentale : {len(new_items)} nouvelles images à encoder (sur {len(all_items)}).")
            device = "cuda" if torch.cuda.is_available() else "cpu"
            model = eb.load_dinov2_model(device=device)
            new_embs, new_meta = eb.extract_embeddings(new_items, model, device=device)
            merged_embs = np.vstack([old_embs, new_embs]) if (len(old_embs) and len(new_embs)) else (new_embs if len(new_embs) else old_embs)
            merged_meta = old_meta + new_meta
        else:
            merged_embs, merged_meta = old_embs, old_meta
        embs, meta, protos, proto_heroes = eb.sanitize_and_build_prototypes(merged_embs, merged_meta)
        shutil.copy2(out_npz, out_npz.with_suffix(".npz.bak"))
        np.savez_compressed(
            str(out_npz),
            embeddings=embs,
            metadata=json.dumps(meta, ensure_ascii=False),
            prototypes=protos,
            prototype_heroes=json.dumps(proto_heroes, ensure_ascii=False),
        )
        print(f"Index mis à jour : {embs.shape} -> {out_npz}")
        return

    sys.argv = ["embeddings_builder.py", "--ref-dir", str(ref_dir), "--out", str(out_npz)]
    eb.main()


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
    parser.add_argument("--delay", type=float, default=0.0, help="Pause entre téléchargements par worker (sec, défaut: 0.0)")
    parser.add_argument("--workers", type=int, default=8, help="Nombre de téléchargements parallèles (défaut: 8)")
    parser.add_argument("--dry-run", action="store_true", help="Afficher uniquement les comptages sans télécharger")
    parser.add_argument("--build-index", action="store_true", help="Mettre à jour character_embeddings.npz (incrémental si déjà présent)")
    parser.add_argument("--force-rebuild", action="store_true", help="Recalculer tout character_embeddings.npz depuis zéro")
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
        workers=args.workers,
        dry_run=args.dry_run,
    )
    print(f"Résumé collecte : {stats}")

    if (args.build_index or args.force_rebuild) and not args.dry_run:
        if args.force_rebuild:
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
        elif stats["downloaded"] > 0 or stats.get("pruned", 0) > 0 or not args.out.exists():
            update_embeddings_incremental(args.ref_dir, args.out)
        else:
            print("Aucun nouveau scan téléchargé : index déjà à jour.")


if __name__ == "__main__":
    main()
