#!/usr/bin/env python3
"""
Convierte imágenes térmicas (DJI DIRP, FLIR R-JPEG APP1 o TIFF radiométrico)
→ GeoTIFF Float32 con valores de temperatura (°C).

- ``dji_dirp``: usa el binario ``dji_irp`` del DJI Thermal SDK v1.8.
- ``flir_rjpeg_native``: decodifica ``RawThermalImage`` + constantes Planck vía ``exiftool``.
- ``radiometric_tiff``: normaliza TIFF ``uint16`` (centi-Kelvin / deci-Kelvin) o
  ``Float32``/``Float64`` a GeoTIFF ``Float32 °C`` preservando EXIF/XMP.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Optional

import numpy as np
from osgeo import gdal

gdal.UseExceptions()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hardware import safe_concurrency  # noqa: E402
from odm_staging import has_gps_coords, read_exif_tags_batch, run_exiftool_batch  # noqa: E402

_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)
from core.platform_utils import is_windows, resolve_dji_irp, resolve_exiftool_bin  # noqa: E402
from core.thermal_params import (  # noqa: E402
    SIATA_DISTANCE,
    SIATA_EMISSIVITY,
    SIATA_HUMIDITY,
    SIATA_REFLECTION,
    build_dji_irp_cmd,
    resolve_thermal_params,
    run_dji_irp_extract,
)
from core.thermal_sensors import (  # noqa: E402
    BACKEND_DJI_DIRP,
    BACKEND_FLIR_RJPEG,
    BACKEND_RADIOMETRIC_TIFF,
    VALID_BACKENDS,
    detect_thermal_backend,
    extract_flir_temperature_c,
    is_thermal_image,
)

_override = os.environ.get("MAX_CONCURRENCY")
NPROCS = safe_concurrency(0.33, override=int(_override) if _override else None)

# ── Configuración ──────────────────────────────────────────────────
_BASE = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_SDK_LIB_DIR = os.path.join(_BASE, "..", "dji_thermal_sdk/tsdk-core/lib/linux/release_x64")
_RESOLVED_DJI_IRP, _ = resolve_dji_irp(_REPO_DIR)
_DEFAULT_DJI_IRP = (
    str(_RESOLVED_DJI_IRP)
    if _RESOLVED_DJI_IRP is not None
    else os.path.join(_BASE, "..", "dji_thermal_sdk/utility/bin/linux/release_x64/dji_irp")
)
SDK_LIB_DIR = _DEFAULT_SDK_LIB_DIR
DJI_IRP = _DEFAULT_DJI_IRP


def _effective_dji_irp():
    """Resuelve `(dji_irp_bin, env)` respetando overrides/monkeypatches de `DJI_IRP`/`SDK_LIB_DIR`."""
    resolved_bin, resolved_env = resolve_dji_irp(_REPO_DIR)
    if DJI_IRP != _DEFAULT_DJI_IRP:
        bin_path = DJI_IRP
    elif resolved_bin is not None:
        bin_path = str(resolved_bin)
    else:
        bin_path = DJI_IRP

    env = dict(resolved_env) if resolved_env else os.environ.copy()
    if not is_windows():
        lib_dir = SDK_LIB_DIR
        existing_ld = env.get("LD_LIBRARY_PATH", "")
        if lib_dir and lib_dir not in existing_ld.split(":"):
            env["LD_LIBRARY_PATH"] = f"{lib_dir}:{existing_ld}" if existing_ld else lib_dir
    return bin_path, env


# Parámetros ambientales (estándar operativo SIATA para calibración con dji_irp).
EMISSIVITY = SIATA_EMISSIVITY
HUMIDITY = SIATA_HUMIDITY
DISTANCE = SIATA_DISTANCE
REFLECTION = SIATA_REFLECTION

# Dimensiones nominales de imagen (512x640 estándar; 1024x1280 si se usa super-resolución)
IMAGE_HEIGHT = 512
IMAGE_WIDTH = 640

_build_dji_irp_cmd = build_dji_irp_cmd


def _jpeg_size(path):
    """(ancho, alto) de la imagen leyendo solo la cabecera."""
    ds = gdal.Open(path)
    try:
        return ds.RasterXSize, ds.RasterYSize
    finally:
        ds = None


def thermal_size(src_jpg, n_floats):
    """Resolución del arreglo radiométrico de un R-JPEG DJI.

    Devuelve (w, h) o None si no se puede determinar con certeza.
    """
    try:
        w, h = _jpeg_size(src_jpg)
    except Exception:
        w, h = None, None

    if w is not None and h is not None:
        if w * h == n_floats:
            return w, h
        return None

    if n_floats == IMAGE_WIDTH * IMAGE_HEIGHT:
        return IMAGE_WIDTH, IMAGE_HEIGHT
    if n_floats == 1280 * 1024:
        return 1280, 1024
    return None


def _write_float32_gtiff(
    dst_tif: str,
    arr: np.ndarray,
    *,
    projection: str = "",
    geotransform: Optional[tuple] = None,
) -> None:
    arr32 = np.asarray(arr, dtype=np.float32)
    h, w = arr32.shape[:2]
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(dst_tif, w, h, 1, gdal.GDT_Float32, ["COMPRESS=LZW", "TILED=YES"])
    if projection:
        ds.SetProjection(projection)
    if geotransform and geotransform != (0.0, 1.0, 0.0, 0.0, 0.0, 1.0):
        ds.SetGeoTransform(geotransform)
    ds.GetRasterBand(1).WriteArray(arr32)
    ds.GetRasterBand(1).SetNoDataValue(np.nan)
    ds.FlushCache()
    ds = None


def convert_one(
    src_jpg: str,
    dst_tif: str,
    emissivity: Optional[float] = None,
    humidity: Optional[float] = None,
    distance: Optional[float] = None,
    reflection: Optional[float] = None,
) -> bool:
    """Convierte un R-JPEG DJI DIRP a GeoTIFF Float32 usando dji_irp.

    Nota: EXIF/GPS/XMP se copian en lotes verificados al cierre en ``main()``.
    """
    cfg = resolve_thermal_params(emissivity, humidity, distance, reflection)
    emissivity = cfg["emissivity"]
    humidity = cfg["humidity"]
    distance = cfg["distance"]
    reflection = cfg["reflection"]

    dji_irp_bin, env = _effective_dji_irp()

    with tempfile.NamedTemporaryFile(suffix=".raw", delete=False) as tmp:
        raw_path = tmp.name

    try:
        ok, _eff_h = run_dji_irp_extract(
            src_jpg,
            raw_path,
            emissivity=emissivity,
            humidity=humidity,
            distance=distance,
            reflection=reflection,
            env=env,
            dji_irp_bin=dji_irp_bin,
            run_fn=subprocess.run,
        )
        if not ok:
            return False

        raw = np.fromfile(raw_path, dtype=np.float32)
        size = thermal_size(src_jpg, len(raw))
        if size is None:
            jw, jh = _jpeg_size(src_jpg)
            print(
                f"  ❌ {os.path.basename(src_jpg)}: dji_irp devolvió {len(raw):,} "
                f"valores pero la imagen es {jw}x{jh} ({jw * jh:,} px) — no coinciden, "
                f"no se puede saber cómo ordenar el arreglo"
            )
            return False
        w, h = size
        arr = raw.reshape(h, w)
        _write_float32_gtiff(dst_tif, arr)
        return True

    finally:
        if os.path.exists(raw_path):
            os.unlink(raw_path)


def convert_one_flir(src_jpg: str, dst_tif: str) -> bool:
    """Convierte un R-JPEG FLIR APP1 a GeoTIFF Float32 °C vía Planck + exiftool.

    Nota: EXIF/GPS/XMP se copian en lotes verificados al cierre en ``main()``.
    """
    try:
        arr = extract_flir_temperature_c(src_jpg)
        _write_float32_gtiff(dst_tif, arr)
        return True
    except Exception as exc:
        if os.path.exists(dst_tif):
            try:
                os.remove(dst_tif)
            except OSError:
                pass
        print(f"  ❌ {os.path.basename(src_jpg)}: fallo extrayendo temperatura FLIR ({exc})")
        return False


def _read_radiometric_tiff_celsius(src_tif: str) -> tuple[np.ndarray, str, Optional[tuple]]:
    """Lee y valida un TIFF radiométrico (uint16 centi/deci-Kelvin o Float32/64 °C/K) → Float32 °C."""
    ds = gdal.Open(src_tif)
    if ds is None:
        raise RuntimeError(f"GDAL no pudo abrir el TIFF: {src_tif}")
    proj = ds.GetProjection() or ""
    gt = ds.GetGeoTransform()
    band = ds.GetRasterBand(1)
    nodata_val = band.GetNoDataValue()
    a = band.ReadAsArray()
    ds = None

    bname = os.path.basename(src_tif)
    if np.issubdtype(a.dtype, np.floating):
        af = a.astype(np.float64, copy=False)
        base_bad = ~np.isfinite(af)
        if nodata_val is not None and math.isfinite(nodata_val):
            base_bad |= af == float(nodata_val)
        pre_valid = af[~(base_bad | (af < -100.0))]
        if pre_valid.size > 0:
            med_val = float(np.median(pre_valid))
            p5_val = float(np.percentile(pre_valid, 5))
            if 220.0 <= med_val <= 400.0 and p5_val >= 200.0:
                print(
                    f"  ⚠ {bname}: valores Float en Kelvin detectados "
                    f"(mediana={med_val:.2f} K, p5={p5_val:.2f} K) — convirtiendo automáticamente a °C (-273.15)"
                )
                af = af - 273.15
        bad = base_bad | (af < -100.0)
        temp_c = af.astype(np.float32)
        temp_c[bad] = np.nan
    else:
        ai = a.astype(np.int64, copy=False)
        raw_bad = ai <= 0
        if nodata_val is not None and math.isfinite(nodata_val):
            raw_bad |= ai == int(round(nodata_val))
        valid_raw = ai[~raw_bad]
        raw_med = float(np.median(valid_raw)) if valid_raw.size > 0 else 0.0
        if 2331.0 <= raw_med <= 4500.0:
            bad = raw_bad | (ai < 2331) | (ai > 6553)
            temp_c = (a.astype(np.float32) * 0.1) - np.float32(273.15)
        else:
            bad = raw_bad | (ai < 23315) | (ai > 65535)
            temp_c = (a.astype(np.float32) - np.float32(27315.0)) * np.float32(0.01)
        temp_c[bad] = np.nan

    valid_count = int(np.count_nonzero(np.isfinite(temp_c)))
    valid_frac = (valid_count / temp_c.size) if temp_c.size > 0 else 0.0
    if valid_frac < 0.01:
        raise ValueError(
            f"TIFF sin temperaturas radiométricas válidas en {bname}: "
            f"solo {valid_frac * 100.0:.2f}% de píxeles válidos (< 1%)."
        )
    return temp_c, proj, gt


def convert_one_radiometric_tiff(src_tif: str, dst_tif: str) -> bool:
    """Normaliza un TIFF radiométrico (uint16 centi/deci-Kelvin o Float32/64 °C/K) a GeoTIFF Float32 °C.

    Nota: EXIF/GPS/XMP se copian en lotes verificados al cierre en ``main()``.
    """
    try:
        temp_c, proj, gt = _read_radiometric_tiff_celsius(src_tif)
        _write_float32_gtiff(dst_tif, temp_c, projection=proj, geotransform=gt)
        return True
    except Exception as exc:
        if os.path.exists(dst_tif):
            try:
                os.remove(dst_tif)
            except OSError:
                pass
        print(f"  ❌ {os.path.basename(src_tif)}: fallo normalizando TIFF radiométrico ({exc})")
        return False


_EXIF_COPY_TAGS = [
    "-gps:all",
    "-xmp-drone-dji:all",
    "-GimbalYawDegree",
    "-GimbalPitchDegree",
    "-GimbalRollDegree",
    "-FlightYawDegree",
    "-FlightPitchDegree",
    "-FlightRollDegree",
    "-RelativeAltitude",
    "-Make",
    "-Model",
    "-FocalLength",
    "-FocalLengthIn35mmFormat",
    "-FocalPlaneXResolution",
    "-FocalPlaneResolutionUnit",
    "-ExifImageWidth",
    "-ExifImageHeight",
    "-DateTimeOriginal",
    "-SubSecTimeOriginal",
]


STAMP_VERIFIED_TOKEN = "v2-verified"
_CORE_EXIF_TAGS = ["GPSLatitude", "GPSLongitude", "Make", "Model", "DateTimeOriginal"]


def _has_core_exif(exif: Optional[dict]) -> bool:
    if not isinstance(exif, dict):
        return False
    if has_gps_coords(exif):
        return True
    for key in ("Make", "Model", "DateTimeOriginal"):
        val = exif.get(key)
        if isinstance(val, str):
            if val.strip():
                return True
        elif val:
            return True
    return False


def _build_exiftool_cmd(src_spec, dst_tif=None):
    """Construye comando exiftool conservando `@drone-dji:*` como atributos."""
    exiftool_bin = resolve_exiftool_bin() or "exiftool"
    cmd = [
        exiftool_bin,
        "-charset",
        "filename=UTF8",
        "-api",
        "Compact=Shorthand",
        "-overwrite_original",
        "-tagsfromfile",
        src_spec,
    ] + _EXIF_COPY_TAGS
    if dst_tif is not None:
        cmd.append(dst_tif)
    else:
        cmd.extend(["-@", "-"])
    return cmd


def stamp_is_verified(stamp_path: str) -> bool:
    if not os.path.isfile(stamp_path):
        return False
    try:
        with open(stamp_path, encoding="utf-8") as fh:
            return fh.read().strip() == STAMP_VERIFIED_TOKEN
    except OSError:
        return False


def remove_stamp(stamp_path: str) -> None:
    try:
        os.unlink(stamp_path)
    except FileNotFoundError:
        pass


_stamp_is_verified = stamp_is_verified
_remove_stamp = remove_stamp


def find_incomplete_exif_tiffs(
    pairs: list[tuple[str, str]],
    *,
    run_fn=None,
) -> list[tuple[str, str]]:
    """Devuelve `(src_path, dst_tif)` donde `dst_tif` carece de GPS o EXIF base que `src_path` sí posee."""
    if not pairs:
        return []

    dst_tifs = [dst for _, dst in pairs]
    dst_probed = read_exif_tags_batch(dst_tifs, _CORE_EXIF_TAGS, run_fn=run_fn)

    candidates: list[tuple[str, str, bool, bool]] = []
    for src_p, dst_p in pairs:
        dst_ex = dst_probed.get(os.path.normpath(dst_p), {})
        dst_has_gps = has_gps_coords(dst_ex)
        dst_has_core = _has_core_exif(dst_ex)
        if not dst_has_gps or not dst_has_core:
            candidates.append((src_p, dst_p, dst_has_gps, dst_has_core))

    if not candidates:
        return []

    cand_srcs = list(dict.fromkeys(src_p for src_p, _, _, _ in candidates))
    src_probed = read_exif_tags_batch(cand_srcs, _CORE_EXIF_TAGS, run_fn=run_fn)

    incomplete: list[tuple[str, str]] = []
    for src_p, dst_p, dst_has_gps, dst_has_core in candidates:
        src_ex = src_probed.get(os.path.normpath(src_p), {})
        src_has_gps = has_gps_coords(src_ex)
        src_has_core = _has_core_exif(src_ex)
        if (not dst_has_gps and src_has_gps) or (not dst_has_core and src_has_core):
            incomplete.append((src_p, dst_p))
    return incomplete


def _copy_exif_batch(src_dir: str, targets_by_ext: dict[str, list[str]]) -> None:
    src_dir_escaped = src_dir.replace("%", "%%")
    copied_pairs: list[tuple[str, str]] = []
    for src_ext, dst_paths in sorted(targets_by_ext.items()):
        if not dst_paths:
            continue
        cmd_prefix = _build_exiftool_cmd(os.path.join(src_dir_escaped, f"%f{src_ext}"))
        run_exiftool_batch(
            cmd_prefix,
            dst_paths,
            label=f"EXIF/GPS térmicos ({src_ext})",
            run_fn=subprocess.run,
        )
        for dst in dst_paths:
            copied_pairs.append((os.path.join(src_dir, f"{Path(dst).stem}{src_ext}"), dst))

    still_incomplete = find_incomplete_exif_tiffs(copied_pairs, run_fn=subprocess.run)
    if still_incomplete:
        sample = ", ".join(os.path.basename(d) for _, d in still_incomplete[:5])
        more = f" (+{len(still_incomplete) - 5} más)" if len(still_incomplete) > 5 else ""
        raise RuntimeError(
            f"verificación post-copia EXIF/GPS falló en {len(still_incomplete)} TIFF (ej.: {sample}{more})"
        )


def _discover_thermal_inputs(src_dir: str) -> list[str]:
    if not os.path.isdir(src_dir):
        return []
    env_override = os.environ.get("THERMAL_BACKEND", "").strip().lower()
    files: list[str] = []
    for fname in sorted(os.listdir(src_dir)):
        if fname.startswith("."):
            continue
        fpath = os.path.join(src_dir, fname)
        if not os.path.isfile(fpath):
            continue
        low = fname.lower()
        stem_l = os.path.splitext(low)[0]
        if stem_l.endswith("_mask"):
            continue
        if env_override == BACKEND_RADIOMETRIC_TIFF:
            if low.endswith((".tif", ".tiff")):
                files.append(fpath)
        elif env_override in (BACKEND_DJI_DIRP, BACKEND_FLIR_RJPEG):
            if low.endswith((".jpg", ".jpeg")):
                files.append(fpath)
        else:
            if is_thermal_image(fpath):
                files.append(fpath)
    return files


def main():
    src_dir = sys.argv[1] if len(sys.argv) > 1 else "data/termica_mosaico"
    dst_dir = sys.argv[2] if len(sys.argv) > 2 else "preprocessing/thermal_dji_sdk"

    os.makedirs(dst_dir, exist_ok=True)

    env_override = os.environ.get("THERMAL_BACKEND", "").strip().lower()
    if env_override and env_override != "auto" and env_override not in VALID_BACKENDS:
        print(f"❌ THERMAL_BACKEND inválido: {env_override!r} (válidos: {', '.join(VALID_BACKENDS)})")
        sys.exit(1)

    src_files = _discover_thermal_inputs(src_dir)
    if not src_files:
        print(f"❌ No se encontraron imágenes térmicas en {src_dir}")
        sys.exit(1)

    try:
        backend = detect_thermal_backend(src_files)
    except ValueError as exc:
        print(f"❌ Error detectando backend térmico: {exc}")
        sys.exit(1)

    eff_dji_irp, _ = _effective_dji_irp()
    if backend == BACKEND_DJI_DIRP and not os.path.isfile(eff_dji_irp):
        print(f"❌ dji_irp no encontrado en {eff_dji_irp}")
        print("   Extrae el SDK: unzip dji_thermal_sdk_v1.8_20250829.zip -d dji_thermal_sdk/")
        sys.exit(1)

    cfg = resolve_thermal_params()
    sdk_desc = {
        BACKEND_DJI_DIRP: "DJI Thermal SDK v1.8 dji_irp (DIRP API 0x13)",
        BACKEND_FLIR_RJPEG: "FLIR APP1 Planck (RawThermalImage + exiftool)",
        BACKEND_RADIOMETRIC_TIFF: "Radiometric TIFF normalization (Float32 °C)",
    }.get(backend, backend)
    sidecar = {
        "backend": backend,
        "sdk": sdk_desc,
        "format": "Float32 apparent temperature (°C)",
        "emissivity": cfg["emissivity"],
        "humidity_requested_pct": cfg["humidity"],
        "distance_m": cfg["distance"],
        "reflection_c": cfg["reflection"],
        "parameter_source": cfg["source"] if backend == BACKEND_DJI_DIRP else "embedded_metadata",
    }
    try:
        with open(os.path.join(dst_dir, "thermal_params.json"), "w", encoding="utf-8") as f:
            json.dump(sidecar, f, indent=2)
    except Exception as exc:
        print(f"  ⚠ Aviso al escribir thermal_params.json: {exc}")

    jw, jh = _jpeg_size(src_files[0])
    print(
        f"Convirtiendo {len(src_files)} imágenes ({backend}) → GeoTIFF Float32 "
        f"(sensor térmico {jw}x{jh}, inferido de las fotos) "
        f"con {NPROCS} en paralelo..."
    )
    t0 = time.time()
    ok = 0
    skip = 0
    fail = 0
    done = 0

    pendientes: list[tuple[str, str, str]] = []
    reused_pairs: list[tuple[str, str, str]] = []
    reused_by_ext: dict[str, list[str]] = {}
    for src in src_files:
        stem = Path(src).stem
        src_ext = Path(src).suffix
        dst = os.path.join(dst_dir, f"{stem}.tif")
        if os.path.exists(dst):
            try:
                ds = gdal.Open(dst)
            except RuntimeError:
                ds = None
            if ds is not None:
                skip += 1
                reused_pairs.append((src, src_ext, dst))
                reused_by_ext.setdefault(src_ext, []).append(dst)
                ds = None
                continue
            os.remove(dst)
        pendientes.append((src, src_ext, dst))

    stamp_path = os.path.join(dst_dir, ".rtk_xmp_v2")
    stamp_exists = os.path.isfile(stamp_path)
    stamp_verified = stamp_is_verified(stamp_path)
    reused_to_backfill_by_ext: dict[str, list[str]] = {}
    if reused_by_ext:
        if not stamp_exists:
            reused_to_backfill_by_ext = {ext: list(paths) for ext, paths in reused_by_ext.items()}
        else:
            try:
                incomplete_pairs = find_incomplete_exif_tiffs(
                    [(src, dst) for src, _ext, dst in reused_pairs],
                    run_fn=subprocess.run,
                )
            except RuntimeError as exc:
                print(f"❌ ERROR verificando EXIF/GPS en TIFF térmicos reutilizados: {exc}")
                remove_stamp(stamp_path)
                sys.exit(1)
            if incomplete_pairs:
                ext_by_dst = {dst: ext for _src, ext, dst in reused_pairs}
                for _src, dst in incomplete_pairs:
                    reused_to_backfill_by_ext.setdefault(ext_by_dst[dst], []).append(dst)

    if pendientes or reused_to_backfill_by_ext:
        remove_stamp(stamp_path)
        stamp_verified = False

    converted_by_ext: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=NPROCS) as pool:
        futuros = {}
        for src, src_ext, dst in pendientes:
            if backend == BACKEND_DJI_DIRP:
                fut = pool.submit(
                    convert_one,
                    src,
                    dst,
                    cfg["emissivity"],
                    cfg["humidity"],
                    cfg["distance"],
                    cfg["reflection"],
                )
            elif backend == BACKEND_FLIR_RJPEG:
                fut = pool.submit(convert_one_flir, src, dst)
            else:
                fut = pool.submit(convert_one_radiometric_tiff, src, dst)
            futuros[fut] = (src, src_ext, dst)

        for fut in as_completed(futuros):
            done += 1
            _src, src_ext, dst = futuros[fut]
            if fut.result():
                ok += 1
                converted_by_ext.setdefault(src_ext, []).append(dst)
            else:
                fail += 1
            if done % 100 == 0:
                elapsed = time.time() - t0
                print(f"  {done}/{len(pendientes)} ({ok} ok, {fail} fail) — {elapsed:.0f}s")

    elapsed = time.time() - t0
    print(f"\n✅ {ok} convertidos, {skip} existentes, {fail} fallidos")
    print(f"   Tiempo: {elapsed:.0f}s ({elapsed / 60:.1f} min)")
    print(f"   Directorio: {os.path.abspath(dst_dir)}/")

    if fail > 0:
        remove_stamp(stamp_path)
        sys.exit(1)

    to_copy_by_ext: dict[str, list[str]] = {}
    for ext in sorted(set(converted_by_ext) | set(reused_to_backfill_by_ext)):
        merged = sorted(set(converted_by_ext.get(ext, ())) | set(reused_to_backfill_by_ext.get(ext, ())))
        if merged:
            to_copy_by_ext[ext] = merged

    if to_copy_by_ext:
        total_to_copy = sum(len(v) for v in to_copy_by_ext.values())
        print(f"🏷️  Copiando EXIF/GPS/XMP en lote a {total_to_copy} TIFF térmicos …")
        try:
            _copy_exif_batch(src_dir, to_copy_by_ext)
        except Exception as exc:
            print(f"❌ ERROR copiando EXIF/GPS/XMP: {exc}")
            remove_stamp(stamp_path)
            sys.exit(1)

    if (ok > 0 or skip > 0) and not stamp_verified:
        with open(stamp_path, "w", encoding="utf-8") as fh:
            fh.write(f"{STAMP_VERIFIED_TOKEN}\n")


if __name__ == "__main__":
    main()
