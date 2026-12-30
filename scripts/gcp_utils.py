#!/usr/bin/env python3
"""Utilidades centrales para puntos de control terrestre (GCP) en RAPTOR.

Fuente única de verdad (SSOT) para:
  - Validación sintáctica y de CRS compatible 1:1 con ODM 3.6.2
    (`/code/opendm/location.py` + `/code/opendm/gcp.py`).
  - Emparejamiento multi-sensor (RGB, térmico con remapeo `.jpg` → `.tif` y
    saneamiento de espacios, multiespectral sobre banda primaria OpenSfM,
    banda D), detección de colisiones de nombre `setup-data.sh` (`__`),
    verificación perezosa de dimensiones de píxel y chequeo geométrico 2D/3D
    (mínimo de puntos triangulables y no colinealidad por autovalores 2×2).
  - Preparación atómica de `<proyecto_odm>/gcp_list.txt` + `.raptor_gcp_meta.json`,
    compromiso post-guardas `<proyecto_odm>/.raptor_gcp_used.json` y publicación
    atómica en 3 pasos de productos verticales con sidecar `<dst>.vertical.json`.
  - Consolidación post-ODM en `outputs/gcp_summary.json` (residuales internos
    sin CE90/LE90) y `outputs/ground_control_points.geojson` plano compatible
    con Shapefile/GPKG/GeoJSON/KML, más guardas de datum vertical por archivo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Iterable

MAX_GCP_BYTES = 5 * 1024 * 1024
MIN_UNIQUE_GCPS = 3
RECOMMENDED_UNIQUE_GCPS = 5
MIN_OBS_PER_GCP = 2
RECOMMENDED_OBS_PER_GCP = 3
VALID_VERTICAL_DATUMS = ("unspecified", "orthometric", "ellipsoidal")
VALID_ON_INSUFFICIENT = ("ask", "skip", "include")
SENSORS_ORDER = ("rgb", "thermal", "multispectral", "dband")
SENSOR_PROJECT_DIR = {
    "rgb": "rgb_odm",
    "thermal": "thermal_native_odm",
    "multispectral": "multispectral_odm",
    "dband": "dband_odm",
}
CANONICAL_VERTICAL_FILES = ("dsm.tif", *(f"point_cloud_{s}.copc.laz" for s in SENSORS_ORDER))

_IMAGE_EXTS = (".jpg", ".jpeg", ".tif", ".tiff", ".png")
_MS_BAND_RE = re.compile(r"(_ms_([a-z0-9]+)\.(tiff?))$", re.IGNORECASE)

# Constantes elipsoidales WGS84 para conversión topocéntrica ENU -> LLA sin dependencias externas.
_WGS84_A = 6378137.0
_WGS84_F = 1.0 / 298.257223563
_WGS84_B = _WGS84_A * (1.0 - _WGS84_F)
_WGS84_E2 = _WGS84_F * (2.0 - _WGS84_F)
_WGS84_EP2 = (_WGS84_A * _WGS84_A - _WGS84_B * _WGS84_B) / (_WGS84_B * _WGS84_B)


def normalize_vertical_datum(raw: str | None) -> str:
    """Normaliza y valida el datum vertical declarado de las cotas GCP."""
    if raw is None or str(raw).strip() == "":
        return "unspecified"
    val = str(raw).strip().lower()
    if val not in VALID_VERTICAL_DATUMS:
        raise ValueError(f"Datum vertical GCP inválido: {raw!r}. Válidos: {', '.join(VALID_VERTICAL_DATUMS)}.")
    return val


def normalize_on_insufficient(raw: str | None) -> str:
    """Normaliza y valida la política ante geometría GCP insuficiente."""
    if raw is None or str(raw).strip() == "":
        return "ask"
    val = str(raw).strip().lower()
    if val not in VALID_ON_INSUFFICIENT:
        raise ValueError(
            f"Política ante GCP insuficientes inválida: {raw!r}. Válidas: {', '.join(VALID_ON_INSUFFICIENT)}."
        )
    return val


def _try_import_pyproj_crs():
    try:
        from pyproj import CRS  # type: ignore

        return CRS
    except Exception:
        return None


def parse_srs_header(header: str) -> dict[str, Any]:
    """Valida el encabezado CRS con paridad exacta frente a ODM 3.6.2 (`location.py`).

    Acepta únicamente:
      1. `EPSG:<code>` (prefijo insensible a mayúsculas, entero positivo)
      2. `WGS84 UTM <1..60><N|S>` (`ref[0] == "WGS84"` y `ref[1] == "UTM"`)
      3. Cadena PROJ4 que contenga `+proj` (quitando comillas simples externas)
    """
    if not isinstance(header, str) or not header.strip():
        raise ValueError("Encabezado CRS vacío en archivo GCP.")

    raw = header.strip()
    ref = raw.split(" ")
    crs_cls = _try_import_pyproj_crs()

    if ref[0] == "WGS84":
        if len(ref) == 1:
            raise ValueError(
                "Encabezado CRS 'WGS84' a secas no es válido en ODM. "
                "Use 'EPSG:4326', 'WGS84 UTM <1..60><N|S>' o una cadena '+proj=...'."
            )
        if len(ref) != 3 or ref[1] != "UTM" or len(ref[2]) < 2:
            raise ValueError(
                f"Encabezado UTM inválido: {raw!r}. Formato exacto esperado por ODM: 'WGS84 UTM <1..60><N|S>'."
            )
        zone_part = ref[2][:-1]
        pole = ref[2][-1].upper()
        if not zone_part.isdigit() or pole not in ("N", "S"):
            raise ValueError(
                f"Zona/hemisferio UTM inválido en {raw!r}. Use zona 1..60 seguida de N o S (p. ej. 'WGS84 UTM 18N')."
            )
        zone = int(zone_part)
        if not (1 <= zone <= 60):
            raise ValueError(f"Zona UTM fuera de rango (1..60) en {raw!r}: {zone}.")
        epsg = (32600 + zone) if pole == "N" else (32700 + zone)
        verified = False
        if crs_cls is not None:
            proj4 = f"+proj=utm +zone={zone} +datum=WGS84 +units=m +no_defs=True"
            if pole == "S":
                proj4 += " +south=True"
            try:
                crs_cls.from_proj4(proj4)
                verified = True
            except Exception as exc:
                raise ValueError(f"PROJ no pudo construir CRS para {raw!r}: {exc}") from exc
        return {"raw": raw, "kind": "utm", "epsg": epsg, "verified_pyproj": verified}

    if "+proj" in raw:
        clean_proj = raw.strip("'").strip()
        tokens = clean_proj.split()
        has_proj_token = any(t.startswith("+proj=") and len(t) > 6 for t in tokens)
        if not has_proj_token:
            raise ValueError(
                f"Cadena PROJ4 inválida en encabezado GCP: {raw!r} (debe incluir '+proj=<nombre>', p. ej. '+proj=utm ...')."
            )
        verified = False
        epsg_resolved: int | None = None
        if crs_cls is not None:
            try:
                crs_obj = crs_cls.from_proj4(clean_proj)
                verified = True
                code = crs_obj.to_epsg()
                epsg_resolved = int(code) if code is not None else None
            except Exception as exc:
                raise ValueError(f"Cadena PROJ4 rechazada por PROJ: {raw!r} ({exc})") from exc
        return {"raw": raw, "kind": "proj4", "epsg": epsg_resolved, "verified_pyproj": verified}

    if raw.lower().startswith("epsg:"):
        code_str = raw[5:]
        if not code_str.isdigit():
            raise ValueError(
                f"Código EPSG inválido en encabezado GCP: {raw!r}. Use 'EPSG:<entero_positivo>' sin espacios."
            )
        code = int(code_str)
        if code <= 0:
            raise ValueError(f"Código EPSG debe ser un entero positivo en {raw!r}.")
        verified = False
        if crs_cls is not None:
            try:
                crs_cls.from_epsg(code)
                verified = True
            except Exception as exc:
                raise ValueError(f"Código EPSG:{code} desconocido o inválido en la base PROJ ({exc}).") from exc
        return {"raw": raw, "kind": "epsg", "epsg": code, "verified_pyproj": verified}

    if raw.upper() == "WGS84":
        raise ValueError(
            f"Encabezado CRS {raw!r} no es válido en ODM. "
            "Use 'EPSG:4326', 'WGS84 UTM <1..60><N|S>' o una cadena '+proj=...'."
        )
    raise ValueError(
        f"Encabezado CRS no reconocido: {raw!r}. Formatos válidos en ODM: "
        "'EPSG:<código>', 'WGS84 UTM <1..60><N|S>' o una cadena PROJ4 ('+proj=...')."
    )


def validate_gcp_text(text: str) -> dict[str, Any]:
    """Valida el contenido completo de un `gcp_list.txt` acumulando todos los errores."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(text, str):
        return {
            "ok": False,
            "errors": ["El contenido GCP debe ser una cadena de texto UTF-8."],
            "warnings": [],
            "crs": None,
            "entries": [],
            "unique_points": 0,
            "observations": 0,
        }

    if "\x00" in text:
        return {
            "ok": False,
            "errors": ["El archivo GCP contiene bytes nulos (\\x00); debe ser texto plano UTF-8."],
            "warnings": [],
            "crs": None,
            "entries": [],
            "unique_points": 0,
            "observations": 0,
        }

    clean = text.replace("\ufeff", "")
    active_lines: list[tuple[int, str]] = []
    for idx, raw_line in enumerate(clean.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        active_lines.append((idx, stripped))

    if not active_lines:
        return {
            "ok": False,
            "errors": ["El archivo GCP está vacío (falta encabezado CRS y observaciones)."],
            "warnings": [],
            "crs": None,
            "entries": [],
            "unique_points": 0,
            "observations": 0,
        }

    hdr_line_no, hdr_text = active_lines[0]
    crs_info: dict[str, Any] | None = None
    try:
        crs_info = parse_srs_header(hdr_text)
    except ValueError as exc:
        errors.append(f"Línea {hdr_line_no}: {exc}")

    data_lines = active_lines[1:]
    if not data_lines:
        errors.append("El archivo GCP no contiene observaciones (solo encabezado CRS).")

    entries: list[dict[str, Any]] = []
    label_coords: dict[str, tuple[tuple[float, float, float], int]] = {}
    seen_obs: set[tuple[str, tuple[float, float, float]]] = set()

    is_epsg_4326 = bool(crs_info and crs_info.get("epsg") == 4326)

    for line_no, line in data_lines:
        parts = line.split()
        if len(parts) < 6:
            errors.append(
                f"Línea {line_no}: formato inválido ({len(parts)} columnas); se requieren al menos 6: "
                "geo_x geo_y geo_z im_x im_y nombre_imagen [id_gcp]."
            )
            continue

        try:
            x = float(parts[0])
            y = float(parts[1])
            z = float(parts[2])
            px = float(parts[3])
            py = float(parts[4])
        except ValueError:
            errors.append(f"Línea {line_no}: coordenadas numéricas inválidas ({' '.join(parts[:5])}).")
            continue

        if not all(math.isfinite(v) for v in (x, y, z, px, py)):
            errors.append(f"Línea {line_no}: coordenadas no finitas (NaN/Inf) en ({' '.join(parts[:5])}).")
            continue

        if px < 0.0 or py < 0.0:
            errors.append(f"Línea {line_no}: coordenadas de píxel negativas ({px}, {py}) para '{parts[5]}'.")
            continue

        filename = parts[5]
        if "/" in filename or "\\" in filename or ".." in filename:
            errors.append(
                f"Línea {line_no}: nombre de imagen inválido '{filename}' "
                "(debe ser nombre base sin rutas '/', '\\' ni '..')."
            )
            continue

        if is_epsg_4326 and not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
            errors.append(
                f"Línea {line_no}: coordenadas fuera de rango para EPSG:4326 (X={x}, Y={y}). "
                "En ODM EPSG:4326 exige X=Lon [-180, 180] e Y=Lat [-90, 90] "
                "(verifique Lat/Lon invertidos o coordenadas proyectadas bajo EPSG:4326)."
            )
            continue

        label = parts[6] if len(parts) >= 7 else ""
        extras = " ".join(parts[7:]) if len(parts) >= 8 else ""
        coords_key = (x, y, z)

        if label:
            prev = label_coords.get(label)
            if prev is None:
                label_coords[label] = (coords_key, line_no)
            elif prev[0] != coords_key:
                errors.append(
                    f"Línea {line_no}: el identificador GCP '{label}' aparece con coordenadas {coords_key} "
                    f"distintas a las de la línea {prev[1]} {prev[0]} "
                    "(IDs idénticos con coordenadas distintas colisionan en OpenSfM)."
                )
                continue

        obs_key = (filename, coords_key)
        if obs_key in seen_obs:
            warnings.append(f"Línea {line_no}: observación duplicada para el mismo punto en '{filename}'.")
        seen_obs.add(obs_key)

        entries.append(
            {
                "x": x,
                "y": y,
                "z": z,
                "px": px,
                "py": py,
                "filename": filename,
                "label": label,
                "extras": extras,
                "line_no": line_no,
                "coords_key": coords_key,
            }
        )

    unique_pts = len({e["coords_key"] for e in entries})
    ok = len(errors) == 0 and crs_info is not None and len(entries) > 0
    return {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "crs": crs_info,
        "entries": entries,
        "unique_points": unique_pts,
        "observations": len(entries),
    }


def parse_gcp_text(text: str) -> dict[str, Any]:
    """Parsea texto `gcp_list.txt` o lanza `ValueError` con todos los errores detectados."""
    res = validate_gcp_text(text)
    if not res["ok"]:
        raise ValueError("\n".join(res["errors"]))
    return res


def validate_gcp_file(path: str | os.PathLike) -> dict[str, Any]:
    """Valida archivo `gcp_list.txt` en disco (archivo regular, <= 5 MiB, UTF-8)."""
    p = Path(path)
    base_err = {
        "ok": False,
        "path": str(p),
        "warnings": [],
        "crs": None,
        "entries": [],
        "unique_points": 0,
        "observations": 0,
    }
    if not p.exists():
        return {**base_err, "errors": [f"Archivo GCP no encontrado: {p}"]}
    if not p.is_file():
        return {**base_err, "errors": [f"La ruta GCP no es un archivo regular: {p}"]}

    try:
        st_size = p.stat().st_size
    except OSError as exc:
        return {**base_err, "errors": [f"No se pudo inspeccionar el archivo GCP '{p}': {exc}"]}

    if st_size > MAX_GCP_BYTES:
        return {
            **base_err,
            "errors": [f"El archivo GCP excede el tamaño máximo ({st_size:,} bytes > {MAX_GCP_BYTES:,} bytes)."],
        }

    try:
        with open(p, "rb") as fh:
            raw = fh.read(MAX_GCP_BYTES + 1)
    except OSError as exc:
        return {**base_err, "errors": [f"No se pudo leer el archivo GCP '{p}': {exc}"]}

    if len(raw) > MAX_GCP_BYTES:
        return {
            **base_err,
            "errors": [f"El archivo GCP excede el tamaño máximo permitido ({MAX_GCP_BYTES:,} bytes)."],
        }

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return {**base_err, "errors": [f"El archivo GCP no está codificado en UTF-8 válido: {exc}"]}

    res = validate_gcp_text(text)
    res["path"] = str(p)
    return res


def parse_gcp_file(path: str | os.PathLike) -> dict[str, Any]:
    """Parsea archivo `gcp_list.txt` o lanza `ValueError` con todos los errores."""
    res = validate_gcp_file(path)
    if not res["ok"]:
        raise ValueError("\n".join(res["errors"]))
    return res


def extract_gcp_stems(path: str | os.PathLike) -> set[str]:
    """Extrae basenames y stems en minúsculas de las líneas de datos válidas (best-effort)."""
    out: set[str] = set()
    if not path:
        return out
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size > MAX_GCP_BYTES:
            return out
        with open(p, "rb") as fh:
            raw = fh.read(MAX_GCP_BYTES)
        text = raw.decode("utf-8", errors="replace").replace("\ufeff", "")
    except OSError:
        return out

    saw_header = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not saw_header:
            saw_header = True
            continue
        parts = line.split()
        if len(parts) < 6:
            continue
        try:
            vals = [float(v) for v in parts[:5]]
        except ValueError:
            continue
        if not all(math.isfinite(v) for v in vals) or vals[3] < 0.0 or vals[4] < 0.0:
            continue
        fname = parts[5].strip()
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            continue
        low = fname.lower()
        stem_low = os.path.splitext(low)[0]
        out.add(low)
        if stem_low:
            out.add(stem_low)
    return out


def _is_mask_or_hidden(name: str) -> bool:
    if not name or name.startswith("."):
        return True
    stem, ext = os.path.splitext(name)
    if not ext or ext.lower() not in _IMAGE_EXTS:
        return True
    return len(stem) > 5 and stem.lower().endswith("_mask")


def list_sensor_images(directory: str | os.PathLike) -> list[str]:
    """Lista los nombres base de imágenes válidas (excluyendo ocultos y `*_mask.*`)."""
    d = Path(directory)
    if not d.is_dir():
        return []
    out: list[str] = []
    try:
        for entry in sorted(os.listdir(d)):
            if _is_mask_or_hidden(entry):
                continue
            full = d / entry
            if full.is_file():
                out.append(entry)
    except OSError:
        return []
    return out


def primary_ms_band_suffix(image_names: Iterable[str]) -> str | None:
    """Identifica el sufijo de banda multiespectral primaria con paridad ODM (`auto`).

    Prioridad: RGB -> `_MS_G.TIF` (Green) -> `_MS_B.TIF` (Blue) -> primera `_MS_<X>.TIF` disponible.
    """
    ordered = sorted(image_names) if isinstance(image_names, (set, frozenset)) else list(image_names)
    found: list[tuple[str, str]] = []
    seen_codes: set[str] = set()
    for bname in ordered:
        m = _MS_BAND_RE.search(os.path.basename(bname))
        if not m:
            continue
        raw_suf = m.group(1).upper()
        code = m.group(2).upper()
        if code not in seen_codes:
            seen_codes.add(code)
            found.append((code, raw_suf))
    if not found:
        return None
    for priority_codes in (("RGB", "REDGREENBLUE"), ("G", "GREEN"), ("B", "BLUE")):
        for code, suf in found:
            if code in priority_codes:
                return suf
    return found[0][1]


def _probe_image_dimensions(img_path: Path) -> tuple[int, int] | None:
    """Lee (ancho, alto) desde la cabecera de la imagen sin decodificar píxeles."""
    if not img_path.is_file():
        return None
    try:
        from PIL import Image  # type: ignore

        with Image.open(img_path) as im:
            w, h = im.size
            if w > 0 and h > 0:
                return int(w), int(h)
    except Exception:
        pass
    try:
        from osgeo import gdal  # type: ignore

        ds = gdal.Open(str(img_path))
        if ds is not None:
            w, h = int(ds.RasterXSize), int(ds.RasterYSize)
            ds = None
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return None


def _match_entry_filename(filename: str, sensor: str, names_set: set[str]) -> tuple[str | None, bool]:
    """Empareja un `filename` GCP contra `names_set` según las reglas del sensor.

    Devuelve `(staged_filename, was_remapped)`.
    """
    if filename in names_set:
        return filename, False

    if sensor == "thermal":
        stem, ext = os.path.splitext(filename)
        ext_l = ext.lower()
        clean_stem = "_".join(stem.split())
        candidates: list[str] = []
        if ext_l in (".jpg", ".jpeg"):
            candidates.append(f"{stem}.tif")
            if clean_stem != stem:
                candidates.append(f"{clean_stem}.tif")
        elif ext_l in (".tif", ".tiff"):
            if clean_stem != stem:
                candidates.append(f"{clean_stem}{ext}")
                if f"{clean_stem}.tif" != f"{clean_stem}{ext}":
                    candidates.append(f"{clean_stem}.tif")
        for cand in candidates:
            if cand in names_set:
                return cand, (cand != filename)

    return None, False


def _find_disambiguated_collisions(filename: str, sensor: str, names_list: list[str]) -> list[str]:
    """Detecta si `>= 2` archivos en `names_list` terminan en `__{filename}` (`M8`)."""
    targets = [f"__{filename}"]
    if sensor == "thermal":
        stem, ext = os.path.splitext(filename)
        clean_stem = "_".join(stem.split())
        if ext.lower() in (".jpg", ".jpeg"):
            targets.append(f"__{stem}.tif")
            if clean_stem != stem:
                targets.append(f"__{clean_stem}.tif")
        elif ext.lower() in (".tif", ".tiff") and clean_stem != stem:
            targets.append(f"__{clean_stem}{ext}")
            targets.append(f"__{clean_stem}.tif")

    cands = sorted({n for n in names_list if any(n.endswith(t) for t in targets)})
    return cands if len(cands) >= 2 else []


def _check_xy_collinearity(points_xyz: Iterable[tuple[float, float, float]]) -> tuple[bool, float | None]:
    """Evalúa colinealidad XY en puntos triangulables mediante matriz de covarianza 2×2.

    Colineal si `l1 <= 1e-10` o `(l2 / l1) < 1e-4` con autovalores `l1 >= l2`.
    """
    pts = [(float(p[0]), float(p[1])) for p in points_xyz]
    n = len(pts)
    if n < 3:
        return False, None
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    cxx = sum((p[0] - mx) ** 2 for p in pts) / n
    cyy = sum((p[1] - my) ** 2 for p in pts) / n
    cxy = sum((p[0] - mx) * (p[1] - my) for p in pts) / n
    trace = cxx + cyy
    disc = math.hypot(cxx - cyy, 2.0 * cxy)
    l1 = 0.5 * (trace + disc)
    l2 = max(0.0, 0.5 * (trace - disc))
    if l1 <= 1e-10:
        return True, 0.0
    ratio = l2 / l1
    return ratio < 1e-4, ratio


def evaluate_sensor_gcp(
    parsed: dict[str, Any],
    image_names: Iterable[str],
    sensor: str,
    image_dir: str | os.PathLike | None = None,
) -> dict[str, Any]:
    """Evalúa las observaciones GCP contra las imágenes de un sensor específico."""
    if sensor not in SENSOR_PROJECT_DIR:
        raise ValueError(f"Sensor desconocido: {sensor!r}. Válidos: {', '.join(SENSORS_ORDER)}.")

    ordered_names = [
        os.path.basename(n)
        for n in (sorted(image_names) if isinstance(image_names, (set, frozenset)) else list(image_names))
        if not os.path.basename(n).startswith(".")
        and not (
            len(os.path.splitext(os.path.basename(n))[0]) > 5
            and os.path.splitext(os.path.basename(n))[0].lower().endswith("_mask")
        )
    ]
    names_set = set(ordered_names)
    primary_band = primary_ms_band_suffix(ordered_names) if sensor == "multispectral" else None

    errors: list[str] = []
    warnings: list[str] = []
    insufficient_reasons: list[str] = []
    matched_usable: list[dict[str, Any]] = []
    non_primary_entries: list[dict[str, Any]] = []
    remapped_pairs: list[tuple[str, str]] = []
    remapped_seen: set[tuple[str, str]] = set()
    collisions: dict[str, list[str]] = {}
    unmatched_checked: set[str] = set()
    dim_cache: dict[str, tuple[int, int] | None] = {}
    img_dir_path = Path(image_dir) if image_dir else None

    for entry in parsed.get("entries") or []:
        orig_name = entry["filename"]
        staged_name, was_remapped = _match_entry_filename(orig_name, sensor, names_set)
        if staged_name is None:
            if orig_name not in unmatched_checked:
                unmatched_checked.add(orig_name)
                cands = _find_disambiguated_collisions(orig_name, sensor, ordered_names)
                if cands:
                    collisions[orig_name] = cands
                    errors.append(
                        f"{sensor}: nombre de imagen ambiguo '{orig_name}' tras colisión de carpetas "
                        f"({len(cands)} candidatos: {', '.join(cands)}). "
                        "Especifique el nombre desambiguado exacto en gcp_list.txt."
                    )
            continue

        if was_remapped and (orig_name, staged_name) not in remapped_seen:
            remapped_seen.add((orig_name, staged_name))
            remapped_pairs.append((orig_name, staged_name))

        if img_dir_path is not None:
            if staged_name not in dim_cache:
                dim_cache[staged_name] = _probe_image_dimensions(img_dir_path / staged_name)
            dims = dim_cache[staged_name]
            if dims is not None:
                w, h = dims
                if entry["px"] >= w or entry["py"] >= h:
                    errors.append(
                        f"Línea {entry['line_no']} ({sensor}): píxel ({entry['px']}, {entry['py']}) "
                        f"fuera de dimensiones {w}x{h} en '{staged_name}'."
                    )
                    continue

        enriched = {**entry, "staged_filename": staged_name}
        if sensor == "multispectral" and primary_band is not None:
            ms_match = _MS_BAND_RE.search(staged_name)
            primary_code = _MS_BAND_RE.search(f"x{primary_band}")
            is_primary = (
                ms_match is not None
                and primary_code is not None
                and ms_match.group(2).upper() == primary_code.group(2).upper()
            ) or staged_name.upper().endswith(primary_band.upper())
            if not is_primary:
                non_primary_entries.append(enriched)
                continue

        matched_usable.append(enriched)

    if non_primary_entries:
        sample_np = ", ".join(sorted({e["staged_filename"] for e in non_primary_entries})[:5])
        warnings.append(
            f"multispectral: {len(non_primary_entries)} observación(es) etiquetada(s) en bandas secundarias "
            f"({sample_np}) fueron excluidas; OpenSfM solo reconstruye la banda primaria ({primary_band})."
        )

    by_point: dict[tuple[float, float, float], list[dict[str, Any]]] = {}
    for item in matched_usable:
        by_point.setdefault(item["coords_key"], []).append(item)

    unique_imgs_by_point: dict[tuple[float, float, float], set[str]] = {
        k: {obs["staged_filename"] for obs in group} for k, group in by_point.items()
    }
    for k, group in by_point.items():
        u_imgs = unique_imgs_by_point[k]
        if len(group) > len(u_imgs):
            counts_per_staged: dict[str, list[str]] = {}
            for obs in group:
                counts_per_staged.setdefault(obs["staged_filename"], []).append(obs["filename"])
            dup_descs: list[str] = []
            for st_name, orig_names in sorted(counts_per_staged.items()):
                if len(orig_names) > 1:
                    distinct_orig = sorted(set(orig_names))
                    if len(distinct_orig) > 1 or distinct_orig[0] != st_name:
                        dup_descs.append(f"'{st_name}' (desde {', '.join(distinct_orig)})")
                    else:
                        dup_descs.append(f"'{st_name}' ({len(orig_names)} líneas)")
            pt_lbl = next((obs["label"] for obs in group if obs.get("label")), f"{k}")
            warnings.append(
                f"{sensor}: el punto GCP '{pt_lbl}' tiene observaciones duplicadas sobre la misma imagen "
                f"preparada ({', '.join(dup_descs)}); cuentan como 1 única foto para triangulación 3D."
            )

    triangulable = {k: obs for k, obs in by_point.items() if len(unique_imgs_by_point[k]) >= MIN_OBS_PER_GCP}
    single_obs = {k: obs for k, obs in by_point.items() if len(unique_imgs_by_point[k]) == 1}

    if single_obs:
        warnings.append(
            f"{sensor}: {len(single_obs)} punto(s) GCP cuenta(n) con 1 sola observación y no puede(n) "
            f"triangularse en 3D (mínimo {MIN_OBS_PER_GCP} imágenes por punto)."
        )

    collinear = False
    eig_ratio: float | None = None
    if len(triangulable) >= MIN_UNIQUE_GCPS:
        collinear, eig_ratio = _check_xy_collinearity(triangulable.keys())

    if errors:
        status = "error"
        can_include = False
    elif len(matched_usable) == 0 and len(non_primary_entries) == 0:
        status = "none"
        can_include = False
    elif len(matched_usable) == 0 and len(non_primary_entries) > 0:
        status = "insufficient"
        can_include = False
        insufficient_reasons.append(
            f"multispectral: solo se etiquetaron bandas secundarias (0 observaciones en la banda primaria "
            f"{primary_band}); ODM/OpenSfM no recibiría ningún GCP utilizable."
        )
    elif len(triangulable) >= MIN_UNIQUE_GCPS and not collinear:
        status = "ok"
        can_include = True
        if len(triangulable) < RECOMMENDED_UNIQUE_GCPS:
            warnings.append(
                f"{sensor}: {len(triangulable)} GCP triangulables (mínimo {MIN_UNIQUE_GCPS} cumplido; "
                f"se recomiendan >= {RECOMMENDED_UNIQUE_GCPS} bien distribuidos)."
            )
        low_obs_pts = sum(1 for k in triangulable if len(unique_imgs_by_point[k]) < RECOMMENDED_OBS_PER_GCP)
        if low_obs_pts > 0:
            warnings.append(
                f"{sensor}: {low_obs_pts} GCP triangulable(s) con solo 2 observaciones "
                f"(se recomiendan >= {RECOMMENDED_OBS_PER_GCP} imágenes por punto)."
            )
    else:
        status = "insufficient"
        can_include = len(matched_usable) > 0
        if len(triangulable) < MIN_UNIQUE_GCPS:
            insufficient_reasons.append(
                f"{sensor}: solo {len(triangulable)} punto(s) GCP triangulable(s) con >= {MIN_OBS_PER_GCP} imágenes "
                f"(mínimo requerido: {MIN_UNIQUE_GCPS})."
            )
        if collinear:
            insufficient_reasons.append(
                f"{sensor}: los {len(triangulable)} puntos GCP triangulables son casi colineales en XY "
                f"(relación de autovalores={eig_ratio:.2e} < 1e-4) y no restringen el giro 3D del bloque."
            )
        insufficient_reasons.append(
            "Riesgo en OpenSfM: forzar pocos GCP o GCP colineales junto con --force-gps puede degradar "
            "el ajuste hasta ~6 m en XY y ~25 m en Z."
        )

    return {
        "sensor": sensor,
        "status": status,
        "can_include": can_include,
        "errors": errors,
        "warnings": warnings,
        "insufficient_reasons": insufficient_reasons,
        "matched_entries": matched_usable,
        "non_primary_entries": non_primary_entries,
        "primary_band": primary_band,
        "remapped": remapped_pairs,
        "collisions": collisions,
        "matched_observations": len(matched_usable),
        "matched_images": sorted({e["staged_filename"] for e in matched_usable}),
        "unique_matched_points": len(by_point),
        "triangulable_points": len(triangulable),
        "single_obs_points": len(single_obs),
        "collinear": collinear,
        "eigenvalue_ratio": eig_ratio,
    }


def validate_gcp_for_mission(
    gcp_path: str | os.PathLike,
    sensor_files: dict[str, list[str]],
    sensor_dirs: dict[str, str | os.PathLike] | None = None,
) -> dict[str, Any]:
    """Evalúa un `gcp_list.txt` contra todos los sensores activos de una misión."""
    parsed = validate_gcp_file(gcp_path)
    if not parsed["ok"]:
        return {
            "ok": False,
            "syntax_ok": False,
            "errors": list(parsed["errors"]),
            "warnings": list(parsed["warnings"]),
            "crs": parsed["crs"],
            "parsed": parsed,
            "sensors": {},
            "ok_sensors": [],
            "insufficient_sensors": [],
            "includible_insufficient_sensors": [],
            "non_includible_insufficient_sensors": [],
            "error_sensors": [],
            "none_sensors": [],
            "unmatched_filenames": [],
            "total_matched_entries": 0,
            "needs_decision": False,
            "can_force_include": False,
        }

    ordered_sensors = [s for s in SENSORS_ORDER if s in sensor_files] + [
        s for s in sensor_files if s not in SENSORS_ORDER
    ]
    sensors_eval: dict[str, dict[str, Any]] = {}
    errors = list(parsed["errors"])
    warnings = list(parsed["warnings"])

    for s in ordered_sensors:
        img_dir = (sensor_dirs or {}).get(s)
        ev = evaluate_sensor_gcp(parsed, sensor_files[s], s, image_dir=img_dir)
        sensors_eval[s] = ev
        errors.extend(ev["errors"])
        warnings.extend(ev["warnings"])

    ok_sensors = [s for s, ev in sensors_eval.items() if ev["status"] == "ok"]
    insufficient_sensors = [s for s, ev in sensors_eval.items() if ev["status"] == "insufficient"]
    error_sensors = [s for s, ev in sensors_eval.items() if ev["status"] == "error"]
    none_sensors = [s for s, ev in sensors_eval.items() if ev["status"] == "none"]

    matched_orig_any = {
        e["filename"] for ev in sensors_eval.values() for e in (ev["matched_entries"] + ev["non_primary_entries"])
    }
    all_orig = list(dict.fromkeys(e["filename"] for e in parsed["entries"]))
    unmatched_filenames = [fn for fn in all_orig if fn not in matched_orig_any]
    if unmatched_filenames and ordered_sensors:
        sample = ", ".join(unmatched_filenames[:5])
        more = "…" if len(unmatched_filenames) > 5 else ""
        warnings.append(
            f"{len(unmatched_filenames)} imagen(es) del archivo GCP no coinciden con ningún sensor activo: "
            f"{sample}{more}."
        )

    includible_insufficient = [s for s in insufficient_sensors if sensors_eval[s].get("can_include")]
    non_includible_insufficient = [s for s in insufficient_sensors if not sensors_eval[s].get("can_include")]
    total_matched_entries = sum(ev["matched_observations"] for ev in sensors_eval.values())
    needs_decision = bool(insufficient_sensors) or total_matched_entries == 0
    can_force_include = bool(includible_insufficient)

    return {
        "ok": len(errors) == 0 and not bool(error_sensors),
        "syntax_ok": True,
        "errors": errors,
        "warnings": warnings,
        "crs": parsed["crs"],
        "parsed": parsed,
        "sensors": sensors_eval,
        "ok_sensors": ok_sensors,
        "insufficient_sensors": insufficient_sensors,
        "includible_insufficient_sensors": includible_insufficient,
        "non_includible_insufficient_sensors": non_includible_insufficient,
        "error_sensors": error_sensors,
        "none_sensors": none_sensors,
        "unmatched_filenames": unmatched_filenames,
        "total_matched_entries": total_matched_entries,
        "needs_decision": needs_decision,
        "can_force_include": can_force_include,
    }


def _write_text_atomic(path: Path, content: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _write_json_atomic(path: Path, payload: dict[str, Any], mode: int | None = 0o666) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=mode)


def vertical_sidecar_path(dst: str | os.PathLike) -> Path:
    """Ruta canónica del sidecar de procedencia vertical para un producto 3D (`<dst>.vertical.json`)."""
    return Path(f"{dst}.vertical.json")


def publish_with_vertical(tmp: str | os.PathLike, dst: str | os.PathLike, prov: dict[str, Any]) -> None:
    """Publica `tmp` -> `dst` y su sidecar `.vertical.json` en 3 pasos atómicos a prueba de SIGKILL."""
    side = vertical_sidecar_path(dst)
    _write_json_atomic(side, {"schema": 1, "state": "publishing"}, mode=0o666)
    os.replace(str(tmp), str(dst))
    _write_json_atomic(side, prov, mode=0o666)


def project_vertical_provenance(proj_dir: str | os.PathLike | None, sensor: str | None) -> dict[str, Any]:
    """Deriva la procedencia vertical comprometida de un proyecto ODM (`<proj_dir>/.raptor_gcp_used.json`)."""
    if proj_dir is None or str(proj_dir).strip() == "":
        return {
            "schema": 1,
            "sensor": sensor,
            "gcp_applied": False,
            "vertical_datum": "ellipsoidal",
            "gcp_sha256": None,
        }
    proj = Path(proj_dir)
    used_json = proj / ".raptor_gcp_used.json"
    if used_json.exists() or used_json.is_symlink():
        data = _read_json_safe(used_json)
        if isinstance(data, dict) and isinstance(data.get("applied"), bool):
            if data["applied"]:
                raw_vd = data.get("vertical_datum")
                if raw_vd is None or (isinstance(raw_vd, str) and not raw_vd.strip()):
                    vd = "unspecified"
                elif isinstance(raw_vd, str) and raw_vd.strip().lower() in (*VALID_VERTICAL_DATUMS, "unknown"):
                    vd = raw_vd.strip().lower()
                else:
                    vd = "unknown"
                sha = data.get("sha256")
                return {
                    "schema": 1,
                    "sensor": sensor,
                    "gcp_applied": True,
                    "vertical_datum": vd,
                    "gcp_sha256": str(sha) if isinstance(sha, str) and sha else None,
                }
            return {
                "schema": 1,
                "sensor": sensor,
                "gcp_applied": False,
                "vertical_datum": "ellipsoidal",
                "gcp_sha256": None,
            }
        return {
            "schema": 1,
            "sensor": sensor,
            "gcp_applied": True,
            "vertical_datum": "unknown",
            "gcp_sha256": None,
        }

    if (
        (proj / ".raptor_gcp_used").exists()
        or (proj / "odm_georeferencing" / "gcp_list_utm.txt").exists()
        or (proj / "opensfm" / "gcp_list.txt").exists()
    ):
        return {
            "schema": 1,
            "sensor": sensor,
            "gcp_applied": True,
            "vertical_datum": "unknown",
            "gcp_sha256": None,
        }

    return {
        "schema": 1,
        "sensor": sensor,
        "gcp_applied": False,
        "vertical_datum": "ellipsoidal",
        "gcp_sha256": None,
    }


def _format_staged_gcp_line(entry: dict[str, Any]) -> str:
    staged_name = entry.get("staged_filename") or entry["filename"]
    tokens = [
        str(entry["x"]),
        str(entry["y"]),
        str(entry["z"]),
        str(entry["px"]),
        str(entry["py"]),
        staged_name,
    ]
    if entry.get("label"):
        tokens.append(str(entry["label"]))
    if entry.get("extras"):
        tokens.append(str(entry["extras"]))
    return " ".join(tokens)


def stage_sensor_gcp(
    gcp_path: str | os.PathLike,
    project_dir: str | os.PathLike,
    sensor: str,
    on_insufficient: str = "skip",
    vertical_datum: str = "unspecified",
) -> dict[str, Any]:
    """Filtra y prepara `<project_dir>/gcp_list.txt` + `.raptor_gcp_meta.json` para un sensor."""
    if sensor not in SENSOR_PROJECT_DIR:
        raise ValueError(f"Sensor desconocido: {sensor!r}. Válidos: {', '.join(SENSORS_ORDER)}.")
    policy = normalize_on_insufficient(on_insufficient)
    vdatum = normalize_vertical_datum(vertical_datum)

    proj = Path(project_dir)
    images_dir = proj / "images"
    staged_gcp = proj / "gcp_list.txt"
    meta_path = proj / ".raptor_gcp_meta.json"

    parsed = parse_gcp_file(gcp_path)

    # Limpia siempre cualquier gcp_list.txt obsoleto antes de decidir.
    if os.path.abspath(str(gcp_path)) != os.path.abspath(str(staged_gcp)) and (
        staged_gcp.exists() or staged_gcp.is_symlink()
    ):
        staged_gcp.unlink()

    if not images_dir.is_dir():
        raise RuntimeError(f"Directorio de imágenes no encontrado para {sensor}: {images_dir}")

    image_names = list_sensor_images(images_dir)
    ev = evaluate_sensor_gcp(parsed, image_names, sensor, image_dir=images_dir)
    status = ev["status"]

    applied = False
    low_count_override = False
    reason = status
    raise_msg: str | None = None

    if status == "error":
        reason = "blocking_error"
        raise_msg = "\n".join(ev["errors"]) or f"Error de validación GCP en {sensor}."
    elif status == "none":
        applied = False
        reason = "no_matching_images"
    elif status == "ok":
        applied = True
        low_count_override = False
        reason = "ok"
    elif status == "insufficient":
        if not ev["can_include"]:
            applied = False
            reason = "no_usable_observations"
            print(
                f"  ⚠ {sensor}: 0 observaciones GCP utilizables (ej. solo bandas no primarias); "
                "omitiendo GCP en este sensor y continuando solo con RTK.",
                file=sys.stderr,
            )
        elif policy == "skip":
            applied = False
            reason = "skipped_insufficient_geometry"
        elif policy == "include":
            applied = True
            low_count_override = True
            reason = "included_insufficient_override"
            print(
                f"  ⚠ ADVERTENCIA GCP ({sensor}): se fuerza inclusión con geometría insuficiente "
                f"({ev['triangulable_points']} punto(s) triangulable(s), colineal={ev['collinear']}). "
                "Riesgo de degradación de hasta ~6 m XY / ~25 m Z en OpenSfM con --force-gps.",
                file=sys.stderr,
            )
        else:
            applied = False
            reason = "blocked_insufficient_geometry"
            reasons_txt = " ".join(ev["insufficient_reasons"])
            raise_msg = (
                f"Geometría GCP insuficiente en {sensor} (política={policy!r}, can_include={ev['can_include']}). "
                f"{reasons_txt}".strip()
            )

    sha256_hex: str | None = None
    if applied:
        header_raw = parsed["crs"]["raw"]
        lines = [header_raw, *(_format_staged_gcp_line(e) for e in ev["matched_entries"])]
        body = "\n".join(lines) + "\n"
        _write_text_atomic(staged_gcp, body)
        sha256_hex = hashlib.sha256(body.encode("utf-8")).hexdigest()

    meta: dict[str, Any] = {
        "schema": 1,
        "sensor": sensor,
        "status": status,
        "applied": applied,
        "reason": reason,
        "low_count_override": low_count_override,
        "on_insufficient": policy,
        "vertical_datum": vdatum,
        "crs": parsed["crs"],
        "source_gcp_path": str(Path(gcp_path)),
        "staged_gcp_path": str(staged_gcp) if applied else None,
        "sha256": sha256_hex,
        "submitted_unique_points": parsed["unique_points"],
        "submitted_observations": parsed["observations"],
        "matched_unique_points": ev["unique_matched_points"],
        "matched_observations": ev["matched_observations"],
        "triangulable_points": ev["triangulable_points"],
        "single_obs_points": ev["single_obs_points"],
        "collinear": ev["collinear"],
        "matched_images_count": len(ev["matched_images"]),
        "primary_band": ev["primary_band"],
        "non_primary_observations_ignored": len(ev["non_primary_entries"]),
        "remapped": [list(pair) for pair in ev["remapped"]],
        "warnings": ev["warnings"],
        "insufficient_reasons": ev["insufficient_reasons"],
        "errors": ev["errors"],
    }
    _write_json_atomic(meta_path, meta)

    if raise_msg is not None:
        raise RuntimeError(raise_msg)
    return meta


def _enu_to_wgs84_lonlatalt(
    east: float,
    north: float,
    up: float,
    ref_lat: float,
    ref_lon: float,
    ref_alt: float = 0.0,
) -> list[float]:
    """Convierte coordenadas topocéntricas ENU (m) de OpenSfM a WGS84 `[lon, lat, alt]`."""
    lat0 = math.radians(float(ref_lat))
    lon0 = math.radians(float(ref_lon))
    alt0 = float(ref_alt)

    sin_lat, cos_lat = math.sin(lat0), math.cos(lat0)
    sin_lon, cos_lon = math.sin(lon0), math.cos(lon0)

    n0 = _WGS84_A / math.sqrt(1.0 - _WGS84_E2 * sin_lat * sin_lat)
    x0 = (n0 + alt0) * cos_lat * cos_lon
    y0 = (n0 + alt0) * cos_lat * sin_lon
    z0 = (n0 * (1.0 - _WGS84_E2) + alt0) * sin_lat

    dx = -sin_lon * east - sin_lat * cos_lon * north + cos_lat * cos_lon * up
    dy = cos_lon * east - sin_lat * sin_lon * north + cos_lat * sin_lon * up
    dz = cos_lat * north + sin_lat * up

    x, y, z = x0 + dx, y0 + dy, z0 + dz
    lon = math.degrees(math.atan2(y, x))
    p = math.hypot(x, y)
    th = math.atan2(_WGS84_A * z, _WGS84_B * p)
    lat_r = math.atan2(
        z + _WGS84_EP2 * _WGS84_B * (math.sin(th) ** 3),
        p - _WGS84_E2 * _WGS84_A * (math.cos(th) ** 3),
    )
    alt = 0.0
    for _ in range(3):
        sl = math.sin(lat_r)
        n_cur = _WGS84_A / math.sqrt(1.0 - _WGS84_E2 * sl * sl)
        if abs(math.cos(lat_r)) > 1e-10:
            alt = p / math.cos(lat_r) - n_cur
        else:
            alt = z / sl - n_cur * (1.0 - _WGS84_E2)
        lat_r = math.atan2(z, p * (1.0 - _WGS84_E2 * n_cur / (n_cur + alt)))
    return [lon, math.degrees(lat_r), alt]


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _truncate_dbf_str(val: str, max_bytes: int = 250) -> str:
    encoded = val.encode("utf-8")
    if len(encoded) <= max_bytes:
        return val
    trimmed = encoded[: max_bytes - 3].decode("utf-8", errors="ignore")
    return f"{trimmed}..."


def _remove_stale_gcp_outputs(out_root: Path) -> None:
    for fname in ("gcp_summary.json", "ground_control_points.geojson"):
        target = out_root / fname
        if target.exists() or target.is_symlink():
            try:
                target.unlink()
            except OSError:
                pass


def _has_reconstruction_evidence(proj_dir: Path) -> bool:
    """Verifica que el proyecto ODM tenga evidencia real de reconstrucción."""
    return any(
        (proj_dir / rel).is_file()
        for rel in (
            Path("opensfm/reconstruction.json"),
            Path("opensfm/stats/ground_control_points.json"),
            Path("odm_georeferencing/ground_control_points.geojson"),
            Path("odm_orthophoto/odm_orthophoto.tif"),
        )
    )


def collect_gcp_summary(
    processing_dir: str | os.PathLike,
    outputs_dir: str | os.PathLike,
) -> dict[str, Any] | None:
    """Consolida métricas QA post-ODM en `outputs/gcp_summary.json` y `ground_control_points.geojson`.

    Lee exclusivamente `<proj_dir>/.raptor_gcp_used.json` (comprometido por `run_odm`)
    junto con evidencia real de reconstrucción para determinar qué sensores aplicaron GCP.
    """
    proc_root = Path(processing_dir)
    out_root = Path(outputs_dir)

    used_by_sensor: dict[str, dict[str, Any]] = {}
    has_recon: dict[str, bool] = {}
    for sensor in SENSORS_ORDER:
        proj_dir = proc_root / SENSOR_PROJECT_DIR[sensor]
        has_recon[sensor] = _has_reconstruction_evidence(proj_dir)
        data = _read_json_safe(proj_dir / ".raptor_gcp_used.json")
        if isinstance(data, dict):
            used_by_sensor[sensor] = data

    applied_used = {s: u for s, u in used_by_sensor.items() if u.get("applied") is True and has_recon.get(s, False)}
    if not applied_used:
        _remove_stale_gcp_outputs(out_root)
        return None

    crs_raw: str | None = None
    crs_detail: dict[str, Any] | None = None
    for m in (*applied_used.values(), *used_by_sensor.values()):
        c = m.get("crs")
        if isinstance(c, dict) and c.get("raw"):
            crs_raw = str(c["raw"])
            crs_detail = c
            break
        if isinstance(c, str) and c.strip():
            crs_raw = c.strip()
            break

    applied_sensors: list[str] = []
    skipped_sensors: list[str] = []
    sensors_out: dict[str, dict[str, Any]] = {}
    geojson_features: list[dict[str, Any]] = []

    for sensor in SENSORS_ORDER:
        proj_dir = proc_root / SENSOR_PROJECT_DIR[sensor]
        meta = used_by_sensor.get(sensor)
        if sensor not in applied_used:
            # Si el sensor tiene `.raptor_gcp_used.json` explícito en False, o bien
            # reconstruyó en RTK sin GCP (donde run_odm limpió `.raptor_gcp_used.json`),
            # regístralo como sensor omitido en marco RTK/GPS (M3).
            if meta is not None and meta.get("applied") is False:
                skipped_sensors.append(sensor)
                sensors_out[sensor] = {
                    "applied": False,
                    "status": meta.get("status", "none"),
                    "reason": meta.get("reason", "not_applied"),
                    "low_count_override": False,
                    "submitted_unique_points": meta.get("submitted_unique_points", 0),
                    "matched_unique_points": meta.get("matched_unique_points", 0),
                    "triangulable_points": meta.get("triangulable_points", 0),
                    "warnings": meta.get("warnings") or [],
                }
            elif has_recon.get(sensor, False):
                prov = project_vertical_provenance(proj_dir, sensor)
                if prov.get("vertical_datum") == "unknown":
                    skipped_sensors.append(sensor)
                    sensors_out[sensor] = {
                        "applied": False,
                        "status": "unknown",
                        "reason": "unknown_corrupt_gcp_used",
                        "vertical_datum": "unknown",
                    }
                elif meta is None:
                    staged_meta = _read_json_safe(proj_dir / ".raptor_gcp_meta.json")
                    if isinstance(staged_meta, dict) and staged_meta.get("applied") is False:
                        skipped_sensors.append(sensor)
                        sensors_out[sensor] = {
                            "applied": False,
                            "status": staged_meta.get("status", "none"),
                            "reason": staged_meta.get("reason", "not_applied"),
                            "low_count_override": False,
                            "submitted_unique_points": staged_meta.get("submitted_unique_points", 0),
                            "matched_unique_points": staged_meta.get("matched_unique_points", 0),
                            "triangulable_points": staged_meta.get("triangulable_points", 0),
                            "warnings": staged_meta.get("warnings") or [],
                        }
                    else:
                        skipped_sensors.append(sensor)
                        sensors_out[sensor] = {
                            "applied": False,
                            "status": "unstaged",
                            "reason": "not_staged_rtk_only",
                        }
            continue

        applied_sensors.append(sensor)
        stats_data = _read_json_safe(proj_dir / "opensfm" / "stats" / "stats.json")
        gcp_pts_stats = _read_json_safe(proj_dir / "opensfm" / "stats" / "ground_control_points.json")
        odm_geojson = _read_json_safe(proj_dir / "odm_georeferencing" / "ground_control_points.geojson")
        ref_lla = _read_json_safe(proj_dir / "opensfm" / "reference_lla.json")

        # Extraer coordenadas WGS84 [lon, lat, alt] desde GeoJSON de ODM si existe.
        odm_features = (
            odm_geojson.get("features")
            if isinstance(odm_geojson, dict) and isinstance(odm_geojson.get("features"), list)
            else []
        )
        wgs84_by_idx: dict[int, list[float]] = {}
        wgs84_by_id: dict[str, list[float]] = {}
        for idx, feat in enumerate(odm_features):
            if not isinstance(feat, dict):
                continue
            geom = feat.get("geometry")
            props = feat.get("properties") if isinstance(feat.get("properties"), dict) else {}
            coords = geom.get("coordinates") if isinstance(geom, dict) else None
            if isinstance(coords, (list, tuple)) and len(coords) >= 2:
                try:
                    lon_f = float(coords[0])
                    lat_f = float(coords[1])
                    alt_f = float(coords[2]) if len(coords) >= 3 else 0.0
                    if all(math.isfinite(v) for v in (lon_f, lat_f, alt_f)):
                        lla = [lon_f, lat_f, alt_f]
                        wgs84_by_idx[idx] = lla
                        fid = str(props.get("id") or "")
                        if fid and fid not in wgs84_by_id:
                            wgs84_by_id[fid] = lla
                except (TypeError, ValueError):
                    pass

        raw_points_source: list[dict[str, Any]] = []
        if isinstance(gcp_pts_stats, list) and gcp_pts_stats:
            raw_points_source = [p for p in gcp_pts_stats if isinstance(p, dict)]
        elif odm_features:
            for feat in odm_features:
                if isinstance(feat, dict) and isinstance(feat.get("properties"), dict):
                    raw_points_source.append(feat["properties"])

        points_list: list[dict[str, Any]] = []
        pt_err_vectors: list[tuple[float, float, float]] = []

        for idx, gcp_item in enumerate(raw_points_source):
            pt_id = str(gcp_item.get("id") if gcp_item.get("id") is not None else f"GCP_{idx + 1}")
            obs_raw = gcp_item.get("observations")
            shot_ids: list[str] = []
            if isinstance(obs_raw, list):
                for ob in obs_raw:
                    if isinstance(ob, dict) and ob.get("shot_id"):
                        shot_ids.append(str(ob["shot_id"]))
                    elif isinstance(ob, str):
                        shot_ids.append(ob)
                n_obs = len(obs_raw)
            else:
                n_obs = int(gcp_item.get("observations_count") or 0)
                if isinstance(gcp_item.get("observations_list"), str) and gcp_item["observations_list"]:
                    shot_ids = [s for s in gcp_item["observations_list"].split(",") if s]

            err_vec = gcp_item.get("error")
            if isinstance(err_vec, (list, tuple)) and len(err_vec) >= 3:
                ex, ey, ez = float(err_vec[0]), float(err_vec[1]), float(err_vec[2])
            else:
                ex = float(gcp_item.get("error_x") or 0.0)
                ey = float(gcp_item.get("error_y") or 0.0)
                ez = float(gcp_item.get("error_z") or 0.0)
            if not all(math.isfinite(v) for v in (ex, ey, ez)):
                continue

            exyz = math.sqrt(ex * ex + ey * ey + ez * ez)
            pt_err_vectors.append((ex, ey, ez))
            pt_record = {
                "id": pt_id,
                "n_obs": n_obs,
                "error_x": round(ex, 4),
                "error_y": round(ey, 4),
                "error_z": round(ez, 4),
                "error_xyz": round(exyz, 4),
            }
            points_list.append(pt_record)

            lla_coords = wgs84_by_idx.get(idx) or wgs84_by_id.get(pt_id)
            if lla_coords is None:
                enu = gcp_item.get("coordinates")
                if (
                    isinstance(enu, (list, tuple))
                    and len(enu) >= 3
                    and isinstance(ref_lla, dict)
                    and ref_lla.get("latitude") is not None
                    and ref_lla.get("longitude") is not None
                ):
                    try:
                        lla_coords = _enu_to_wgs84_lonlatalt(
                            float(enu[0]),
                            float(enu[1]),
                            float(enu[2]),
                            float(ref_lla["latitude"]),
                            float(ref_lla["longitude"]),
                            float(ref_lla.get("altitude") or 0.0),
                        )
                    except (TypeError, ValueError):
                        lla_coords = None

            if lla_coords is not None and all(math.isfinite(v) for v in lla_coords):
                geojson_features.append(
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "Point",
                            "coordinates": [
                                round(lla_coords[0], 8),
                                round(lla_coords[1], 8),
                                round(lla_coords[2], 4),
                            ],
                        },
                        "properties": {
                            "id": _truncate_dbf_str(pt_id, 80),
                            "sensor": sensor,
                            "n_obs": n_obs,
                            "error_x": round(ex, 4),
                            "error_y": round(ey, 4),
                            "error_z": round(ez, 4),
                            "error_xyz": round(exyz, 4),
                            "obs_list": _truncate_dbf_str(",".join(shot_ids), 250),
                        },
                    }
                )

        # Extraer RMSE global desde stats.json -> gcp_errors (NUNCA incluir ce90/le90 por M10).
        rmse_dict: dict[str, float | None] | None = None
        gcp_errors_clean: dict[str, Any] | None = None
        raw_gcp_errors = stats_data.get("gcp_errors") if isinstance(stats_data, dict) else None
        err_xyz_obj = raw_gcp_errors.get("error") if isinstance(raw_gcp_errors, dict) else None

        if isinstance(err_xyz_obj, dict) and all(k in err_xyz_obj for k in ("x", "y", "z")):
            try:
                rx = float(err_xyz_obj["x"])
                ry = float(err_xyz_obj["y"])
                rz = float(err_xyz_obj["z"])
                if all(math.isfinite(v) for v in (rx, ry, rz)):
                    rxy = math.hypot(rx, ry)
                    rxyz = math.sqrt(rx * rx + ry * ry + rz * rz)
                    avg_raw = raw_gcp_errors.get("average_error")
                    avg_val = (
                        round(float(avg_raw), 4) if (avg_raw is not None and math.isfinite(float(avg_raw))) else None
                    )
                    rmse_dict = {
                        "x": round(rx, 4),
                        "y": round(ry, 4),
                        "z": round(rz, 4),
                        "xy": round(rxy, 4),
                        "xyz": round(rxyz, 4),
                        "average_error": avg_val,
                    }
            except (TypeError, ValueError):
                rmse_dict = None

        if rmse_dict is None and pt_err_vectors:
            n_pts = len(pt_err_vectors)
            rx = math.sqrt(sum(v[0] * v[0] for v in pt_err_vectors) / n_pts)
            ry = math.sqrt(sum(v[1] * v[1] for v in pt_err_vectors) / n_pts)
            rz = math.sqrt(sum(v[2] * v[2] for v in pt_err_vectors) / n_pts)
            rxy = math.hypot(rx, ry)
            rxyz = math.sqrt(rx * rx + ry * ry + rz * rz)
            avg_val = round(sum(math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2) for v in pt_err_vectors) / n_pts, 4)
            rmse_dict = {
                "x": round(rx, 4),
                "y": round(ry, 4),
                "z": round(rz, 4),
                "xy": round(rxy, 4),
                "xyz": round(rxyz, 4),
                "average_error": avg_val,
            }

        if rmse_dict is not None:
            gcp_errors_clean = {
                "error": {
                    "x": rmse_dict["x"],
                    "y": rmse_dict["y"],
                    "z": rmse_dict["z"],
                    "xy": rmse_dict["xy"],
                    "xyz": rmse_dict["xyz"],
                },
                "average_error": rmse_dict["average_error"],
            }

        raw_sensor_vd = meta.get("vertical_datum")
        sensor_vdatum = (
            raw_sensor_vd.strip().lower()
            if (isinstance(raw_sensor_vd, str) and raw_sensor_vd.strip().lower() in VALID_VERTICAL_DATUMS)
            else "unspecified"
        )

        sensors_out[sensor] = {
            "applied": True,
            "status": meta.get("status", "ok"),
            "reason": meta.get("reason", "ok"),
            "vertical_datum": sensor_vdatum,
            "low_count_override": bool(meta.get("low_count_override")),
            "sha256": meta.get("sha256"),
            "submitted_unique_points": meta.get("submitted_unique_points", 0),
            "submitted_observations": meta.get("submitted_observations", 0),
            "matched_unique_points": meta.get("matched_unique_points", 0),
            "matched_observations": meta.get("matched_observations", 0),
            "triangulable_points": meta.get("triangulable_points", 0),
            "used_points": len(points_list),
            "primary_band": meta.get("primary_band"),
            "rmse": rmse_dict,
            "gcp_errors": gcp_errors_clean,
            "points": points_list,
            "warnings": meta.get("warnings") or [],
        }

    distinct_applied_vd = list(dict.fromkeys(sensors_out[s]["vertical_datum"] for s in applied_sensors))
    effective_vdatum = distinct_applied_vd[0] if len(distinct_applied_vd) == 1 else "mixed"

    low_override_any = any(
        bool(sdata.get("low_count_override")) for sdata in sensors_out.values() if sdata.get("applied")
    )
    summary: dict[str, Any] = {
        "enabled": True,
        "vertical_datum": effective_vdatum,
        "residual_kind": "fit_residual_non_independent",
        "crs": crs_raw,
        "crs_detail": crs_detail,
        "force_gps": True,
        "low_count_override": low_override_any,
        "applied_sensors": applied_sensors,
        "skipped_sensors": skipped_sensors,
        "sensors": sensors_out,
    }

    out_root.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(out_root / "gcp_summary.json", summary, mode=0o666)

    geojson_out = out_root / "ground_control_points.geojson"
    if geojson_features:
        _write_json_atomic(
            geojson_out,
            {"type": "FeatureCollection", "features": geojson_features},
            mode=0o666,
        )
    elif geojson_out.is_file():
        try:
            geojson_out.unlink()
        except OSError:
            pass

    return summary


def load_gcp_summary(outputs_dir: str | os.PathLike = "outputs") -> dict[str, Any] | None:
    """Lee `outputs/gcp_summary.json` si existe y es válido."""
    data = _read_json_safe(Path(outputs_dir) / "gcp_summary.json")
    return data if isinstance(data, dict) else None


def sensor_for_pointcloud_path(src_path: str | os.PathLike) -> str | None:
    """Mapea una ruta de nube de puntos (`point_cloud_<sensor>.*` o `<proyecto_odm>`) a su sensor."""
    if not src_path:
        return None
    p = Path(src_path)
    bname = p.name.lower()
    for sensor in SENSORS_ORDER:
        if bname.startswith(f"point_cloud_{sensor}."):
            return sensor
    parts_low = {part.lower() for part in p.parts}
    for sensor, proj_name in SENSOR_PROJECT_DIR.items():
        if proj_name.lower() in parts_low:
            return sensor
    return None


def read_product_vertical_provenance(
    product_path: str | os.PathLike,
    outputs_dir: str | os.PathLike | None = None,
) -> dict[str, Any]:
    """Lee la procedencia vertical de un producto 3D (`<product_path>.vertical.json`) con respaldo fail-closed."""
    p = Path(product_path)
    side = vertical_sidecar_path(p)
    inferred_sensor = sensor_for_pointcloud_path(p)

    if side.exists() or side.is_symlink():
        data = _read_json_safe(side)
        if not isinstance(data, dict):
            return {
                "state": "unknown",
                "sensor": inferred_sensor,
                "gcp_applied": True,
                "vertical_datum": "unknown",
                "gcp_sha256": None,
            }
        s_val = data.get("sensor") if isinstance(data.get("sensor"), str) and data.get("sensor") else inferred_sensor
        if data.get("state") in ("publishing", "unknown") or not isinstance(data.get("gcp_applied"), bool):
            return {
                "state": "unknown",
                "sensor": s_val,
                "gcp_applied": True,
                "vertical_datum": "unknown",
                "gcp_sha256": None,
            }
        gcp_applied = data["gcp_applied"]
        raw_vd = data.get("vertical_datum")
        vd = raw_vd.strip().lower() if isinstance(raw_vd, str) else ""
        sha = data.get("gcp_sha256")
        clean_sha = str(sha) if isinstance(sha, str) and sha else None
        if gcp_applied:
            if vd not in VALID_VERTICAL_DATUMS:
                return {
                    "state": "unknown",
                    "sensor": s_val,
                    "gcp_applied": True,
                    "vertical_datum": "unknown",
                    "gcp_sha256": clean_sha,
                }
            return {
                "state": "ready",
                "sensor": s_val,
                "gcp_applied": True,
                "vertical_datum": vd,
                "gcp_sha256": clean_sha,
            }
        if vd and vd != "ellipsoidal":
            return {
                "state": "unknown",
                "sensor": s_val,
                "gcp_applied": True,
                "vertical_datum": "unknown",
                "gcp_sha256": None,
            }
        return {
            "state": "ready",
            "sensor": s_val,
            "gcp_applied": False,
            "vertical_datum": "ellipsoidal",
            "gcp_sha256": None,
        }

    out_dir = Path(outputs_dir) if outputs_dir is not None else p.parent
    sum_file = out_dir / "gcp_summary.json"
    if sum_file.exists() or sum_file.is_symlink():
        return {
            "state": "unknown",
            "sensor": inferred_sensor,
            "gcp_applied": True,
            "vertical_datum": "unknown",
            "gcp_sha256": None,
        }
    return {
        "state": "legacy",
        "sensor": inferred_sensor,
        "gcp_applied": False,
        "vertical_datum": "ellipsoidal",
        "gcp_sha256": None,
    }


def load_all_vertical_provenance(outputs_dir: str | os.PathLike = "outputs") -> dict[str, dict[str, Any]]:
    """Devuelve `{basename: prov}` para todos los productos verticales canónicos en `outputs_dir` con sidecar."""
    out_root = Path(outputs_dir)
    result: dict[str, dict[str, Any]] = {}
    if not out_root.is_dir():
        return result
    for bname in CANONICAL_VERTICAL_FILES:
        fpath = out_root / bname
        side = vertical_sidecar_path(fpath)
        if fpath.is_file() and (side.exists() or side.is_symlink()):
            result[bname] = read_product_vertical_provenance(fpath, outputs_dir=out_root)
    return result


def product_blocks_geoid(prov: dict[str, Any]) -> bool:
    """True si la procedencia del archivo prohíbe aplicar conversión geoidal EGM96/`geoid:` (`M2`)."""
    if not isinstance(prov, dict) or prov.get("state") == "unknown":
        return True
    return bool(prov.get("gcp_applied")) and prov.get("vertical_datum") != "ellipsoidal"


def product_manifest_vertical_label(prov: dict[str, Any], default_label: str = "ellipsoidal") -> str:
    """Etiqueta de datum vertical en `export_manifest.json` para un producto 3D sin conversión vertical."""
    if not isinstance(prov, dict) or prov.get("state") == "unknown":
        return "gcp_unknown"
    if not prov.get("gcp_applied"):
        return default_label
    vd = prov.get("vertical_datum")
    if vd == "orthometric":
        return "gcp_orthometric"
    if vd == "ellipsoidal":
        return "gcp_ellipsoidal"
    return "gcp_source"


def format_blocked_vertical_reason(blocked_files: dict[str, dict[str, Any]]) -> str:
    """Construye un mensaje de error claro en español detallando archivo(s), sensor(es) y datum bloqueados."""
    if not blocked_files:
        return ""
    items_desc: list[str] = []
    has_unknown = False
    for bname, prov in blocked_files.items():
        sensor = prov.get("sensor")
        state = prov.get("state")
        vd = prov.get("vertical_datum") or "unknown"
        s_prefix = f"sensor={sensor}, " if sensor else ""
        if state == "unknown" or vd == "unknown":
            has_unknown = True
            items_desc.append(f"{bname} ({s_prefix}datum='unknown'/publishing)")
        else:
            items_desc.append(f"{bname} ({s_prefix}datum='{vd}')")
    joined = ", ".join(items_desc)
    if has_unknown:
        return (
            f"Conversión geoidal bloqueada (fail-closed) para productos con procedencia GCP desconocida o en publicación "
            f"[{joined}]. Aplicar EGM96 o una grilla geoidal podría restar la ondulación N por segunda vez. "
            "Exporte con EXPORT_VERTICAL_DATUM=ellipsoidal (sin conversión geoidal) o reprocese la misión declarando "
            "--gcp-vertical-datum ellipsoidal si las cotas del archivo GCP eran elipsoidales."
        )
    return (
        f"Conversión geoidal bloqueada porque los productos seleccionados ya están amarrados a alturas GCP "
        f"[{joined}] (distinto de 'ellipsoidal'). "
        "Aplicar EGM96 o una grilla geoidal restaría la ondulación N por segunda vez. "
        "Exporte con EXPORT_VERTICAL_DATUM=ellipsoidal (sin conversión geoidal) o reprocese con "
        "--gcp-vertical-datum ellipsoidal si las cotas del archivo GCP eran elipsoidales."
    )


def inspect_vertical_products(
    outputs_dir: str | os.PathLike,
    products: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Inspecciona únicamente los archivos verticales existentes en `outputs_dir` y evalúa la guarda geoidal M2."""
    out_root = Path(outputs_dir)
    if products is None:
        check_dsm = True
        check_pc = True
    else:
        prod_set = {str(p).strip() for p in products if str(p).strip()}
        if "all" in prod_set:
            prod_set.update(("dsm", "pointclouds"))
        check_dsm = "dsm" in prod_set
        check_pc = "pointclouds" in prod_set

    files: dict[str, dict[str, Any]] = {}
    blocked_files: dict[str, dict[str, Any]] = {}
    blocked_by_prod: dict[str, dict[str, dict[str, Any]]] = {}

    if check_dsm:
        dsm_file = out_root / "dsm.tif"
        if dsm_file.is_file():
            prov = read_product_vertical_provenance(dsm_file, outputs_dir=out_root)
            files["dsm.tif"] = prov
            if product_blocks_geoid(prov):
                blocked_files["dsm.tif"] = prov
                blocked_by_prod.setdefault("dsm", {})["dsm.tif"] = prov

    if check_pc:
        for s in SENSORS_ORDER:
            bname = f"point_cloud_{s}.copc.laz"
            pc_file = out_root / bname
            if pc_file.is_file():
                prov = read_product_vertical_provenance(pc_file, outputs_dir=out_root)
                files[bname] = prov
                if product_blocks_geoid(prov):
                    blocked_files[bname] = prov
                    blocked_by_prod.setdefault("pointclouds", {})[bname] = prov

    blocked_products = [k for k in ("dsm", "pointclouds") if k in blocked_by_prod]
    reasons_by_product = {k: format_blocked_vertical_reason(v) for k, v in blocked_by_prod.items()}
    return {
        "files": files,
        "blocked_files": blocked_files,
        "blocked_products": blocked_products,
        "reasons_by_product": reasons_by_product,
        "blocks_geoid": bool(blocked_files),
        "reason": format_blocked_vertical_reason(blocked_files),
    }


# ── CLI ────────────────────────────────────────────────────────────────────


def _write_decision_file(path_str: str | None, decision: str) -> None:
    if not path_str:
        return
    _write_text_atomic(Path(path_str), f"{decision}\n")


def _print_mission_gcp_overview(report: dict[str, Any]) -> None:
    crs_raw = (report.get("crs") or {}).get("raw", "—")
    parsed = report.get("parsed") or {}
    print(
        f"  📌 GCP ({crs_raw}): {parsed.get('unique_points', 0)} punto(s) único(s), "
        f"{parsed.get('observations', 0)} observación(es) en archivo"
    )
    for s, ev in (report.get("sensors") or {}).items():
        st = ev["status"]
        if st == "ok":
            print(
                f"     ✅ {s}: {ev['triangulable_points']} GCP triangulables "
                f"({ev['matched_observations']} obs en {len(ev['matched_images'])} imágenes)"
            )
        elif st == "insufficient":
            print(
                f"     ⚠ {s}: geometría insuficiente — {ev['triangulable_points']} GCP triangulable(s), "
                f"{ev['matched_observations']} obs utilizables"
            )
            for reason in ev["insufficient_reasons"]:
                print(f"        · {reason}")
        elif st == "none":
            print(f"     – {s}: 0 imágenes coincidentes (correrá en marco RTK/GPS)")
    for w in report.get("warnings") or []:
        print(f"  ⚠ {w}")


def _cmd_validate_syntax(args: argparse.Namespace) -> int:
    try:
        normalize_vertical_datum(args.vertical_datum)
        normalize_on_insufficient(args.on_insufficient)
    except ValueError as exc:
        print(f"❌ ERROR: {exc}", file=sys.stderr)
        return 2

    res = validate_gcp_file(args.gcp)
    if args.json:
        print(json.dumps({k: v for k, v in res.items() if k != "entries"}, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 2

    if not res["ok"]:
        for err in res["errors"]:
            print(f"❌ ERROR GCP: {err}", file=sys.stderr)
        return 2

    for w in res["warnings"]:
        print(f"  ⚠ {w}")
    crs_raw = (res.get("crs") or {}).get("raw", "—")
    print(
        f"  ✅ Sintaxis GCP válida ({crs_raw}): {res['unique_points']} punto(s), {res['observations']} observación(es)"
    )
    return 0


def _cmd_validate_staged(args: argparse.Namespace) -> int:
    try:
        policy = normalize_on_insufficient(args.on_insufficient)
        normalize_vertical_datum(args.vertical_datum)
    except ValueError as exc:
        print(f"❌ ERROR: {exc}", file=sys.stderr)
        return 2

    dir_args = (
        ("rgb", args.rgb_dir),
        ("thermal", args.thermal_dir),
        ("multispectral", args.ms_dir),
        ("dband", args.dband_dir),
    )
    sensor_files: dict[str, list[str]] = {}
    sensor_dirs: dict[str, str | os.PathLike] = {}
    for sensor, raw_dir in dir_args:
        if raw_dir is None or str(raw_dir).strip() == "":
            continue
        d = Path(str(raw_dir).strip())
        sensor_files[sensor] = list_sensor_images(d)
        if d.is_dir():
            sensor_dirs[sensor] = d

    report = validate_gcp_for_mission(args.gcp, sensor_files, sensor_dirs=sensor_dirs)
    if not report["ok"]:
        for err in report["errors"]:
            print(f"❌ ERROR GCP: {err}", file=sys.stderr)
        return 2

    _print_mission_gcp_overview(report)

    if not report["needs_decision"]:
        decision = "include" if policy == "include" else "skip"
        _write_decision_file(args.decision_out, decision)
        return 0

    # needs_decision == True
    if policy == "skip":
        if report["total_matched_entries"] == 0:
            print(
                "  ⚠ Ninguna imagen activa coincide con gcp_list.txt — se continúa solo con RTK/GPS (--gcp-on-insufficient skip)."
            )
        else:
            ins = ", ".join(report["insufficient_sensors"])
            print(
                f"  ⚠ Geometría GCP insuficiente en [{ins}] — se omiten esos GCP y esos sensores correrán "
                "solo con RTK/GPS (--gcp-on-insufficient skip)."
            )
        _write_decision_file(args.decision_out, "skip")
        return 0

    if policy == "include":
        if not report["can_force_include"]:
            non_inc_list = report.get("non_includible_insufficient_sensors") or []
            if non_inc_list:
                non_inc = ", ".join(non_inc_list)
                print(
                    f"❌ ERROR GCP: No existen observaciones GCP utilizables para incluir en [{non_inc}] "
                    "(0 observaciones en banda primaria); no se puede aplicar '--gcp-on-insufficient include'.",
                    file=sys.stderr,
                )
            else:
                print(
                    "❌ ERROR GCP: No existen observaciones GCP utilizables en ningún sensor activo; "
                    "no se puede aplicar '--gcp-on-insufficient include'.",
                    file=sys.stderr,
                )
            return 2
        inc = ", ".join(report.get("includible_insufficient_sensors") or report["insufficient_sensors"])
        print(
            f"  ⚠ ADVERTENCIA: Se incluirán GCP con geometría insuficiente en [{inc}] "
            "(--gcp-on-insufficient include). Riesgo en OpenSfM con --force-gps: "
            "degradación de hasta ~6 m en XY y ~25 m en Z.",
            file=sys.stderr,
        )
        non_inc_list = report.get("non_includible_insufficient_sensors") or []
        if non_inc_list:
            print(
                f"  ⚠ Nota: [{', '.join(non_inc_list)}] tiene 0 observaciones utilizables en banda primaria "
                "y se omitirá siempre (solo RTK).",
                file=sys.stderr,
            )
        _write_decision_file(args.decision_out, "include")
        return 0

    # policy == "ask"
    if not sys.stdin.isatty():
        hint = " o '--gcp-on-insufficient include'" if report["can_force_include"] else ""
        print(
            "❌ ERROR GCP: Se requiere decisión ante GCP insuficientes o sin coincidencias en ejecución no interactiva. "
            f"Pase '--gcp-on-insufficient skip' (recomendado, solo RTK){hint}.",
            file=sys.stderr,
        )
        return 2

    non_inc_list = report.get("non_includible_insufficient_sensors") or []
    inc_list = report.get("includible_insufficient_sensors") or []
    if report["can_force_include"]:
        if non_inc_list:
            print(
                f"  ℹ Nota: [{', '.join(non_inc_list)}] tiene 0 observaciones utilizables en banda primaria "
                f"y se omitirá siempre (solo RTK), incluso si elige [i] para [{', '.join(inc_list)}]."
            )
        prompt = (
            "  ¿Cómo continuar? [s] Continuar sin esos GCP (solo RTK, recomendado) / "
            "[i] Incluirlos igualmente / [a] Abortar [s/i/a]: "
        )
        valid_choices = {
            "s": "skip",
            "skip": "skip",
            "i": "include",
            "include": "include",
            "a": "abort",
            "abort": "abort",
        }
    else:
        if report.get("ok_sensors") and non_inc_list:
            prompt = (
                f"  ¿Cómo continuar? [s] Continuar (omitiendo GCP no utilizables en {', '.join(non_inc_list)}) / "
                "[a] Abortar [s/a]: "
            )
        elif non_inc_list:
            prompt = (
                f"  ¿Cómo continuar? [s] Continuar solo con RTK (omitiendo GCP no utilizables en {', '.join(non_inc_list)}) / "
                "[a] Abortar [s/a]: "
            )
        else:
            prompt = "  ¿Cómo continuar? [s] Continuar solo con RTK / [a] Abortar [s/a]: "
        valid_choices = {"s": "skip", "skip": "skip", "a": "abort", "abort": "abort"}

    while True:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            ans = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n❌ Corrida abortada por el usuario.", file=sys.stderr)
            return 2
        action = valid_choices.get(ans)
        if action == "abort":
            print("❌ Corrida abortada por el usuario.", file=sys.stderr)
            return 2
        if action in ("skip", "include"):
            _write_decision_file(args.decision_out, action)
            return 0
        opciones = "s, i o a" if report["can_force_include"] else "s o a"
        print(f"  Respuesta no válida ({ans!r}). Ingrese {opciones}.")


def _cmd_stage(args: argparse.Namespace) -> int:
    try:
        meta = stage_sensor_gcp(
            args.gcp,
            args.project_dir,
            args.sensor,
            on_insufficient=args.on_insufficient,
            vertical_datum=args.vertical_datum,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"❌ ERROR GCP ({args.sensor}): {exc}", file=sys.stderr)
        return 2

    if meta["applied"]:
        override_tag = " [FORZADO: geometría insuficiente]" if meta["low_count_override"] else ""
        print(
            f"  📌 GCP preparados para {args.sensor}: {meta['matched_observations']} obs, "
            f"{meta['triangulable_points']} GCP triangulables → {meta['staged_gcp_path']}{override_tag}"
        )
    else:
        print(f"  – GCP no aplicados en {args.sensor} ({meta['reason']}); correrá en marco RTK/GPS")
    return 0


def _cmd_collect_summary(args: argparse.Namespace) -> int:
    try:
        summary = collect_gcp_summary(
            args.processing_dir,
            args.outputs_dir,
        )
    except ValueError as exc:
        print(f"❌ ERROR GCP: {exc}", file=sys.stderr)
        return 2

    if summary is None:
        return 0
    applied = ", ".join(summary["applied_sensors"]) if summary["applied_sensors"] else "ninguno"
    print(f"  ✅ Resumen GCP generado en {Path(args.outputs_dir) / 'gcp_summary.json'} (sensores con GCP: {applied})")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validación, preparación y resumen de GCP para RAPTOR.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_syn = sub.add_parser("validate-syntax", help="Valida sintaxis y encabezado CRS de un archivo GCP.")
    p_syn.add_argument("--gcp", required=True, help="Ruta a gcp_list.txt")
    p_syn.add_argument("--vertical-datum", default="unspecified")
    p_syn.add_argument("--on-insufficient", default="ask")
    p_syn.add_argument("--json", action="store_true", help="Emitir resultado JSON")
    p_syn.set_defaults(func=_cmd_validate_syntax)

    p_stg_val = sub.add_parser("validate-staged", help="Valida GCP contra las imágenes organizadas por sensor.")
    p_stg_val.add_argument("--gcp", required=True, help="Ruta a gcp_list.txt")
    p_stg_val.add_argument("--rgb-dir", default=None)
    p_stg_val.add_argument("--thermal-dir", default=None)
    p_stg_val.add_argument("--ms-dir", default=None)
    p_stg_val.add_argument("--dband-dir", default=None)
    p_stg_val.add_argument("--on-insufficient", default="ask")
    p_stg_val.add_argument("--vertical-datum", default="unspecified")
    p_stg_val.add_argument("--decision-out", default=None)
    p_stg_val.set_defaults(func=_cmd_validate_staged)

    p_stage = sub.add_parser("stage", help="Escribe gcp_list.txt filtrado y metadatos en un proyecto ODM.")
    p_stage.add_argument("--gcp", required=True, help="Ruta a gcp_list.txt fuente")
    p_stage.add_argument("--project-dir", required=True, help="Ruta a processing/<sensor>_odm")
    p_stage.add_argument("--sensor", required=True, choices=SENSORS_ORDER)
    p_stage.add_argument("--on-insufficient", default="skip")
    p_stage.add_argument("--vertical-datum", default="unspecified")
    p_stage.set_defaults(func=_cmd_stage)

    p_col = sub.add_parser("collect-summary", help="Consolida residuales post-ODM en outputs/gcp_summary.json.")
    p_col.add_argument("--processing-dir", default="processing")
    p_col.add_argument("--outputs-dir", default="outputs")
    p_col.set_defaults(func=_cmd_collect_summary)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
