"""Manifiesto externo seguro de carpetas fuente y enumeración virtual multi-unidad.

Almacena enlaces lógicos de carpetas de origen en `mission_dir/raw/linked_<kind>.json`
(siempre FUERA de `raw/<kind>/`, imposible de envenenar vía `/api/upload`),
enumerando archivos con rutas virtuales POSIX (`<entry_name>/<rel>`) para evitar
errores `os.path.relpath` entre unidades distintas en Windows (`D:` vs `E:`) y
deduplicando de forma case-insensitive en Windows.
"""

from __future__ import annotations

import collections
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Sequence

from core.platform_utils import is_unc_path, is_within_root

_EXCLUDED_EXACT = {"videos", "video", "calib", "360", "rgb_360"}
_SAFE_KIND_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def es_subdir_excluido(dirname: str) -> bool:
    """True si el nombre de subcarpeta corresponde a material no cartográfico."""
    if os.environ.get("RAPTOR_INCLUDE_ALL_DIRS") == "1":
        return False
    low = dirname.strip().lower()
    if not low:
        return False
    if "audiovisual" in low or "panoramica" in low or "panorama" in low:
        return True
    return low in _EXCLUDED_EXACT or low.endswith("_360")


def _validate_kind(kind: str) -> str:
    k = str(kind or "").strip()
    if not k or not _SAFE_KIND_RE.match(k):
        raise ValueError(f"Tipo de fuente inválido: {kind!r}")
    return k


def manifest_path(mission_dir: str | Path, kind: str) -> Path:
    """Devuelve `mission_dir/raw/linked_<kind>.json` (siempre fuera de `raw/<kind>/`)."""
    k = _validate_kind(kind)
    return Path(mission_dir) / "raw" / f"linked_{k}.json"


def _write_manifest_atomic(mpath: Path, entries: list[dict[str, str]]) -> None:
    mpath.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".linked_", suffix=".tmp", dir=str(mpath.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
        os.replace(tmp_path, mpath)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _sanitize_entry_name(raw_name: str, fallback: str = "carpeta") -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", "_", str(raw_name or "").strip()).strip(". ")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    return cleaned


def _load_raw_manifest(mpath: Path) -> list[dict[str, str]]:
    if not mpath.is_file():
        return []
    try:
        with open(mpath, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if isinstance(data, dict) and isinstance(data.get("folders"), list):
        items = data["folders"]
    elif isinstance(data, list):
        items = data
    else:
        return []

    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        path = str(item.get("path") or "").strip()
        if not name or not path:
            continue
        if "/" in name or "\\" in name or name in (".", ".."):
            continue
        if is_unc_path(path):
            continue
        out.append({"name": name, "path": path})
    return out


def load_linked_folders(
    mission_dir: str | Path,
    kind: str,
    allowed_roots: Sequence[str | Path] | None = None,
) -> list[dict[str, str]]:
    """Carga las carpetas enlazadas válidas de `raw/linked_<kind>.json`.

    Ignora entradas malformadas o UNC y revalida cada ruta contra `allowed_roots`
    con `is_within_root` cuando `allowed_roots` está definido.
    """
    mpath = manifest_path(mission_dir, kind)
    entries = _load_raw_manifest(mpath)
    if allowed_roots is None:
        return entries

    valid_roots = [r for r in allowed_roots if str(r or "").strip() and not is_unc_path(r)]
    if not valid_roots:
        return []
    return [e for e in entries if any(is_within_root(e["path"], root) for root in valid_roots)]


def add_linked_folder(
    mission_dir: str | Path,
    kind: str,
    name: str,
    target_path: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> dict[str, str]:
    """Registra una carpeta fuente en `raw/linked_<kind>.json` sin copiar ni tocar el destino."""
    t_str = str(target_path or "").strip()
    if not t_str or is_unc_path(t_str):
        raise ValueError(f"Ruta fuente inválida o UNC: {target_path!r}")
    if allowed_roots is not None:
        if not any(is_within_root(t_str, root) for root in allowed_roots if str(root or "").strip()):
            raise ValueError(f"La ruta {t_str!r} está fuera de las raíces permitidas.")

    target_resolved = Path(t_str).resolve()
    if not target_resolved.is_dir():
        raise ValueError(f"La carpeta fuente no existe o no es un directorio: {t_str!r}")

    mpath = manifest_path(mission_dir, kind)
    entries = _load_raw_manifest(mpath)
    target_key = os.path.normcase(str(target_resolved))
    for existing in entries:
        try:
            if os.path.normcase(str(Path(existing["path"]).resolve())) == target_key:
                return existing
        except OSError:
            continue

    base = _sanitize_entry_name(name or target_resolved.name, fallback=target_resolved.name or "carpeta")
    used_names = {e["name"].lower() for e in entries}
    cand = base
    idx = 2
    while cand.lower() in used_names:
        cand = f"{base}-{idx}"
        idx += 1

    new_entry = {"name": cand, "path": str(target_resolved)}
    entries.append(new_entry)
    _write_manifest_atomic(mpath, entries)
    return new_entry


def remove_linked_folder(mission_dir: str | Path, kind: str, name: str) -> bool:
    """Elimina una entrada del manifiesto JSON; NUNCA toca ni borra archivos del destino."""
    mpath = manifest_path(mission_dir, kind)
    entries = _load_raw_manifest(mpath)
    kept = [e for e in entries if e["name"] != name]
    if len(kept) == len(entries):
        return False
    _write_manifest_atomic(mpath, kept)
    return True


def clear_linked_folders(mission_dir: str | Path, kind: str) -> None:
    """Vacía/elimina el manifiesto JSON; NUNCA toca ni borra archivos del destino."""
    mpath = manifest_path(mission_dir, kind)
    try:
        mpath.unlink()
    except FileNotFoundError:
        pass


def _dir_visit_key(path_str: str) -> tuple[str, object] | None:
    try:
        st = os.stat(path_str)
    except OSError:
        return None
    if st.st_ino != 0:
        return ("ino", (st.st_dev, st.st_ino))
    return ("path", os.path.normcase(os.path.realpath(path_str)))


def _walk_source_tree(
    root_dir: Path,
    *,
    virtual_prefix: str = "",
    preserve_level1_symlinks: bool = False,
    filter_non_photogrammetric: bool = True,
) -> list[tuple[str, Path]]:
    """Recorre `root_dir` devolviendo `(virtual_rel_posix, Path)` sin bucles ni crash `st_ino==0`."""
    root_str = str(root_dir)
    if not os.path.isdir(root_str):
        return []

    root_real_norm = os.path.normcase(os.path.realpath(root_str))
    visited: set[tuple[str, object]] = set()
    results: list[tuple[str, Path]] = []

    for curr_root, dirs, files in os.walk(root_str, followlinks=True):
        vkey = _dir_visit_key(curr_root)
        if vkey is None or vkey in visited:
            dirs[:] = []
            continue
        visited.add(vkey)

        at_root = os.path.normcase(os.path.realpath(curr_root)) == root_real_norm
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            d_path = os.path.join(curr_root, d)
            if preserve_level1_symlinks and at_root and os.path.islink(d_path):
                kept_dirs.append(d)
                continue
            if not filter_non_photogrammetric or not es_subdir_excluido(d):
                kept_dirs.append(d)
        dirs[:] = kept_dirs

        rel_dir = os.path.relpath(curr_root, root_str)
        rel_dir_posix = "" if rel_dir in ("", ".") else rel_dir.replace("\\", "/")

        for fname in sorted(files):
            fpath = Path(curr_root) / fname
            if rel_dir_posix:
                rel_inside = f"{rel_dir_posix}/{fname}"
            else:
                rel_inside = fname
            vrel = f"{virtual_prefix}/{rel_inside}" if virtual_prefix else rel_inside
            results.append((vrel, fpath))

    return results


def iter_source_files(
    raw_kind_dir: str | Path,
    mission_dir: str | Path | None = None,
    kind: str | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
    filter_non_photogrammetric: bool = True,
) -> list[tuple[str, Path]]:
    """Enumera `(virtual_rel, real_path)` desde `raw/<kind>/`, symlinks heredados y `linked_<kind>.json`.

    - Orden determinista por `virtual_rel` (separador `/`).
    - Deduplicación case-insensitive por ruta real resuelta (evita duplicados `*.jpg`/`*.JPG`
      en Windows y solapamientos entre symlinks y manifiesto).
    - Nunca llama a `os.path.relpath` entre unidades distintas de Windows.
    - Nunca poda las raíces de nivel 1 declaradas explícitamente por el usuario.
    """
    raw_p = Path(raw_kind_dir)
    if mission_dir is None and kind is None and raw_p.parent.name == "raw":
        mission_dir = raw_p.parent.parent
        kind = raw_p.name

    collected: list[tuple[str, Path]] = []

    if raw_p.is_dir():
        collected.extend(
            _walk_source_tree(
                raw_p,
                virtual_prefix="",
                preserve_level1_symlinks=True,
                filter_non_photogrammetric=filter_non_photogrammetric,
            )
        )

    if mission_dir is not None and kind is not None:
        linked = load_linked_folders(mission_dir, kind, allowed_roots=allowed_roots)
        for entry in linked:
            target = Path(entry["path"])
            if not target.is_dir():
                continue
            collected.extend(
                _walk_source_tree(
                    target,
                    virtual_prefix=entry["name"],
                    preserve_level1_symlinks=False,
                    filter_non_photogrammetric=filter_non_photogrammetric,
                )
            )

    collected.sort(key=lambda pair: (pair[0].lower(), pair[0]))

    deduped: list[tuple[str, Path]] = []
    seen_real: set[str] = set()
    for vrel, rpath in collected:
        try:
            key = os.path.normcase(os.path.realpath(str(rpath)))
        except OSError:
            key = os.path.normcase(str(rpath))
        if key in seen_real:
            continue
        seen_real.add(key)
        deduped.append((vrel, rpath))

    return deduped


def disambiguate_virtual_paths(pairs: list[tuple[str, Path]]) -> dict[Path, str]:
    """Asigna nombres destino sin colisiones desde pares `(virtual_rel, real_path)`.

    Conserva el basename intacto cuando es único (preservando pares `_V`/`_T`,
    emparejamiento `.MRK` y firmas ODM). Cuando hay colisión real de basename
    (case-insensitive para compatibilidad con Windows), prefija con la subcarpeta
    virtual saneada (`<subcarpeta>__<basename>`), sin usar `os.path.relpath`
    entre unidades.
    """
    ordered = sorted(pairs, key=lambda pair: (pair[0].lower(), pair[0]))
    counts: collections.Counter[str] = collections.Counter()
    for vrel, rpath in ordered:
        base = vrel.rsplit("/", 1)[-1] if "/" in vrel else rpath.name
        counts[base.lower()] += 1

    used_lower: set[str] = set()
    for vrel, rpath in ordered:
        base = vrel.rsplit("/", 1)[-1] if "/" in vrel else rpath.name
        if counts[base.lower()] == 1:
            used_lower.add(base.lower())

    mapping: dict[Path, str] = {}
    for vrel, rpath in ordered:
        norm_vrel = vrel.replace("\\", "/")
        if "/" in norm_vrel:
            rel_dir, base = norm_vrel.rsplit("/", 1)
        else:
            rel_dir, base = "", rpath.name

        if counts[base.lower()] == 1:
            mapping[rpath] = base
            continue

        if rel_dir in ("", "."):
            prefix = "root"
        else:
            norm_rel = rel_dir.replace("/", "_")
            prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", norm_rel).strip("._") or "sub"

        cand = f"{prefix}__{base}"
        idx = 2
        while cand.lower() in used_lower:
            cand = f"{prefix}_{idx}__{base}"
            idx += 1
        used_lower.add(cand.lower())
        mapping[rpath] = cand

    return mapping
