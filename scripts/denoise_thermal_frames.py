#!/usr/bin/env python3
"""Reduce el ruido del sensor amplificado por la corrección de distancia.

distance=25 (vs el default=5 mal calibrado) recupera contraste real, pero
amplifica proporcionalmente el ruido de fondo del sensor (~1.39x medido
empíricamente en zona uniforme). Un filtro de mediana lo reduciría pero
también recorta picos reales (probado: -17.5°C en el píxel más caliente
del incendio). Se usa un filtro BILATERAL simple (3x3, ponderado por
similitud de intensidad) que sí preserva extremos reales:
  - en zonas planas (ruido) los vecinos son similares → promedia → reduce ruido.
  - en un pico real aislado (ej. incendio) los vecinos son muy distintos →
    peso≈0 → el valor casi no cambia (-0.1°C medido en el frame del incendio
    vs -17.5°C de la mediana).
"""

import glob
import os
import subprocess
import sys
import time

import numpy as np
from osgeo import gdal

gdal.UseExceptions()

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from convert_thermal_tiff import (  # noqa: E402
    STAMP_VERIFIED_TOKEN,
    _EXIF_COPY_TAGS,
    find_incomplete_exif_tiffs,
    remove_stamp,
    stamp_is_verified,
)
from odm_staging import run_exiftool_batch  # noqa: E402

THERMAL_DIR = "preprocessing/thermal_dji_sdk"
THERMAL_DENOISE_DIR = "preprocessing/thermal_dji_sdk_denoised"
SIGMA_R = 1.5  # °C, ancho de la ventana de similitud de intensidad


def bilateral_3x3(img: np.ndarray, sigma_r: float = SIGMA_R) -> np.ndarray:
    H, W = img.shape
    pad = np.pad(img, 1, mode="edge")
    acc = img.copy()
    wacc = np.ones_like(img)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            nb = pad[1 + dy : 1 + dy + H, 1 + dx : 1 + dx + W]
            diff = nb - img
            w = np.exp(-(diff * diff) / (2 * sigma_r * sigma_r))
            acc += nb * w
            wacc += w
    return acc / wacc


def main():
    os.makedirs(THERMAL_DENOISE_DIR, exist_ok=True)
    all_files = sorted(glob.glob(f"{THERMAL_DIR}/*.tif"))

    # Salteo de ya procesados: un retry sobre una misión ya denoised no debería
    # volver a correr el filtro bilateral (pixel a pixel, Python puro) sobre
    # cientos/miles de frames que ya están listos. Se valida con gdal.Open
    # (no solo os.path.exists) para no confiar en un archivo truncado por una
    # corrida cortada a mitad de escritura.
    files = []
    existing_files = []
    ya = 0
    for f in all_files:
        out_f = os.path.join(THERMAL_DENOISE_DIR, os.path.basename(f))
        if os.path.exists(out_f):
            try:
                ds = gdal.Open(out_f)
            except RuntimeError:
                ds = None
            if ds is not None:
                ds = None
                ya += 1
                existing_files.append(out_f)
                continue
            os.remove(out_f)  # corrupto: se regenera
        files.append(f)

    stamp_path = os.path.join(THERMAL_DENOISE_DIR, ".rtk_xmp_v2")
    stamp_exists = os.path.isfile(stamp_path)
    stamp_verified = stamp_is_verified(stamp_path)
    existing_to_backfill: list[str] = []
    if existing_files:
        if not stamp_exists:
            existing_to_backfill = list(existing_files)
        else:
            existing_pairs = [(os.path.join(THERMAL_DIR, os.path.basename(p)), p) for p in existing_files]
            try:
                incomplete_pairs = find_incomplete_exif_tiffs(existing_pairs, run_fn=subprocess.run)
            except RuntimeError as exc:
                print(f"❌ ERROR verificando EXIF/GPS en frames denoised reutilizados: {exc}")
                remove_stamp(stamp_path)
                sys.exit(1)
            existing_to_backfill = [dst for _src, dst in incomplete_pairs]

    if files or existing_to_backfill:
        remove_stamp(stamp_path)
        stamp_verified = False

    print(
        f"Denoising {len(files)} frames nuevos (bilateral 3x3, sigma_r={SIGMA_R})"
        + (f" — {ya} ya existentes, reutilizados" if ya else "")
        + "…"
    )
    t0 = time.time()
    out_files = []
    for i, f in enumerate(files):
        ds = gdal.Open(f, gdal.GA_ReadOnly)
        band = ds.GetRasterBand(1)
        gt = ds.GetGeoTransform()
        proj = ds.GetProjection()
        a = band.ReadAsArray().astype(np.float32)
        ds = None

        valid = np.isfinite(a)
        if not valid.all():
            a = np.where(valid, a, np.nanmedian(a[valid]) if valid.any() else 0.0)
        den = bilateral_3x3(a, SIGMA_R)

        # Escribir a directorio de salida
        out_f = os.path.join(THERMAL_DENOISE_DIR, os.path.basename(f))
        drv = gdal.GetDriverByName("GTiff")
        out_ds = drv.Create(out_f, den.shape[1], den.shape[0], 1, gdal.GDT_Float32, ["COMPRESS=LZW", "TILED=YES"])
        out_ds.SetGeoTransform(gt)
        out_ds.SetProjection(proj)
        out_band = out_ds.GetRasterBand(1)
        out_band.WriteArray(den.astype(np.float32))
        out_band.SetNoDataValue(np.nan)
        out_ds = None
        out_files.append(out_f)

        if (i + 1) % 200 == 0:
            print(f"  {i + 1}/{len(files)} ({time.time() - t0:.0f}s)")
    print(f"✅ {len(files)} frames procesados en {time.time() - t0:.0f}s")

    # GDAL no copia EXIF/GPS/XMP al crear el raster desde cero — se copia acá
    # desde la fuente (mismo patrón que convert_thermal_tiff.py), preservando
    # `-xmp-drone-dji:all` en formato atributo para conservar RtkFlag y RtkStd*.
    targets = sorted(set(out_files) | set(existing_to_backfill))
    if targets:
        src_pattern = os.path.join(THERMAL_DIR.replace("%", "%%"), "%f.tif")
        cmd_prefix = [
            "exiftool",
            "-api",
            "Compact=Shorthand",
            "-overwrite_original",
            "-tagsfromfile",
            src_pattern,
            *_EXIF_COPY_TAGS,
        ]
        try:
            run_exiftool_batch(
                cmd_prefix,
                targets,
                label="EXIF/GPS frames denoised",
                run_fn=subprocess.run,
            )
            copied_pairs = [(os.path.join(THERMAL_DIR, os.path.basename(p)), p) for p in targets]
            still_incomplete = find_incomplete_exif_tiffs(copied_pairs, run_fn=subprocess.run)
        except Exception as exc:
            print(f"❌ ERROR copiando EXIF/GPS/XMP a frames denoised: {exc}")
            remove_stamp(stamp_path)
            sys.exit(1)

        if still_incomplete:
            sample = ", ".join(os.path.basename(d) for _, d in still_incomplete[:5])
            more = f" (+{len(still_incomplete) - 5} más)" if len(still_incomplete) > 5 else ""
            print(
                f"❌ ERROR: verificación post-copia EXIF/GPS falló en {len(still_incomplete)} "
                f"frame(s) denoised (ej.: {sample}{more})"
            )
            remove_stamp(stamp_path)
            sys.exit(1)

    if all_files and not stamp_verified:
        with open(stamp_path, "w", encoding="utf-8") as fh:
            fh.write(f"{STAMP_VERIFIED_TOKEN}\n")


if __name__ == "__main__":
    main()
