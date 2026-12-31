"""Staging multiplataforma en Python puro (port de `setup-data*.sh`).

Organiza `raw/rgb_thermal` y `raw/multispectral` (incluyendo archivos subidos,
symlinks heredados y carpetas enlazadas vía `raw/linked_<kind>.json`) hacia
`mission_dir/data/{rgb_mosaico,termica_mosaico,multiespectral_mosaico,dband_mosaico}`
y `mission_dir/data/mrk/{rgb,dband}` con:
  - Desambiguación determinista de colisiones (`core/sources.py`),
  - Verificación previa de espacio libre en disco antes de copias entre
    volúmenes distintos (R5),
  - Enlace duro (`os.link`) cuando es mismo volumen o `shutil.copy2` si no,
    en modo estrictamente solo lectura sobre las fuentes originales.
"""

from __future__ import annotations

import collections
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
from typing import Sequence

from core.platform_utils import check_free_disk_bytes
from core.sources import disambiguate_virtual_paths, iter_source_files
from core.thermal_sensors import is_thermal_image, non_dirp_enabled

RGB_PREFERRED_SUFFIXES = ("_V.JPG", "_W.JPG")
RGB_FALLBACK_SUFFIXES = (".JPG", ".JPEG", ".PNG", ".TIF", ".TIFF")
THERMAL_PREFERRED_SUFFIXES = ("_T.JPG", "_T.JPEG")
MS_BAND_SUFFIXES = ("_MS_G.TIF", "_MS_R.TIF", "_MS_RE.TIF", "_MS_NIR.TIF")
MS_BANDS = ("G", "R", "RE", "NIR")
_MS_BAND_RE = re.compile(r"_MS_(G|R|RE|NIR)\.TIF$", re.IGNORECASE)


def _default_nprocs(megapixels: float) -> int:
    override = os.environ.get("MAX_CONCURRENCY", "").strip()
    if override:
        try:
            return max(1, int(override))
        except ValueError:
            pass
    try:
        from scripts.hardware import safe_concurrency

        return max(1, int(safe_concurrency(megapixels)))
    except Exception:
        return max(1, min(4, os.cpu_count() or 4))


def _ensure_disk_space_for_plan(dst_dir: Path, copy_plan: list[tuple[Path, Path]]) -> None:
    """Verifica espacio libre (R5) cuando hay archivos que deben copiarse entre volúmenes."""
    if not copy_plan:
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    try:
        dst_dev = os.stat(dst_dir).st_dev
    except OSError:
        dst_dev = None

    bytes_needed = 0
    for src, dst in copy_plan:
        if dst.is_file():
            continue
        try:
            st = os.stat(src)
        except OSError:
            continue
        if dst_dev is None or st.st_dev != dst_dev:
            bytes_needed += st.st_size

    if bytes_needed <= 0:
        return

    free_bytes = check_free_disk_bytes(dst_dir)
    if free_bytes is not None and free_bytes < bytes_needed:
        need_mb = bytes_needed / (1024 * 1024)
        free_mb = free_bytes / (1024 * 1024)
        raise OSError(
            f"Espacio insuficiente en disco para staging en '{dst_dir}': "
            f"se requieren {need_mb:.1f} MB y solo hay {free_mb:.1f} MB libres."
        )


def _link_or_copy_readonly(src: Path, dst: Path) -> None:
    """Hardlink si es posible en el mismo volumen; si no, `shutil.copy2` sin tocar `src`."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _execute_staging_plan(
    pairs: list[tuple[str, Path]],
    dst_dir: Path,
    nprocs: int,
) -> int:
    """Ejecuta el plan de staging con desambiguación y devuelve cuántos archivos nuevos se copiaron."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    if not pairs:
        return 0

    name_map = disambiguate_virtual_paths(pairs)
    plan: list[tuple[Path, Path]] = []
    for _vrel, src in pairs:
        dst_name = name_map[src]
        dst = dst_dir / dst_name
        if not dst.is_file():
            plan.append((src, dst))

    if not plan:
        return 0

    _ensure_disk_space_for_plan(dst_dir, plan)

    workers = max(1, min(int(nprocs), len(plan)))
    if workers == 1:
        for src, dst in plan:
            _link_or_copy_readonly(src, dst)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda item: _link_or_copy_readonly(item[0], item[1]), plan))
    return len(plan)


def _stage_mrk_files(mrk_pairs: list[tuple[str, Path]], mrk_dst: Path) -> int:
    """Limpia `mrk_dst` y copia archivos `*Timestamp.MRK` sin colisiones ni mutar fuentes."""
    if mrk_dst.exists():
        shutil.rmtree(mrk_dst, ignore_errors=True)
    if not mrk_pairs:
        return 0

    mrk_dst.mkdir(parents=True, exist_ok=True)
    plan: list[tuple[Path, Path]] = []
    used: set[str] = set()
    idx = 0
    for _vrel, src in sorted(mrk_pairs, key=lambda p: (p[0].lower(), p[0])):
        base = src.name
        cand = base
        while cand.lower() in used or (mrk_dst / cand).exists():
            idx += 1
            cand = f"{idx}_{base}"
        used.add(cand.lower())
        plan.append((src, mrk_dst / cand))

    _ensure_disk_space_for_plan(mrk_dst, plan)
    for src, dst in plan:
        _link_or_copy_readonly(src, dst)
    return len(plan)


def _classify_rgb_thermal_pairs(
    all_pairs: list[tuple[str, Path]],
) -> tuple[list[tuple[str, Path]], list[tuple[str, Path]], list[tuple[str, Path]]]:
    rgb_pref = [(v, p) for v, p in all_pairs if p.name.upper().endswith(RGB_PREFERRED_SUFFIXES)]
    if rgb_pref:
        rgb_pairs = rgb_pref
    else:
        check_thermal = non_dirp_enabled()
        rgb_pairs = []
        for v, p in all_pairs:
            bname_u = p.name.upper()
            if not bname_u.endswith(RGB_FALLBACK_SUFFIXES):
                continue
            stem_u = bname_u.rsplit(".", 1)[0]
            if stem_u.endswith(("_T", "_D", "_MASK")):
                continue
            if "_MS_" in bname_u:
                continue
            if check_thermal and is_thermal_image(p):
                continue
            rgb_pairs.append((v, p))

    th_pref = [(v, p) for v, p in all_pairs if p.name.upper().endswith(THERMAL_PREFERRED_SUFFIXES)]
    if th_pref:
        thermal_pairs = th_pref
    else:
        thermal_pairs = [(v, p) for v, p in all_pairs if is_thermal_image(p)]

    mrk_pairs = [(v, p) for v, p in all_pairs if p.name.upper().endswith("TIMESTAMP.MRK")]
    return rgb_pairs, thermal_pairs, mrk_pairs


def stage_rgb_thermal(
    mission_dir: str | Path,
    *,
    src_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
    nprocs: int | None = None,
) -> dict:
    """Organiza `raw/rgb_thermal` hacia `data/rgb_mosaico/`, `data/termica_mosaico/` y `data/mrk/rgb/`."""
    m_dir = Path(mission_dir)
    raw_dir = Path(src_dir) if src_dir is not None else (m_dir / "raw" / "rgb_thermal")
    d_dir = Path(data_dir) if data_dir is not None else (m_dir / "data")
    rgb_dst = d_dir / "rgb_mosaico"
    th_dst = d_dir / "termica_mosaico"
    mrk_dst = d_dir / "mrk" / "rgb"
    rgb_dst.mkdir(parents=True, exist_ok=True)
    th_dst.mkdir(parents=True, exist_ok=True)

    eff_nprocs = _default_nprocs(12.3) if nprocs is None else max(1, int(nprocs))
    all_pairs = iter_source_files(
        raw_dir,
        mission_dir=m_dir,
        kind="rgb_thermal",
        allowed_roots=allowed_roots,
    )
    rgb_pairs, thermal_pairs, mrk_pairs = _classify_rgb_thermal_pairs(all_pairs)

    rgb_staged = _execute_staging_plan(rgb_pairs, rgb_dst, eff_nprocs)
    th_staged = _execute_staging_plan(thermal_pairs, th_dst, eff_nprocs)
    mrk_staged = _stage_mrk_files(mrk_pairs, mrk_dst)

    rgb_total = sum(1 for p in rgb_dst.iterdir() if p.is_file())
    th_total = sum(1 for p in th_dst.iterdir() if p.is_file())
    return {
        "rgb_found": len(rgb_pairs),
        "rgb_staged": rgb_staged,
        "rgb_total": rgb_total,
        "thermal_found": len(thermal_pairs),
        "thermal_staged": th_staged,
        "thermal_total": th_total,
        "mrk_staged": mrk_staged,
    }


def _validate_multispectral_bands(ms_dst: Path) -> dict[str, int]:
    """Valida presencia y paridad exacta de las 4 bandas MS (`G`, `R`, `RE`, `NIR`)."""
    band_counts = {b: 0 for b in MS_BANDS}
    captures: dict[str, set[str]] = collections.defaultdict(set)
    for entry in sorted(ms_dst.iterdir()):
        if not entry.is_file():
            continue
        m = _MS_BAND_RE.search(entry.name)
        if not m:
            continue
        band = m.group(1).upper()
        prefix = entry.name[: m.start()]
        band_counts[band] += 1
        captures[prefix].add(band)

    missing = [b for b in MS_BANDS if band_counts[b] == 0]
    if missing:
        raise ValueError(
            f"Faltan bandas multiespectrales: {', '.join(missing)}. "
            "ODM requiere las 4 bandas (*_MS_G.TIF, *_MS_R.TIF, *_MS_RE.TIF, *_MS_NIR.TIF)."
        )

    if len(set(band_counts.values())) > 1:
        incomplete = sorted((pref, len(bands)) for pref, bands in captures.items() if len(bands) != 4)
        sample = ", ".join(f"{pref} ({cnt}/4)" for pref, cnt in incomplete[:10])
        more = f" (+{len(incomplete) - 10} más)" if len(incomplete) > 10 else ""
        raise ValueError(
            f"Las bandas multiespectrales no están parejas "
            f"(G={band_counts['G']}, R={band_counts['R']}, RE={band_counts['RE']}, NIR={band_counts['NIR']}). "
            f"Capturas incompletas: {sample}{more}"
        )
    return band_counts


def stage_multispectral(
    mission_dir: str | Path,
    *,
    src_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
    nprocs: int | None = None,
    validate_bands: bool = True,
) -> dict:
    """Organiza `raw/multispectral` hacia `data/multiespectral_mosaico/`, `data/dband_mosaico/` y `data/mrk/dband/`."""
    m_dir = Path(mission_dir)
    raw_dir = Path(src_dir) if src_dir is not None else (m_dir / "raw" / "multispectral")
    d_dir = Path(data_dir) if data_dir is not None else (m_dir / "data")
    ms_dst = d_dir / "multiespectral_mosaico"
    dband_dst = d_dir / "dband_mosaico"
    mrk_dst = d_dir / "mrk" / "dband"
    ms_dst.mkdir(parents=True, exist_ok=True)
    dband_dst.mkdir(parents=True, exist_ok=True)

    eff_nprocs = _default_nprocs(5.0) if nprocs is None else max(1, int(nprocs))
    all_pairs = iter_source_files(
        raw_dir,
        mission_dir=m_dir,
        kind="multispectral",
        allowed_roots=allowed_roots,
    )

    ms_pairs = [(v, p) for v, p in all_pairs if p.name.upper().endswith(MS_BAND_SUFFIXES)]
    dband_pairs = [(v, p) for v, p in all_pairs if p.name.upper().endswith("_D.JPG")]
    mrk_pairs = [(v, p) for v, p in all_pairs if p.name.upper().endswith("TIMESTAMP.MRK")]

    ms_staged = _execute_staging_plan(ms_pairs, ms_dst, eff_nprocs)
    dband_staged = _execute_staging_plan(dband_pairs, dband_dst, eff_nprocs)
    mrk_staged = _stage_mrk_files(mrk_pairs, mrk_dst)

    band_counts = _validate_multispectral_bands(ms_dst) if validate_bands else {}
    dband_total = sum(1 for p in dband_dst.iterdir() if p.is_file() and p.name.upper().endswith("_D.JPG"))
    return {
        "ms_found": len(ms_pairs),
        "ms_staged": ms_staged,
        "band_counts": band_counts,
        "dband_found": len(dband_pairs),
        "dband_staged": dband_staged,
        "dband_total": dband_total,
        "mrk_staged": mrk_staged,
    }
