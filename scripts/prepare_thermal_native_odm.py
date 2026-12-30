#!/usr/bin/env python3
"""
Prepara imágenes térmicas para el pipeline ODM NATIVO (malla 3D + ortofoto radiométrica).

Soporta tres backends térmicos:
  1. ``dji_dirp`` (CONGELADO): parte de TIFF ``Float32 °C`` producidos por
     ``convert_thermal_tiff.py`` (``dji_irp``), re-encodea a ``uint16`` centi-Kelvin
     y etiqueta ``Make=DJI``, ``Model=ZH20T``, ``XMP-Camera:BandName=LWIR`` sin copiar
     focales ni escribir ``.raptor_camera_seed.json`` (salvo ``RAPTOR_THERMAL_SEED_DIRP=1``).
  2. ``flir_rjpeg_native``: parte de R-JPEG FLIR en ``data/termica_mosaico/`` validando
     ``RawThermalImageType`` + constantes ``Planck*``, enlaza si ya traen ``BandName=LWIR``
     compatible con ODM (o copia + inyecta ``XMP-Camera:BandName=LWIR`` sin tocar fuente),
     genera ``geo.txt`` y ``.raptor_camera_seed.json``.
  3. ``radiometric_tiff``: parte de TIFF térmicos (``Float32``/``Float64`` °C o ``uint16``
     centi-Kelvin / deci-Kelvin) en ``data/termica_mosaico/``, rellena nodata con la
     mediana válida (``min >= 23315``), genera ``<stem>_mask.png`` cuando hay nodata,
     etiqueta ``Make=DJI``, ``Model=ZH20T``, ``XMP-Camera:BandName=LWIR`` (sin copiar
     ``FocalLength`` crudo; escribe ``FocalLengthIn35mmFormat`` solo desde el
     ``focal_ratio`` físico real) y genera ``.raptor_camera_seed.json``.

Al detectar cambio de backend respecto a ``.raptor_thermal_meta.json`` previo (o
extensiones incompatibles en ``images/``), purga por completo ``images/``, ``geo.txt``,
cachés, semillas y artefactos ODM previos dejando ``.raptor_purgado``.
"""

from __future__ import annotations

import glob
import json
import math
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
import tempfile
from typing import Optional

import numpy as np
from osgeo import gdal

gdal.UseExceptions()

DATA_THERMAL = "data/termica_mosaico"
SRC_DENOISED = "preprocessing/thermal_dji_sdk_denoised"
SRC_RAW = "preprocessing/thermal_dji_sdk"
OUTPUT_DIR = "processing/thermal_native_odm"
IMAGES_DIR = os.path.join(OUTPUT_DIR, "images")
GEO_TXT = os.path.join(OUTPUT_DIR, "geo.txt")
_BASE = os.path.dirname(os.path.abspath(__file__))
_REPO_DIR = os.path.dirname(_BASE)
EXIFTOOL_CONFIG = os.path.join(_BASE, "camera_ns.exiftool.config")

if _BASE not in sys.path:
    sys.path.insert(0, _BASE)
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

from core.thermal_sensors import (  # noqa: E402
    BACKEND_DJI_DIRP,
    BACKEND_FLIR_RJPEG,
    BACKEND_RADIOMETRIC_TIFF,
    VALID_BACKENDS,
    compute_natural_gsd_cm,
    compute_thermal_focal_ratio,
    detect_thermal_backend,
    estimate_thermal_odm_overrides,
    has_odm_lwir_band_tag,
    inspect_image_thermal,
    is_low_res_thermal_sensor,
    is_thermal_image,
    lookup_thermal_sensor_profile,
)
from hardware import safe_concurrency  # noqa: E402
from odm_staging import (  # noqa: E402
    _warn_partial_gps,
    enlazar_o_copiar,
    escribir_geo_txt,
    escribir_thermal_camera_seed,
    has_gps_coords,
    read_exif_tags_batch,
    recolectar_exif,
    run_exiftool_batch,
)

_override = os.environ.get("MAX_CONCURRENCY")
NPROCS = safe_concurrency(2, override=int(_override) if _override else None)

# Cotas uint16 centi-Kelvin exigidas por ODM (/code/opendm/thermal.py:
# image.min() >= 23315 para disparar la conversión Kelvin×100 → °C en ZH20T).
# 23315 = -40.00 °C, 65535 = +382.20 °C.
THERMAL_K100_MIN = 23315
THERMAL_K100_MAX = 65535

_THERMAL_ODM_EXIF_TAGS = (
    "-gps:all",
    "-xmp-drone-dji:all",
    "-GimbalYawDegree",
    "-GimbalPitchDegree",
    "-GimbalRollDegree",
    "-FlightYawDegree",
    "-FlightPitchDegree",
    "-FlightRollDegree",
    "-Make=DJI",
    "-Model=ZH20T",
    "-XMP-Camera:BandName=LWIR",
)

_ODM_ARTIFACT_DIRS = (
    "opensfm",
    "openmvs",
    "odm_meshing",
    "odm_texturing",
    "odm_texturing_25d",
    "odm_georeferencing",
    "odm_orthophoto",
    "odm_dem",
    "odm_filterpoints",
    "odm_report",
    "entwine_pointcloud",
    "submodels",
)

_ODM_ARTIFACT_FILES = (
    "images.json",
    "cameras.json",
    "img_list.txt",
    "benchmark.txt",
    ".raptor_odm_ok",
    ".raptor_camera_seed.json",
    ".raptor_camera_seed.used",
    ".raptor_camseed_used",
    ".exif_limpio_v1.json",
    ".raptor_src_exif.exif_cache.json",
)

# Artefactos generados por ODM / run_odm() que docker/entrypoint.sh purga al
# detectar .raptor_purgado (+ .raptor_odm_ok). Excluye archivos propios escritos
# por este script (images/, geo.txt, .raptor_camera_seed.json,
# .raptor_thermal_meta.json, .raptor_src_exif.exif_cache.json).
_ODM_RUN_ARTIFACTS = (
    ".raptor_odm_ok",
    ".raptor_camseed_used",
    ".raptor_images.json.bak",
    "images.json",
    "img_list.txt",
    "cameras.json",
    "opensfm",
    "openmvs",
    "odm_filterpoints",
    "odm_meshing",
    "odm_texturing",
    "odm_texturing_25d",
    "odm_georeferencing",
    "odm_orthophoto",
    "odm_dem",
    "odm_report",
    "entwine_pointcloud",
)


def _list_tiffs(directory: str) -> list[str]:
    if not os.path.isdir(directory):
        return []
    out = []
    for fname in sorted(os.listdir(directory)):
        if fname.startswith("."):
            continue
        low = fname.lower()
        stem_l = os.path.splitext(low)[0]
        if low.endswith((".tif", ".tiff")) and not stem_l.endswith("_mask"):
            out.append(os.path.join(directory, fname))
    return out


def _source_dir() -> str:
    if os.path.isdir(SRC_DENOISED) and _list_tiffs(SRC_DENOISED):
        return SRC_DENOISED
    return SRC_RAW


def _file_sig(path: str) -> Optional[list[int]]:
    try:
        st = os.stat(path)
        return [int(st.st_size), int(st.st_mtime_ns)]
    except OSError:
        return None


def _to_pos_float(val) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(str(val).strip().split()[0])
    except (TypeError, ValueError, IndexError):
        return None
    return f if (math.isfinite(f) and f > 0) else None


def _read_prev_meta(meta_path: str) -> dict:
    if not os.path.isfile(meta_path):
        return {}
    try:
        with open(meta_path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def _write_json_atomic(path: str, payload: dict) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".thmeta_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _has_incompatible_staged_files(images_dir: str, backend: str) -> bool:
    if not os.path.isdir(images_dir):
        return False
    expected_exts = {".jpg", ".jpeg"} if backend == BACKEND_FLIR_RJPEG else {".tif", ".tiff"}
    for fname in os.listdir(images_dir):
        if fname.startswith(".tmp_"):
            continue
        low = fname.lower()
        if low.endswith("_mask.png"):
            if backend != BACKEND_RADIOMETRIC_TIFF:
                return True
            continue
        ext_l = os.path.splitext(low)[1]
        if ext_l in (".jpg", ".jpeg", ".tif", ".tiff", ".png") and ext_l not in expected_exts:
            return True
    return False


def _purgar_estado_odm(output_dir: str, images_dir: str, geo_txt: str, motivo: str) -> None:
    print(f"🧹 Purgando estado previo de ODM térmico ({motivo}) …")
    if os.path.isdir(images_dir):
        shutil.rmtree(images_dir, ignore_errors=True)

    for rel_file in _ODM_ARTIFACT_FILES:
        p = os.path.join(output_dir, rel_file)
        if os.path.lexists(p):
            try:
                os.unlink(p)
            except OSError:
                pass

    for p in (geo_txt, f"{geo_txt}.exif_cache.json"):
        if os.path.lexists(p):
            try:
                os.unlink(p)
            except OSError:
                pass

    for rel_dir in _ODM_ARTIFACT_DIRS:
        d = os.path.join(output_dir, rel_dir)
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)

    os.makedirs(output_dir, exist_ok=True)
    with open(os.path.join(output_dir, ".raptor_purgado"), "w", encoding="utf-8"):
        pass


def _has_prev_odm_artifacts(output_dir: str) -> bool:
    if not os.path.isdir(output_dir):
        return False
    return any(os.path.lexists(os.path.join(output_dir, name)) for name in _ODM_RUN_ARTIFACTS)


def _marcar_reconstruccion_odm_invalida(
    output_dir: str,
    nuevas: int,
    accion: str = "re-encodeados",
    eliminadas: int = 0,
) -> None:
    """Invalida estado previo de ODM cuando se re-codifican, actualizan o eliminan frames.

    Elimina ``.raptor_odm_ok`` (si existe) y crea ``.raptor_purgado`` cuando hay
    artefactos previos de ODM en ``output_dir``, forzando a ``run_odm`` en
    ``docker/entrypoint.sh`` a purgar ``opensfm/``, ``odm_texturing/``,
    ``odm_orthophoto/``, etc. en lugar de reanudar sobre ``undistorted/`` antiguo.
    """
    if (nuevas <= 0 and eliminadas <= 0) or not _has_prev_odm_artifacts(output_dir):
        return

    odm_ok_path = os.path.join(output_dir, ".raptor_odm_ok")
    purgado_path = os.path.join(output_dir, ".raptor_purgado")
    unlinked_ok = False
    try:
        os.unlink(odm_ok_path)
        unlinked_ok = True
    except FileNotFoundError:
        pass

    with open(purgado_path, "w", encoding="utf-8"):
        pass

    cambios: list[str] = []
    if nuevas > 0:
        cambios.append(f"{nuevas} frame(s) {accion}")
    if eliminadas > 0:
        cambios.append(f"{eliminadas} frame(s) eliminados")
    detalle = ", ".join(cambios)

    if unlinked_ok:
        print(f"  🧹 Invalidado {odm_ok_path} y marcado {purgado_path} ({detalle}; ODM purgará artefactos previos)")
    else:
        print(f"  🧹 Marcado {purgado_path} ({detalle} con artefactos ODM previos; ODM purgará antes de reanudar)")


def _verificar_y_purgar_cambio_backend(
    backend: str,
    prev_meta: dict,
    output_dir: str,
    images_dir: str,
    geo_txt: str,
) -> bool:
    prev_backend = prev_meta.get("backend")
    if prev_backend is not None and prev_backend != backend:
        _purgar_estado_odm(output_dir, images_dir, geo_txt, f"cambio de backend {prev_backend} → {backend}")
        return True

    if _has_incompatible_staged_files(images_dir, backend):
        _purgar_estado_odm(output_dir, images_dir, geo_txt, f"archivos incompatibles en images/ para {backend}")
        return True

    if prev_backend is None and backend != BACKEND_DJI_DIRP and os.path.isdir(output_dir):
        has_prev_odm = any(
            os.path.exists(os.path.join(output_dir, name))
            for name in ("opensfm", "odm_orthophoto", "images.json", "cameras.json", ".raptor_odm_ok")
        )
        if has_prev_odm:
            _purgar_estado_odm(output_dir, images_dir, geo_txt, f"estado legacy previo antes de {backend}")
            return True

    return False


def _limpiar_obsoletos_images(images_dir: str, active_filenames: set[str]) -> int:
    if not os.path.isdir(images_dir):
        return 0
    obsoletos: list[tuple[str, bool]] = []
    for fname in os.listdir(images_dir):
        if fname in active_filenames:
            continue
        low = fname.lower()
        is_image_or_mask = not fname.startswith(".tmp_") and low.endswith(
            (".tif", ".tiff", ".jpg", ".jpeg", "_mask.png")
        )
        if is_image_or_mask or fname.startswith(".tmp_") or low.endswith(".aux.xml"):
            obsoletos.append((os.path.join(images_dir, fname), is_image_or_mask))
    eliminadas = 0
    if obsoletos:
        print(f"🧹 Limpiando {len(obsoletos)} archivos obsoletos en {images_dir} …")
        for fpath, count_as_image in obsoletos:
            try:
                os.remove(fpath)
                if count_as_image:
                    eliminadas += 1
            except OSError:
                pass
    return eliminadas


def _write_mask_png(mask_path: str, mask_u8: np.ndarray) -> None:
    """Escribe máscara binaria uint8 (255=válido, 0=nodata) sin dejar sidecars ``.aux.xml``."""
    try:
        from PIL import Image

        Image.fromarray(mask_u8).save(mask_path)
        return
    except ImportError:
        pass

    mem_ds = gdal.GetDriverByName("MEM").Create("", mask_u8.shape[1], mask_u8.shape[0], 1, gdal.GDT_Byte)
    mem_ds.GetRasterBand(1).WriteArray(mask_u8)
    out_ds = gdal.GetDriverByName("PNG").CreateCopy(mask_path, mem_ds)
    out_ds = None
    mem_ds = None
    aux_xml = f"{mask_path}.aux.xml"
    if os.path.exists(aux_xml):
        try:
            os.remove(aux_xml)
        except OSError:
            pass


def _median_relative_alt(registros: list[tuple[str, dict]]) -> Optional[float]:
    alts = []
    for _nombre, exif in registros:
        v = _to_pos_float(exif.get("RelativeAltitude"))
        if v is not None:
            alts.append(v)
    return round(float(median(alts)), 3) if alts else None


def _extract_source_make_model(
    registros_src: Optional[list[tuple[str, dict]]] = None,
    candidate_paths: Optional[list[str]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Obtiene (Make, Model) reales de las imágenes fuente antes de etiquetar ZH20T."""
    if registros_src:
        for _nombre, exif in registros_src:
            if not isinstance(exif, dict):
                continue
            mk = str(exif.get("Make") or "").strip()
            md = str(exif.get("Model") or "").strip()
            if mk or md:
                return mk or None, md or None

    for path in candidate_paths or ():
        if not path or not os.path.isfile(path):
            continue
        try:
            insp = inspect_image_thermal(path)
            mk = str(insp.make or "").strip()
            md = str(insp.model or "").strip()
            if mk or md:
                return mk or None, md or None
        except Exception:
            pass
        try:
            r = subprocess.run(
                ["exiftool", "-j", "-n", "-Make", "-Model", path],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r.returncode == 0:
                items = json.loads(r.stdout)
                if items and isinstance(items[0], dict):
                    mk = str(items[0].get("Make") or "").strip()
                    md = str(items[0].get("Model") or "").strip()
                    if mk or md:
                        return mk or None, md or None
        except Exception:
            pass
    return None, None


def _build_sensor_profile_meta(
    profile_name: Optional[str],
    make: Optional[str],
    model: Optional[str],
) -> Optional[dict]:
    pname = str(profile_name or "").strip() or None
    mk = str(make or "").strip() or None
    md = str(model or "").strip() or None
    if not pname and not mk and not md:
        return None
    out: dict[str, Optional[str]] = {"name": pname}
    if mk:
        out["make"] = mk
    if md:
        out["model"] = md
    return out


def _discover_backend_and_sources() -> tuple[str, str, list[str]]:
    env_override = os.environ.get("THERMAL_BACKEND", "").strip().lower()
    if env_override and env_override != "auto" and env_override not in VALID_BACKENDS:
        print(f"❌ ERROR: THERMAL_BACKEND inválido: {env_override!r} (válidos: {', '.join(VALID_BACKENDS)})")
        sys.exit(1)

    data_candidates: list[str] = []
    if os.path.isdir(DATA_THERMAL):
        for fname in sorted(os.listdir(DATA_THERMAL)):
            if fname.startswith("."):
                continue
            fpath = os.path.join(DATA_THERMAL, fname)
            if not os.path.isfile(fpath):
                continue
            low = fname.lower()
            stem_l = os.path.splitext(low)[0]
            if stem_l.endswith("_mask"):
                continue
            if env_override == BACKEND_RADIOMETRIC_TIFF:
                if low.endswith((".tif", ".tiff")):
                    data_candidates.append(fpath)
            elif env_override in (BACKEND_DJI_DIRP, BACKEND_FLIR_RJPEG):
                if low.endswith((".jpg", ".jpeg")):
                    data_candidates.append(fpath)
            else:
                if is_thermal_image(fpath):
                    data_candidates.append(fpath)

    if data_candidates:
        try:
            backend = detect_thermal_backend(
                data_candidates,
                override=env_override if env_override and env_override != "auto" else None,
                probe_exiftool=True,
            )
        except ValueError as exc:
            print(f"❌ ERROR detectando backend térmico en {DATA_THERMAL}: {exc}")
            sys.exit(1)

        if backend == BACKEND_DJI_DIRP:
            sdir = _source_dir()
            sfiles = _list_tiffs(sdir)
            if not sfiles:
                print(f"❌ ERROR: no se encontraron TIFF térmicos en {sdir}")
                print("   Corré primero: make sdk-convert [denoise-thermal]")
                sys.exit(1)
            return backend, sdir, sfiles
        return backend, DATA_THERMAL, data_candidates

    # Fallback para invocación directa sin data/termica_mosaico (compatibilidad dji_dirp)
    if env_override in ("", "auto", BACKEND_DJI_DIRP):
        sdir = _source_dir()
        sfiles = sorted(glob.glob(os.path.join(sdir, "*.tif"))) or _list_tiffs(sdir)
        if sfiles:
            return BACKEND_DJI_DIRP, sdir, sfiles
        print(f"❌ ERROR: no se encontraron TIFF térmicos en {sdir}")
        print("   Corré primero: make sdk-convert [denoise-thermal]")
        sys.exit(1)

    print(f"❌ ERROR: no se encontraron imágenes térmicas para backend {env_override!r} en {DATA_THERMAL}")
    sys.exit(1)


def _prepare_dji_dirp(
    src_dir: str,
    src_files: list[str],
    prev_meta: dict,
    output_dir: str,
    images_dir: str,
    geo_txt: str,
    seed_path: str,
    meta_path: str,
) -> None:
    os.makedirs(images_dir, exist_ok=True)
    active_names = {os.path.basename(f) for f in src_files}
    eliminadas = _limpiar_obsoletos_images(images_dir, active_names)

    prev_sigs = prev_meta.get("source_signatures") if prev_meta.get("backend") == BACKEND_DJI_DIRP else None
    if not isinstance(prev_sigs, dict):
        prev_sigs = {}
    prev_k100_floor = prev_meta.get("k100_floor") if prev_meta.get("backend") == BACKEND_DJI_DIRP else None
    curr_sigs: dict[str, Optional[list[int]]] = {}

    # ── 1. Re-encodear Float32 °C → uint16 Kelvin×100 (CONGELADO) ──────────
    drv = gdal.GetDriverByName("GTiff")
    dst_files: list[str] = []
    nuevas = 0
    nonfinite_px_total = 0
    nonfinite_frames = 0
    all_nonfinite_frames = 0
    clamped_px_total = 0
    clamped_frames = 0
    w_img = 0
    h_img = 0
    for src in src_files:
        bname = os.path.basename(src)
        sig = _file_sig(src)
        curr_sigs[bname] = sig
        dst = os.path.join(images_dir, bname)
        if (
            os.path.exists(dst)
            and bool(prev_sigs)
            and prev_k100_floor == THERMAL_K100_MIN
            and sig is not None
            and prev_sigs.get(bname) == sig
        ):
            try:
                ds = gdal.Open(dst)
            except RuntimeError:
                ds = None
            if ds is not None:
                w_img = ds.RasterXSize
                h_img = ds.RasterYSize
                ds = None
                dst_files.append(dst)
                continue
            os.remove(dst)

        ds = gdal.Open(src)
        a = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        h_img, w_img = a.shape[:2]
        af = a.astype(np.float64, copy=False)
        finite_mask = np.isfinite(af)
        if not finite_mask.all():
            nonfinite_px_total += int((~finite_mask).sum())
            nonfinite_frames += 1
            if finite_mask.any():
                fill_c = float(np.median(af[finite_mask]))
            else:
                fill_c = 20.0
                all_nonfinite_frames += 1
            af = np.where(finite_mask, af, fill_c)
        raw_k100 = (af + 273.15) * 100.0
        n_below = int((raw_k100 < THERMAL_K100_MIN).sum())
        if n_below > 0:
            clamped_px_total += n_below
            clamped_frames += 1
        k100 = np.round(np.clip(raw_k100, THERMAL_K100_MIN, THERMAL_K100_MAX)).astype(np.uint16)
        out = drv.Create(dst, k100.shape[1], k100.shape[0], 1, gdal.GDT_UInt16)
        out.GetRasterBand(1).WriteArray(k100)
        out = None
        dst_files.append(dst)
        nuevas += 1
        if nuevas % 100 == 0:
            print(f"  {nuevas} re-encodeadas …")
    print(
        f"  ✅ {nuevas} TIFF re-encodeados nuevos, {len(dst_files) - nuevas} ya existentes "
        f"reutilizados (°C → Kelvin×100 uint16)"
    )
    if nonfinite_px_total > 0:
        fallback_note = (
            f" ({all_nonfinite_frames} frame(s) 100% no-finitos con fallback 20.0 °C)"
            if all_nonfinite_frames > 0
            else ""
        )
        print(
            f"  ⚠ {nonfinite_px_total:,} px no-finitos (NaN/±inf) en {nonfinite_frames} frame(s) "
            f"rellenados con la mediana del frame{fallback_note}"
        )
    if clamped_px_total > 0:
        print(
            f"  ⚠ {clamped_px_total:,} px en {clamped_frames} frame(s) < -40.0 °C "
            f"clampeados al piso ODM {THERMAL_K100_MIN} (-40.00 °C) para preservar conversión radiométrica"
        )
    _marcar_reconstruccion_odm_invalida(output_dir, nuevas, eliminadas=eliminadas)

    # ── 2. EXIF/XMP: copiar GPS/gimbal de la fuente + forzar tags de banda ──
    print("  Etiquetando EXIF/XMP (GPS + Make=DJI/Model=ZH20T + Camera:BandName=LWIR) …")
    src_pattern = os.path.join(src_dir.replace("%", "%%"), "%f.%e")
    try:
        run_exiftool_batch(
            [
                "exiftool",
                "-config",
                EXIFTOOL_CONFIG,
                "-api",
                "Compact=Shorthand",
                "-overwrite_original",
                "-tagsfromfile",
                src_pattern,
                *_THERMAL_ODM_EXIF_TAGS,
            ],
            dst_files,
            label="etiquetado EXIF/XMP térmico (dji_dirp)",
            run_fn=subprocess.run,
        )
    except RuntimeError as exc:
        print(f"❌ ERROR etiquetando EXIF/XMP: {exc}")
        sys.exit(1)

    # ── 3. geo.txt, defensa en profundidad GPS y semilla opt-in estricta ──
    print("  Generando geo.txt …")
    has_raw_dir = os.path.isdir(DATA_THERMAL)
    con_gps, sin_gps = escribir_geo_txt(
        dst_files,
        geo_txt,
        NPROCS,
        etiqueta="imágenes térmicas",
        warn_partial_gps=not has_raw_dir,
    )
    registros_staged, _ = recolectar_exif(dst_files, geo_txt, NPROCS, etiqueta="imágenes térmicas")

    if sin_gps > 0:
        did_recover = False
        dst_by_name = {os.path.basename(p): p for p in dst_files}
        missing_dsts = [
            dst_by_name[nombre]
            for nombre, exif in registros_staged
            if not has_gps_coords(exif) and nombre in dst_by_name
        ]

        raw_by_stem: dict[str, str] = {}
        if has_raw_dir:
            for fname in sorted(os.listdir(DATA_THERMAL)):
                if fname.startswith("."):
                    continue
                fpath = os.path.join(DATA_THERMAL, fname)
                if not os.path.isfile(fpath):
                    continue
                low = fname.lower()
                stem_l = os.path.splitext(low)[0]
                if stem_l.endswith("_mask"):
                    continue
                if low.endswith((".jpg", ".jpeg", ".tif", ".tiff")):
                    raw_by_stem.setdefault(Path(fname).stem, fpath)

        matched_pairs = [
            (raw_by_stem[Path(dst_p).stem], dst_p) for dst_p in missing_dsts if Path(dst_p).stem in raw_by_stem
        ]
        if matched_pairs:
            raw_paths = [raw_p for raw_p, _ in matched_pairs]
            try:
                raw_exifs = read_exif_tags_batch(raw_paths, ["GPSLatitude", "GPSLongitude"], run_fn=subprocess.run)
            except RuntimeError as exc:
                print(f"❌ ERROR leyendo GPS de crudos en {DATA_THERMAL}: {exc}")
                sys.exit(1)

            recoverable = [
                (raw_p, dst_p)
                for raw_p, dst_p in matched_pairs
                if has_gps_coords(raw_exifs.get(os.path.normpath(raw_p)))
            ]
            if recoverable:
                print(
                    f"  ⚠ {len(recoverable)}/{len(dst_files)} TIFF intermedios llegaron sin GPS aunque sus crudos "
                    f"en {DATA_THERMAL} sí tienen GPS — recuperando EXIF/GPS/XMP desde crudos …"
                )
                _marcar_reconstruccion_odm_invalida(output_dir, len(recoverable), accion="recuperados con GPS")
                rec_by_ext: dict[str, list[str]] = {}
                for raw_p, dst_p in recoverable:
                    rec_by_ext.setdefault(Path(raw_p).suffix, []).append(dst_p)
                data_thermal_escaped = DATA_THERMAL.replace("%", "%%")
                for raw_ext, rec_dsts in sorted(rec_by_ext.items()):
                    try:
                        run_exiftool_batch(
                            [
                                "exiftool",
                                "-config",
                                EXIFTOOL_CONFIG,
                                "-api",
                                "Compact=Shorthand",
                                "-overwrite_original",
                                "-tagsfromfile",
                                os.path.join(data_thermal_escaped, f"%f{raw_ext}"),
                                *_THERMAL_ODM_EXIF_TAGS,
                            ],
                            rec_dsts,
                            label=f"recuperación EXIF/GPS desde crudos ({raw_ext})",
                            run_fn=subprocess.run,
                        )
                    except RuntimeError as exc:
                        print(f"❌ ERROR recuperando EXIF/GPS/XMP desde {DATA_THERMAL}: {exc}")
                        sys.exit(1)

                did_recover = True
                con_gps, sin_gps = escribir_geo_txt(
                    dst_files,
                    geo_txt,
                    NPROCS,
                    etiqueta="imágenes térmicas",
                    warn_partial_gps=True,
                )
                registros_staged, _ = recolectar_exif(dst_files, geo_txt, NPROCS, etiqueta="imágenes térmicas")
                staged_by_name = {nombre: exif for nombre, exif in registros_staged}
                still_missing = [
                    os.path.basename(dst_p)
                    for _, dst_p in recoverable
                    if not has_gps_coords(staged_by_name.get(os.path.basename(dst_p)))
                ]
                if still_missing:
                    sample = ", ".join(still_missing[:5])
                    more = f" (+{len(still_missing) - 5} más)" if len(still_missing) > 5 else ""
                    print(
                        f"❌ ERROR: {len(still_missing)} TIFF térmicos siguen sin GPS tras recuperación "
                        f"desde {DATA_THERMAL}: {sample}{more}"
                    )
                    sys.exit(1)

        if not did_recover and has_raw_dir:
            _warn_partial_gps(con_gps, sin_gps, "imágenes térmicas")

        if sin_gps > 0:
            remaining_missing = [
                dst_by_name[nombre]
                for nombre, exif in registros_staged
                if not has_gps_coords(exif) and nombre in dst_by_name
            ]
            src_counterparts = [
                os.path.join(src_dir, os.path.basename(dst_p))
                for dst_p in remaining_missing
                if os.path.isfile(os.path.join(src_dir, os.path.basename(dst_p)))
            ]
            if src_counterparts:
                try:
                    src_exifs = read_exif_tags_batch(
                        src_counterparts, ["GPSLatitude", "GPSLongitude"], run_fn=subprocess.run
                    )
                except RuntimeError as exc:
                    print(f"❌ ERROR verificando GPS en fuentes {src_dir}: {exc}")
                    sys.exit(1)
                lost_in_staging = [
                    os.path.basename(sp)
                    for sp in src_counterparts
                    if has_gps_coords(src_exifs.get(os.path.normpath(sp)))
                ]
                if lost_in_staging:
                    sample = ", ".join(lost_in_staging[:5])
                    more = f" (+{len(lost_in_staging) - 5} más)" if len(lost_in_staging) > 5 else ""
                    print(
                        f"❌ ERROR: pérdida inesperada de GPS en staging térmico en "
                        f"{len(lost_in_staging)} archivo(s) (la fuente en {src_dir} sí tiene GPS): {sample}{more}"
                    )
                    sys.exit(1)

    if con_gps == 0:
        print("  ⚠ Ningún TIFF térmico contiene coordenadas GPS válidas en EXIF.")

    med_rel_alt = _median_relative_alt(registros_staged)

    seed_written = False
    registros_src_dirp = None
    if os.environ.get("RAPTOR_THERMAL_SEED_DIRP", "0").strip() == "1":
        src_cache = os.path.join(output_dir, ".raptor_src_exif")
        registros_src_dirp, _ = recolectar_exif(src_files, src_cache, NPROCS, etiqueta="fuentes térmicas DIRP")
        seed_written = escribir_thermal_camera_seed(
            registros_src_dirp, registros_staged, seed_path, etiqueta="imágenes térmicas DIRP"
        )
    else:
        if os.path.isfile(seed_path):
            os.unlink(seed_path)

    dirp_candidates: list[str] = []
    if os.path.isdir(DATA_THERMAL):
        for fname in sorted(os.listdir(DATA_THERMAL)):
            if fname.startswith("."):
                continue
            low = fname.lower()
            if low.endswith((".jpg", ".jpeg", ".tif", ".tiff")) and not os.path.splitext(low)[0].endswith("_mask"):
                dirp_candidates.append(os.path.join(DATA_THERMAL, fname))
                break
    raw_tiffs = _list_tiffs(SRC_RAW)
    if raw_tiffs:
        dirp_candidates.append(raw_tiffs[0])
    if src_files:
        dirp_candidates.append(src_files[0])
    src_make, src_model = _extract_source_make_model(registros_src_dirp, dirp_candidates)

    _write_json_atomic(
        meta_path,
        {
            "schema": 1,
            "backend": BACKEND_DJI_DIRP,
            "k100_floor": THERMAL_K100_MIN,
            "image_count": len(dst_files),
            "gps_count": con_gps,
            "width": w_img,
            "height": h_img,
            "sensor_profile": _build_sensor_profile_meta(
                "dji_m3t_h20t_640" if (w_img, h_img) == (640, 512) else None,
                src_make,
                src_model,
            ),
            "low_res_sensor": False,
            "focal_ratio": None,
            "focal_source": "frozen_dji_dirp",
            "camera_seed_written": seed_written,
            "median_relative_altitude_m": med_rel_alt,
            "natural_gsd_cm": None,
            "recommended_odm_overrides": {},
            "source_signatures": curr_sigs,
        },
    )

    print(f"\n✅ {con_gps}/{len(dst_files)} imágenes con GPS (backend={BACKEND_DJI_DIRP})")
    print(f"   Directorio ODM: {output_dir}/")
    print(f"   geo.txt: {geo_txt}")


def _prepare_flir_rjpeg(
    src_files: list[str],
    prev_meta: dict,
    output_dir: str,
    images_dir: str,
    geo_txt: str,
    seed_path: str,
    meta_path: str,
) -> None:
    # Verificación explícita de RawThermalImageType + constantes Planck
    try:
        detect_thermal_backend(src_files, override=BACKEND_FLIR_RJPEG, probe_exiftool=True)
    except ValueError as exc:
        print(f"❌ ERROR de validación radiométrica FLIR: {exc}")
        sys.exit(1)

    os.makedirs(images_dir, exist_ok=True)
    active_names = {os.path.basename(f) for f in src_files}
    eliminadas = _limpiar_obsoletos_images(images_dir, active_names)

    src_cache = os.path.join(output_dir, ".raptor_src_exif")
    registros_src, _ = recolectar_exif(src_files, src_cache, NPROCS, etiqueta="fuentes FLIR R-JPEG")

    prev_sigs = prev_meta.get("source_signatures") if prev_meta.get("backend") == BACKEND_FLIR_RJPEG else None
    if not isinstance(prev_sigs, dict):
        prev_sigs = {}
    curr_sigs: dict[str, Optional[list[int]]] = {}

    dst_files: list[str] = []
    para_etiquetar_lwir: list[str] = []
    enlazadas = 0
    copiadas = 0
    reusadas = 0

    for src in src_files:
        bname = os.path.basename(src)
        sig = _file_sig(src)
        curr_sigs[bname] = sig
        dst = os.path.join(images_dir, bname)
        tiene_lwir_odm = has_odm_lwir_band_tag(src)

        if tiene_lwir_odm:
            if os.path.exists(dst):
                if prev_sigs.get(bname) == sig:
                    reusadas += 1
                    dst_files.append(dst)
                    continue
                os.unlink(dst)
            enlazar_o_copiar(src, dst)
            enlazadas += 1
            dst_files.append(dst)
        else:
            if os.path.exists(dst):
                try:
                    same_inode = os.path.islink(dst) or os.path.samefile(src, dst)
                except OSError:
                    same_inode = True
                if not same_inode and prev_sigs.get(bname) == sig and has_odm_lwir_band_tag(dst):
                    reusadas += 1
                    dst_files.append(dst)
                    continue
                os.unlink(dst)
            shutil.copy2(src, dst)
            copiadas += 1
            para_etiquetar_lwir.append(dst)
            dst_files.append(dst)

    if para_etiquetar_lwir:
        print(f"  Etiquetando XMP-Camera:BandName=LWIR en {len(para_etiquetar_lwir)} copias independientes …")
        try:
            run_exiftool_batch(
                [
                    "exiftool",
                    "-config",
                    EXIFTOOL_CONFIG,
                    "-overwrite_original",
                    "-XMP-Camera:BandName=LWIR",
                ],
                para_etiquetar_lwir,
                label="etiquetado BandName=LWIR (FLIR)",
                run_fn=subprocess.run,
            )
        except RuntimeError as exc:
            for p in para_etiquetar_lwir:
                if os.path.exists(p):
                    os.unlink(p)
            print(f"❌ ERROR inyectando BandName=LWIR en FLIR R-JPEG: {exc}")
            sys.exit(1)

    print(
        f"  ✅ FLIR R-JPEG preparados: {enlazadas} enlazados (ya tenían LWIR), "
        f"{copiadas} copiados+etiquetados, {reusadas} reutilizados"
    )
    _marcar_reconstruccion_odm_invalida(
        output_dir,
        enlazadas + copiadas,
        accion="actualizados",
        eliminadas=eliminadas,
    )

    print("  Generando geo.txt …")
    src_with_gps = sum(1 for _, ex in registros_src if has_gps_coords(ex))
    con_gps, _missing = escribir_geo_txt(dst_files, geo_txt, NPROCS, etiqueta="imágenes térmicas FLIR")
    if con_gps < src_with_gps:
        print(
            f"❌ ERROR: pérdida inesperada de GPS en staging térmico "
            f"({con_gps}/{src_with_gps} imágenes con GPS preservadas)"
        )
        sys.exit(1)
    if con_gps == 0:
        print("  ⚠ Ningún R-JPEG FLIR contiene coordenadas GPS válidas en EXIF.")

    registros_staged, _ = recolectar_exif(dst_files, geo_txt, NPROCS, etiqueta="imágenes térmicas FLIR")
    seed_written = escribir_thermal_camera_seed(
        registros_src, registros_staged, seed_path, etiqueta="imágenes térmicas FLIR"
    )

    first_exif = registros_src[0][1] if registros_src else {}
    w_img = int(first_exif.get("ImageWidth") or first_exif.get("ExifImageWidth") or 0)
    h_img = int(first_exif.get("ImageHeight") or first_exif.get("ExifImageHeight") or 0)
    focal_ratio, focal_source, profile = compute_thermal_focal_ratio(first_exif, w_img, h_img)
    med_rel_alt = _median_relative_alt(registros_src)
    nat_gsd = compute_natural_gsd_cm(w_img, h_img, focal_ratio, med_rel_alt)
    low_res = is_low_res_thermal_sensor(w_img, h_img)
    overrides = estimate_thermal_odm_overrides(
        w_img,
        h_img,
        focal_ratio,
        med_rel_alt,
        backend=BACKEND_FLIR_RJPEG,
    )

    src_make, src_model = _extract_source_make_model(registros_src, src_files)

    _write_json_atomic(
        meta_path,
        {
            "schema": 1,
            "backend": BACKEND_FLIR_RJPEG,
            "image_count": len(dst_files),
            "gps_count": con_gps,
            "width": w_img,
            "height": h_img,
            "sensor_profile": _build_sensor_profile_meta(
                profile.name if profile is not None else None,
                src_make,
                src_model,
            ),
            "low_res_sensor": low_res,
            "focal_ratio": round(focal_ratio, 6) if focal_ratio is not None else None,
            "focal_source": focal_source,
            "camera_seed_written": seed_written,
            "median_relative_altitude_m": med_rel_alt,
            "natural_gsd_cm": nat_gsd,
            "recommended_odm_overrides": overrides,
            "source_signatures": curr_sigs,
        },
    )

    print(f"\n✅ {con_gps}/{len(dst_files)} imágenes con GPS (backend={BACKEND_FLIR_RJPEG})")
    print(f"   Directorio ODM: {output_dir}/")
    print(f"   geo.txt: {geo_txt}")


def _encode_radiometric_tiff_to_k100(src: str) -> tuple[np.ndarray, np.ndarray]:
    """Convierte TIFF radiométrico (Float32/64 °C/K o uint16 centi/deci-Kelvin) a uint16 centi-Kelvin >= 23315."""
    ds = gdal.Open(src)
    if ds is None:
        raise RuntimeError(f"No se pudo abrir TIFF térmico: {src}")
    band = ds.GetRasterBand(1)
    nodata_val = band.GetNoDataValue()
    a = band.ReadAsArray()
    ds = None

    bname = os.path.basename(src)
    if np.issubdtype(a.dtype, np.floating):
        af = a.astype(np.float64, copy=False)
        base_bad = ~np.isfinite(af)
        if nodata_val is not None and math.isfinite(nodata_val):
            base_bad |= af == float(nodata_val)
        pre_valid = af[~(base_bad | (af < -40.0))]
        if pre_valid.size > 0:
            med_val = float(np.median(pre_valid))
            p5_val = float(np.percentile(pre_valid, 5))
            if 220.0 <= med_val <= 400.0 and p5_val >= 200.0:
                print(
                    f"  ⚠ {bname}: valores Float en Kelvin detectados "
                    f"(mediana={med_val:.2f} K, p5={p5_val:.2f} K) — convirtiendo automáticamente a °C (-273.15)"
                )
                af = af - 273.15
        nodata_mask = base_bad | (af < -40.0)
        valid_vals = af[~nodata_mask]
        valid_frac = (valid_vals.size / af.size) if af.size > 0 else 0.0
        if valid_frac < 0.01:
            raise ValueError(
                f"TIFF sin temperaturas radiométricas válidas en {bname}: "
                f"solo {valid_frac * 100.0:.2f}% de píxeles válidos (< 1%)."
            )
        med_c = float(np.median(valid_vals))
        filled = np.where(nodata_mask, med_c, af)
        k100 = np.round(np.clip((filled + 273.15) * 100.0, THERMAL_K100_MIN, THERMAL_K100_MAX)).astype(np.uint16)
        return k100, nodata_mask

    # Enteros (uint16 centi-Kelvin o deci-Kelvin)
    ai = a.astype(np.int64, copy=False)
    raw_bad = ai <= 0
    if nodata_val is not None and math.isfinite(nodata_val):
        raw_bad |= ai == int(round(nodata_val))
    raw_valid = ai[~raw_bad]
    raw_med = float(np.median(raw_valid)) if raw_valid.size > 0 else 0.0

    if 2331.0 <= raw_med <= 4500.0:
        scaled = ai * 10
    else:
        scaled = ai

    nodata_mask = raw_bad | (scaled < THERMAL_K100_MIN) | (scaled > THERMAL_K100_MAX)
    valid_k100 = scaled[~nodata_mask]
    valid_frac = (valid_k100.size / ai.size) if ai.size > 0 else 0.0
    if valid_frac < 0.01:
        raise ValueError(
            f"TIFF sin temperaturas radiométricas válidas en {bname}: "
            f"solo {valid_frac * 100.0:.2f}% de píxeles válidos (< 1%; mediana cruda={raw_med:.1f})."
        )
    med_k100 = int(round(float(np.median(valid_k100))))
    med_k100 = max(THERMAL_K100_MIN, min(THERMAL_K100_MAX, med_k100))
    filled_k100 = np.where(nodata_mask, med_k100, scaled)
    k100 = np.clip(filled_k100, THERMAL_K100_MIN, THERMAL_K100_MAX).astype(np.uint16)
    return k100, nodata_mask


def _sanitize_staged_name(bname: str, used: set[str]) -> str:
    stem, ext = os.path.splitext(bname)
    has_ws = any(ch.isspace() for ch in stem)
    clean_stem = "_".join(stem.split()) if has_ws else stem
    cand = f"{clean_stem}{ext}"
    idx = 2
    while cand in used:
        cand = f"{clean_stem}__{idx}{ext}"
        idx += 1
    if cand != bname:
        print(f"  ⚠ Nombre normalizado/desambiguado para compatibilidad con máscaras ODM: {bname!r} → {cand!r}")
    used.add(cand)
    return cand


def _prepare_radiometric_tiff(
    src_dir: str,
    src_files: list[str],
    prev_meta: dict,
    output_dir: str,
    images_dir: str,
    geo_txt: str,
    seed_path: str,
    meta_path: str,
) -> None:
    os.makedirs(images_dir, exist_ok=True)
    src_cache = os.path.join(output_dir, ".raptor_src_exif")
    registros_src, _ = recolectar_exif(src_files, src_cache, NPROCS, etiqueta="TIFF térmicos fuente")
    exif_by_src_name = {nombre: exif for nombre, exif in registros_src}

    prev_sigs = prev_meta.get("source_signatures") if prev_meta.get("backend") == BACKEND_RADIOMETRIC_TIFF else None
    if not isinstance(prev_sigs, dict):
        prev_sigs = {}
    curr_sigs: dict[str, Optional[list]] = {}

    drv = gdal.GetDriverByName("GTiff")
    used_names: set[str] = set()
    active_files: set[str] = set()
    dst_files: list[str] = []
    registros_src_mapped: list[tuple[str, dict]] = []
    # Agrupación para etiquetado exiftool: (same_basename_as_src, f35_int) -> [(src, dst), ...]
    batch_groups: dict[Optional[int], list[str]] = {}
    renamed_items: list[tuple[str, str, Optional[int]]] = []

    nuevas = 0
    mascaras = 0
    w_img = 0
    h_img = 0
    resolved_ratios: list[float] = []
    resolved_sources: list[str] = []
    matched_profile = None

    ordered_src_files = sorted(
        src_files,
        key=lambda p: (any(ch.isspace() for ch in os.path.basename(p)), os.path.basename(p)),
    )
    for src in ordered_src_files:
        orig_bname = os.path.basename(src)
        staged_bname = _sanitize_staged_name(orig_bname, used_names)
        active_files.add(staged_bname)
        dst = os.path.join(images_dir, staged_bname)
        stem = os.path.splitext(staged_bname)[0]
        mask_name = f"{stem}_mask.png"
        mask_path = os.path.join(images_dir, mask_name)

        raw_sig = _file_sig(src)
        sig = [orig_bname, *raw_sig] if raw_sig is not None else None
        curr_sigs[staged_bname] = sig

        need_encode = True
        if os.path.exists(dst) and prev_sigs and prev_sigs.get(staged_bname) == sig:
            try:
                ds_chk = gdal.Open(dst)
            except RuntimeError:
                ds_chk = None
            if ds_chk is not None:
                w_img = ds_chk.RasterXSize
                h_img = ds_chk.RasterYSize
                ds_chk = None
                need_encode = False
                if os.path.isfile(mask_path):
                    active_files.add(mask_name)
                    mascaras += 1

        if need_encode:
            k100, nodata_mask = _encode_radiometric_tiff_to_k100(src)
            h_img, w_img = k100.shape[:2]
            out = drv.Create(dst, w_img, h_img, 1, gdal.GDT_UInt16)
            out.GetRasterBand(1).WriteArray(k100)
            out = None
            nuevas += 1

            if bool(nodata_mask.any()):
                mask_u8 = np.where(nodata_mask, 0, 255).astype(np.uint8)
                _write_mask_png(mask_path, mask_u8)
                active_files.add(mask_name)
                mascaras += 1
            elif os.path.exists(mask_path):
                os.remove(mask_path)

        src_exif = exif_by_src_name.get(orig_bname, {})
        registros_src_mapped.append((staged_bname, src_exif))

        w_curr = int(src_exif.get("ImageWidth") or src_exif.get("ExifImageWidth") or w_img or 0)
        h_curr = int(src_exif.get("ImageHeight") or src_exif.get("ExifImageHeight") or h_img or 0)
        fr, fsrc, prof = compute_thermal_focal_ratio(src_exif, w_curr, h_curr)
        if prof is not None and matched_profile is None:
            matched_profile = prof
        elif matched_profile is None:
            matched_profile = lookup_thermal_sensor_profile(src_exif.get("Make"), src_exif.get("Model"), w_curr, h_curr)
        f35_int: Optional[int] = None
        if fr is not None and fr > 0:
            resolved_ratios.append(fr)
            resolved_sources.append(fsrc)
            f35_int = int(round(fr * 36.0))

        if staged_bname == orig_bname:
            batch_groups.setdefault(f35_int, []).append(dst)
        else:
            renamed_items.append((src, dst, f35_int))

        dst_files.append(dst)

    dst_files.sort(key=os.path.basename)
    registros_src_mapped.sort(key=lambda item: item[0])
    eliminadas = _limpiar_obsoletos_images(images_dir, active_files)

    print(
        f"  ✅ {nuevas} TIFF radiométricos normalizados nuevos, {len(dst_files) - nuevas} reutilizados "
        f"(máscaras nodata: {mascaras})"
    )
    _marcar_reconstruccion_odm_invalida(output_dir, nuevas, eliminadas=eliminadas)

    # Etiquetar EXIF/XMP NUNCA copiando FocalLength crudo (Must fix #3)
    print("  Etiquetando EXIF/XMP (Make=DJI/Model=ZH20T + BandName=LWIR, sin FocalLength crudo) …")
    src_pattern = os.path.join(src_dir.replace("%", "%%"), "%f.%e")
    for f35_int, group_dsts in batch_groups.items():
        focal_args = ["-FocalLength="]
        if f35_int is not None:
            focal_args.append(f"-FocalLengthIn35mmFormat={f35_int}")
        else:
            focal_args.append("-FocalLengthIn35mmFormat=")
        try:
            run_exiftool_batch(
                [
                    "exiftool",
                    "-config",
                    EXIFTOOL_CONFIG,
                    "-api",
                    "Compact=Shorthand",
                    "-overwrite_original",
                    "-tagsfromfile",
                    src_pattern,
                    *_THERMAL_ODM_EXIF_TAGS,
                    *focal_args,
                ],
                group_dsts,
                label="etiquetado EXIF/XMP (TIFF radiométrico)",
                run_fn=subprocess.run,
            )
        except RuntimeError as exc:
            print(f"❌ ERROR etiquetando EXIF/XMP en TIFF radiométrico: {exc}")
            sys.exit(1)

    for src_one, dst_one, f35_int in renamed_items:
        focal_args = ["-FocalLength="]
        if f35_int is not None:
            focal_args.append(f"-FocalLengthIn35mmFormat={f35_int}")
        else:
            focal_args.append("-FocalLengthIn35mmFormat=")
        try:
            run_exiftool_batch(
                [
                    "exiftool",
                    "-config",
                    EXIFTOOL_CONFIG,
                    "-api",
                    "Compact=Shorthand",
                    "-overwrite_original",
                    "-tagsfromfile",
                    src_one.replace("%", "%%"),
                    *_THERMAL_ODM_EXIF_TAGS,
                    *focal_args,
                ],
                [dst_one],
                label=f"etiquetado EXIF/XMP ({os.path.basename(dst_one)})",
                run_fn=subprocess.run,
            )
        except RuntimeError as exc:
            print(f"❌ ERROR etiquetando EXIF/XMP en {dst_one}: {exc}")
            sys.exit(1)

    print("  Generando geo.txt …")
    src_with_gps = sum(1 for _, ex in registros_src_mapped if has_gps_coords(ex))
    con_gps, _missing = escribir_geo_txt(dst_files, geo_txt, NPROCS, etiqueta="TIFF térmicos")
    if con_gps < src_with_gps:
        print(
            f"❌ ERROR: pérdida inesperada de GPS en staging térmico "
            f"({con_gps}/{src_with_gps} imágenes con GPS preservadas)"
        )
        sys.exit(1)
    if con_gps == 0:
        print("  ⚠ Ningún TIFF térmico trae coordenadas GPS válidas (geo.txt sin posiciones).")

    registros_staged, _ = recolectar_exif(dst_files, geo_txt, NPROCS, etiqueta="TIFF térmicos")
    if resolved_ratios:
        seed_written = escribir_thermal_camera_seed(
            registros_src_mapped,
            registros_staged,
            seed_path,
            etiqueta="TIFF térmicos",
        )
    else:
        if os.path.isfile(seed_path):
            os.unlink(seed_path)
        seed_written = False

    med_focal = float(median(resolved_ratios)) if resolved_ratios else None
    focal_src_label = resolved_sources[0] if resolved_sources else "unresolved"
    med_rel_alt = _median_relative_alt(registros_src)
    nat_gsd = compute_natural_gsd_cm(w_img, h_img, med_focal, med_rel_alt)
    low_res = is_low_res_thermal_sensor(w_img, h_img)
    overrides = estimate_thermal_odm_overrides(
        w_img,
        h_img,
        med_focal,
        med_rel_alt,
        backend=BACKEND_RADIOMETRIC_TIFF,
    )

    src_make, src_model = _extract_source_make_model(registros_src, ordered_src_files)

    _write_json_atomic(
        meta_path,
        {
            "schema": 1,
            "backend": BACKEND_RADIOMETRIC_TIFF,
            "image_count": len(dst_files),
            "mask_count": mascaras,
            "gps_count": con_gps,
            "width": w_img,
            "height": h_img,
            "sensor_profile": _build_sensor_profile_meta(
                matched_profile.name if matched_profile is not None else None,
                src_make,
                src_model,
            ),
            "low_res_sensor": low_res,
            "focal_ratio": round(med_focal, 6) if med_focal is not None else None,
            "focal_source": focal_src_label,
            "camera_seed_written": seed_written,
            "median_relative_altitude_m": med_rel_alt,
            "natural_gsd_cm": nat_gsd,
            "recommended_odm_overrides": overrides,
            "source_signatures": curr_sigs,
        },
    )

    print(f"\n✅ {con_gps}/{len(dst_files)} imágenes con GPS (backend={BACKEND_RADIOMETRIC_TIFF})")
    print(f"   Directorio ODM: {output_dir}/")
    print(f"   geo.txt: {geo_txt}")


def main() -> None:
    output_dir = OUTPUT_DIR
    images_dir = IMAGES_DIR
    geo_txt = GEO_TXT
    seed_path = os.path.join(output_dir, ".raptor_camera_seed.json")
    meta_path = os.path.join(output_dir, ".raptor_thermal_meta.json")

    backend, src_dir, src_files = _discover_backend_and_sources()

    print("=" * 60)
    print(f"  Preparación térmica NATIVA (ODM malla 3D · {backend})")
    print("=" * 60)
    print(f"  Fuente: {src_dir} ({len(src_files)} imágenes)")

    prev_meta = _read_prev_meta(meta_path)
    purged = _verificar_y_purgar_cambio_backend(backend, prev_meta, output_dir, images_dir, geo_txt)
    if purged:
        prev_meta = {}

    if backend == BACKEND_DJI_DIRP:
        _prepare_dji_dirp(src_dir, src_files, prev_meta, output_dir, images_dir, geo_txt, seed_path, meta_path)
    elif backend == BACKEND_FLIR_RJPEG:
        _prepare_flir_rjpeg(src_files, prev_meta, output_dir, images_dir, geo_txt, seed_path, meta_path)
    elif backend == BACKEND_RADIOMETRIC_TIFF:
        _prepare_radiometric_tiff(src_dir, src_files, prev_meta, output_dir, images_dir, geo_txt, seed_path, meta_path)
    else:
        print(f"❌ ERROR: backend no soportado: {backend}")
        sys.exit(1)

    print("\nSiguiente paso: ODM térmico nativo (invocado por docker/entrypoint.sh)")


if __name__ == "__main__":
    main()
