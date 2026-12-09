"""
Construit un dataset visuel de style graphique par dessinateur et origine Inducks :
- uniquement des entrées mono-dessinateur (artsummary = ',CODE,')
- uniquement <= 1 page (entirepages <= 1), illustrations ('i') et couvertures ('c')
- réutilise en priorité les scans déjà téléchargés dans data/references_inducks

Produit pipeline/models/artist_embeddings.npz avec prototypes par dessinateur et par origine.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

VISION_DIR = Path(__file__).resolve().parent
PIPELINE_DIR = VISION_DIR.parent
if str(VISION_DIR) not in sys.path:
    sys.path.insert(0, str(VISION_DIR))

from build_inducks_vision_dataset import (
    DEFAULT_REF_DIR as HERO_REF_DIR,
    download_and_prepare,
    find_default_db,
    resolve_inducks_scan_url,
)

DEFAULT_ARTIST_REF_DIR = VISION_DIR / "data" / "references_artists"
DEFAULT_ARTIST_NPZ = PIPELINE_DIR / "models" / "artist_embeddings.npz"


def extract_origin_prefix(storycode: str) -> str:
    """Extrait l'origine Inducks d'un storycode (ex: 'I TL 3600-1' -> 'I', 'D 2011-072' -> 'D')."""
    sc = (storycode or "").strip()
    if not sc:
        return ""
    head = sc.split()[0]
    if head in ("FC", "IC", "BC", "GC", "RC", "XC", "QC") and len(head) >= 2:
        return head[0]
    for prefix in ("XPW", "XFC", "AR", "BR", "F", "I", "D", "H", "W", "B", "S", "G", "K", "M", "N", "Q", "U", "Z"):
        if head == prefix or head.startswith(prefix):
            return prefix
    return head[:2]


def discover_mono_artists(conn: sqlite3.Connection, min_scans: int = 20) -> List[str]:
    """Découvre tous les dessinateurs Inducks ayant au moins `min_scans` scans mono-auteur (c/i <= 1p)."""
    rows = conn.execute(
        """
        SELECT TRIM(sv.artsummary, ',') AS artist, COUNT(DISTINCT sv.storycode) AS cnt
        FROM storyversions sv
        JOIN inducks_entry e ON e.storyversioncode = sv.storyversioncode
        JOIN inducks_entryurl eu ON eu.entrycode = e.entrycode
        WHERE sv.entirepages <= 1
          AND sv.kind IN ('c', 'i')
          AND sv.artsummary LIKE ',%,'
          AND sv.artsummary NOT LIKE ',%,%,'
          AND LENGTH(TRIM(sv.artsummary, ',')) >= 1
          AND TRIM(sv.artsummary, ',') NOT IN ('--', '-', '?')
          AND sv.artsummary NOT LIKE '%?%'
          AND LOWER(sv.artsummary) NOT LIKE '%studio%'
          AND eu.url IS NOT NULL AND eu.url != ''
        GROUP BY artist
        HAVING cnt >= ?
        ORDER BY cnt DESC
        """,
        (min_scans,),
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def query_all_mono_artist_scans(
    conn: sqlite3.Connection,
    artists: Iterable[str],
    per_artist: int = 150,
    illu_ratio: float = 0.5,
) -> Dict[str, List[Tuple[str, str, str, str, str]]]:
    """Charge en une seule requête SQLite tous les scans mono-dessinateur groupés par artiste (priorité aux auto-encrés)."""
    wanted = {a for a in artists if a and a not in ("--", "-", "?")}
    by_art_i: Dict[str, List[Tuple[str, str, str, str, str]]] = {}
    by_art_c: Dict[str, List[Tuple[str, str, str, str, str]]] = {}
    seen_sc: Dict[str, set[Tuple[str, str]]] = {}
    sql = """
        SELECT TRIM(sv.artsummary, ',') AS artist,
               TRIM(COALESCE(sv.inksummary, ''), ',') AS ink,
               sv.storycode, sv.kind, eu.sitecode, eu.url
        FROM storyversions sv
        JOIN inducks_entry e ON e.storyversioncode = sv.storyversioncode
        JOIN inducks_entryurl eu ON eu.entrycode = e.entrycode
        WHERE sv.entirepages <= 1
          AND sv.kind IN ('c', 'i')
          AND sv.artsummary LIKE ',%,'
          AND sv.artsummary NOT LIKE ',%,%,'
          AND eu.url IS NOT NULL AND eu.url != ''
        ORDER BY
          CASE WHEN sv.inksummary = sv.artsummary OR sv.inksummary IS NULL OR sv.inksummary = '' THEN 0 ELSE 1 END,
          CASE WHEN eu.sitecode = 'webusers' THEN 0 ELSE 1 END,
          eu.url DESC
    """
    for artist, ink, sc, kind, sitecode, url in conn.execute(sql):
        if artist not in wanted:
            continue
        s = seen_sc.setdefault(artist, set())
        if (kind, sc) in s:
            continue
        s.add((kind, sc))
        target = by_art_i if kind == "i" else by_art_c
        target.setdefault(artist, []).append((sc, kind, sitecode, url, ink or ""))

    out: Dict[str, List[Tuple[str, str, str, str, str]]] = {}
    for artist in wanted:
        i_list = by_art_i.get(artist, [])
        c_list = by_art_c.get(artist, [])
        if per_artist <= 0:
            out[artist] = i_list + c_list
        else:
            target_i = int(per_artist * illu_ratio)
            picked_i = i_list[:target_i]
            picked_c = c_list[: max(0, per_artist - len(picked_i))]
            if len(picked_i) + len(picked_c) < per_artist:
                picked_i = i_list[: per_artist - len(picked_c)]
            out[artist] = (picked_i + picked_c)[:per_artist]
    return out


def index_existing_hero_scans(hero_ref_dir: Path) -> Dict[str, Path]:
    """Indexe les scans déjà présents dans references_inducks pour éviter les re-téléchargements."""
    existing: Dict[str, Path] = {}
    if not hero_ref_dir.exists():
        return existing
    for p in hero_ref_dir.rglob("*.jpg"):
        existing.setdefault(p.name, p)
    return existing


def build_artist_dataset(
    db_path: Path,
    ref_dir: Path,
    artists: Iterable[str],
    per_artist: int = 150,
    color_only: bool = True,
    delay: float = 0.0,
    workers: int = 8,
    dry_run: bool = False,
) -> Tuple[dict, Dict[str, dict]]:
    """Collecte les scans mono-dessinateur en parallèle et enregistre leurs métadonnées d'origine."""
    conn = sqlite3.connect(str(db_path))
    stats = {"downloaded": 0, "reused": 0, "cached": 0, "skipped_bw": 0, "errors": 0, "planned": 0}
    bw_cache_path = ref_dir / ".skipped_bw.txt"
    err_log_path = ref_dir / ".errors.log"
    seen_bw = set(bw_cache_path.read_text(encoding="utf-8", errors="ignore").splitlines()) if bw_cache_path.exists() else set()
    new_bw: list[str] = []
    err_lines: list[str] = []
    artist_list = list(artists)
    existing_local = {} if dry_run else index_existing_hero_scans(HERO_REF_DIR)
    item_meta_map: Dict[str, dict] = {}
    lock = threading.Lock()

    try:
        print("Chargement de l'index SQLite des scans dessinateurs (1 requête)...", flush=True)
        scans_by_artist = query_all_mono_artist_scans(conn, artist_list, per_artist=per_artist)
        for a_idx, artist in enumerate(artist_list, 1):
            rows = scans_by_artist.get(artist, [])
            stats["planned"] += len(rows)
            if dry_run:
                n_i = sum(1 for r in rows if r[1] == "i")
                n_c = sum(1 for r in rows if r[1] == "c")
                print(f"  [dry-run] {artist:10s}: {len(rows):4d} scans ({n_i} illustrations, {n_c} couvertures)")
                continue

            safe_artist = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in artist)
            artist_dir = ref_dir / safe_artist
            seen_urls: set[str] = set()
            tasks: list[Tuple[str, str, str, Path, str]] = []
            for sc, kind, sitecode, raw_url, ink in rows:
                url = resolve_inducks_scan_url(sitecode, raw_url)
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                safe_sc = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (sc or "")).strip("_")
                if not safe_sc:
                    safe_sc = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
                fname = f"{safe_sc}.jpg"
                dest = artist_dir / fname
                item_meta_map[str(dest.resolve())] = {
                    "artist": artist,
                    "ink": ink,
                    "origin": extract_origin_prefix(sc),
                    "storycode": sc,
                    "kind": kind,
                }
                key_id = f"{safe_artist}/{kind}_{safe_sc}"
                if color_only and key_id in seen_bw:
                    stats["skipped_bw"] += 1
                elif dest.exists():
                    stats["cached"] += 1
                elif fname in existing_local:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.link(existing_local[fname], dest)
                    except OSError:
                        shutil.copy2(existing_local[fname], dest)
                    stats["reused"] += 1
                else:
                    tasks.append((sc, kind, url, dest, key_id))

            total_t = len(tasks)
            if not tasks:
                print(
                    f"  [{a_idx}/{len(artist_list)} {artist}] 0 à télécharger "
                    f"(reused={stats['reused']} cache={stats['cached']} bw={stats['skipped_bw']})",
                    flush=True,
                )
                continue

            def _job(item: Tuple[str, str, str, Path, str]) -> Tuple[str, str, str, str, str]:
                sc_i, kind_i, url_i, dest_i, key_i = item
                try:
                    st = download_and_prepare(url_i, dest_i, kind=kind_i, color_only=color_only, cover_top_crop=0.0)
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
                            err_lines.append(f"{artist}\t{sc_i}\t{url_i}\t{err_msg}")
                            if stats["errors"] <= 5:
                                print(f"\n  [!] Erreur {artist} {sc_i}: {err_msg}", flush=True)
                        else:
                            stats[st] = stats.get(st, 0) + 1
                            if st == "skipped_bw":
                                seen_bw.add(key_i)
                                new_bw.append(key_i)
                        if done_t == 1 or done_t % 20 == 0 or done_t == total_t:
                            print(
                                f"\r  [{a_idx}/{len(artist_list)} {artist}] {done_t}/{total_t} "
                                f"| dl={stats['downloaded']} reused={stats['reused']} cache={stats['cached']} bw={stats['skipped_bw']} err={stats['errors']}   ",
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
    return stats, item_meta_map


def build_artist_index(ref_dir: Path, out_npz: Path, item_meta_map: Dict[str, dict], force_rebuild: bool = False) -> None:
    """Construit ou met à jour artist_embeddings.npz avec prototypes par dessinateur et origine."""
    import numpy as np
    import torch
    import embeddings_builder as eb

    all_items = eb.scan_reference_images(str(ref_dir))
    if not all_items:
        print("Aucune image trouvée pour les dessinateurs.")
        return

    old_embs = None
    old_meta: list = []
    known_paths: set[str] = set()
    pruned_count = 0
    if out_npz.exists() and not force_rebuild:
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
            print(f"Purge dessinateurs : {pruned_count} vecteur(s) obsolète(s) retiré(s).")
        known_paths = {m.get("filepath", "") for m in old_meta}

    new_items = [
        it for it in all_items
        if os.path.relpath(it["filepath"], os.path.dirname(eb.__file__)) not in known_paths
    ]
    if not new_items and not pruned_count and old_embs is not None:
        print("Index dessinateurs déjà à jour (0 nouvelle image, 0 purge).")
        return

    if new_items:
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model = eb.load_dinov2_model(device=device)
        new_embs, new_meta = eb.extract_embeddings(new_items, model, device=device)
        for m, it in zip(new_meta, new_items):
            extra = item_meta_map.get(str(Path(it["filepath"]).resolve()), {})
            m["artist"] = extra.get("artist", m["hero"])
            m["ink"] = extra.get("ink", "")
            m["origin"] = extra.get("origin", "")
            m["storycode"] = extra.get("storycode", "")
            m["kind"] = extra.get("kind", "")
        embs = np.vstack([old_embs, new_embs]) if (old_embs is not None and len(old_embs) and len(new_embs)) else (new_embs if len(new_embs) else old_embs)
        meta = old_meta + new_meta
    else:
        embs = old_embs
        meta = old_meta

    def _centroids(key: str) -> Tuple[np.ndarray, List[str]]:
        groups: Dict[str, List[int]] = {}
        for idx, m in enumerate(meta):
            val = m.get(key, "")
            if val:
                groups.setdefault(val, []).append(idx)
        labels = sorted(groups.keys())
        vecs = []
        for lbl in labels:
            c = np.mean(embs[groups[lbl]], axis=0)
            n = np.linalg.norm(c)
            if n > 1e-6:
                c /= n
            vecs.append(c)
        return (np.array(vecs, dtype=np.float32) if vecs else np.empty((0, 384), dtype=np.float32)), labels

    artist_protos, artist_labels = _centroids("artist")
    origin_protos, origin_labels = _centroids("origin")
    if out_npz.exists():
        shutil.copy2(out_npz, out_npz.with_suffix(".npz.bak"))
    out_npz.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        str(out_npz),
        embeddings=embs,
        metadata=json.dumps(meta, ensure_ascii=False),
        prototypes=artist_protos,
        prototype_artists=json.dumps(artist_labels, ensure_ascii=False),
        origin_prototypes=origin_protos,
        origin_codes=json.dumps(origin_labels, ensure_ascii=False),
    )
    print(f"Index dessinateurs sauvegardé : {embs.shape}, {len(artist_labels)} dessinateurs, {len(origin_labels)} origines -> {out_npz}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Construit le dataset visuel par dessinateur et origine Inducks (<= 1 page mono-auteur)."
    )
    parser.add_argument("--db", type=Path, default=find_default_db(), help="Chemin vers inducks_cache.db")
    parser.add_argument("--ref-dir", type=Path, default=DEFAULT_ARTIST_REF_DIR, help="Dossier de sortie des images")
    parser.add_argument("--out", type=Path, default=DEFAULT_ARTIST_NPZ, help="Index .npz de sortie")
    parser.add_argument("--min-scans", type=int, default=20, help="Nombre min de scans par dessinateur (défaut: 20)")
    parser.add_argument("--per-artist", type=int, default=150, help="Max d'images par dessinateur (0 = sans limite, défaut: 150)")
    parser.add_argument("--include-bw", action="store_true", help="Inclure aussi les scans noir et blanc")
    parser.add_argument("--delay", type=float, default=0.0, help="Pause entre téléchargements par worker (sec, défaut: 0.0)")
    parser.add_argument("--workers", type=int, default=8, help="Nombre de téléchargements parallèles (défaut: 8)")
    parser.add_argument("--dry-run", action="store_true", help="Afficher uniquement les comptages")
    parser.add_argument("--build-index", action="store_true", help="Mettre à jour artist_embeddings.npz (incrémental)")
    parser.add_argument("--force-rebuild", action="store_true", help="Recalculer artist_embeddings.npz depuis zéro")
    args = parser.parse_args()

    if not args.db or not args.db.exists():
        print(f"Erreur : base Inducks introuvable ({args.db}). Précisez --db.", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(str(args.db))
    try:
        artists = discover_mono_artists(conn, min_scans=args.min_scans)
    finally:
        conn.close()
    print(f"Dessinateurs découverts (>= {args.min_scans} scans mono-auteur) : {len(artists)}")

    stats, meta_map = build_artist_dataset(
        db_path=args.db,
        ref_dir=args.ref_dir,
        artists=artists,
        per_artist=args.per_artist,
        color_only=not args.include_bw,
        delay=args.delay,
        workers=args.workers,
        dry_run=args.dry_run,
    )
    print(f"Résumé collecte : {stats}")

    if (args.build_index or args.force_rebuild) and not args.dry_run:
        build_artist_index(args.ref_dir, args.out, meta_map, force_rebuild=args.force_rebuild)


if __name__ == "__main__":
    main()
