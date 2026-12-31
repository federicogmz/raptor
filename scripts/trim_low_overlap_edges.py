#!/usr/bin/env python3
"""Recorta los mosaicos (RGB, térmico nativo, multiespectral) y el DSM al
área REALMENTE fotografiada por el vuelo: el casco convexo de las huellas en
el suelo de TODAS las fotos que entraron a la reconstrucción SfM — no la
línea de vuelo ni las posiciones de cámara solas (el casco de esos CENTROS
subestimaría el área real cubierta, que se extiende medio ancho de foto más
allá de cada centro), la huella COMPLETA de cada foto proyectada al suelo.

Reemplaza el recorte anterior (piso de solape de cámaras + recorte de
"confiabilidad" con opening/closing morfológico, ~500 líneas de heurísticas
calibradas). Ese enfoque exigía VARIAS fotos superpuestas cubriendo cada
celda (REL_MIN_OVERLAP_*) para conservarla — así que el borde de CADA pasada
del vuelo, donde una franja angosta solo tiene la cobertura de UNA foto (sin
solape con la pasada vecina, típico en los bordes del patrón de vuelo o en
vuelos con poco solape lateral), quedaba recortado aunque esa foto la haya
fotografiado de verdad. Reportado en vivo: el mosaico térmico se estaba
recortando mucho más de lo que la cobertura real del vuelo justificaba.

El casco convexo no exige solape entre fotos: alcanza con que UNA sola foto
haya cubierto el punto para que quede adentro. Sigue partiendo del alpha
real de ODM (qué triángulo de la malla 3D se renderizó) como base — el casco
solo agrega el límite de EXTENSIÓN real del vuelo, no reemplaza esa señal.

trim_rgb/trim_multispectral/trim_thermal_native/trim_dsm comparten el mismo
cálculo de casco (_footprint_hull_mask), apuntando cada uno a su propio
reconstruction.json — el principio (huella real de cámara) no depende del
sensor.
"""

import json
import os
from pathlib import Path
import sys
import numpy as np
from osgeo import gdal, ogr, osr
from scipy import ndimage
from scipy.spatial import ConvexHull

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_DIR = os.path.dirname(_SCRIPT_DIR)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

from core.platform_utils import safe_chmod  # noqa: E402
from gcp_utils import (  # noqa: E402
    SENSOR_PROJECT_DIR,
    project_vertical_provenance,
    read_product_vertical_provenance,
    vertical_sidecar_path,
)

gdal.UseExceptions()

RGB_PATH = os.environ.get("RGB_PATH", "outputs/rgb_orthomosaic.tif")
ODM_RGB_DIR = os.environ.get("ODM_RGB_DIR", "processing/rgb_odm")
RGB_ODM_SRC = os.path.join(ODM_RGB_DIR, "odm_orthophoto/odm_orthophoto.tif")  # alpha real de ODM
RGB_RECON = os.path.join(ODM_RGB_DIR, "opensfm/reconstruction.json")  # poses + intrínsecas
DSM_PATH = os.environ.get("DSM_PATH", "outputs/dsm.tif")
TH_PATH = "outputs/thermal_orthomosaic.tif"
ODM_MS_DIR = os.environ.get("ODM_MS_DIR", "processing/multispectral_odm")
MS_ODM_SRC = os.path.join(ODM_MS_DIR, "odm_orthophoto/odm_orthophoto.tif")
MS_RECON = os.path.join(ODM_MS_DIR, "opensfm/reconstruction.json")
MS_PATH = "outputs/multispectral_orthomosaic.tif"
ODM_THNAT_DIR = os.environ.get("ODM_THNAT_DIR", "processing/thermal_native_odm")
THNAT_ODM_SRC = os.path.join(ODM_THNAT_DIR, "odm_orthophoto/odm_orthophoto.tif")
THNAT_RECON = os.path.join(ODM_THNAT_DIR, "opensfm/reconstruction.json")
THNAT_DSM_PATH = os.path.join(ODM_THNAT_DIR, "odm_dem/dsm.tif")
THNAT_META_PATH = os.path.join(ODM_THNAT_DIR, ".raptor_thermal_meta.json")
_DEFAULT_THNAT_RECON = THNAT_RECON
_DEFAULT_THNAT_DSM_PATH = THNAT_DSM_PATH
_DEFAULT_THNAT_META_PATH = THNAT_META_PATH
# Solo RESPALDO, para el caso de un raster sin proyección legible: la CRS real
# se deriva del propio raster que se está recortando (ver _target_crs).
UTM_EPSG = 32618
STRIP_ROWS = int(os.environ.get("RAPTOR_STRIP_ROWS", 1024))

# Cascos convexos exportados como GeoJSON (ver _footprint_hull_mask), una
# capa más del geovisor (grupo "🛩️ Vuelo") — permite validar a simple vista
# si el recorte real coincide con el casco esperado, en vez de inferirlo de
# la forma del mosaico. DSM reusa el casco de RGB (mismo RGB_RECON, ver
# trim_dsm), así que no tiene un archivo propio.
HULL_RGB_PATH = "outputs/hull_rgb.geojson"
HULL_THERMAL_PATH = "outputs/hull_thermal.geojson"
HULL_MS_PATH = "outputs/hull_multispectral.geojson"


def _parse_float_env(var_name: str, default: float) -> float:
    raw = os.environ.get(var_name)
    if raw is not None and raw.strip() != "":
        try:
            val = float(raw)
            if np.isfinite(val):
                return val
        except ValueError:
            pass
        print(f"  ⚠ {var_name}={raw!r} inválido — usando {default!r}")
    return default


def _parse_thnat_temp_min(default=-20.0):
    return _parse_float_env("RAPTOR_THNAT_TEMP_MIN", default)


def _parse_thnat_temp_max(default=150.0):
    return _parse_float_env("RAPTOR_THNAT_TEMP_MAX", default)


def _parse_ms_reflectance_bounds(default_min: float = 0.0, default_max: float = 2.0) -> tuple[float, float]:
    fb_min, fb_max = (default_min, default_max) if (default_min >= 0.0 and default_min < default_max) else (0.0, 2.0)
    lo = _parse_float_env("RAPTOR_MS_REFLECTANCE_MIN", fb_min)
    hi = _parse_float_env("RAPTOR_MS_REFLECTANCE_MAX", fb_max)
    if lo >= 0.0 and lo < hi:
        return lo, hi
    print(
        f"  ⚠ Rango de reflectancia inválido RAPTOR_MS_REFLECTANCE_MIN={lo:g}, "
        f"RAPTOR_MS_REFLECTANCE_MAX={hi:g} (se exige 0 <= min < max) "
        f"— usando [{fb_min:g}, {fb_max:g}]"
    )
    return fb_min, fb_max


def _parse_thnat_max_trim_frac(default: float = 0.35) -> float:
    fallback = default if 0.0 <= default <= 1.0 else 0.35
    val = _parse_float_env("RAPTOR_THNAT_MAX_TRIM_FRAC", fallback)
    if 0.0 <= val <= 1.0:
        return val
    raw = os.environ.get("RAPTOR_THNAT_MAX_TRIM_FRAC")
    print(f"  ⚠ RAPTOR_THNAT_MAX_TRIM_FRAC={raw!r} fuera de rango [0.0, 1.0] — usando {fallback}")
    return fallback


THNAT_HOTSPOT_PROTECT_MIN_C = 20.0
THNAT_HOTSPOT_PROTECT_MAX_C = 150.0


def _parse_thnat_hotspot_protect_c(default: float = 40.0) -> float:
    fallback = default if THNAT_HOTSPOT_PROTECT_MIN_C <= default <= THNAT_HOTSPOT_PROTECT_MAX_C else 40.0
    val = _parse_float_env("RAPTOR_THNAT_HOTSPOT_PROTECT_C", fallback)
    if THNAT_HOTSPOT_PROTECT_MIN_C <= val <= THNAT_HOTSPOT_PROTECT_MAX_C:
        return val
    raw = os.environ.get("RAPTOR_THNAT_HOTSPOT_PROTECT_C")
    print(
        f"  ⚠ RAPTOR_THNAT_HOTSPOT_PROTECT_C={raw!r} fuera de rango "
        f"[{THNAT_HOTSPOT_PROTECT_MIN_C:.1f}, {THNAT_HOTSPOT_PROTECT_MAX_C:.1f}] °C — usando {fallback:.1f}"
    )
    return fallback


def _remove_stale_hull_geojson(path: str | None) -> None:
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _parse_trim_thermal_hull_mode(default: str = "auto") -> str:
    raw = os.environ.get("RAPTOR_TRIM_THERMAL_HULL")
    if raw is None or raw.strip() == "":
        return default
    mode = raw.strip().lower()
    if mode in ("auto", "on", "off"):
        return mode
    if mode in ("1", "true", "yes"):
        return "on"
    if mode in ("0", "false", "no"):
        return "off"
    print(f"  ⚠ RAPTOR_TRIM_THERMAL_HULL={raw!r} inválido — usando {default!r}")
    return default


def _thnat_recon_path():
    if THNAT_RECON != _DEFAULT_THNAT_RECON:
        return THNAT_RECON
    return os.path.join(ODM_THNAT_DIR, "opensfm/reconstruction.json")


def _thnat_dsm_path():
    if THNAT_DSM_PATH != _DEFAULT_THNAT_DSM_PATH:
        return THNAT_DSM_PATH
    return os.path.join(ODM_THNAT_DIR, "odm_dem/dsm.tif")


def _thnat_meta_path():
    if THNAT_META_PATH != _DEFAULT_THNAT_META_PATH:
        return THNAT_META_PATH
    return os.path.join(ODM_THNAT_DIR, ".raptor_thermal_meta.json")


# Cotas físicas de reflectancia multiespectral: descarta rellenos sin NoData
# de ODM (p.ej. 2^32 en huecos alpha=0), reflectancias negativas por ringing
# de mvstex y desbordes O(10^8). El techo 2.0 conserva reflejos especulares
# reales ligeramente > 1.0 mientras elimina al 100 % valores no físicos.
MS_REFLECTANCE_MIN, MS_REFLECTANCE_MAX = _parse_ms_reflectance_bounds(0.0, 2.0)

# Cotas físicas del sensor térmico (°C) — descarta valores fuera de rango
# plausible como artefacto de blending/textura, no superficie real. Rango
# amplio a propósito: en misiones de incendio los focos reales superan 60°C.
# Sin relación con el recorte espacial (casco convexo, más abajo): esto es
# limpieza de VALORES, no de extensión.
THNAT_TEMP_MIN = _parse_thnat_temp_min(-20.0)
THNAT_TEMP_MAX = _parse_thnat_temp_max(150.0)
THNAT_HARD_LO, THNAT_HARD_HI = THNAT_TEMP_MIN, THNAT_TEMP_MAX
THNAT_DESPIKE_WIN = 9  # px: ventana de mediana para detectar spikes puntuales
THNAT_DESPIKE_DEV = 10.0  # °C: desviación vs mediana local = spike (reemplaza por mediana)
THNAT_HOTSPOT_MIN_CLUSTER_PX = 3  # px mínimos en vecindad 3×3 / clúster para proteger foco real
THNAT_HOTSPOT_PROTECT_C = _parse_thnat_hotspot_protect_c(40.0)  # °C (= TERM_BREAKS[0]), rango [20, 150]
THNAT_HOTSPOT_DILATE_PX = 2  # px de contexto térmico preservados alrededor de focos en borde
THNAT_HOTSPOT_BORDER_BAND_PX = 12  # px: franja máxima fuera del casco para rescate de focos que cruzan borde
THNAT_RELIEF_MIN_M = 80.0  # m: piso absoluto de relieve (p95-p5) antes de omitir casco de plano único
THNAT_RELIEF_AGL_FACTOR = 0.75  # múltiplo de AGL por encima del cual un plano z_ref único es inválido
THNAT_MAX_TRIM_FRAC = _parse_thnat_max_trim_frac(0.35)  # fracción máx recortable por casco en modo auto


def _target_crs(proj_wkt):
    """CRS a la que se proyectan las huellas de cámara: la del PROPIO raster
    que se está recortando, no una zona UTM fija.

    Tiene que ser la del raster porque las huellas se comparan contra su
    geotransform, que ODM escribe en la UTM real de la misión. Con una zona
    fija, cualquier misión fuera de esa zona pone las huellas a cientos de
    kilómetros del raster: la máscara del casco daría 0 en todas partes sin
    lanzar ninguna excepción, y el recorte dejaría el mosaico entero vacío
    sin ningún aviso claro del motivo.
    """
    from pyproj import CRS

    if proj_wkt:
        try:
            return CRS.from_wkt(proj_wkt)
        except Exception as exc:
            print(f"  ⚠ no se pudo leer la proyección del raster ({exc}) — se cae al respaldo EPSG:{UTM_EPSG}")
    else:
        print(f"  ⚠ el raster no trae proyección — se usa el respaldo EPSG:{UTM_EPSG}")
    return CRS.from_epsg(UTM_EPSG)


def _aa_to_R(aa):
    x, y, z = aa
    ang = np.sqrt(x * x + y * y + z * z)
    if ang < 1e-12:
        return np.eye(3)
    ax = np.array([x, y, z]) / ang
    c, s = np.cos(ang), np.sin(ang)
    t = 1 - c
    ux, uy, uz = ax
    return np.array(
        [
            [c + ux * ux * t, ux * uy * t - uz * s, ux * uz * t + uy * s],
            [uy * ux * t + uz * s, c + uy * uy * t, uy * uz * t - ux * s],
            [uz * ux * t - uy * s, uz * uy * t + ux * s, c + uz * uz * t],
        ]
    )


def _shot_center(shot):
    """Centro de cámara en coordenadas locales OpenSfM: C = -R^T @ t."""
    R = _aa_to_R(shot["rotation"])
    t = np.asarray(shot["translation"], dtype=float)
    return -R.T @ t


def _select_main_reconstruction(data):
    """Devuelve la reconstrucción principal de OpenSfM (la de más shots)."""
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        candidates = [rec for rec in data if isinstance(rec, dict)]
        if not candidates:
            return None
        return max(candidates, key=lambda rec: len(rec["shots"]) if isinstance(rec.get("shots"), dict) else 0)
    return None


AGL_TIPICO_M = 80.0
_SPARSE_AGL_MIN_CAMS = 3
_SPARSE_AGL_MIN_POINTS = 10
_SPARSE_AGL_MIN_M = 5.0
_SPARSE_AGL_MAX_M = 2000.0


def _extract_georef_sparse_point_zs(rec: dict) -> list[float] | None:
    """Extrae las cotas Z finitas de `points` si la reconstrucción trae
    `reference_lla` válido y al menos `_SPARSE_AGL_MIN_POINTS` (10) puntos."""
    ref_lla = rec.get("reference_lla")
    if not isinstance(ref_lla, dict) or ref_lla.get("latitude") is None or ref_lla.get("longitude") is None:
        return None
    points = rec.get("points")
    if not isinstance(points, dict):
        return None
    pt_zs: list[float] = []
    for pt in points.values():
        if not isinstance(pt, dict):
            continue
        coords = pt.get("coordinates")
        if not isinstance(coords, (list, tuple)) or len(coords) < 3:
            continue
        raw_z = coords[2]
        if isinstance(raw_z, bool):
            continue
        try:
            pz = float(raw_z)
        except (TypeError, ValueError):
            continue
        if np.isfinite(pz):
            pt_zs.append(pz)
    if len(pt_zs) < _SPARSE_AGL_MIN_POINTS:
        return None
    return pt_zs


def _estimate_agl_from_reconstruction(recon_path: str) -> float | None:
    """Estima el AGL (altura sobre el terreno) en metros desde la nube dispersa
    de un opensfm/reconstruction.json: median(camera_z) - median(sparse_points_z).

    Toma la reconstrucción principal (la que más shots tiene), exige al menos 3
    cámaras válidas y 10 puntos 3D con Z finita, y valida un rango físico
    razonable [5, 2000] m. Devuelve None si faltan datos o el valor queda fuera
    de rango.
    """
    if not recon_path or not os.path.isfile(recon_path):
        return None
    try:
        with open(recon_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    rec = _select_main_reconstruction(data)
    if rec is None:
        return None

    shots = rec.get("shots")
    if not isinstance(shots, dict):
        return None
    pt_zs = _extract_georef_sparse_point_zs(rec)
    if pt_zs is None:
        return None

    cam_zs = []
    for shot in shots.values():
        if not isinstance(shot, dict):
            continue
        rot = shot.get("rotation")
        trans = shot.get("translation")
        if not (
            isinstance(rot, (list, tuple)) and len(rot) == 3 and isinstance(trans, (list, tuple)) and len(trans) == 3
        ):
            continue
        try:
            cz = float(_shot_center(shot)[2])
        except Exception:
            continue
        if np.isfinite(cz):
            cam_zs.append(cz)

    if len(cam_zs) < _SPARSE_AGL_MIN_CAMS:
        return None

    agl = float(np.median(cam_zs) - np.median(pt_zs))
    if not np.isfinite(agl) or not (_SPARSE_AGL_MIN_M <= agl <= _SPARSE_AGL_MAX_M):
        return None
    return agl


def _estimate_relief_from_reconstruction(recon_path: str) -> float | None:
    """Estima el relieve vertical robusto (p95 - p5 en metros) desde `points`
    de la reconstrucción principal de OpenSfM.

    Exige `reference_lla` válido y al menos 10 puntos 3D con Z finita. El rango
    interpercentil p95-p5 ignora outliers extremos de triangulación SfM.
    """
    if not recon_path or not os.path.isfile(recon_path):
        return None
    try:
        with open(recon_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    rec = _select_main_reconstruction(data)
    if rec is None:
        return None

    pt_zs = _extract_georef_sparse_point_zs(rec)
    if pt_zs is None:
        return None

    p5, p95 = np.percentile(pt_zs, [5, 95])
    relief = float(p95 - p5)
    if not np.isfinite(relief) or relief < 0.0:
        return None
    return relief


RGB_OV_ZBANDS = 5  # nº de bandas de elevación para el solape de cámaras.
# Terreno con relieve real (montañoso) invalida el supuesto
# de "una sola Z de terreno" — proyectar con una Z plana
# única desalinea la huella de cámara en zonas de elevación
# distinta a la mediana, marcando ov=0 en área BIEN
# reconstruida solo porque está más alto/bajo que la
# mediana. 5 bandas por percentil de Z real alcanza para
# terrenos con cientos de metros de relieve sin volverse
# costoso (5× las proyecciones, no por-celda).
RGB_OV_COARSE = 16  # factor de submuestreo para el conteo de solape (rápido; ~1.8m/celda)
NADIR_MAX_TILT_DEG = 30  # inclinación máxima (respecto a mirar derecho hacia
# abajo) para considerar una foto "nadir".


def _sensor_proj_dir_from_recon(recon_path: str | None) -> str | None:
    if not recon_path:
        return None
    rdir = os.path.dirname(os.path.abspath(recon_path))
    return os.path.dirname(rdir) if os.path.basename(rdir) == "opensfm" else rdir


def _project_vertical_frame(proj_dir: str) -> tuple[bool, str, bool]:
    """Devuelve `(gcp_applied, vertical_datum, is_unknown)` para un proyecto ODM."""
    proj_p = Path(proj_dir)
    sensor = {v: k for k, v in SENSOR_PROJECT_DIR.items()}.get(proj_p.name)
    prov = project_vertical_provenance(proj_p, sensor)
    vd = str(prov.get("vertical_datum") or "unknown")
    return bool(prov["gcp_applied"]), vd, (vd == "unknown")


def _dsm_vertical_frame(eff: str, rgb_proj: str) -> tuple[bool, str, bool]:
    """Devuelve `(gcp_applied, vertical_datum, is_unknown)` para el DSM candidato `eff`."""
    if eff:
        side = vertical_sidecar_path(eff)
        if side.exists() or side.is_symlink():
            prov = read_product_vertical_provenance(eff)
            vd = str(prov.get("vertical_datum") or "unknown")
            is_unk = prov.get("state") == "unknown" or vd == "unknown"
            return bool(prov["gcp_applied"]), vd, is_unk
        eff_dir = os.path.dirname(os.path.abspath(eff))
        if os.path.basename(eff_dir) == "odm_dem":
            return _project_vertical_frame(os.path.dirname(eff_dir))
    return _project_vertical_frame(rgb_proj)


def _vertical_frames_match(f1: tuple[bool, str, bool], f2: tuple[bool, str, bool]) -> bool:
    return (not f1[2]) and (not f2[2]) and (f1[0] == f2[0]) and (f1[1] == f2[1])


def _describe_vertical_frame(frame: tuple[bool, str, bool]) -> str:
    gcp_app, vd, unk = frame
    if unk:
        return "procedencia desconocida"
    return f"con GCP ({vd})" if gcp_app else "sin GCP (ellipsoidal)"


def _resolve_dsm_for_sensor(recon_path: str | None, dsm_path: str | None) -> tuple[str, bool]:
    """Devuelve `(effective_dsm_path, gcp_anchor_mismatch)` para `recon_path` (`M3`).

    Compara tanto `gcp_applied` como `vertical_datum` (rechazando estados `unknown`/
    `publishing`) entre el sidecar `.vertical.json` del DSM candidato (con respaldo a
    `.raptor_gcp_used.json` / `gcp_list.txt`) y el sensor actual.
    """
    eff = dsm_path or ""
    cur_proj = _sensor_proj_dir_from_recon(recon_path)
    if not cur_proj:
        return eff, False
    has_sidecar = bool(eff) and (vertical_sidecar_path(eff).exists() or vertical_sidecar_path(eff).is_symlink())
    if os.path.basename(cur_proj) == "rgb_odm" and not has_sidecar:
        return eff, False
    proc_root = os.path.dirname(cur_proj)
    rgb_proj = os.path.join(proc_root, "rgb_odm")
    if not os.path.exists(rgb_proj):
        cand_rgb = _sensor_proj_dir_from_recon(RGB_RECON)
        if cand_rgb and os.path.basename(cand_rgb) == "rgb_odm":
            rgb_proj = cand_rgb
    dsm_frame = _dsm_vertical_frame(eff, rgb_proj)
    cur_frame = _project_vertical_frame(cur_proj)
    if _vertical_frames_match(dsm_frame, cur_frame):
        return eff, False
    own_dsm = (
        _thnat_dsm_path()
        if os.path.basename(cur_proj) == "thermal_native_odm" and THNAT_DSM_PATH != _DEFAULT_THNAT_DSM_PATH
        else os.path.join(cur_proj, "odm_dem", "dsm.tif")
    )
    fallback_dsm = own_dsm if (own_dsm and os.path.isfile(own_dsm)) else ""
    destino = f"DSM propio ({fallback_dsm})" if fallback_dsm else "nube dispersa OpenSfM"
    print(
        f"  ⚠ {os.path.basename(cur_proj)}: marco vertical distinto del DSM externo "
        f"(DSM={_describe_vertical_frame(dsm_frame)}, "
        f"{os.path.basename(cur_proj)}={_describe_vertical_frame(cur_frame)}) "
        f"— omitiendo DSM externo ({eff or DSM_PATH}); usando {destino}"
    )
    return fallback_dsm, True


def _rgb_camera_overlap(gt, W, H, recon_path=None, proj_wkt=None):
    """Mapas de solape de cámaras (nº de fotos cuya huella en el suelo cubre
    cada celda) — YA NO lo usa el recorte de bordes (ver _footprint_hull_mask
    más abajo, que reemplazó el piso de solape por el casco convexo), pero
    scripts/compute_flight_quality.py SÍ sigue necesitando esto: la mediana
    de fotos por celda (solape_p50) es una métrica real de calidad del
    levantamiento, distinta de "hasta dónde recortar" — sigue viviendo acá
    porque es la misma huella de cámara/poses SfM que ya se parsea en este
    módulo, no tiene sentido duplicarlo en otro archivo.

    Proyecta las 4 esquinas de cada foto al plano del terreno usando las
    poses SfM y rasteriza el cuadrilátero. Devuelve
    (solape_full, solape_central, solape_nadir, factor): el COMPLETO, el
    CENTRAL (esquinas hacia adentro, análogo a n_contrib) y el NADIR (solo
    fotos con inclinación ≤NADIR_MAX_TILT_DEG). Si falta reconstruction.json,
    devuelve (None, None, None, None).

    Con terreno de relieve real (no plano) una sola Z global desalinea la
    huella de cámara lejos de esa Z — se proyecta por BANDAS de elevación
    (percentiles de la Z real del DSM) y cada celda usa el resultado de la
    banda a la que pertenece su propia Z local (ver RGB_OV_ZBANDS).
    """
    recon_path = recon_path if recon_path is not None else RGB_RECON
    if not os.path.isfile(recon_path):
        return None, None, None, None
    from pyproj import Transformer

    with open(recon_path) as f:
        data = json.load(f)
    rec = _select_main_reconstruction(data)
    if not rec or not rec.get("shots") or not rec.get("cameras"):
        return None, None, None, None
    cam = list(rec["cameras"].values())[0]
    w, h = cam["width"], cam["height"]
    sc = max(w, h)
    if "focal_x" in cam:
        fx = cam["focal_x"] * sc
        fy = cam.get("focal_y", cam["focal_x"]) * sc
    else:
        fx = fy = cam["focal"] * sc
    cx = cam.get("c_x", 0.0) * sc + w / 2
    cy = cam.get("c_y", 0.0) * sc + h / 2
    tr = Transformer.from_crs("EPSG:4326", _target_crs(proj_wkt), always_xy=True)
    ref = rec["reference_lla"]
    ref_e, ref_n = tr.transform(ref["longitude"], ref["latitude"])

    cf = RGB_OV_COARSE
    gw, gh = max(1, W // cf), max(1, H // cf)
    res = gt[1] * cf
    x0, y0 = gt[0], gt[3]
    gx = x0 + (np.arange(gw) + 0.5) * res
    gy = y0 - (np.arange(gh) + 0.5) * res

    shots = list(rec["shots"].values())
    all_Cz = [float(_shot_center(shot)[2]) for shot in shots]
    cam_z_median = float(np.median(all_Cz)) if all_Cz else 0.0

    z_local = None
    z_bands = np.array([0.0])
    eff_dsm, gcp_mismatch = _resolve_dsm_for_sensor(recon_path, DSM_PATH)
    dsm_src = None
    using_thnat_dsm = False
    if eff_dsm and os.path.isfile(eff_dsm):
        dsm_src = eff_dsm
    elif not gcp_mismatch:
        thnat_dsm = _thnat_dsm_path()
        if os.path.isfile(thnat_dsm):
            th_proj = os.path.dirname(os.path.dirname(os.path.abspath(thnat_dsm)))
            cur_proj = _sensor_proj_dir_from_recon(recon_path)
            if not cur_proj or _vertical_frames_match(
                _project_vertical_frame(cur_proj), _project_vertical_frame(th_proj)
            ):
                dsm_src = thnat_dsm
                using_thnat_dsm = True

    if dsm_src is not None:
        dd = gdal.Open(dsm_src)
        zsrc = dd.GetRasterBand(1).ReadAsArray(buf_xsize=gw, buf_ysize=gh).astype(np.float32)
        dd = None
        bad = ~np.isfinite(zsrc) | (zsrc < -500)
        if (~bad).any():
            zvalid_raw = zsrc[~bad]
            dsm_lo, dsm_hi = float(zvalid_raw.min()), float(zvalid_raw.max())
            if using_thnat_dsm and not (dsm_lo - 500.0 <= cam_z_median <= dsm_hi + 2000.0):
                print(
                    f"  solape de cámaras: DSM térmico {dsm_src} desalineado en Z "
                    f"(cam_z_median={cam_z_median:.1f} m vs DSM [{dsm_lo:.1f}, {dsm_hi:.1f}] m) — ignorando DSM"
                )
            else:
                if using_thnat_dsm:
                    print(f"  solape de cámaras: sin {DSM_PATH} — usando DSM térmico {dsm_src}")
                if bad.any():
                    zsrc[bad] = np.median(zvalid_raw)
                z_local = zsrc
                zvalid = z_local[np.isfinite(z_local)]
                if zvalid.size:
                    z_bands = np.unique(np.percentile(zvalid, np.linspace(0, 100, RGB_OV_ZBANDS + 1)))

    if z_local is None:
        agl_hint = _reference_agl_m(recon_path=recon_path) or AGL_TIPICO_M
        z_est = cam_z_median - agl_hint
        z_local = np.full((gh, gw), z_est, dtype=np.float32)
        z_bands = np.array([z_est], dtype=np.float32)
        print(
            f"  solape de cámaras: sin DSM — usando plano estimado "
            f"cam_z_median - agl_hint = {z_est:.1f} m "
            f"(cam_z_median={cam_z_median:.1f} m, agl_hint={agl_hint:.1f} m)"
        )

    if z_bands.size < 2:
        z_bands = np.array([float(z_local.mean()) - 1, float(z_local.mean()) + 1])
    band_idx = np.clip(np.digitize(z_local, z_bands[1:-1]), 0, len(z_bands) - 2)
    band_reps = [(z_bands[b] + z_bands[b + 1]) / 2 for b in range(len(z_bands) - 1)]

    ctr = np.array([w / 2.0, h / 2.0])
    corners = np.array([[0, 0], [w, 0], [w, h], [0, h]], float)
    corners_c = ctr + 0.55 * (corners - ctr)

    def _project(R, Cu, corner_set, Zg):
        q = []
        for u, v in corner_set:
            d = R.T @ np.array([(u - cx) / fx, (v - cy) / fy, 1.0])
            if abs(d[2]) < 1e-9:
                return None
            g = Cu + (Zg - Cu[2]) / d[2] * d
            q.append((g[0], g[1]))
        return np.array(q)

    def _accum(acc, q):
        c0 = max(0, int((q[:, 0].min() - x0) / res))
        c1 = min(gw, int((q[:, 0].max() - x0) / res) + 1)
        r0 = max(0, int((y0 - q[:, 1].max()) / res))
        r1 = min(gh, int((y0 - q[:, 1].min()) / res) + 1)
        if c0 >= c1 or r0 >= r1:
            return
        XX, YY = np.meshgrid(gx[c0:c1], gy[r0:r1])
        for sign in (1, -1):  # winding-agnostic point-in-quad
            inside = np.ones(XX.shape, bool)
            for k in range(4):
                x1, y1 = q[k]
                x2, y2 = q[(k + 1) % 4]
                inside &= sign * ((x2 - x1) * (YY - y1) - (y2 - y1) * (XX - x1)) >= 0
            if inside.any():
                acc[r0:r1, c0:c1] += inside
                return

    def _tilt_deg(R):
        d = R.T @ np.array([0.0, 0.0, 1.0])
        return np.degrees(np.arccos(np.clip(-d[2], -1.0, 1.0)))

    ov = np.zeros((gh, gw), np.int32)
    ovc = np.zeros((gh, gw), np.int32)
    ovn = np.zeros((gh, gw), np.int32)
    for b, Zg in enumerate(band_reps):
        band_mask = band_idx == b
        if not band_mask.any():
            continue
        ov_b = np.zeros((gh, gw), np.int32)
        ovc_b = np.zeros((gh, gw), np.int32)
        ovn_b = np.zeros((gh, gw), np.int32)
        for shot in shots:
            R = _aa_to_R(shot["rotation"])
            t = np.array(shot["translation"])
            C = -R.T @ t
            Cu = np.array([ref_e + C[0], ref_n + C[1], C[2]])
            qf = _project(R, Cu, corners, Zg)
            if qf is not None:
                _accum(ov_b, qf)
                if _tilt_deg(R) <= NADIR_MAX_TILT_DEG:
                    _accum(ovn_b, qf)
            qc = _project(R, Cu, corners_c, Zg)
            if qc is not None:
                _accum(ovc_b, qc)
        ov[band_mask] = ov_b[band_mask]
        ovc[band_mask] = ovc_b[band_mask]
        ovn[band_mask] = ovn_b[band_mask]
    g = lambda x: ndimage.gaussian_filter(x.astype(np.float32), 2)
    return g(ov), g(ovc), g(ovn), cf


def _reference_agl_m(dsm_path=DSM_PATH, recon_path=None):
    """AGL (altura real de vuelo sobre el terreno) de referencia para
    sensores cuyo PROPIO reconstruction.json no está alineado con la
    elevación real del DSM (ver z_ref en _footprint_hull_mask) — reportado
    en vivo: térmico y RGB son el MISMO dron a la MISMA altura real en el
    MISMO vuelo (cámara dual H20T), pero solo RGB traía --dsm y por lo tanto
    su reconstruction.json quedaba en la elevación real; térmico usaba un
    valor fijo (80 m) inventado sin relación con la altura real (~219 m en
    esa misión), y eso desalineaba su casco frente al de RGB en vez de
    achicarlo correctamente.

    Cadena de prioridad (cuando no hay DSM directo para el sensor):
      1. RGB_RECON / MS_RECON alineados contra dsm_path.
      2. Nube dispersa OpenSfM del propio reconstruction.json (recon_path o
         THNAT_RECON): median(camera_z) - median(sparse_points_z).
      3. median_relative_altitude_m desde .raptor_thermal_meta.json.
      4. None (el caller cae a AGL_TIPICO_M = 80.0 m)."""
    target_recon = recon_path if recon_path is not None else _thnat_recon_path()
    eff_dsm, gcp_mismatch = _resolve_dsm_for_sensor(target_recon, dsm_path)
    ref_candidates = (target_recon,) if gcp_mismatch else (RGB_RECON, MS_RECON)
    for ref_recon in ref_candidates:
        if not ref_recon or not os.path.isfile(ref_recon) or not eff_dsm or not os.path.isfile(eff_dsm):
            continue
        try:
            with open(ref_recon) as f:
                data = json.load(f)
            rec = _select_main_reconstruction(data)
            if not rec or not rec.get("shots"):
                continue
            all_Cz = [float(_shot_center(shot)[2]) for shot in rec["shots"].values()]
            cam_z_median = float(np.median(all_Cz))
            dd = gdal.Open(eff_dsm)
            zarr = dd.GetRasterBand(1).ReadAsArray()
            dd = None
            zvalid = zarr[np.isfinite(zarr) & (zarr > -500)]
            if not zvalid.size:
                continue
            dsm_lo, dsm_hi = float(zvalid.min()), float(zvalid.max())
            if dsm_lo - 500.0 <= cam_z_median <= dsm_hi + 2000.0:
                return cam_z_median - float(np.median(zvalid))
        except Exception:
            continue
    agl_sparse = _estimate_agl_from_reconstruction(target_recon)
    if agl_sparse is not None:
        print(f"  AGL estimado desde nube dispersa OpenSfM: {agl_sparse:.1f} m")
        return agl_sparse
    meta_path = _thnat_meta_path()
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            if isinstance(meta, dict):
                val = meta.get("median_relative_altitude_m")
                if val is not None and not isinstance(val, bool):
                    agl = float(val)
                    if np.isfinite(agl) and agl > 0.0:
                        return agl
        except Exception:
            pass
    return None


def _footprint_hull_mask(
    recon_path, gt, W, H, proj_wkt, dsm_path=DSM_PATH, buffer_m=None, geojson_out=None, agl_hint_m=None
):
    """Máscara booleana (H,W): True donde cae DENTRO del casco convexo de las
    huellas en el suelo de TODAS las fotos que entraron a la reconstrucción
    SfM (recon_path) — el área REALMENTE fotografiada, no una aproximación
    por densidad de solape entre fotos vecinas.

    Usa la huella COMPLETA de cada foto (las 4 esquinas del sensor
    proyectadas al suelo, no una versión achicada hacia el centro) para que
    el casco cubra la zona que la foto de verdad capturó — incluida la
    franja de borde de cada pasada que solo tiene UNA foto encima, sin
    solape con la pasada vecina, que el criterio anterior (piso de solape de
    cámaras) descartaba aunque estuviera bien fotografiada.

    buffer_m: margen agregado al casco antes de rasterizar, además de la
    huella completa (no una reducción) — evita perder borde real fotografiado
    tanto por el redondeo de rasterizar un polígono a grilla como por el
    error de la Z de referencia única (mediana de la altura de cámara menos
    un AGL típico, ver AGL_TIPICO_M más abajo — no la Z real bajo cada
    esquina) con la que se proyectan las huellas: en terreno con relieve,
    esa aproximación corre el contorno del casco unos metros. Reportado en
    vivo: con un margen de apenas 2 px el mosaico térmico se seguía viendo
    recortado. Default 3 m o 10 px del raster destino (lo mayor de los
    dos) — generoso a propósito:
    un margen de más solo agrega el borde real que la huella ya cubrió, no
    reintroduce el fleco de baja calidad que el recorte anterior sacaba
    (ese lo sigue filtrando el alpha real de ODM, no este casco).

    geojson_out: si se pasa, además escribe el polígono del casco (el mismo
    que se rasteriza, con el buffer ya aplicado) en EPSG:4326 — para que el
    geovisor lo pueda mostrar como capa y así VALIDAR a simple vista si el
    recorte real coincide con el casco esperado, en vez de inferirlo de la
    forma del mosaico. Reportado en vivo: sin esto, un mosaico que se ve mal
    recortado no dice si el problema es el casco en sí (mal calculado) o
    algo aguas abajo (alpha crudo de ODM, filtro de parches sueltos).

    Devuelve None si no hay reconstruction.json (sin SfM no hay huellas que
    calcular — el caller cae al alpha crudo de ODM sin este recorte extra).
    """
    if not os.path.isfile(recon_path):
        return None
    from pyproj import Transformer

    with open(recon_path) as f:
        data = json.load(f)
    rec = _select_main_reconstruction(data)
    if not rec or not rec.get("shots"):
        return None
    cam = list(rec["cameras"].values())[0]
    w, h = cam["width"], cam["height"]
    sc = max(w, h)
    # Modelo de cámara OpenSfM: "brown" (RGB, con focal_x/focal_y y
    # descentrado c_x/c_y) vs "perspective"/"simple_pinhole" (multiespectral
    # M3M: una sola "focal", sin descentrado — c_x/c_y quedan en 0).
    if "focal_x" in cam:
        fx = cam["focal_x"] * sc
        fy = cam.get("focal_y", cam["focal_x"]) * sc
    else:
        fx = fy = cam["focal"] * sc
    cx = cam.get("c_x", 0.0) * sc + w / 2
    cy = cam.get("c_y", 0.0) * sc + h / 2
    target_wkt = _target_crs(proj_wkt).to_wkt()
    tr = Transformer.from_crs("EPSG:4326", target_wkt, always_xy=True)
    ref = rec["reference_lla"]
    ref_e, ref_n = tr.transform(ref["longitude"], ref["latitude"])

    # Z de referencia para proyectar las esquinas al suelo. Reportado en vivo
    # (bug real): en una misión real, RGB y multiespectral tenían Cu[2]
    # (altura de cámara en el frame topocéntrico de CADA reconstruction.json)
    # ~1988 m, cerca de la elevación real del DSM (~1769-1963 m, AGL
    # ~220-240 m, plausible) — pero el térmico tenía Cu[2] entre -4 y 133 m
    # (mediana ~2 m), un frame COMPLETAMENTE distinto, aunque los tres
    # reconstruction.json declaran el mismo reference_lla.altitude=0.0. Usar
    # la mediana del DSM (~1769 m) como z_ref para el térmico desalineaba la
    # Z casi 1770 m — cada esquina se proyectaba lejísimos, e inflaba el
    # casco a ~19.400 ha (para un incendio de pocas hectáreas).
    #
    # Cada sensor reconstruye su Z en SU PROPIO frame — a veces alineado con
    # la elevación real del DSM (post-georreferenciación de ODM), a veces
    # no. Se DETECTA la alineación en vez de asumirla: si la mediana de
    # Cu[2] cae dentro de un margen generoso sobre el techo del DSM (hasta
    # 2 km — cualquier AGL real de un vuelo de mapeo), se usa la mediana del
    # DSM (terreno real, más preciso). Si no, el DSM no está en el mismo
    # frame que este sensor — se cae a un z_ref autoconsistente derivado de
    # las propias posiciones de cámara (mediana de Cu[2] menos un AGL típico
    # de vuelo de mapeo). Ninguno de los dos necesita ser exacto: un error
    # de Z solo corre el CONTORNO del casco unos metros (ver buffer_m), no
    # cambia sistemáticamente si un punto cae adentro o afuera.
    # Las posiciones de cámara son confiables TAL CUAL — OpenSfM las ancla con
    # el GPS del EXIF como prior, y confirmado en vivo sobre una misión real:
    # el bbox de posiciones de RGB y del térmico (los dos sensores de esta
    # misión) cae en el mismo rango, sin ninguna pose perdida a kilómetros de
    # las demás. El intento anterior de "robustecer" esto con estadística
    # tipo MAD (asumiendo una distribución ~normal) resultó CONTRAPRODUCENTE:
    # las posiciones de un vuelo en grilla son casi UNIFORMES a lo largo de
    # cada pasada, no concentradas alrededor de una mediana como una normal,
    # así que 1.4826×MAD sobreestima muchísimo el desvío real — reportado en
    # vivo con capas de validación: un bbox real de ~550×650 m terminaba con
    # una región "robusta" de ~1660×1980 m, casi 3× más ancha en cada eje.
    # Se usa directo el bbox real (min/max) de las posiciones de cámara, sin
    # ensanchar con ninguna fórmula estadística.
    all_C = []
    all_Cz = []
    for shot in rec["shots"].values():
        C = _shot_center(shot)
        all_C.append((ref_e + C[0], ref_n + C[1]))
        all_Cz.append(C[2])
    all_C = np.array(all_C)
    cam_z_median = float(np.median(all_Cz))
    z_ref = None
    eff_dsm, _gcp_mismatch = _resolve_dsm_for_sensor(recon_path, dsm_path)
    if eff_dsm and os.path.isfile(eff_dsm):
        dd = gdal.Open(eff_dsm)
        zarr = dd.GetRasterBand(1).ReadAsArray()
        dd = None
        zvalid = zarr[np.isfinite(zarr) & (zarr > -500)]
        if zvalid.size:
            dsm_lo, dsm_hi = float(zvalid.min()), float(zvalid.max())
            # Alineado = la cámara está razonablemente ENCIMA del terreno
            # real, no muy por debajo (eso es justo la señal de un frame
            # distinto, como el térmico con Cu[2]~2m contra un DSM de
            # ~1769m — muy por debajo del terreno más bajo, imposible para
            # una cámara real) ni absurdamente por encima.
            if dsm_lo - 500.0 <= cam_z_median <= dsm_hi + 2000.0:
                z_ref = float(np.median(zvalid))
    if z_ref is None:
        if agl_hint_m is not None:
            agl_m = agl_hint_m
        else:
            agl_sparse = _estimate_agl_from_reconstruction(recon_path)
            if agl_sparse is not None:
                print(f"  AGL estimado desde nube dispersa OpenSfM: {agl_sparse:.1f} m")
                agl_m = agl_sparse
            else:
                agl_m = AGL_TIPICO_M
        z_ref = cam_z_median - agl_m  # respaldo: frame propio de este sensor
    # Bbox real de cámaras, SIN margen: ya son posiciones confiables (ver el
    # comentario de arriba) — un colchón "por las dudas" solo vuelve a
    # inflar el casco. Solo se usa para el guard de POSICIÓN de cámara (una
    # pose con traslación garbage), no para las esquinas.
    lo_cam, hi_cam = all_C.min(axis=0), all_C.max(axis=0)

    # Las esquinas NO se validan contra un margen fijo estimado a mano (eso
    # es justo lo que salió mal: una fórmula que mezclaba GSD del raster de
    # SALIDA con la cuenta de píxeles del SENSOR sobreestimaba mucho la
    # huella real de RGB —sensor de 4056×3040— frente a la del térmico
    # —640×512—, aunque las dos cámaras vuelan la MISMA altura real.
    # Reportado en vivo: con esa fórmula el casco de RGB quedaba visiblemente
    # más ancho que el del térmico sobre la MISMA misión). Cada esquina YA SE
    # PROYECTA con el modelo de cámara real (foco, rotación, altura) — su
    # propia distancia a SU cámara, medida después de proyectar, es la huella
    # real de ESA esquina. Se valida esa distancia contra un múltiplo
    # generoso del AGL de esa cámara (agl = altura real sobre el terreno):
    # con FOV ancho + oblicuidad realista la esquina más lejana de una foto
    # real no pasa de un par de veces el AGL; CORNER_AGL_MULT=5 da margen de
    # sobra para cualquier geometría real sin dejar pasar una proyección
    # degenerada (que en la práctica salía a cientos de AGL de distancia).
    CORNER_AGL_MULT = 2.5

    # Achicamos la huella proyectada (ej. 85% del tamaño real) para ignorar
    # los bordes muy oblicuos de cada foto que causan "smears" en el borde del mosaico.
    SHRINK = 0.60
    ctr = np.array([w / 2.0, h / 2.0])
    corners = np.array([[0, 0], [w, 0], [w, h], [0, h]], float)
    corners = ctr + SHRINK * (corners - ctr)
    pts = []
    for shot in rec["shots"].values():
        R = _aa_to_R(shot["rotation"])
        t = np.array(shot["translation"])
        C = -R.T @ t
        Cu = np.array([ref_e + C[0], ref_n + C[1], C[2]])
        if not (lo_cam[0] <= Cu[0] <= hi_cam[0] and lo_cam[1] <= Cu[1] <= hi_cam[1]):
            continue  # la cámara misma cae fuera de la región robusta de vuelo
        agl = max(1.0, abs(Cu[2] - z_ref))
        max_corner_dist = CORNER_AGL_MULT * agl
        for u, v in corners:
            d = R.T @ np.array([(u - cx) / fx, (v - cy) / fy, 1.0])
            if abs(d[2]) < 0.05:  # rayo casi horizontal: sin intersección de suelo confiable
                continue
            g = Cu + (z_ref - Cu[2]) / d[2] * d
            if np.hypot(g[0] - Cu[0], g[1] - Cu[1]) > max_corner_dist:
                continue  # esquina proyectada más lejos de lo que cualquier huella real llega
            pts.append((g[0], g[1]))
    if len(pts) < 3:
        return None
    pts = np.array(pts)

    hull = ConvexHull(pts)
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for i in hull.vertices:  # scipy ya los da en orden (antihorario en 2D)
        ring.AddPoint(float(pts[i, 0]), float(pts[i, 1]))
    ring.CloseRings()
    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    if buffer_m is None:
        buffer_m = max(3.0, 10 * abs(gt[1]))
    if buffer_m:
        poly = poly.Buffer(buffer_m)

    if geojson_out:
        os.makedirs(os.path.dirname(geojson_out) or ".", exist_ok=True)
        wgs84 = osr.SpatialReference()
        wgs84.ImportFromEPSG(4326)
        wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        to_wgs84 = osr.CoordinateTransformation(osr.SpatialReference(wkt=target_wkt), wgs84)
        out_geom = poly.Clone()
        out_geom.Transform(to_wgs84)
        if os.path.exists(geojson_out):
            os.remove(geojson_out)
        out_ds = ogr.GetDriverByName("GeoJSON").CreateDataSource(geojson_out)
        out_layer = out_ds.CreateLayer("hull", wgs84, ogr.wkbPolygon)
        out_layer.CreateField(ogr.FieldDefn("area_m2", ogr.OFTReal))
        feat = ogr.Feature(out_layer.GetLayerDefn())
        feat.SetGeometry(out_geom)
        feat.SetField("area_m2", poly.Area())
        out_layer.CreateFeature(feat)
        out_ds = None
        safe_chmod(geojson_out, 0o666)

    mem_ds = (ogr.GetDriverByName("MEM") or ogr.GetDriverByName("Memory")).CreateDataSource("hull")
    srs = osr.SpatialReference(wkt=target_wkt)
    layer = mem_ds.CreateLayer("hull", srs, ogr.wkbPolygon)
    feat = ogr.Feature(layer.GetLayerDefn())
    feat.SetGeometry(poly)
    layer.CreateFeature(feat)

    mask_ds = gdal.GetDriverByName("MEM").Create("", W, H, 1, gdal.GDT_Byte)
    mask_ds.SetGeoTransform(gt)
    mask_ds.SetProjection(proj_wkt or target_wkt)
    gdal.RasterizeLayer(mask_ds, [1], layer, burn_values=[1])
    mask = mask_ds.GetRasterBand(1).ReadAsArray().astype(bool)
    mask_ds = None
    return mask


def _apply_hull(valid, recon_path, gt, W, H, proj, label, geojson_out=None, agl_hint_m=None):
    """valid & (dentro del casco convexo de huellas) — el ÚNICO criterio
    espacial de recorte: nada de pisos de solape, nada de filtrado de
    parches sueltos por tamaño. El casco es la única autoridad sobre qué
    extensión es "área realmente fotografiada"; lo que quede alpha=255 de
    ODM adentro del casco se conserva tal cual, sea o no parte del mismo
    componente conexo (un incendio real casi nunca es un solo blob —
    cortafuegos, caminos, parches salteados — así que imponer conectividad
    descartaría área real).

    Si no hay reconstruction.json (sensor sin SfM propio, por ejemplo un
    producto reusado sin recorte pedido) se deja `valid` tal cual, con
    aviso — sin casco no hay con qué recortar."""
    mask = _footprint_hull_mask(recon_path, gt, W, H, proj, geojson_out=geojson_out, agl_hint_m=agl_hint_m)
    if mask is None:
        print(f"  ⚠ {recon_path} no encontrado — sin recorte por casco convexo ({label})")
        return valid
    before = int(valid.sum())
    after_check = int((valid & mask).sum())
    if before > 0 and after_check == 0:
        print(
            f"  ⚠ El casco convexo ({label}) no se superpone con los píxeles válidos ({before:,} px) — conservando ortomosaico original"
        )
        return valid
    valid = valid & mask
    after_hull = int(valid.sum())
    print(f"  casco convexo de huellas ({label}): −{before - after_hull:,} px fuera del área realmente fotografiada")
    return valid


def trim_rgb():
    # Fuente: el ortofoto crudo de ODM con su alpha real de malla 3D (no el
    # producto ya procesado — siempre se recalcula desde la fuente original).
    src = RGB_ODM_SRC if os.path.isfile(RGB_ODM_SRC) else RGB_PATH
    if not os.path.isfile(src):
        print(f"  ⚠ {src} no encontrado — sin recorte RGB")
        return
    ds = gdal.Open(src)
    gt, proj = ds.GetGeoTransform(), ds.GetProjection()
    W, H = ds.RasterXSize, ds.RasterYSize
    has_alpha = ds.RasterCount >= 4

    # Pass 1: construir máscara booleana en tiras (1 byte/px en vez de 16-20 bytes/px)
    valid = np.zeros((H, W), dtype=bool)
    for yoff in range(0, H, STRIP_ROWS):
        num_rows = min(STRIP_ROWS, H - yoff)
        if has_alpha:
            valid[yoff : yoff + num_rows] = ds.GetRasterBand(4).ReadAsArray(0, yoff, W, num_rows) == 255
        else:
            strip_rgb = np.stack([ds.GetRasterBand(b + 1).ReadAsArray(0, yoff, W, num_rows) for b in range(3)], axis=0)
            valid[yoff : yoff + num_rows] = strip_rgb.mean(axis=0) >= 10

    before = int(valid.sum())
    valid = _apply_hull(valid, RGB_RECON, gt, W, H, proj, "RGB", geojson_out=HULL_RGB_PATH)
    after = int(valid.sum())
    print(
        f"RGB: válidos antes={before:,} ({100 * before / valid.size:.1f}%) "
        f"después={after:,} ({100 * after / valid.size:.1f}%)  "
        f"recortado={100 * (before - after) / max(before, 1):.2f}%"
    )

    # Pass 2: escribir tiras al archivo temporal con SetColorInterpretation previo
    tmp_path = RGB_PATH + ".tmp.tif"
    drv = gdal.GetDriverByName("GTiff")
    out = drv.Create(tmp_path, W, H, 4, gdal.GDT_Byte, ["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_NEEDED"])
    out.SetGeoTransform(gt)
    out.SetProjection(proj)
    out.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)

    band_rgb = [ds.GetRasterBand(b + 1) for b in range(3)]
    out_rgb = [out.GetRasterBand(b + 1) for b in range(3)]
    out_alpha = out.GetRasterBand(4)

    for yoff in range(0, H, STRIP_ROWS):
        num_rows = min(STRIP_ROWS, H - yoff)
        strip_valid = valid[yoff : yoff + num_rows]
        for b in range(3):
            strip_b = band_rgb[b].ReadAsArray(0, yoff, W, num_rows)
            out_rgb[b].WriteArray(strip_b, 0, yoff)
        out_alpha.WriteArray((strip_valid * 255).astype(np.uint8), 0, yoff)

    out.FlushCache()
    out_alpha = None
    out_rgb = None
    band_rgb = None
    out = None
    ds = None
    safe_chmod(tmp_path, 0o666)
    os.replace(tmp_path, RGB_PATH)
    print(f"✅ {RGB_PATH} (RGBA)")


def trim_multispectral():
    """Recorta al casco convexo de huellas el ortomosaico multiespectral
    (M3M), mismo criterio que trim_rgb() — reusa _apply_hull() apuntando al
    reconstruction.json del proyecto ODM multiespectral (el principio físico,
    huella de cámara, no depende de si el sensor es RGB o multiespectral).

    El ortofoto de ODM multiespectral es un GeoTIFF Float32 multibanda (una
    banda por canal espectral + alpha), con el nombre de banda en
    GetDescription() (p.ej. "Green"/"Red"/"RedEdge"/"NIR" — ODM los agrupa
    automáticamente vía el tag XMP Camera:BandName, nada que armar acá).
    """
    if not os.path.isfile(MS_ODM_SRC):
        print(f"  ⚠ {MS_ODM_SRC} no encontrado — sin recorte multiespectral")
        return
    ds = gdal.Open(MS_ODM_SRC)
    gt, proj = ds.GetGeoTransform(), ds.GetProjection()
    W, H = ds.RasterXSize, ds.RasterYSize
    n_total = ds.RasterCount
    has_alpha = n_total > 1 and (ds.GetRasterBand(n_total).GetColorInterpretation() == gdal.GCI_AlphaBand)
    nb = (n_total - 1) if has_alpha else n_total

    band_names = [ds.GetRasterBand(i + 1).GetDescription() or f"band{i + 1}" for i in range(nb)]

    # Pass 1: construir máscara booleana en tiras (1 byte/px)
    valid = np.zeros((H, W), dtype=bool)
    in_bands = [ds.GetRasterBand(i + 1) for i in range(nb)]
    in_alpha_band = ds.GetRasterBand(n_total) if has_alpha else None
    ms_min, ms_max = _parse_ms_reflectance_bounds(MS_REFLECTANCE_MIN, MS_REFLECTANCE_MAX)
    rejected_alpha = 0
    rejected_range = 0

    for yoff in range(0, H, STRIP_ROWS):
        num_rows = min(STRIP_ROWS, H - yoff)
        if in_alpha_band is not None:
            strip_alpha = in_alpha_band.ReadAsArray(0, yoff, W, num_rows).astype(np.float32)
            alpha_ok = np.isfinite(strip_alpha) & (strip_alpha > 0)
            rejected_alpha += int((~alpha_ok).sum())
        else:
            alpha_ok = np.ones((num_rows, W), dtype=bool)

        strip_spectral = np.stack(
            [in_bands[i].ReadAsArray(0, yoff, W, num_rows).astype(np.float32) for i in range(nb)], axis=0
        )
        spectral_in_range = (
            np.isfinite(strip_spectral).all(axis=0)
            & (strip_spectral >= ms_min).all(axis=0)
            & (strip_spectral <= ms_max).all(axis=0)
        )
        with np.errstate(invalid="ignore", over="ignore"):
            spectral_pos = np.mean(strip_spectral, axis=0) > 0
        rejected_range += int((alpha_ok & ~spectral_in_range).sum())
        valid[yoff : yoff + num_rows] = alpha_ok & spectral_in_range & spectral_pos

    print(
        f"  multiespectral filtro: alpha<=0={rejected_alpha:,} px, "
        f"reflectancia fuera [{ms_min:g},{ms_max:g}]={rejected_range:,} px"
    )

    before = int(valid.sum())
    valid = _apply_hull(
        valid,
        MS_RECON,
        gt,
        W,
        H,
        proj,
        "MS",
        geojson_out=HULL_MS_PATH,
        agl_hint_m=_reference_agl_m(recon_path=MS_RECON),
    )
    after = int(valid.sum())
    print(
        f"Multiespectral: válidos antes={before:,} ({100 * before / valid.size:.1f}%) "
        f"después={after:,} ({100 * after / valid.size:.1f}%)  "
        f"recortado={100 * (before - after) / max(before, 1):.2f}%"
    )

    # Pass 2: escribir tiras a .tmp.tif con SetColorInterpretation previo
    tmp_path = MS_PATH + ".tmp.tif"
    drv = gdal.GetDriverByName("GTiff")
    out = drv.Create(tmp_path, W, H, nb + 1, gdal.GDT_Float32, ["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_NEEDED"])
    out.SetGeoTransform(gt)
    out.SetProjection(proj)

    for b in range(nb):
        out.GetRasterBand(b + 1).SetDescription(band_names[b])
        out.GetRasterBand(b + 1).SetNoDataValue(float("nan"))
    alpha_band = out.GetRasterBand(nb + 1)
    alpha_band.SetColorInterpretation(gdal.GCI_AlphaBand)

    out_bands = [out.GetRasterBand(b + 1) for b in range(nb)]

    for yoff in range(0, H, STRIP_ROWS):
        num_rows = min(STRIP_ROWS, H - yoff)
        strip_valid = valid[yoff : yoff + num_rows]
        strip_spectral = np.stack(
            [in_bands[i].ReadAsArray(0, yoff, W, num_rows).astype(np.float32) for i in range(nb)], axis=0
        )
        for b in range(nb):
            masked_band = np.where(strip_valid, strip_spectral[b], np.nan)
            out_bands[b].WriteArray(masked_band, 0, yoff)
        alpha_band.WriteArray((strip_valid * 255).astype(np.float32), 0, yoff)

    out.FlushCache()
    out_bands = None
    alpha_band = None
    in_bands = None
    in_alpha_band = None
    out = None
    ds = None
    safe_chmod(tmp_path, 0o666)
    os.replace(tmp_path, MS_PATH)
    print(f"✅ {MS_PATH} ({nb} bandas + alpha: {', '.join(band_names)})")


def trim_thermal_native():
    """Recorta al casco convexo de huellas el ortomosaico térmico NATIVO,
    que ODM produce renderizando la malla 3D (ver docker/entrypoint.sh +
    prepare_thermal_native_odm.py). Mismo criterio que trim_rgb()/
    trim_multispectral(): reusa _apply_hull() apuntando al reconstruction.json
    del proyecto ODM térmico nativo.

    El render de malla no produce "smears" (manchones borroneados por
    blending, que sí puede dejar un mosaico por costura tipo el RGB), pero SÍ
    puede salir fragmentado en islas desconectadas — confirmado en vivo con
    fast_orthophoto=True (vistazo/rápido): la malla de la nube DISPERSA de
    SfM deja huecos reales donde la textura es pobre (32 componentes conexos
    en una misión real, aunque las poses de cámara se reconstruyeron casi
    completas). Eso no es un recorte de este script — es la extensión real
    que ODM pudo mallar; el casco convexo de abajo solo puede ACHICARLA
    (nunca rellena huecos internos). Acá además hace falta limpieza de
    VALORES puntual (despike + cota física dura) — sin relación con el
    recorte espacial de arriba.
    """
    if not os.path.isfile(THNAT_ODM_SRC):
        print(f"  ⚠ {THNAT_ODM_SRC} no encontrado — sin recorte térmico nativo")
        return
    ds = gdal.Open(THNAT_ODM_SRC)
    gt, proj = ds.GetGeoTransform(), ds.GetProjection()
    W, H = ds.RasterXSize, ds.RasterYSize
    full = ds.ReadAsArray().astype(np.float32)
    if full.ndim == 2:
        full = full[np.newaxis, ...]
    n_total = full.shape[0]
    has_alpha = n_total > 1 and (ds.GetRasterBand(n_total).GetColorInterpretation() == gdal.GCI_AlphaBand)
    a = full[0]
    if has_alpha:
        alpha = full[-1]
        amax = float(np.nanmax(alpha)) if np.isfinite(alpha).any() else 0.0
        valid = alpha > (amax / 2 if amax > 0 else 0)
    else:
        valid = np.isfinite(a)
    ds = None
    before = int(valid.sum())

    hotspot_protect_c = _parse_thnat_hotspot_protect_c(THNAT_HOTSPOT_PROTECT_C)
    min_cluster_px = max(1, int(THNAT_HOTSPOT_MIN_CLUSTER_PX))
    thnat_lo = _parse_thnat_temp_min(THNAT_TEMP_MIN if THNAT_TEMP_MIN != -20.0 else THNAT_HARD_LO)
    thnat_hi = _parse_thnat_temp_max(THNAT_TEMP_MAX if THNAT_TEMP_MAX != 150.0 else THNAT_HARD_HI)
    if thnat_lo >= thnat_hi:
        print(f"  ⚠ Cotas térmicas inválidas ([{thnat_lo:g}, {thnat_hi:g}] °C) — usando [-20, 150] °C")
        thnat_lo, thnat_hi = -20.0, 150.0

    # Despike relativo consciente de clústeres + detector de impulso en anillo 3×3:
    # - Reemplaza anomalías frías (med - a > THNAT_DESPIKE_DEV).
    # - Reemplaza anomalías calientes (a - med > THNAT_DESPIKE_DEV) si:
    #     1) sobresalen > THNAT_DESPIKE_DEV sobre TODOS sus 8 vecinos inmediatos
    #        (impulso puntual incluso junto a un techo caliente o en escena >= 40 °C),
    #     2) carecen de soporte relativo en vecindad 3×3 (< min_cluster_px píxeles
    #        con a - med > 0.5 * THNAT_DESPIKE_DEV y a <= thnat_hi), o
    #     3) superan thnat_hi.
    a_fill = np.where(valid, a, np.nanmedian(a[valid]) if valid.any() else 0.0)
    med = ndimage.median_filter(a_fill, size=THNAT_DESPIKE_WIN)
    cold_anom = valid & ((med - a) > THNAT_DESPIKE_DEV)
    warm_anom = valid & ((a - med) > THNAT_DESPIKE_DEV)
    if warm_anom.any():
        hot_support = valid & (a <= thnat_hi) & ((a - med) > 0.5 * THNAT_DESPIKE_DEV)
        hot_neighbors = ndimage.convolve(
            hot_support.astype(np.uint8),
            np.ones((3, 3), dtype=np.uint8),
            mode="constant",
            cval=0,
        )
        ring_fp = np.ones((3, 3), dtype=bool)
        ring_fp[1, 1] = False
        ring_max = ndimage.maximum_filter(
            np.where(valid & np.isfinite(a), a, np.float32(-np.inf)),
            footprint=ring_fp,
            mode="constant",
            cval=float("-inf"),
        )
        is_impulse_warm = np.isfinite(ring_max) & ((a - ring_max) > THNAT_DESPIKE_DEV)
        warm_spike = warm_anom & (is_impulse_warm | (hot_neighbors < min_cluster_px) | (a > thnat_hi))
        protected_hot = warm_anom & ~warm_spike
    else:
        protected_hot = np.zeros_like(valid, dtype=bool)
        warm_spike = warm_anom
    spike = cold_anom | warm_spike
    a[spike] = med[spike]
    print(
        f"  despike: {int(spike.sum()):,} px reemplazados por mediana local "
        f"(|ΔT|>{THNAT_DESPIKE_DEV}°C; focos calientes protegidos={int(protected_hot.sum()):,} px)"
    )

    # Cota física dura: valores fuera de rango plausible del sensor → nodata.
    extreme = valid & ((a < thnat_lo) | (a > thnat_hi))
    valid = valid & ~extreme
    print(f"  extremos físicos (fuera [{thnat_lo:.0f},{thnat_hi:.0f}]°C): {int(extreme.sum()):,} px")

    hull_mode = _parse_trim_thermal_hull_mode("auto")
    recon_path = _thnat_recon_path()
    apply_hull = True
    agl_hint_m = None
    rescued_px = 0

    if hull_mode == "off":
        apply_hull = False
        print("  Térmico: RAPTOR_TRIM_THERMAL_HULL=off — se omite recorte espacial por casco convexo")
    else:
        # Prioridad original RGB/MS vs DSM -> nube térmica -> meta -> 80 m para proyectar el casco
        agl_hint_m = _reference_agl_m(recon_path=recon_path)
        if hull_mode == "auto":
            # La guarda de relieve compara contra el AGL propio del vuelo térmico primero
            th_agl = _estimate_agl_from_reconstruction(recon_path) or agl_hint_m or AGL_TIPICO_M
            relief_m = _estimate_relief_from_reconstruction(recon_path)
            relief_limit_m = max(THNAT_RELIEF_MIN_M, THNAT_RELIEF_AGL_FACTOR * th_agl)
            if relief_m is not None and relief_m > relief_limit_m:
                apply_hull = False
                print(
                    f"Térmico: relieve fuerte (p95-p5={relief_m:.1f} m vs AGL={th_agl:.1f} m) "
                    f"— se omite recorte por casco de plano único para preservar cobertura y focos"
                )

    if not apply_hull:
        _remove_stale_hull_geojson(HULL_THERMAL_PATH)
    else:
        valid_pre_hull = valid
        mask = _footprint_hull_mask(
            recon_path,
            gt,
            W,
            H,
            proj,
            geojson_out=HULL_THERMAL_PATH,
            agl_hint_m=agl_hint_m,
        )
        if mask is None:
            _remove_stale_hull_geojson(HULL_THERMAL_PATH)
            print(f"  ⚠ {recon_path} no encontrado — sin recorte por casco convexo (térmico)")
        else:
            before_hull = int(valid_pre_hull.sum())
            after_hull_raw = int((valid_pre_hull & mask).sum())
            if before_hull > 0 and after_hull_raw == 0:
                _remove_stale_hull_geojson(HULL_THERMAL_PATH)
                print(
                    f"  ⚠ El casco convexo (térmico) no se superpone con los píxeles válidos "
                    f"({before_hull:,} px) — conservando ortomosaico original"
                )
            else:
                max_trim_frac = _parse_thnat_max_trim_frac(THNAT_MAX_TRIM_FRAC)
                trim_frac = (before_hull - after_hull_raw) / before_hull if before_hull > 0 else 0.0
                if hull_mode == "auto" and trim_frac > max_trim_frac:
                    _remove_stale_hull_geojson(HULL_THERMAL_PATH)
                    print(
                        f"  ⚠ Térmico: casco convexo recortaría {100 * trim_frac:.1f}% "
                        f"(>{100 * max_trim_frac:.1f}% máx, RAPTOR_THNAT_MAX_TRIM_FRAC) "
                        f"— se omite recorte por casco para preservar cobertura"
                    )
                else:
                    valid = valid_pre_hull & mask
                    raw_hull_trimmed = before_hull - after_hull_raw
                    if hull_mode == "auto":
                        hot_cand = valid_pre_hull & (a >= hotspot_protect_c) & ((a - med) > THNAT_DESPIKE_DEV)
                        if hot_cand.any():
                            labels, n_labels = ndimage.label(hot_cand, structure=np.ones((3, 3), dtype=np.uint8))
                            if n_labels > 0:
                                if min_cluster_px <= 1:
                                    hot_clusters = hot_cand
                                else:
                                    counts = np.bincount(labels.ravel())
                                    counts[0] = 0
                                    hot_clusters = (counts >= min_cluster_px)[labels]
                                touching_ids = np.unique(labels[mask & hot_clusters])
                                touching_ids = touching_ids[touching_ids > 0]
                                if touching_ids.size > 0:
                                    keep_id = np.zeros(n_labels + 1, dtype=bool)
                                    keep_id[touching_ids] = True
                                    rescued_clusters = keep_id[labels]
                                    border_band = ndimage.binary_dilation(
                                        mask,
                                        iterations=THNAT_HOTSPOT_BORDER_BAND_PX,
                                    )
                                    hot_keep = (
                                        ndimage.binary_dilation(
                                            rescued_clusters,
                                            structure=np.ones((3, 3), dtype=bool),
                                            iterations=THNAT_HOTSPOT_DILATE_PX,
                                        )
                                        & valid_pre_hull
                                        & border_band
                                    )
                                    rescued_px = int((hot_keep & ~valid).sum())
                                    if rescued_px > 0:
                                        valid = valid | hot_keep
                    net_hull_trimmed = before_hull - int(valid.sum())
                    if rescued_px > 0:
                        print(
                            f"  protección de focos (>={hotspot_protect_c:.1f}°C): "
                            f"+{rescued_px:,} px rescatados en borde del casco"
                        )
                        print(
                            f"  casco convexo de huellas (térmico): "
                            f"−{net_hull_trimmed:,} px recorte neto "
                            f"(bruto −{raw_hull_trimmed:,} px, +{rescued_px:,} px rescatados en borde)"
                        )
                    else:
                        print(
                            f"  casco convexo de huellas (térmico): "
                            f"−{net_hull_trimmed:,} px fuera del área realmente fotografiada"
                        )
    after = int(valid.sum())
    rescued_note = f"  (rescatados en borde={rescued_px:,} px)" if rescued_px > 0 else ""
    print(
        f"Térmico: válidos antes={before:,} ({100 * before / valid.size:.1f}%) "
        f"después={after:,} ({100 * after / valid.size:.1f}%)  "
        f"recortado={100 * (before - after) / max(before, 1):.2f}%{rescued_note}"
    )

    out = np.where(valid, a, np.nan)
    os.makedirs(os.path.dirname(TH_PATH) or ".", exist_ok=True)
    drv = gdal.GetDriverByName("GTiff")
    o = drv.Create(TH_PATH, W, H, 1, gdal.GDT_Float32, ["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_NEEDED"])
    o.SetGeoTransform(gt)
    o.SetProjection(proj)
    o.GetRasterBand(1).WriteArray(out)
    o.GetRasterBand(1).SetNoDataValue(float("nan"))
    o = None
    vals = out[np.isfinite(out)]
    if vals.size:
        print(f"✅ {TH_PATH}  T {vals.min():.1f}-{vals.max():.1f}°C")
    else:
        print(f"✅ {TH_PATH}  (sin píxeles válidos)")


def trim_dsm():
    """Recorta al casco convexo de huellas el DSM — mismo criterio que
    trim_rgb()/trim_multispectral()/trim_thermal_native(): la elevación
    también es fiable solo dentro del área realmente fotografiada.

    dsm_clean.py (que corre ANTES, ver docker/entrypoint.sh) ya filtra
    relleno sintético (varianza local exactamente 0) y outliers puntuales
    (mediana+MAD) — ninguno de los dos atrapa la extrapolación de borde del
    vuelo, que tiene textura y variación real, así que este recorte sigue
    haciendo falta encima de esos dos filtros.
    """
    if not os.path.isfile(DSM_PATH):
        print(f"  ⚠ {DSM_PATH} no encontrado — sin recorte de DSM")
        return
    ds = gdal.Open(DSM_PATH)
    gt, proj = ds.GetGeoTransform(), ds.GetProjection()
    W, H = ds.RasterXSize, ds.RasterYSize
    z = ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
    ds = None
    valid = np.isfinite(z)
    before = int(valid.sum())

    valid = _apply_hull(valid, RGB_RECON, gt, W, H, proj, "DSM")
    after = int(valid.sum())
    print(
        f"DSM: válidos antes={before:,} ({100 * before / valid.size:.1f}%) "
        f"después={after:,} ({100 * after / valid.size:.1f}%)  "
        f"recortado={100 * (before - after) / max(before, 1):.2f}%"
    )

    out = np.where(valid, z, np.nan).astype(np.float32)
    os.makedirs(os.path.dirname(DSM_PATH) or ".", exist_ok=True)
    tmp_dsm = f"{DSM_PATH}.tmp.{os.getpid()}.tif"
    o = None
    try:
        drv = gdal.GetDriverByName("GTiff")
        o = drv.Create(tmp_dsm, W, H, 1, gdal.GDT_Float32, ["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_NEEDED"])
        o.SetGeoTransform(gt)
        o.SetProjection(proj)
        o.GetRasterBand(1).WriteArray(out)
        o.GetRasterBand(1).SetNoDataValue(float("nan"))
        o.FlushCache()
        o = None
        safe_chmod(tmp_dsm, 0o666)
        os.replace(tmp_dsm, DSM_PATH)
    finally:
        o = None
        if os.path.exists(tmp_dsm):
            try:
                os.unlink(tmp_dsm)
            except OSError:
                pass
    print(f"✅ {DSM_PATH}")


if __name__ == "__main__":
    # Los cuatro productos, en el mismo orden que el entrypoint. trim_dsm() va
    # después de trim_rgb() porque comparten RGB_RECON; cada uno sale solo si
    # su ortomosaico no existe.
    trim_rgb()
    trim_dsm()
    trim_thermal_native()
    trim_multispectral()
