#!/usr/bin/env python3
"""
Backend web de RAPTOR: subida de fotos crudas + selección de sensores/modo
+ progreso en vivo + geovisor, todo en un solo proceso.

No reimplementa nada del pipeline — reusa tal cual core/scan.py y
core/runner.py (activate_mission, PipelineRun, parse_progress_events), que ya
corren docker/entrypoint.sh como subprocess y exponen progreso estructurado
(ver PROGRESS_FILE en scripts/progress.py). core/ es el orquestador del
pipeline y no tiene UI propia.

Los tres sensores son OPCIONALES e independientes: se puede volar solo el
M3T/H20T (RGB+térmico), solo el M3M (multiespectral) o los dos. El modo se
deriva de qué se subió + qué eligió el usuario, y se VALIDA acá antes de
lanzar el pipeline: una misión que no puede terminar bien tiene que fallar
en el formulario (en segundos, corregible ahí mismo) y no 40 minutos después
adentro de ODM.

Solo UNA misión corre a la vez (activate_mission() redirige
processing/outputs/preprocessing/geovisor/tiles vía symlinks — dos corridas
simultáneas se pisarían).

Uso:
  python3 -m webapp.main [puerto]
"""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import html as html_lib
import json
import math
import os
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.params import Param as _FastAPIParam
from pydantic.fields import FieldInfo as _PydanticFieldInfo
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

try:
    from osgeo import gdal, ogr, osr

    gdal.UseExceptions()
except ImportError:
    gdal = None
    ogr = None
    osr = None
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import scan as core_scan
from core import thermal_sensors
from core.config import (
    RaptorConfig,
    apply_config_tool_env,
    config_file_path,
    default_cache_dir,
    default_runs_dir,
    load_config,
    save_config,
)
from core.odm_native import probe_odm_native
from core.platform_utils import (
    check_free_disk_bytes,
    is_unc_path,
    is_windows,
    is_within_root,
    native_subprocess_env,
    resolve_dji_irp,
    resolve_exiftool_bin,
    resolve_pdal_bin,
    resolve_zenith_bin,
    runtime_mode,
)
from core.runner import PipelineRun, activate_mission, deactivate_mission, normalize_mode, parse_progress_events
from core.scan import RUNS_ROOT, sanitize_mission_name, scan_existing_runs
from core.sources import (
    add_linked_folder,
    clear_linked_folders,
    disambiguate_virtual_paths,
    iter_source_files as iter_source_pairs,
    load_linked_folders,
    remove_linked_folder,
)
from core.thermal_params import resolve_thermal_params

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from hardware import detect_hardware  # noqa: E402 — diagnóstico de hardware/GPU/RAM
from hardware import estimate_message  # noqa: E402 — mensaje de calidad del formulario
from hardware import preset as hw_preset  # noqa: E402 — valida el nombre del preset
from export_products import CATALOG as EXPORT_CATALOG  # noqa: E402 — misma fuente que export_products.py
from export_products import parse_vertical_datum  # noqa: E402
from gcp_utils import (  # noqa: E402 — SSOT validación/resumen/guardas GCP
    MAX_GCP_BYTES,
    inspect_vertical_products,
    load_gcp_summary,
    normalize_on_insufficient,
    normalize_vertical_datum,
    validate_gcp_for_mission,
    validate_gcp_text,
)

_DEFAULT_APP_DIR = "/app" if Path("/app/geovisor").is_dir() else str(Path(__file__).resolve().parent.parent)
APP_DIR = Path(os.environ.get("RAPTOR_APP_DIR", _DEFAULT_APP_DIR))
STATIC_DIR = Path(__file__).resolve().parent / "static"
GEOVISOR_DIR = APP_DIR / "geovisor"

UPLOAD_KINDS = ("rgb_thermal", "multispectral")
VALID_MODES = ("2.5d", "3d", "thermal-convert")

# Allowlist estricta de extensiones aceptadas por POST /api/upload (S3).
# Rechaza ejecutables/scripts (.exe, .dll, .so, .bat, .cmd, .ps1, .sh, .py, .vbs, .msi) y dotfiles.
ALLOWED_UPLOAD_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".tif",
        ".tiff",
        ".png",
        ".dng",
        ".mrk",
        ".obs",
        ".nav",
        ".bin",
        ".rjpeg",
        ".txt",
        ".csv",
        ".json",
        ".geojson",
        ".xml",
        ".kml",
        ".kmz",
        ".prj",
        ".dbf",
        ".shp",
        ".shx",
        ".cpg",
        ".las",
        ".laz",
        ".copc",
        ".zip",
        ".yaml",
        ".yml",
    }
)

_ALLOWED_SETTINGS_KEYS = frozenset(
    {
        "runs_dir",
        "cache_dir",
        "export_dir",
        "import_roots",
        "odm_native_path",
        "dji_sdk_dir",
    }
)

_MISSION_SUBDIRS = ("processing", "outputs", "preprocessing", "data", "tiles")
_MISSION_EVIDENCE_DIRS = ("raw", "outputs", "processing", "preprocessing", "tiles")
_MISSION_EVIDENCE_FILES = ("progress.ndjson", "area_afectada_experto.geojson")

# Token de sesión para modo nativo (M7/O3). Tauri inyecta RAPTOR_SESSION_TOKEN;
# en modo CLI nativo se genera uno efímero por proceso con CSPRNG.
SESSION_TOKEN: str = os.environ.get("RAPTOR_SESSION_TOKEN", "").strip() or secrets.token_hex(32)

# Misión activa en memoria para aislamiento nativo sin symlinks globales (M2/M3).
_active_mission: str | None = None


def _session_token() -> str:
    env_tok = os.environ.get("RAPTOR_SESSION_TOKEN", "").strip()
    if env_tok:
        return env_tok
    return SESSION_TOKEN


# ── Exportación de la entrega ───────────────────────────────────────────
# Catálogo y formatos los define scripts/export_products.py; acá solo se
# valida lo que llega del formulario para poder devolver un error corregible
# ANTES de arrancar (mismo principio que _validate() para los sensores).
EXPORT_PRODUCTS = (
    "rgb",
    "thermal",
    "dsm",
    "multispectral",
    "indices",
    "classes",
    "confidence",
    "area",
    "flight_path",
    "gcps",
    "situation",
    "pointclouds",
)
EXPORT_RASTER_FORMATS = ("cog", "gtiff")
EXPORT_VECTOR_FORMATS = ("geojson", "gpkg", "shp", "kml")


# La entrega va al DISCO DEL HOST, no a una ruta interna del contenedor: un
# producto que muere con el contenedor no le sirve a nadie. El lanzador
# (./raptor webapp --export DIR) monta esa carpeta del host en EXPORT_MOUNT y
# pasa su ruta real en EXPORT_HOST_DIR, para que el formulario pueda mostrar y
# validar rutas que el usuario reconoce en su propio disco.
# EXPORT_MOUNT es configurable solo para poder probarlo sin escribir en /: en
# producción siempre es /export, que es donde monta el lanzador.
def _normalize_host_dir(v):
    """Normaliza rutas de host con `os.path.normpath` preservando raíces (`/` y `D:\\`)."""
    if not v:
        return ""
    text = str(v).strip()
    if not text:
        return ""
    return os.path.normpath(text)


def _relative_if_within(path_str: str, root_str: str) -> Path | None:
    """Devuelve `Path` relativo si `path_str` cae dentro de `root_str`, o `None`.

    Usa `core.platform_utils.is_within_root` para rechazar rutas UNC, manejar
    raíces de unidad Windows (`D:\\`) y evitar falsos positivos de prefijo o
    cruce de unidades (`D:` vs `E:`).
    """
    if not path_str or not root_str:
        return None
    if is_unc_path(path_str) or is_unc_path(root_str):
        return None
    if not is_within_root(path_str, root_str):
        return None
    try:
        p_res = Path(path_str).resolve()
        r_res = Path(root_str).resolve()
        return p_res.relative_to(r_res)
    except (OSError, ValueError, RuntimeError):
        return None


def _init_io_paths() -> tuple[str, str, str, str, list[str]]:
    env_exp_mount = os.environ.get("EXPORT_MOUNT")
    env_exp_host = os.environ.get("EXPORT_HOST_DIR")
    env_imp_mount = os.environ.get("IMPORT_MOUNT")
    env_imp_host = os.environ.get("IMPORT_HOST_DIR")

    if runtime_mode() == "native":
        try:
            cfg = load_config()
        except Exception:
            cfg = RaptorConfig()
        exp_host = _normalize_host_dir(env_exp_host if env_exp_host is not None else cfg.export_dir)
        exp_mount = _normalize_host_dir(env_exp_mount if env_exp_mount is not None else exp_host)
        if env_imp_host is not None:
            imp_host = _normalize_host_dir(env_imp_host)
            imp_mount = _normalize_host_dir(env_imp_mount if env_imp_mount is not None else imp_host)
            imp_roots = [imp_host] if imp_host else []
        else:
            imp_roots = [_normalize_host_dir(r) for r in cfg.import_roots if str(r or "").strip()]
            imp_host = imp_roots[0] if imp_roots else ""
            imp_mount = _normalize_host_dir(env_imp_mount if env_imp_mount is not None else imp_host)
        return exp_mount, exp_host, imp_mount, imp_host, imp_roots

    exp_mount = _normalize_host_dir(env_exp_mount if env_exp_mount is not None else "/export")
    exp_host = _normalize_host_dir(env_exp_host or "")
    imp_mount = _normalize_host_dir(env_imp_mount if env_imp_mount is not None else "/import")
    imp_host = _normalize_host_dir(env_imp_host or "")
    imp_roots = [imp_host] if imp_host else []
    return exp_mount, exp_host, imp_mount, imp_host, imp_roots


EXPORT_MOUNT, EXPORT_HOST_DIR, IMPORT_MOUNT, IMPORT_HOST_DIR, IMPORT_ROOTS = _init_io_paths()


def _apply_native_config(cfg: RaptorConfig) -> None:
    """Aplica en vivo `RaptorConfig` sobre las rutas efectivas en memoria."""
    global RUNS_ROOT, EXPORT_MOUNT, EXPORT_HOST_DIR, IMPORT_MOUNT, IMPORT_HOST_DIR, IMPORT_ROOTS

    runs_str = (cfg.runs_dir or "").strip() or str(default_runs_dir())
    new_runs = Path(runs_str)
    try:
        new_runs.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    RUNS_ROOT = new_runs
    core_scan.RUNS_ROOT = new_runs

    cache_str = (cfg.cache_dir or "").strip()
    if cache_str:
        try:
            Path(cache_str).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    exp_str = _normalize_host_dir(cfg.export_dir)
    if exp_str:
        try:
            Path(exp_str).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    EXPORT_HOST_DIR = exp_str
    EXPORT_MOUNT = exp_str

    imp_roots = [_normalize_host_dir(r) for r in (cfg.import_roots or []) if str(r or "").strip()]
    IMPORT_ROOTS = imp_roots
    IMPORT_HOST_DIR = imp_roots[0] if imp_roots else ""
    IMPORT_MOUNT = IMPORT_HOST_DIR


def _allowed_import_roots() -> list[str] | None:
    """Raíces de importación válidas para revalidar el manifiesto de fuentes."""
    roots: list[str] = []
    seen: set[str] = set()
    for raw in (IMPORT_MOUNT, IMPORT_HOST_DIR, *IMPORT_ROOTS):
        if not raw or is_unc_path(raw):
            continue
        norm = _normalize_host_dir(raw)
        key = os.path.normcase(norm)
        if key not in seen and os.path.isdir(norm):
            seen.add(key)
            roots.append(norm)
    return roots or None


def export_disponible():
    """La exportación solo se ofrece si hay una carpeta del host disponible."""
    return bool(EXPORT_HOST_DIR) and bool(EXPORT_MOUNT) and os.path.isdir(EXPORT_MOUNT)


def import_disponible():
    if bool(IMPORT_HOST_DIR) and bool(IMPORT_MOUNT) and os.path.isdir(IMPORT_MOUNT):
        return True
    if runtime_mode() == "native":
        return any(r and os.path.isdir(r) for r in IMPORT_ROOTS)
    return False


def import_host_a_contenedor(ruta_host):
    """Traduce una ruta del host (dentro de IMPORT_HOST_DIR o IMPORT_ROOTS) a su ruta
    local/contenedor. None si no hay carpeta disponible o la ruta cae fuera."""
    if not import_disponible():
        return None
    raw = str(ruta_host or "").strip()
    if not raw:
        if IMPORT_MOUNT and os.path.isdir(IMPORT_MOUNT):
            return IMPORT_MOUNT
        for r in IMPORT_ROOTS:
            if r and os.path.isdir(r):
                return r
        return None
    if is_unc_path(raw):
        return None

    if IMPORT_HOST_DIR and IMPORT_MOUNT:
        rel = _relative_if_within(raw, IMPORT_HOST_DIR)
        if rel is not None:
            return IMPORT_MOUNT if rel == Path(".") else os.path.join(IMPORT_MOUNT, str(rel))

    if runtime_mode() == "native":
        for root in IMPORT_ROOTS:
            if not root or not os.path.isdir(root):
                continue
            rel = _relative_if_within(raw, root)
            if rel is not None:
                return root if rel == Path(".") else os.path.join(root, str(rel))

    return None


def import_contenedor_a_host(ruta_cont):
    """Inversa de import_host_a_contenedor() para mostrar rutas del disco del usuario."""
    if not ruta_cont:
        return ruta_cont
    if not IMPORT_HOST_DIR or not IMPORT_MOUNT:
        return str(ruta_cont)
    rel = _relative_if_within(str(ruta_cont), IMPORT_MOUNT)
    if rel is not None:
        return IMPORT_HOST_DIR if rel == Path(".") else os.path.join(IMPORT_HOST_DIR, str(rel))
    return str(ruta_cont)


def host_a_contenedor(ruta_host):
    """Traduce una ruta del host a la ruta equivalente local/contenedor.

    Devuelve None si cae fuera de la carpeta de exportación configurada/montada.
    """
    if not export_disponible():
        return None
    raw = str(ruta_host or "").strip() or EXPORT_HOST_DIR
    if is_unc_path(raw):
        return None
    rel = _relative_if_within(raw, EXPORT_HOST_DIR)
    if rel is None:
        return None
    return EXPORT_MOUNT if rel == Path(".") else os.path.join(EXPORT_MOUNT, str(rel))


def _cleanup_stale_deletions(runs_root: Path) -> None:
    """Limpieza best-effort de carpetas `.borrando_*` residuales al arrancar."""
    if not runs_root.is_dir():
        return
    try:
        for entry in runs_root.iterdir():
            if entry.is_dir() and entry.name.startswith(".borrando_"):
                threading.Thread(
                    target=shutil.rmtree,
                    args=(entry,),
                    kwargs={"ignore_errors": True},
                    daemon=True,
                ).start()
    except OSError:
        pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _cleanup_stale_deletions(RUNS_ROOT)
    yield


app = FastAPI(title="RAPTOR UAV photogrammetric pipeline", lifespan=_lifespan)


# StaticFiles no manda Cache-Control — sin eso, el navegador puede quedarse
# con una copia vieja de app.js/index.html/style.css sin revalidar (pasó en
# la práctica: cambios reales en el servidor, "no veo cambios" del lado del
# usuario). "no-cache" NO es "sin caché" — el navegador SIGUE cacheando,
# pero tiene que revalidar con ETag/Last-Modified en cada carga; si el
# archivo no cambió, el servidor responde 304 y no reenvía el contenido, así
# que no cuesta ancho de banda de más.
#
# Los tiles PNG de geovisor/tiles ANTES llevaban un cache "fuerte" (1 año,
# immutable) bajo la premisa de que una corrida nunca los pisa in-place,
# siempre los regenera desde cero — falso: "Corregir y reintentar" sobre la
# MISMA misión reescribe los tiles en el MISMO path (mismo nombre de misión →
# misma carpeta geovisor/tiles), y con esa marca el navegador ni se molestaba
# en revalidar — se quedaba con el tile viejo (mosaico más recortado, de la
# corrida anterior) para siempre. Bug real, reportado en vivo durante un
# reintento. Ahora todo bajo /geovisor y /static usa el mismo "no-cache" que
# ya tenían app.js/index.html/style.css: sigue siendo barato (StaticFiles
# responde 304 con Last-Modified/ETag si el tile no cambió), pero un
# reintento que sí reescribe los tiles se ve reflejado sin que el usuario
# tenga que forzar un hard-refresh.
class NoCacheStaticMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith(("/geovisor", "/static")):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.add_middleware(NoCacheStaticMiddleware)

# Compresión HTTP. Sin esto se mandaban SIN comprimir, en cada carga, el
# app.js del geovisor (176 KB), su hoja de estilos (42 KB) y la página de la
# webapp (93 KB) — texto que comprime ~4x. En una laptop sobre localhost eso
# no se nota; en la tablet del puesto de mando, contra el hotspot del celular
# de alguien, sí.
#
# minimum_size deja pasar sin comprimir lo chico (donde el gasto de CPU no se
# paga) y, sobre todo, no toca los tiles: son PNG ya comprimidos, y el
# middleware los saltea solo porque no están en el rango de tipos de texto.
app.add_middleware(GZipMiddleware, minimum_size=1024)


# ── Seguridad nativa loopback / CSRF / token (M7, O2, O3) ────────────────
_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


def _is_valid_port_str(port_str: str) -> bool:
    if not port_str or not port_str.isdigit():
        return False
    val = int(port_str)
    return 1 <= val <= 65535


def _is_allowed_loopback_host(host_header: str) -> bool:
    """Valida el header HTTP `Host` contra loopback (`127.0.0.1`, `localhost`, `[::1]`).

    Acepta `testserver` únicamente cuando `RAPTOR_TESTING=1` está definido.
    """
    raw = (host_header or "").strip().lower()
    if not raw or any(ch in raw for ch in (" ", "\t", "/", "\\", "@", "\r", "\n")):
        return False

    testing = os.environ.get("RAPTOR_TESTING", "").strip() == "1"

    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return False
        host_part = raw[1:end]
        rest = raw[end + 1 :]
        if host_part != "::1":
            return False
        if not rest:
            return True
        if rest.startswith(":"):
            return _is_valid_port_str(rest[1:])
        return False

    if ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
        if not _is_valid_port_str(port_part):
            return False
    else:
        host_part = raw

    if host_part in ("127.0.0.1", "localhost"):
        return True
    if testing and host_part == "testserver":
        return True
    return False


def _is_allowed_loopback_origin(origin_header: str) -> bool:
    """Valida que `Origin` apunte a loopback (`127.0.0.1`, `localhost`, `::1`)."""
    raw = (origin_header or "").strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    if os.environ.get("RAPTOR_TESTING", "").strip() == "1" and hostname == "testserver":
        return True
    return False


class NativeSecurityMiddleware(BaseHTTPMiddleware):
    """Protección loopback, anti-CSRF y token de sesión activa solo en modo nativo."""

    async def dispatch(self, request: Request, call_next):
        if runtime_mode() != "native":
            return await call_next(request)

        host_hdr = request.headers.get("host", "")
        if not _is_allowed_loopback_host(host_hdr):
            return JSONResponse(status_code=403, content={"detail": "Host header not allowed in native mode"})

        if request.method.upper() in _MUTATING_METHODS:
            sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if sfs == "cross-site":
                return JSONResponse(status_code=403, content={"detail": "Cross-site request rejected"})

            origin = (request.headers.get("origin") or "").strip()
            if origin and not _is_allowed_loopback_origin(origin):
                return JSONResponse(status_code=403, content={"detail": "Origin not allowed in native mode"})

            provided = (request.headers.get("x-raptor-token") or "").strip()
            expected = _session_token()
            if not provided or not hmac.compare_digest(provided, expected):
                return JSONResponse(status_code=403, content={"detail": "Missing or invalid X-Raptor-Token"})

        return await call_next(request)


app.add_middleware(NativeSecurityMiddleware)


def _inject_raptor_token_meta(html_text: str) -> str:
    """Inyecta `<meta name="raptor-token" content="...">` en HTML servido en modo nativo (O3)."""
    if runtime_mode() != "native":
        return html_text
    tok = html_lib.escape(_session_token(), quote=True)
    meta_tag = f'<meta name="raptor-token" content="{tok}">'
    low = html_text.lower()
    idx = low.find("<head>")
    if idx >= 0:
        insert_at = idx + len("<head>")
        return html_text[:insert_at] + "\n" + meta_tag + html_text[insert_at:]
    idx_close = low.find("</head>")
    if idx_close >= 0:
        return html_text[:idx_close] + meta_tag + "\n" + html_text[idx_close:]
    return meta_tag + "\n" + html_text


# ── Clasificación de archivos crudos ────────────────────────────────────
# Los mismos sufijos que busca docker/setup-data.sh recursivamente. Se
# clasifica acá para poder decirle al usuario QUÉ subió realmente (y qué le
# falta) antes de arrancar, en vez de que se entere por un error de ODM.
MS_BANDS = ("G", "R", "RE", "NIR")
_THERMAL_HEADER_CACHE_MAX = 50_000
_THERMAL_HEADER_CACHE: dict[tuple[str, int, int], bool] = {}


def _is_thermal_cached(full_path: str) -> bool:
    try:
        st = os.stat(full_path)
    except OSError:
        return False
    key = (str(full_path), st.st_size, st.st_mtime_ns)
    cached = _THERMAL_HEADER_CACHE.get(key)
    if cached is not None:
        return cached
    result = bool(thermal_sensors.is_thermal_image(full_path))
    if len(_THERMAL_HEADER_CACHE) >= _THERMAL_HEADER_CACHE_MAX:
        _THERMAL_HEADER_CACHE.clear()
    _THERMAL_HEADER_CACHE[key] = result
    return result


def classify_files(names, base_dir=None):
    counts = {"rgb": 0, "thermal": 0, "ms": 0, "dband": 0, "otros": 0}
    # Por banda además del total: ODM necesita las 4 de CADA captura, así que
    # el total por sí solo no dice si el vuelo está completo (ver
    # _incomplete_captures).
    counts["ms_bands"] = {b: 0 for b in MS_BANDS}
    non_dirp = thermal_sensors.non_dirp_enabled()
    base_dir_str = str(base_dir) if base_dir is not None else ""
    virtual_names: list[str] = []
    for item in names:
        if isinstance(item, tuple) and len(item) == 2:
            vrel, rpath = str(item[0]), item[1]
            real_path_str = str(rpath) if rpath is not None else ""
        else:
            vrel = str(item)
            real_path_str = os.path.join(base_dir_str, vrel) if base_dir is not None else ""
        virtual_names.append(vrel)

        bname = os.path.basename(vrel)
        u = bname.upper()
        stem, dot, _ext = u.rpartition(".")
        if dot and stem.endswith("_MASK"):
            counts["otros"] += 1
        elif u.endswith(("_T.JPG", "_T.JPEG", "_T.TIF", "_T.TIFF")):
            counts["thermal"] += 1
        elif "_MS_" in u and u.endswith((".TIF", ".TIFF")):
            counts["ms"] += 1
            banda = u.rsplit("_MS_", 1)[1].split(".")[0]
            if banda in counts["ms_bands"]:
                counts["ms_bands"][banda] += 1
        elif u.endswith(("_D.JPG", "_D.JPEG")):
            counts["dband"] += 1
        elif u.endswith(("_V.JPG", "_V.JPEG", "_W.JPG", "_W.JPEG", "_Z.JPG", "_Z.JPEG")):
            counts["rgb"] += 1
        elif u.endswith((".JPG", ".JPEG", ".TIF", ".TIFF")):
            if non_dirp and real_path_str and _is_thermal_cached(real_path_str):
                counts["thermal"] += 1
            else:
                counts["rgb"] += 1
        elif u.endswith(".PNG"):
            counts["rgb"] += 1
        else:
            counts["otros"] += 1
    counts["total"] = sum(counts[k] for k in ("rgb", "thermal", "ms", "dband", "otros"))
    counts["incompletas"] = _incomplete_captures(virtual_names) if counts["ms"] else []
    return counts


def _incomplete_captures(names):
    """Capturas multiespectrales a las que les falta alguna banda.

    Devuelve [(prefijo, bandas_presentes)] ordenado. ODM empareja las 4 bandas
    de cada captura por nombre y aborta si a alguna le falta su compañera —
    pero recién dentro de compute_band_maps(), o sea después del SfM completo y
    con un mensaje genérico sobre CaptureUUID. Detectarlo acá cuesta
    milisegundos y evita perder una hora de procesamiento.
    """
    capturas = {}
    for n in names:
        u = os.path.basename(n).upper()
        if "_MS_" not in u or not u.endswith(".TIF"):
            continue
        prefijo, banda = u.rsplit("_MS_", 1)
        banda = banda[:-4]
        if banda in MS_BANDS:
            capturas.setdefault(prefijo, set()).add(banda)
    return sorted((p, sorted(b)) for p, b in capturas.items() if len(b) != len(MS_BANDS))


def _mission_source_pairs(
    dest_dir: Path,
    mission_dir: Path | None = None,
    kind: str | None = None,
) -> list[tuple[str, Path]]:
    """Devuelve pares `(virtual_rel, real_path)` desde `raw/<kind>/`, symlinks y manifiesto externo."""
    if mission_dir is None and kind is None and dest_dir.parent.name == "raw":
        mission_dir = dest_dir.parent.parent
        kind = dest_dir.name
    return iter_source_pairs(
        dest_dir,
        mission_dir=mission_dir,
        kind=kind,
        allowed_roots=_allowed_import_roots(),
    )


def _classify_mission_kind(mission_dir: Path, kind: str) -> dict:
    """Clasifica archivos de `raw/<kind>` + manifiesto externo leyendo `real_path` directamente (O4)."""
    pairs = _mission_source_pairs(mission_dir / "raw" / kind, mission_dir=mission_dir, kind=kind)
    return classify_files(pairs)


def _listdir_names(d: Path):
    """Rutas virtuales POSIX bajo `d` (+ manifiesto externo si aplica) vía `core.sources`."""
    return [vrel for vrel, _rpath in _mission_source_pairs(d)]


def _link_one_folder(dest_dir: Path, src_root: str) -> str:
    """Agrega UNA carpeta fuente como symlink adentro de dest_dir, con
    nombre libre de colisión. Si src_root ya estaba agregada (mismo destino
    real, aunque bajo otro nombre), no duplica — devuelve la entrada
    existente tal cual."""
    real_src = os.path.realpath(src_root)
    for entry in dest_dir.iterdir():
        if entry.is_symlink() and os.path.realpath(entry) == real_src:
            return entry.name
    base = Path(src_root).name or "carpeta"
    name, i = base, 2
    while (dest_dir / name).exists():
        name = f"{base}-{i}"
        i += 1
    os.symlink(src_root, dest_dir / name)
    return name


def _add_import_folder(
    dest_dir: Path,
    src_root: str,
    *,
    mission_dir: Path | None = None,
    kind: str | None = None,
) -> str:
    """Agrega `src_root` a `raw/<kind>/` intentando `os.symlink` primero y cayendo
    al manifiesto externo `raw/linked_<kind>.json` ante `OSError` o `RAPTOR_LINK_MANIFEST=1`."""
    if mission_dir is None and kind is None and dest_dir.parent.name == "raw":
        mission_dir = dest_dir.parent.parent
        kind = dest_dir.name

    force_manifest = os.environ.get("RAPTOR_LINK_MANIFEST", "").strip() == "1"
    if force_manifest and mission_dir is not None and kind is not None:
        entry = add_linked_folder(
            mission_dir,
            kind,
            Path(src_root).name or "carpeta",
            src_root,
            allowed_roots=_allowed_import_roots(),
        )
        return entry["name"]

    try:
        if dest_dir.is_symlink():
            old_target = os.readlink(dest_dir)
            dest_dir.unlink()
            dest_dir.mkdir(parents=True)
            _link_one_folder(dest_dir, old_target)
        dest_dir.mkdir(parents=True, exist_ok=True)
        return _link_one_folder(dest_dir, src_root)
    except OSError:
        if mission_dir is None or kind is None:
            raise
        entry = add_linked_folder(
            mission_dir,
            kind,
            Path(src_root).name or "carpeta",
            src_root,
            allowed_roots=_allowed_import_roots(),
        )
        return entry["name"]


def _imported_folders(
    dest_dir: Path,
    *,
    mission_dir: Path | None = None,
    kind: str | None = None,
):
    """Carpetas fuente ya agregadas a `raw/<kind>/` (symlinks + manifiesto externo)."""
    if mission_dir is None and kind is None and dest_dir.parent.name == "raw":
        mission_dir = dest_dir.parent.parent
        kind = dest_dir.name

    out: list[dict[str, str]] = []
    seen_names: set[str] = set()

    if dest_dir.is_dir() and not dest_dir.is_symlink():
        try:
            for entry in dest_dir.iterdir():
                if entry.is_symlink():
                    seen_names.add(entry.name.lower())
                    out.append({"name": entry.name, "host_path": import_contenedor_a_host(os.path.realpath(entry))})
        except OSError:
            pass

    if mission_dir is not None and kind is not None:
        for item in load_linked_folders(mission_dir, kind, allowed_roots=_allowed_import_roots()):
            if item["name"].lower() in seen_names:
                continue
            seen_names.add(item["name"].lower())
            out.append({"name": item["name"], "host_path": import_contenedor_a_host(item["path"])})

    return sorted(out, key=lambda e: e["name"].lower())


# ── Estado de la corrida activa (una sola a la vez, ver docstring) ─────────
class RunState:
    # Con las barras de progreso partidas por `\r` (ver runner.read_output)
    # el log son miles de redibujos: se guarda una ventana, no todo.
    MAX_LOG = 4000

    def __init__(self, mission_name, mission_dir, run_obj, mode, has_ms, dband=False, has_rgb=True, has_thermal=True):
        self.mission_name = mission_name
        self.mission_dir = mission_dir
        self.run = run_obj
        self.mode = mode
        self.has_ms = has_ms
        self.dband = dband
        self.has_rgb = has_rgb
        self.has_thermal = has_thermal
        self.log_lines = []
        self.log_dropped = 0  # cuántas se descartaron por la ventana
        self.done = False
        self.returncode = None
        self.error = None
        # Reloj del SERVIDOR: el cronómetro de la UI se calcula contra esto,
        # así recargar la página no lo reinicia desde cero.
        self.started_at = time.time()
        self.finished_at = None

    @property
    def log_total(self):
        """Índice absoluto de líneas emitidas (incluidas las descartadas)."""
        return self.log_dropped + len(self.log_lines)

    def _append(self, line):
        self.log_lines.append(line)
        excess = len(self.log_lines) - self.MAX_LOG
        if excess > 0:
            del self.log_lines[:excess]
            self.log_dropped += excess

    async def consume(self):
        # try/finally: pase lo que pase acá adentro, `done` TIENE que quedar
        # marcado. Cuando una excepción escapaba de este método (ver el
        # ValueError de readline en runner.py) el proceso terminaba bien pero
        # la UI se quedaba esperando un `done` que ya nunca iba a llegar.
        try:
            async for line in self.run.read_output():
                self._append(line)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self._append(f"[webapp] error leyendo la salida del pipeline: {self.error}")
        finally:
            # wait() explícito: si read_output() abortó, nadie cosechó el
            # proceso todavía y `returncode` seguiría en None (la UI no
            # podría distinguir éxito de fallo).
            try:
                self.returncode = await self.run.wait()
            except Exception:
                self.returncode = self.run.returncode
            self.finished_at = time.time()
            self.done = True

    def elapsed(self):
        return (self.finished_at or time.time()) - self.started_at


# Se conserva DESPUÉS de terminar (no se limpia): es lo que permite volver a
# la pantalla de progreso —o al log de error— tras recargar el navegador, en
# vez de perder el motivo de la falla y tener que rearrancar a ciegas.
_state: RunState | None = None
_start_lock = asyncio.Lock()


def _mission_dir(name, create=False):
    """(nombre saneado, directorio) de una misión.

    `create` SOLO en los endpoints que realmente reciben datos (upload/start).
    Un GET de lectura —/status, /sample, /view— sobre un nombre inexistente no
    debe crear nada: el directorio quedaría como una misión fantasma vacía en
    la lista del selector."""
    safe = sanitize_mission_name(name)
    d = RUNS_ROOT / safe
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return safe, d


def _running_mission():
    """Nombre de la misión que está procesándose AHORA, o None."""
    return _state.mission_name if (_state and not _state.done) else None


def _refuse_if_other_mission_running(safe):
    """Rechaza activar una misión DISTINTA de la que está procesándose.

    activate_mission() redirige processing/outputs/preprocessing/geovisor/tiles
    por symlink (ver core/runner.py) — es un estado GLOBAL del contenedor, no
    algo por pestaña. Sin esta guarda, abrir el geovisor de una misión vieja
    mientras otra está corriendo mueve esos symlinks debajo del pipeline en
    curso, que sigue escribiendo tan tranquilo en el directorio equivocado: los
    productos de la misión que corre terminan mezclados dentro de la misión que
    se abrió para mirar, con un simple clic en el selector.

    Todos los endpoints que tocan los symlinks o los archivos de una misión
    (/activate, /view, /clear-uploads, DELETE) tienen que protegerse igual."""
    running = _running_mission()
    if running is not None and running != safe:
        raise HTTPException(
            409,
            f"«{running}» está procesándose ahora mismo. Abrir otra misión "
            f"redirigiría los directorios de trabajo del pipeline en curso "
            f"y mezclaría los productos de las dos. Espera a que termine.",
        )


def _sample_raster(path: Path, lat: float, lon: float, band_idx: int = 1):
    """Lee UN valor de un GeoTIFF en (lat, lon) WGS84 — para la ficha 'qué
    significa este punto' del geovisor. None si el archivo no existe, el
    punto cae fuera del raster o es nodata — nunca se inventa un valor."""
    if gdal is None or not path.is_file():
        return None
    ds = None
    try:
        ds = gdal.Open(str(path))
        if ds is None:
            return None
        gt = ds.GetGeoTransform()
        if gt is None:
            return None
        inv = gdal.InvGeoTransform(gt)
        if inv is None:
            return None
        proj = ds.GetProjection()
        if not proj:
            return None
        raster_srs = osr.SpatialReference(wkt=proj)
        wgs84 = osr.SpatialReference()
        wgs84.ImportFromEPSG(4326)
        wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        mx, my, _ = osr.CoordinateTransformation(wgs84, raster_srs).TransformPoint(lon, lat)
        px, py = (int(v) for v in gdal.ApplyGeoTransform(inv, mx, my))
        if px < 0 or py < 0 or px >= ds.RasterXSize or py >= ds.RasterYSize:
            return None
        band = ds.GetRasterBand(band_idx)
        if band is None:
            return None
        arr = band.ReadAsArray(px, py, 1, 1)
        if arr is None:
            return None
        v = float(arr[0, 0])
        nodata = band.GetNoDataValue()
        if (nodata is not None and abs(v - nodata) < 1e-6) or not math.isfinite(v):
            return None
        return v
    except Exception:
        return None
    finally:
        ds = None


# Umbral de "misma zona": dos misiones cuyo centro cae a menos de esta
# distancia se consideran el mismo incidente/predio capturado en fechas
# distintas — es lo único que habilita el comparador Antes/Después en el
# geovisor (con una sola captura no hay nada que comparar). 400m cubre el
# tamaño típico de un vuelo de esta escala (decenas de hectáreas) sin
# confundir dos incendios cercanos pero distintos.
SAME_LOCATION_M = 400


def _mission_center(mission_dir: Path):
    bounds_path = mission_dir / "tiles" / "bounds.json"
    if not bounds_path.is_file():
        return None
    try:
        b = json.loads(bounds_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    c = b.get("center")
    return tuple(c) if c and len(c) == 2 else None


def _haversine_m(p1, p2):
    r = 6371000.0
    lat1, lon1, lat2, lon2 = map(math.radians, (p1[0], p1[1], p2[0], p2[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _related_missions(safe_name: str, mission_dir: Path):
    """Otras misiones (terminadas, con bounds.json) cuyo centro cae dentro
    de SAME_LOCATION_M de esta — candidatas para el comparador temporal."""
    center = _mission_center(mission_dir)
    if center is None:
        return []
    out = []
    for run in scan_existing_runs():
        if run.name == safe_name or not run.has_tiles:
            continue
        other_center = _mission_center(run.path)
        if other_center is None or _haversine_m(center, other_center) > SAME_LOCATION_M:
            continue
        captura = None
        situation_path = run.path / "outputs" / "situation.json"
        if situation_path.is_file():
            try:
                captura = json.loads(situation_path.read_text(encoding="utf-8")).get("captura")
            except (OSError, json.JSONDecodeError):
                pass
        out.append({"name": run.name, "captura": captura})
    out.sort(key=lambda m: m["captura"] or "")
    return out


def _odm_projects(mission_dir: Path):
    """Proyectos ODM ya reconstruidos de esta misión (lo caro: SfM+MVS) — solo
    informativo para el status de la misión. Ya NO hay un toggle "reusar ODM"
    (SKIP_ODM) del lado de la webapp: ese interruptor era GLOBAL (saltaba las
    TRES reconstrucciones a la vez, no sensor por sensor) y, peor, se ofrecía
    en base a que `reconstruction.json` existiera — que solo confirma que el
    SfM terminó, no que la reconstrucción llegó al ortomosaico final. Un
    sensor con SfM/MVS/malla ya hechos pero que se cortó en texturizado (visto
    en vivo: multiespectral falló en mvs_texturing) igual se ofrecía como
    'reusable', y reusarlo saltaba ODM entero e iba directo al recorte, que
    fallaba al toque por no encontrar el ortomosaico. Ahora start_mission()
    siempre invoca ODM (SKIP_ODM=0): el propio run.py resuelve esto solo,
    etapa por etapa — lo que ya está completo lo saltea rápido, lo que no,
    lo retoma o lo hace de cero — sin que el usuario tenga que juzgar de
    antemano qué tan completo quedó cada sensor."""
    proc = mission_dir / "processing"
    found = {}
    for key, sub in (
        ("rgb", "rgb_odm"),
        ("thermal", "thermal_native_odm"),
        ("multispectral", "multispectral_odm"),
        ("dband", "dband_odm"),
    ):
        d = proc / sub
        found[key] = (d / "opensfm" / "reconstruction.json").exists()
    return found


# ── Puntos de control terrestre (GCP) por misión ─────────────────────────
# Se almacenan en `raw/gcp_list.txt` y `raw/gcp_meta.json`, fuera de
# `raw/rgb_thermal/` y `raw/multispectral/` para que el escaneo de fotos
# nunca los mezcle ni los cuente como imágenes.
def _gcp_paths(mission_dir: Path) -> tuple[Path, Path]:
    raw_dir = mission_dir / "raw"
    return raw_dir / "gcp_list.txt", raw_dir / "gcp_meta.json"


def _read_gcp_vertical_datum(mission_dir: Path) -> str:
    _gcp_path, meta_path = _gcp_paths(mission_dir)
    if not meta_path.is_file():
        return "unspecified"
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return normalize_vertical_datum(data.get("vertical_datum"))
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return "unspecified"


def _disambiguate_sensor_paths(
    entries: list[tuple[str, Path]] | list[Path],
    root_dir: Path | None = None,
) -> tuple[list[str], Path | None]:
    """Desambigua colisiones de basename usando `core.sources.disambiguate_virtual_paths`
    sin llamar a `os.path.relpath` entre unidades Windows."""
    if not entries:
        return [], None
    pairs: list[tuple[str, Path]] = []
    for item in entries:
        if isinstance(item, tuple) and len(item) == 2:
            pairs.append((str(item[0]), Path(item[1])))
        else:
            p = Path(item)
            vrel = p.name
            if root_dir is not None and is_within_root(p, root_dir):
                try:
                    vrel = p.resolve().relative_to(root_dir.resolve()).as_posix()
                except (OSError, ValueError):
                    vrel = p.name
            pairs.append((vrel, p))

    ordered_pairs = sorted(pairs, key=lambda pair: (pair[0].lower(), pair[0]))
    mapping = disambiguate_virtual_paths(ordered_pairs)
    names = [mapping[rpath] for _vrel, rpath in ordered_pairs]
    has_collision = any(mapping[rpath] != rpath.name for _vrel, rpath in ordered_pairs)
    common_dir: Path | None = None
    if not has_collision:
        parents = {rpath.parent for _vrel, rpath in ordered_pairs}
        if len(parents) == 1:
            common_dir = next(iter(parents))
    return names, common_dir


def _mission_sensor_files(
    mission_dir: Path, include_ms: bool = True, include_dband: bool = True
) -> tuple[dict[str, list[str]], dict[str, Path]]:
    """Lista los archivos fuente de cada sensor activo de la misión aplicando
    `core.sources.iter_source_files` (symlinks + manifiesto externo) y clasificación térmica real."""
    rgb_pairs: list[tuple[str, Path]] = []
    thermal_pairs: list[tuple[str, Path]] = []
    ms_pairs: list[tuple[str, Path]] = []
    dband_pairs: list[tuple[str, Path]] = []

    rt_dir = mission_dir / "raw" / "rgb_thermal"
    rt_source = _mission_source_pairs(rt_dir, mission_dir=mission_dir, kind="rgb_thermal")
    if rt_source:
        check_non_dirp = thermal_sensors.non_dirp_enabled()
        for vrel, p in rt_source:
            u = p.name.upper()
            stem, dot, _ext = u.rpartition(".")
            if dot and stem.endswith("_MASK"):
                continue
            if u.endswith(("_T.JPG", "_T.JPEG", "_T.TIF", "_T.TIFF")):
                thermal_pairs.append((vrel, p))
            elif ("_MS_" in u and u.endswith((".TIF", ".TIFF"))) or u.endswith(("_D.JPG", "_D.JPEG")):
                continue
            elif u.endswith(("_V.JPG", "_V.JPEG", "_W.JPG", "_W.JPEG", "_Z.JPG", "_Z.JPEG")):
                rgb_pairs.append((vrel, p))
            elif u.endswith((".JPG", ".JPEG", ".TIF", ".TIFF")):
                if check_non_dirp and _is_thermal_cached(str(p)):
                    thermal_pairs.append((vrel, p))
                else:
                    rgb_pairs.append((vrel, p))
            elif u.endswith(".PNG"):
                rgb_pairs.append((vrel, p))

    ms_dir = mission_dir / "raw" / "multispectral"
    if include_ms:
        for vrel, p in _mission_source_pairs(ms_dir, mission_dir=mission_dir, kind="multispectral"):
            u = p.name.upper()
            stem, dot, _ext = u.rpartition(".")
            if dot and stem.endswith("_MASK"):
                continue
            if "_MS_" in u and u.endswith((".TIF", ".TIFF")):
                ms_pairs.append((vrel, p))
            elif include_dband and u.endswith(("_D.JPG", "_D.JPEG")):
                dband_pairs.append((vrel, p))

    sensor_files: dict[str, list[str]] = {}
    sensor_dirs: dict[str, Path] = {}
    for sensor, pairs, root_dir in (
        ("rgb", rgb_pairs, rt_dir),
        ("thermal", thermal_pairs, rt_dir),
        ("multispectral", ms_pairs, ms_dir),
        ("dband", dband_pairs, ms_dir),
    ):
        if not pairs:
            continue
        names, common_dir = _disambiguate_sensor_paths(pairs, root_dir)
        sensor_files[sensor] = names
        if common_dir is not None:
            sensor_dirs[sensor] = common_dir
    return sensor_files, sensor_dirs


def _serialize_gcp_validation(raw_val: dict) -> dict:
    """Compacta el reporte de `validate_gcp_for_mission()` para respuestas JSON."""
    parsed = raw_val.get("parsed") or {}
    sensors_compact = {}
    for s, ev in (raw_val.get("sensors") or {}).items():
        sensors_compact[s] = {
            "sensor": ev.get("sensor", s),
            "status": ev.get("status"),
            "can_include": bool(ev.get("can_include")),
            "errors": list(ev.get("errors") or []),
            "warnings": list(ev.get("warnings") or []),
            "insufficient_reasons": list(ev.get("insufficient_reasons") or []),
            "primary_band": ev.get("primary_band"),
            "remapped": [list(pair) for pair in (ev.get("remapped") or [])],
            "collisions": dict(ev.get("collisions") or {}),
            "matched_observations": int(ev.get("matched_observations") or 0),
            "matched_images_count": len(ev.get("matched_images") or []),
            "unique_matched_points": int(ev.get("unique_matched_points") or 0),
            "triangulable_points": int(ev.get("triangulable_points") or 0),
            "single_obs_points": int(ev.get("single_obs_points") or 0),
            "collinear": bool(ev.get("collinear")),
            "eigenvalue_ratio": ev.get("eigenvalue_ratio"),
        }
    return {
        "ok": bool(raw_val.get("ok")),
        "syntax_ok": bool(raw_val.get("syntax_ok")),
        "errors": list(raw_val.get("errors") or []),
        "warnings": list(raw_val.get("warnings") or []),
        "crs": raw_val.get("crs"),
        "unique_points": int(parsed.get("unique_points") or 0),
        "observations": int(parsed.get("observations") or 0),
        "sensors": sensors_compact,
        "ok_sensors": list(raw_val.get("ok_sensors") or []),
        "insufficient_sensors": list(raw_val.get("insufficient_sensors") or []),
        "includible_insufficient_sensors": list(raw_val.get("includible_insufficient_sensors") or []),
        "non_includible_insufficient_sensors": list(raw_val.get("non_includible_insufficient_sensors") or []),
        "error_sensors": list(raw_val.get("error_sensors") or []),
        "none_sensors": list(raw_val.get("none_sensors") or []),
        "unmatched_filenames": list(raw_val.get("unmatched_filenames") or []),
        "total_matched_entries": int(raw_val.get("total_matched_entries") or 0),
        "needs_decision": bool(raw_val.get("needs_decision")),
        "can_force_include": bool(raw_val.get("can_force_include")),
    }


def _mission_gcp_status(mission_dir: Path, include_ms: bool = True, include_dband: bool = True) -> dict:
    gcp_path, _meta_path = _gcp_paths(mission_dir)
    attached = gcp_path.is_file()
    vdatum = _read_gcp_vertical_datum(mission_dir)
    validation = None
    if attached:
        sensor_files, sensor_dirs = _mission_sensor_files(
            mission_dir, include_ms=include_ms, include_dband=include_dband
        )
        validation = _serialize_gcp_validation(
            validate_gcp_for_mission(gcp_path, sensor_files, sensor_dirs=sensor_dirs)
        )
    summary = load_gcp_summary(mission_dir / "outputs")
    vcheck = inspect_vertical_products(mission_dir / "outputs")
    return {
        "attached": attached,
        "filename": "gcp_list.txt" if attached else None,
        "vertical_datum": vdatum,
        "validation": validation,
        "summary": summary,
        "blocks_geoid": vcheck["blocks_geoid"],
        "blocks_geoid_reason": vcheck["reason"],
        "blocked_products": vcheck["blocked_products"],
    }


def _gcp_summary_rmse_xyz(summary: dict | None) -> tuple[bool, float | None]:
    if not isinstance(summary, dict) or not summary.get("enabled"):
        return False, None
    applied = summary.get("applied_sensors")
    if not isinstance(applied, list) or not applied:
        return False, None
    sensors_map = summary.get("sensors")
    if not isinstance(sensors_map, dict):
        return True, None
    first_sensor = "rgb" if "rgb" in applied else applied[0]
    s_info = sensors_map.get(first_sensor)
    if not isinstance(s_info, dict):
        return True, None
    rmse_obj = s_info.get("rmse") or s_info.get("rmse_m")
    if isinstance(rmse_obj, dict) and rmse_obj.get("xyz") is not None:
        try:
            val = float(rmse_obj["xyz"])
            if math.isfinite(val):
                return True, val
        except (TypeError, ValueError):
            pass
    return True, None


# ── Landing + páginas estáticas de la webapp (no confundir con geovisor/) ──
# index.html es un archivo estático que no cambia durante la vida del
# proceso: se cachea en memoria contra su mtime (si el archivo se edita en
# caliente, la próxima request lo recarga — sin invalidación manual).
_INDEX_CACHE = {"mtime": None, "html": None}


@app.get("/", response_class=HTMLResponse)
def index():
    p = STATIC_DIR / "index.html"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return "index.html no encontrado"
    if _INDEX_CACHE["mtime"] != mtime:
        _INDEX_CACHE["html"] = p.read_text(encoding="utf-8")
        _INDEX_CACHE["mtime"] = mtime
    return _inject_raptor_token_meta(_INDEX_CACHE["html"])


def _run_ok_from_disk(mission_dir):
    """True/False según outputs/run_summary.json — docker/entrypoint.sh lo
    escribe SIEMPRE al terminar una corrida, incluso si falló (trap
    resumen_al_salir). Es la fuente que sobrevive a que el contenedor se
    reinicie (redeploy): _state (en memoria) se pierde en cada arranque
    nuevo del proceso, así que sin esto una misión que falló justo antes de
    un redeploy volvía a mostrarse como si nunca hubiera corrido — el botón
    de la tarjeta (webapp/static/index.html::loadMissions) mandaba al
    geovisor en vez de a "corregir y reintentar". None = nunca corrió."""
    p = mission_dir / "outputs" / "run_summary.json"
    if not p.is_file():
        return None
    try:
        with open(p) as f:
            return bool(json.load(f).get("ok"))
    except Exception:
        return None


@app.get("/api/missions")
def list_missions():
    out = []
    for r in scan_existing_runs():
        ok = _run_ok_from_disk(r.path)
        # _state manda si es la misión que corrió en ESTA sesión del
        # proceso — más al día que el archivo en el instante entre que
        # termina la corrida y run_summary.py alcanza a escribirlo.
        if _state and _state.done and _state.mission_name == r.name:
            ok = _state.returncode == 0
        # mtime: fecha de la última actividad de la misión (subida/reconstrucción),
        # para la línea de tiempo del landing. Barato y sin tests que dependan
        # del set exacto de claves de este endpoint.
        try:
            mtime = r.path.stat().st_mtime
        except OSError:
            mtime = None
        th_out = r.path / "outputs" / "thermal_converted"
        th_prep = r.path / "preprocessing" / "thermal_dji_sdk"
        has_thermal_converted = bool(
            (r.path / "outputs" / "termicas_convertidas_tiff.zip").exists()
            or (th_out.exists() and list(th_out.glob("*.tif")))
            or (th_prep.exists() and list(th_prep.glob("*.tif")))
        )
        gcp_summary = load_gcp_summary(r.path / "outputs")
        has_gcp, gcp_rmse_xyz_m = _gcp_summary_rmse_xyz(gcp_summary)
        out.append(
            {
                "name": r.name,
                "has_outputs": r.has_outputs,
                "has_processing": r.has_processing,
                "has_tiles": r.has_tiles,
                "has_thermal_converted": has_thermal_converted,
                "has_gcp": has_gcp,
                "gcp_rmse_xyz_m": gcp_rmse_xyz_m,
                "ok": ok,
                "mtime": mtime,
            }
        )
    running = _running_mission()
    last = None
    if _state and _state.done:
        last = {"name": _state.mission_name, "ok": _state.returncode == 0}
    return {"missions": out, "active": running, "last_run": last}


@app.get("/api/missions/{mission}/status")
def mission_status(mission: str):
    """Todo lo que la UI necesita para decidir qué ofrecer: qué se subió (por
    tipo real de archivo), qué reconstrucciones ODM ya existen (para ofrecer
    reusarlas) y en qué quedó la última corrida."""
    safe, mission_dir = _mission_dir(mission)
    uploads = {k: _classify_mission_kind(mission_dir, k) for k in UPLOAD_KINDS}
    tiles_ready = (mission_dir / "tiles" / "bounds.json").exists()
    running = bool(_state and not _state.done and _state.mission_name == safe)
    last_run = None
    if _state and _state.mission_name == safe and _state.done:
        last_run = {
            "ok": _state.returncode == 0,
            "returncode": _state.returncode,
            "mode": _state.mode,
            "elapsed": round(_state.elapsed()),
        }
    # elapsed del SERVIDOR: la UI lo usa para que el cronómetro sobreviva a
    # un F5 en vez de arrancar de nuevo en 00:00.
    elapsed = round(_state.elapsed()) if (_state and _state.mission_name == safe) else None
    th_conv_dir = mission_dir / "outputs" / "thermal_converted"
    sdk_conv_dir = mission_dir / "preprocessing" / "thermal_dji_sdk"
    has_thermal_converted = bool(
        (mission_dir / "outputs" / "termicas_convertidas_tiff.zip").exists()
        or (th_conv_dir.exists() and list(th_conv_dir.glob("*.tif")))
        or (sdk_conv_dir.exists() and list(sdk_conv_dir.glob("*.tif")))
    )
    return {
        "name": safe,
        "uploads": uploads,
        "odm": _odm_projects(mission_dir),
        "export_enabled": export_disponible(),
        "export_host_root": EXPORT_HOST_DIR,
        "default_export_dir": (os.path.join(EXPORT_HOST_DIR, safe) if export_disponible() else ""),
        "import_enabled": import_disponible(),
        "import_host_root": IMPORT_HOST_DIR,
        "imported": {
            k: _imported_folders(mission_dir / "raw" / k, mission_dir=mission_dir, kind=k) for k in UPLOAD_KINDS
        },
        "has_tiles": tiles_ready,
        "has_thermal_converted": has_thermal_converted,
        "running": running,
        "last_run": last_run,
        "elapsed": elapsed,
        "mode": _state.mode if (_state and _state.mission_name == safe) else None,
        "has_multispectral": _state.has_ms if (_state and _state.mission_name == safe) else None,
        # Otras misiones en la misma zona: es lo único que habilita el
        # comparador Antes/Después en el geovisor (ver _related_missions).
        "related_missions": _related_missions(safe, mission_dir) if tiles_ready else [],
        "gcp": _mission_gcp_status(mission_dir),
    }


@app.post("/api/missions/{mission}/gcp")
async def upload_gcp(
    mission: str,
    file: UploadFile = File(...),
    vertical_datum: str = Form("unspecified"),
):
    """Sube y valida `gcp_list.txt` para una misión sin persistir archivos inválidos."""
    try:
        vdatum = normalize_vertical_datum(vertical_datum)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    async with _start_lock:
        safe = sanitize_mission_name(mission)
        if _state is not None and not _state.done and _state.mission_name == safe:
            raise HTTPException(409, "No se puede modificar el archivo GCP mientras la misión está procesándose.")

        def _read_bounded() -> bytes:
            chunks: list[bytes] = []
            total = 0
            limit = MAX_GCP_BYTES + 1
            while total < limit:
                chunk = file.file.read(min(65536, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return b"".join(chunks)

        raw = await run_in_threadpool(_read_bounded)
        if len(raw) > MAX_GCP_BYTES:
            raise HTTPException(413, "El archivo gcp_list.txt supera el límite de 5 MiB.")
        if b"\x00" in raw:
            msg = "El archivo GCP contiene bytes nulos (\\x00); debe ser texto plano UTF-8."
            return JSONResponse(status_code=400, content={"ok": False, "errors": [msg], "detail": msg})
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            msg = f"El archivo GCP no está codificado en UTF-8 válido: {exc}"
            return JSONResponse(status_code=400, content={"ok": False, "errors": [msg], "detail": msg})

        parsed = validate_gcp_text(text)
        if not parsed["ok"]:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "errors": parsed["errors"], "detail": "; ".join(parsed["errors"])},
            )

        _safe, mission_dir = _mission_dir(mission, create=True)
        gcp_path, meta_path = _gcp_paths(mission_dir)
        _atomic_write_text(gcp_path, text)
        _atomic_write_text(meta_path, json.dumps({"vertical_datum": vdatum}, ensure_ascii=False) + "\n")
        return {"ok": True, "gcp": _mission_gcp_status(mission_dir)}


@app.post("/api/missions/{mission}/gcp-datum")
async def update_gcp_datum(mission: str, vertical_datum: str = Form(...)):
    """Actualiza el datum vertical declarado (`unspecified|orthometric|ellipsoidal`) de un GCP adjunto."""
    try:
        vdatum = normalize_vertical_datum(vertical_datum)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    async with _start_lock:
        safe, mission_dir = _mission_dir(mission, create=False)
        if _state is not None and not _state.done and _state.mission_name == safe:
            raise HTTPException(
                409, "No se puede modificar el datum vertical GCP mientras la misión está procesándose."
            )
        gcp_path, meta_path = _gcp_paths(mission_dir)
        if not mission_dir.is_dir() or not gcp_path.is_file():
            raise HTTPException(404, "No hay un archivo gcp_list.txt adjunto en esta misión.")
        _atomic_write_text(meta_path, json.dumps({"vertical_datum": vdatum}, ensure_ascii=False) + "\n")
        return {"ok": True, "vertical_datum": vdatum}


@app.delete("/api/missions/{mission}/gcp")
async def delete_gcp(mission: str):
    """Elimina `raw/gcp_list.txt` y `raw/gcp_meta.json` sin crear directorios inexistentes."""
    async with _start_lock:
        safe, mission_dir = _mission_dir(mission, create=False)
        if _state is not None and not _state.done and _state.mission_name == safe:
            raise HTTPException(409, "No se puede quitar el archivo GCP mientras la misión está procesándose.")
        if not mission_dir.is_dir():
            return {"ok": True, "deleted": False}
        gcp_path, meta_path = _gcp_paths(mission_dir)
        deleted = False
        for p in (gcp_path, meta_path):
            if p.exists() or p.is_symlink():
                p.unlink()
                if p == gcp_path:
                    deleted = True
        return {"ok": True, "deleted": deleted}


@app.get("/api/missions/{mission}/thermal-tiffs-zip")
def download_thermal_tiffs_zip(mission: str):
    safe, mission_dir = _mission_dir(mission)
    zip_path = mission_dir / "outputs" / "termicas_convertidas_tiff.zip"
    if not zip_path.is_file():
        tiffs = list((mission_dir / "outputs" / "thermal_converted").glob("*.tif"))
        if not tiffs:
            tiffs = list((mission_dir / "preprocessing" / "thermal_dji_sdk").glob("*.tif"))
        if tiffs:
            import zipfile

            zip_path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for tif in tiffs:
                    zf.write(tif, arcname=tif.name)
        else:
            raise HTTPException(404, "No hay imágenes térmicas convertidas para esta misión")
    return FileResponse(str(zip_path), media_type="application/zip", filename=f"{safe}_termicas_convertidas_tiff.zip")


# ── Subida de archivos: un POST por archivo (carpeta completa vía
# <input webkitdirectory multiple> en el navegador). Solo el nombre base del
# archivo se conserva (sin subcarpetas) — el pipeline busca por SUFIJO de
# nombre en TODO SOURCE_DIR recursivamente (ver docker/setup-data.sh), no
# importa la estructura de carpetas original. ──
@app.post("/api/upload")
async def upload(mission: str = Form(...), kind: str = Form(...), file: UploadFile = None):
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"kind debe ser uno de {UPLOAD_KINDS}")
    if file is None:
        raise HTTPException(400, "falta el archivo")

    raw_name = (file.filename or "").replace("\\", "/")
    fname = os.path.basename(raw_name).strip()
    if not fname or fname in (".", "..") or fname.startswith("."):
        raise HTTPException(400, f"Nombre de archivo no permitido: {file.filename!r}")
    ext = Path(fname).suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            400,
            f"Extensión de archivo no permitida en /api/upload: {ext or '(sin extensión)'}",
        )

    safe, mission_dir = _mission_dir(mission, create=True)
    dest_dir = mission_dir / "raw" / kind
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / fname

    # La escritura a disco va a un hilo de trabajo (run_in_threadpool): con
    # cientos de fotos de varios MB, el write sincrónico dentro del handler
    # async bloqueaba el event loop mientras el SSE del progreso y las demás
    # subidas esperaban. UploadFile.file es el spooled file subyacente — se
    # lee directo en el hilo, sin tocar el loop.
    def _escribir_archivo():
        with open(dest, "wb") as f:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        return dest.stat().st_size

    size = await run_in_threadpool(_escribir_archivo)
    return {"ok": True, "mission": safe, "file": fname, "size": size}


@app.get("/api/import/browse")
def import_browse(path: str = ""):
    """Explorador de carpetas del lado del SERVIDOR para elegir la fuente de
    import-local() a golpe de clic, sin escribir ninguna ruta a mano."""
    if not import_disponible():
        raise HTTPException(400, "no hay carpeta de importación montada — arrancá con --import DIR")
    src = import_host_a_contenedor(path)
    if src is None or not os.path.isdir(src):
        raise HTTPException(400, f"«{path}» no existe o está fuera de la carpeta montada.")

    src_res = Path(src).resolve()
    allowed_roots = _allowed_import_roots() or []
    is_at_root = any(os.path.normcase(str(src_res)) == os.path.normcase(str(Path(r).resolve())) for r in allowed_roots)
    parent = None
    if not is_at_root and src_res.parent != src_res:
        parent_cand = str(src_res.parent)
        if any(is_within_root(parent_cand, r) for r in allowed_roots):
            parent = import_contenedor_a_host(parent_cand)

    entries = []
    try:
        subdirs = sorted(
            (e for e in os.scandir(src) if e.is_dir() and not e.name.startswith(".")), key=lambda e: e.name.lower()
        )
    except OSError as exc:
        raise HTTPException(400, f"no se pudo leer «{path}»: {exc}")
    for e in subdirs:
        hint = classify_files(_quick_hint_names(e.path), base_dir=e.path)
        entries.append(
            {
                "name": e.name,
                "host_path": import_contenedor_a_host(e.path),
                "hint": {
                    "rgb": hint["rgb"],
                    "thermal": hint["thermal"],
                    "ms": hint["ms"],
                    "dband": hint["dband"],
                    "total": hint["total"],
                },
            }
        )
    return {"host_path": import_contenedor_a_host(src), "parent": parent, "entries": entries}


def _quick_hint_names(path, max_files=800, max_dirs=60):
    """Pista de contenido para el explorador: sufijos de archivo bajo `path`,
    RECURSIVO pero acotado. Probado en vivo con "solo el nivel superior": una
    carpeta de vuelo real (drone SD card / export típico) casi nunca tiene
    las fotos sueltas ahí mismo — vienen en subcarpetas (rgb_mosaico/,
    termica/, 100MEDIA/) — así que un hint no-recursivo mostraba "vacía"
    para carpetas con miles de fotos adentro. Los topes (800 archivos / 60
    subcarpetas) evitan que listar una carpeta con muchas hijas (donde ESTE
    hint corre una vez por hija) se vuelva lento — alcanzan de sobra para
    reconocer un vuelo real, que rara vez pasa de un puñado de subcarpetas."""
    names = []
    dirs_seen = 0
    path_str = str(path)
    for root, _dirs, files in os.walk(path_str):
        dirs_seen += 1
        names.extend(os.path.relpath(os.path.join(root, f), path_str) for f in files)
        if len(names) >= max_files or dirs_seen >= max_dirs:
            break
    return names


@app.post("/api/missions/{mission}/import-local")
def import_local(mission: str, kind: str = Form(...), host_path: str = Form(...)):
    """Agrega una carpeta ya presente en el disco local/montado como fuente para `kind`."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"kind debe ser uno de {UPLOAD_KINDS}")
    src_root = import_host_a_contenedor(host_path)
    if src_root is None:
        raise HTTPException(
            400,
            f"«{host_path}» está fuera de la carpeta montada "
            f"({IMPORT_HOST_DIR or 'ninguna — arrancá con --import DIR'}).",
        )
    if not os.path.isdir(src_root):
        raise HTTPException(400, f"«{host_path}» no existe o no es una carpeta.")

    safe, mission_dir = _mission_dir(mission, create=True)
    dest_dir = mission_dir / "raw" / kind
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        entry = _add_import_folder(dest_dir, src_root, mission_dir=mission_dir, kind=kind)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    uploads = _classify_mission_kind(mission_dir, kind)
    return {"ok": True, "mission": safe, "kind": kind, "entry": entry, "uploads": uploads}


@app.post("/api/missions/{mission}/import-remove")
def import_remove(mission: str, kind: str = Form(...), name: str = Form(...)):
    """Saca UNA carpeta ya agregada (symlink o entrada en manifiesto JSON).
    NUNCA toca ni borra archivos de la carpeta destino original."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"kind debe ser uno de {UPLOAD_KINDS}")
    if _state and not _state.done and _state.mission_name == sanitize_mission_name(mission):
        raise HTTPException(409, "no se pueden borrar archivos de una misión que está procesándose")
    _safe, mission_dir = _mission_dir(mission)
    dest_dir = mission_dir / "raw" / kind
    base_name = os.path.basename(name)
    entry = dest_dir / base_name
    removed = False
    if entry.is_symlink():
        entry.unlink()
        removed = True
    if remove_linked_folder(mission_dir, kind, base_name):
        removed = True
    if not removed:
        raise HTTPException(404, "esa carpeta no está agregada")
    return {"ok": True, "uploads": _classify_mission_kind(mission_dir, kind)}


@app.post("/api/missions/{mission}/clear-uploads")
def clear_uploads(mission: str, kind: str = Form(...)):
    """Vaciar un lote ya subido o enlazado sin tocar jamás archivos del destino original."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, f"kind debe ser uno de {UPLOAD_KINDS}")
    if _state and not _state.done and _state.mission_name == sanitize_mission_name(mission):
        raise HTTPException(409, "no se pueden borrar archivos de una misión que está procesándose")
    _safe, mission_dir = _mission_dir(mission)
    d = mission_dir / "raw" / kind
    if d.is_symlink():
        d.unlink()
    elif d.is_dir():
        shutil.rmtree(d)
    clear_linked_folders(mission_dir, kind)
    return {"ok": True}


# ── Validación previa: la misma decisión que toma docker/entrypoint.sh, pero
# ANTES de lanzarlo, para poder devolver un mensaje corregible en el
# formulario en vez de un fallo a mitad de una corrida larga. ──
def _validate(mode, has_ms, uploads):
    norm_mode = normalize_mode(mode)
    rt, ms = uploads["rgb_thermal"], uploads["multispectral"]
    errors = []
    if norm_mode not in VALID_MODES:
        errors.append(f"Modo inválido: {mode}")
        return errors

    if norm_mode == "thermal-convert":
        if rt["thermal"] == 0:
            errors.append(
                "Elegiste «Solo conversión térmica» pero no hay fotos térmicas "
                f"(*_T.JPG) entre los {rt['total']} archivos subidos. Agrega "
                "las fotos térmicas del vuelo M3T/H20T."
            )
        return errors

    if norm_mode == "2.5d":
        if rt["rgb"] == 0 and rt["thermal"] == 0:
            if has_ms and ms["ms"] > 0:
                errors.append(
                    "El sensor Multiespectral (DJI M3M) no está soportado en Modo 2.5D rápido. "
                    "Para procesar este vuelo multiespectral, selecciona 'Modo 3D — Reconstrucción SfM (ODM)'."
                )
            else:
                errors.append(
                    "Elegiste Modo 2.5D (Zenith) pero no se detectaron fotos RGB ni térmicas entre los archivos subidos. "
                    "Agrega las fotos del vuelo (DJI M3T/H20T). Si es un vuelo multiespectral (M3M), selecciona Modo 3D."
                )
        return errors

    # Modo 3D (ODM)
    if rt["rgb"] == 0 and rt["thermal"] == 0 and not (has_ms and ms["ms"] > 0):
        errors.append("No seleccionaste ningún sensor para procesar en 3D.")
        return errors
    if has_ms and ms["ms"] == 0:
        errors.append(
            "Activaste el multiespectral pero no hay bandas (*_MS_*.TIF) entre "
            f"los {ms['total']} archivos subidos en ese sensor. Sube la carpeta "
            "del vuelo M3M, o desactiva ese sensor."
        )
    elif has_ms:
        por_banda = ms.get("ms_bands", {})
        faltantes = [b for b in MS_BANDS if not por_banda.get(b)]
        if faltantes:
            errors.append(
                f"Al vuelo multiespectral le faltan bandas enteras: {', '.join(faltantes)}. "
                f"ODM necesita las 4 (G, R, RE, NIR) para agrupar cada captura. "
                "Revisa que hayas subido la carpeta completa del M3M."
            )
        elif ms.get("incompletas"):
            incompletas = ms["incompletas"]
            muestra = "; ".join(f"{p} (solo {', '.join(b)})" for p, b in incompletas[:3])
            errors.append(
                f"{len(incompletas)} captura(s) multiespectral(es) están incompletas: {muestra}"
                + (f"; y {len(incompletas) - 3} más" if len(incompletas) > 3 else "")
                + ". Cada captura del M3M son 4 archivos y ODM las empareja por nombre: "
                "si a una le falta una banda, la reconstrucción aborta después de "
                "una hora de procesamiento. Sube las bandas que faltan o quita "
                "esas capturas."
            )
    if mode == "none" and not has_ms:
        errors.append("No seleccionaste ningún sensor para procesar.")
    return errors


def _validate_export(
    mission_dir,
    export_dir,
    products,
    raster_fmt,
    vector_fmt,
    epsg,
    crear=True,
    vertical_datum="ellipsoidal",
    gcp_products="__use_products__",
):
    """Valida la configuración de entrega y devuelve (errores, dict EXPORT_*).

    `export_dir` es una ruta del HOST. Se traduce a la ruta equivalente dentro
    del contenedor y se comprueba acá —no adentro del pipeline— que se pueda
    crear y escribir: descubrirlo al final, con la misión ya procesada, sería
    exactamente lo que la validación previa existe para evitar.

    `crear=False` valida SIN crear nada (ver /check-export, que corre mientras
    el usuario escribe): se comprueba la escritura sobre el ancestro que ya
    existe, no sobre la carpeta destino. Con crear=True se creaba una carpeta
    por cada pausa de tecleo — la carpeta de entregas terminaba con la basura
    completa del prefijo ("20260816", "20260816_e", "20260816_emergencia"…),
    confirmado en vivo."""
    errors = []
    if not export_dir:
        return errors, {}

    if not export_disponible():
        return (
            [
                "Para exportar hay que arrancar con una carpeta del host montada: "
                "«./raptor webapp --export /ruta/de/entregas». Sin eso los productos "
                "solo quedan dentro del contenedor y se pierden al cerrarlo."
            ],
            {},
        )

    host_dir = export_dir
    if not os.path.isabs(host_dir):
        host_dir = os.path.join(EXPORT_HOST_DIR, host_dir)
    export_dir = host_a_contenedor(host_dir)
    if export_dir is None:
        return (
            [
                f"«{host_dir}» está fuera de la carpeta montada ({EXPORT_HOST_DIR}). "
                f"Elige una ruta adentro de esa carpeta, o reinicia con "
                f"«./raptor webapp --export» apuntando a otro lado."
            ],
            {},
        )

    desconocidos = [p for p in products if p not in EXPORT_PRODUCTS]
    if desconocidos:
        errors.append(f"Productos de exportación desconocidos: {', '.join(desconocidos)}.")
    if not products:
        errors.append("Elegiste exportar pero no marcaste ningún producto.")
    if raster_fmt not in EXPORT_RASTER_FORMATS:
        errors.append(f"Formato ráster inválido: {raster_fmt}.")
    if vector_fmt not in EXPORT_VECTOR_FORMATS:
        errors.append(f"Formato vectorial inválido: {vector_fmt}.")

    epsg = (epsg or "").strip().lower()
    if epsg and epsg != "source":
        # RuntimeError incluido: con gdal.UseExceptions() activo (arriba de este
        # módulo), ImportFromEPSG LANZA en vez de devolver un código de error.
        try:
            if osr is not None:
                osr.SpatialReference().ImportFromEPSG(int(epsg))
            else:
                code = int(epsg)
                if code < 1024 or code > 60000:
                    raise ValueError(f"EPSG {code} out of valid range")
        except (ValueError, TypeError, RuntimeError):
            errors.append(f"EPSG «{epsg}» no existe o no lo reconoce PROJ. Usa un código numérico válido, p. ej. 9377.")

    vdatum = (vertical_datum or "ellipsoidal").strip() or "ellipsoidal"
    vdatum_low = vdatum.lower()
    gcp_blocked_geoid = False
    if mission_dir is not None and (vdatum_low == "egm96" or vdatum_low.startswith("geoid:")):
        eff_gcp_products = products if gcp_products == "__use_products__" else gcp_products
        vcheck = inspect_vertical_products(Path(mission_dir) / "outputs", products=eff_gcp_products)
        if vcheck["blocks_geoid"]:
            errors.append(vcheck["reason"])
            gcp_blocked_geoid = True

    if vdatum_low.startswith("geoid:"):
        raw_grid = vdatum[6:].strip()
        if raw_grid and not os.path.isfile(raw_grid):
            mapped = host_a_contenedor(raw_grid) or import_host_a_contenedor(raw_grid)
            if mapped:
                raw_grid = mapped
        if raw_grid and os.path.isfile(raw_grid):
            vdatum = f"geoid:{os.path.abspath(raw_grid)}"
        else:
            vdatum = f"geoid:{raw_grid}"
    vdatum_env = vdatum
    if not gcp_blocked_geoid:
        try:
            parsed_vdatum = parse_vertical_datum(vdatum)
            if parsed_vdatum["kind"] == "geoid":
                vdatum_env = f"geoid:{os.path.abspath(parsed_vdatum['grid'])}"
            elif parsed_vdatum["kind"] == "offset":
                vdatum_env = f"offset:{parsed_vdatum['offset']}"
            else:
                vdatum_env = parsed_vdatum["label"]
        except ValueError as exc:
            errors.append(str(exc))

    # Se prueba a escribir sobre el ancestro existente más cercano: con
    # crear=True es la carpeta destino misma (se crea acá); con crear=False es
    # el directorio padre que YA existe, sin crear nada. En los dos casos el
    # permiso de escritura que importa es el mismo.
    destino = export_dir
    if not crear:
        while destino != os.path.dirname(destino) and not os.path.isdir(destino):
            destino = os.path.dirname(destino)
    try:
        if crear:
            os.makedirs(destino, exist_ok=True)
        probe = os.path.join(destino, ".raptor_write_test")
        with open(probe, "w") as f:
            f.write("")
        os.remove(probe)
    except OSError as exc:
        errors.append(f"No se puede escribir en «{host_dir}»: {exc}.")

    if errors:
        return errors, {}
    return [], {
        "EXPORT_DIR": export_dir,
        # La ruta del host viaja al pipeline para que el manifiesto y
        # el resumen JSON digan dónde quedaron los archivos EN EL DISCO
        # DEL USUARIO, no la ruta interna que no le sirve a nadie.
        "EXPORT_HOST_DIR": host_dir,
        "EXPORT_PRODUCTS": ",".join(products),
        "EXPORT_RASTER_FORMAT": raster_fmt,
        "EXPORT_VECTOR_FORMAT": vector_fmt,
        "EXPORT_EPSG": epsg or "source",
        "EXPORT_VERTICAL_DATUM": vdatum_env,
    }


def _parse_products(raw):
    return [p.strip() for p in (raw or "").split(",") if p.strip()]


@app.post("/api/missions/{mission}/check-export")
def check_export(
    mission: str,
    export_dir: str = Form(""),
    export_products: Optional[str] = Form(None),
    export_epsg: str = Form(""),
    export_vertical_datum: str = Form("ellipsoidal"),
):
    """Comprueba carpeta destino y EPSG sin arrancar nada, para poder avisar
    mientras el usuario escribe. El error típico es una ruta del host que no
    está montada dentro del contenedor: acá se ve al instante en vez de al
    final de una corrida de una hora."""
    _safe, mission_dir = _mission_dir(mission)
    raw_export_products = _unwrap_form(export_products)
    parsed_products = _parse_products(raw_export_products) if raw_export_products is not None else []
    products_for_validation = parsed_products if parsed_products else ["rgb"]
    gcp_products_for_check = parsed_products if parsed_products else None
    errors, env = _validate_export(
        mission_dir,
        export_dir.strip(),
        products_for_validation,
        "cog",
        "geojson",
        export_epsg,
        crear=False,
        vertical_datum=export_vertical_datum,
        gcp_products=gcp_products_for_check,
    )
    resolved = env.get("EXPORT_HOST_DIR", "")
    nombre = None
    epsg = (export_epsg or "").strip().lower()
    if epsg and epsg != "source" and not errors:
        if osr is not None:
            srs = osr.SpatialReference()
            try:
                srs.ImportFromEPSG(int(epsg))
                nombre = srs.GetName()
            except (ValueError, TypeError, RuntimeError):
                pass
        else:
            _names = {"9377": "MAGNA-SIRGAS 2018 / Origen-Nacional", "32618": "WGS 84 / UTM zone 18N", "4326": "WGS 84"}
            nombre = _names.get(str(epsg), f"EPSG:{epsg}")
    return {"ok": not errors, "errors": errors, "resolved": resolved, "crs_name": nombre}


def _available_export_products(mission_dir):
    """Qué claves de EXPORT_CATALOG tienen de verdad al menos un archivo
    fuente en ESTA misión — para no ofrecer, por ejemplo, "multiespectral"
    en el modal de una misión que nunca voló el M3M. Mismo criterio que ya
    usa export_products.py al saltear en silencio lo que no existe, solo que
    acá se resuelve ANTES de mostrar el checkbox, no después de tildarlo."""
    outputs = mission_dir / "outputs"
    disponibles = []
    for clave, (_etiqueta, _tipo, fuentes) in EXPORT_CATALOG.items():
        for fuente in fuentes:
            # Las rutas del catálogo son relativas a OUTPUTS ("outputs/...");
            # acá se resuelven contra la carpeta REAL de esta misión, no
            # contra el symlink activo (que puede ser el de otra misión).
            rel = os.path.relpath(fuente, "outputs")
            if (outputs / rel).is_file():
                disponibles.append(clave)
                break
    return disponibles


@app.get("/api/missions/{mission}/export-options")
def export_options(mission: str):
    """Lo que necesita el modal de exportación post-hoc para armarse: qué
    productos existen DE VERDAD en esta misión (para no ofrecer checkboxes
    de algo que nunca se generó) y los mismos datos de carpeta/puerto que ya
    calculaba mission_status() para el formulario viejo."""
    _safe, mission_dir = _mission_dir(mission)
    summary = load_gcp_summary(mission_dir / "outputs")
    vcheck = inspect_vertical_products(mission_dir / "outputs", products=None)
    gcp_vdatum = summary.get("vertical_datum") if isinstance(summary, dict) and summary.get("enabled") else None
    if gcp_vdatum is None and vcheck["files"]:
        gcp_datums = list(
            dict.fromkeys(
                str(p.get("vertical_datum") or "unknown")
                for p in vcheck["files"].values()
                if p.get("gcp_applied") or p.get("state") == "unknown"
            )
        )
        if len(gcp_datums) == 1:
            gcp_vdatum = gcp_datums[0]
        elif len(gcp_datums) > 1:
            gcp_vdatum = "mixed"
    return {
        "available_products": _available_export_products(mission_dir),
        "export_enabled": export_disponible(),
        "export_host_root": EXPORT_HOST_DIR,
        "default_export_dir": (os.path.join(EXPORT_HOST_DIR, _safe) if export_disponible() else ""),
        "gcp_blocks_geoid": vcheck["blocks_geoid"],
        "gcp_blocks_geoid_reason": vcheck["reason"],
        "gcp_blocked_products": vcheck["blocked_products"],
        "gcp_blocked_reasons": vcheck["reasons_by_product"],
        "gcp_vertical_datum": gcp_vdatum,
    }


@app.post("/api/missions/{mission}/export")
async def export_mission(
    mission: str,
    export_dir: str = Form(...),
    export_products: str = Form(...),
    export_raster_format: str = Form("cog"),
    export_vector_format: str = Form("geojson"),
    export_epsg: str = Form("9377"),
    export_vertical_datum: str = Form("ellipsoidal"),
):
    """Exporta los productos de una misión YA TERMINADA a demanda — no
    depende de haberlo pedido antes de arrancar la corrida (ver
    start_mission()) ni de que esta misión sea la que está symlinkeada como
    /app/outputs ahora mismo: corre export_products.py apuntado por
    RAPTOR_EXPORT_SOURCE_DIR directo a la carpeta real de ESTA misión, así
    que exportar una misión vieja no interfiere con otra que se esté
    mirando (o procesando) al mismo tiempo en el geovisor."""
    safe, mission_dir = _mission_dir(mission)
    if _running_mission() == safe:
        raise HTTPException(409, "Esta misión está procesándose ahora mismo — esperá a que termine para exportar.")
    if not export_dir.strip():
        raise HTTPException(400, "Elegí una carpeta de destino.")
    products = _parse_products(export_products)
    if not products:
        raise HTTPException(400, "Elegiste exportar pero no marcaste ningún producto.")
    disponibles = set(_available_export_products(mission_dir))
    pedidos_no_disponibles = [p for p in products if p not in disponibles]
    if pedidos_no_disponibles:
        raise HTTPException(400, f"Esta misión no tiene generado: {', '.join(pedidos_no_disponibles)}.")
    errors, env = _validate_export(
        mission_dir,
        export_dir.strip(),
        products,
        export_raster_format.strip().lower(),
        export_vector_format.strip().lower(),
        export_epsg,
        crear=True,
        vertical_datum=export_vertical_datum,
    )
    if errors:
        raise HTTPException(400, " ".join(errors))

    run_env = apply_config_tool_env(native_subprocess_env(os.environ.copy()))
    run_env.pop("RAPTOR_SESSION_TOKEN", None)
    for k in (
        "EXPORT_DIR",
        "EXPORT_PRODUCTS",
        "EXPORT_RASTER_FORMAT",
        "EXPORT_VECTOR_FORMAT",
        "EXPORT_EPSG",
        "EXPORT_VERTICAL_DATUM",
    ):
        run_env.pop(k, None)
    run_env.update(env)
    run_env["RAPTOR_EXPORT_SOURCE_DIR"] = str(mission_dir / "outputs")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "scripts/export_products.py",
        cwd=str(APP_DIR),
        env=run_env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    log = out.decode(errors="replace")
    if proc.returncode != 0:
        # Cola del log, no todo: export_products.py puede imprimir bastante
        # por producto y el modal solo necesita el motivo del fallo.
        raise HTTPException(
            500,
            log.strip().splitlines()[-1]
            if log.strip()
            else "la exportación falló sin mensaje — ver logs del contenedor",
        )
    return {"ok": True, "host_dir": env.get("EXPORT_HOST_DIR", "")}


@app.get("/api/missions/{mission}/quality-estimate")
def quality_estimate(
    mission: str,
    preset: str = "",
    quality: int | None = None,
    mode: str = "rgb+thermal",
    terreno: str = "escarpado",
    has_multispectral: bool = False,
    n_photos: int | None = None,
    lang: str = "es",
):
    """A qué resolución van a salir los productos y cuánto se espera que
    tarde — mismo cálculo que ve `./raptor run` antes de arrancar
    (scripts/hardware.py, fuente única) y que corre después de verdad en
    docker/entrypoint.sh.

    La respuesta trae `opciones`: los CINCO presets con su tiempo estimado
    para esta misión concreta. Es lo que hace que la elección sea informada
    — antes era un slider de 0 a 100 y el usuario no tenía forma de saber
    qué compraba cada tramo.

    `quality` (0-100) se sigue aceptando: el mapeo a preset lo hace
    scripts/hardware.py.

    n_photos: el navegador ya lo sabe apenas el usuario elige la carpeta
    (classify() sobre el FileList, sin esperar nada del servidor) y lo manda
    directo — contar desde disco daba "0 fotos" mientras la subida seguía en
    curso, porque el archivo recién llega a raw/ cuando termina de subirse,
    no cuando se elige. Si no llega (llamada vieja a la API, o sin JS), se
    cae al conteo de lo que ya está en disco como antes."""
    elegido = preset.strip() or (str(quality) if quality is not None else "cartografico")
    por_sensor = None
    if n_photos is None:
        _safe, mission_dir = _mission_dir(mission)
        uploads = {k: _classify_mission_kind(mission_dir, k) for k in UPLOAD_KINDS}
        n_photos = 0
        rgb = th = ms = 0
        if mode != "none":
            if mode != "thermal":
                rgb = uploads["rgb_thermal"]["rgb"]
                n_photos += rgb
            if mode in ("rgb+thermal", "thermal"):
                th = uploads["rgb_thermal"]["thermal"]
                n_photos += th
        if has_multispectral:
            # classify_files ya cuenta TIFs individuales (una banda = un
            # archivo), así que esto ya es "4 por captura" sin multiplicar
            # de nuevo.
            ms = uploads["multispectral"]["ms"]
            n_photos += ms
        # Desglose por sensor para la estimación (térmico ≈ X, RGB ≈ Y —
        # costos por foto muy distintos). Solo cuando contamos desde disco;
        # con n_photos explícito del navegador no hay desglose confiable
        # todavía (subida en curso) y se cae al número único.
    norm_mode = normalize_mode(mode)
    idioma = "en" if lang.strip().lower() == "en" else "es"
    if norm_mode == "thermal-convert":
        en = idioma == "en"
        return {
            "tiempo_texto": "Estimated time: ~1 minute (SDK conversion to GeoTIFF with EXIF tags)"
            if en
            else "Tiempo estimado: ~1 minuto (conversión con SDK a GeoTIFF con tags EXIF/GPS)",
            "resolucion_texto": "Native thermal resolution (640×512) in Float32 °C"
            if en
            else "Resolución nativa del sensor térmico (640×512) en Float32 °C",
            "modelo_texto": "Thermal conversion only (no 3D reconstruction)"
            if en
            else "Solo conversión térmica (sin reconstrucción 3D)",
            "hardware": {"cores": 8, "mem_available_mb": 16384, "gpu": False, "gpu_name": None},
            "opciones": [],
        }
    if norm_mode == "2.5d":
        en = idioma == "en"
        return {
            "tiempo_texto": "Estimated time: ~20-40 seconds (Zenith Direct 2.5D Ortho)"
            if en
            else "Tiempo estimado: ~20-40 segundos (Ortorrectificación directa Zenith 2.5D)",
            "resolucion_texto": "Native sensor GSD (~10-18 cm/px) with elevation ray-casting"
            if en
            else "GSD nativo del sensor (~10-18 cm/px) corregido por elevación",
            "modelo_texto": "Direct ray projection on DEM (Copernicus 30m / DEM Local / Telemetry)"
            if en
            else "Proyección directa sobre DEM (Copernicus 30m / DEM Local / Telemetría)",
            "hardware": {"cores": 8, "mem_available_mb": 16384, "gpu": False, "gpu_name": None},
            "opciones": [],
        }
    try:
        return estimate_message(elegido, n_photos, terreno=terreno, por_sensor=por_sensor, idioma=idioma)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _unwrap_form(val):
    if isinstance(val, (_FastAPIParam, _PydanticFieldInfo)):
        return val.default
    return val


@app.post("/api/missions/{mission}/validate")
def validate_mission(
    mission: str,
    mode: str = Form(...),
    has_multispectral: bool = Form(False),
    dband: bool = Form(False),
    skip_odm: bool = Form(False),
    gcp_vertical_datum: Optional[str] = Form(None),
    gcp_on_insufficient: str = Form("ask"),
):
    dband = bool(_unwrap_form(dband))
    skip_odm = bool(_unwrap_form(skip_odm))
    gcp_vertical_datum = _unwrap_form(gcp_vertical_datum)
    gcp_on_insufficient = _unwrap_form(gcp_on_insufficient)
    try:
        gcp_policy = normalize_on_insufficient(gcp_on_insufficient)
        if gcp_vertical_datum is not None and gcp_vertical_datum.strip() != "":
            normalize_vertical_datum(gcp_vertical_datum)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    _safe, mission_dir = _mission_dir(mission)
    uploads = {k: _classify_mission_kind(mission_dir, k) for k in UPLOAD_KINDS}
    norm_mode = normalize_mode(mode)
    errors = _validate(norm_mode, has_multispectral, uploads)
    gcp_path, _meta_path = _gcp_paths(mission_dir)
    if gcp_path.is_file():
        if norm_mode in ("2.5d", "thermal-convert"):
            errors.append(
                "Hay un archivo gcp_list.txt adjunto, pero los GCP solo aplican al modo 3D ODM. "
                "Cambiá a 3D o quitá el archivo GCP."
            )
        elif norm_mode == "3d":
            if skip_odm:
                errors.append("No se puede reutilizar ODM previo cuando hay un archivo GCP adjunto.")
            else:
                sensor_files, sensor_dirs = _mission_sensor_files(
                    mission_dir, include_ms=has_multispectral, include_dband=dband
                )
                raw_val = validate_gcp_for_mission(gcp_path, sensor_files, sensor_dirs=sensor_dirs)
                val = _serialize_gcp_validation(raw_val)
                if not raw_val["ok"]:
                    errors.extend(raw_val["errors"])
                elif raw_val["needs_decision"]:
                    if gcp_policy == "ask":
                        return {
                            "ok": False,
                            "errors": errors,
                            "needs_gcp_decision": True,
                            "can_force_include": bool(raw_val["can_force_include"]),
                            "includible_insufficient_sensors": list(
                                raw_val.get("includible_insufficient_sensors") or []
                            ),
                            "non_includible_insufficient_sensors": list(
                                raw_val.get("non_includible_insufficient_sensors") or []
                            ),
                            "gcp_validation": val,
                        }
                    if gcp_policy == "include" and not raw_val["can_force_include"]:
                        non_inc = raw_val.get("non_includible_insufficient_sensors") or []
                        if non_inc:
                            errors.append(
                                f"No existen observaciones GCP utilizables para forzar inclusión en "
                                f"[{', '.join(non_inc)}] (0 observaciones en banda primaria)."
                            )
                        else:
                            errors.append(
                                "No existen observaciones GCP utilizables en ningún sensor activo; "
                                "no se puede forzar su inclusión."
                            )
    return {"ok": not errors, "errors": errors}


# ── Iniciar procesamiento ───────────────────────────────────────────────
# Export ya NO se configura acá: se pide después de que un producto exista de
# verdad, desde el listado de misiones (ver /api/missions/{mission}/export
# más abajo) — antes había que decidir carpeta/formato/CRS de entrega ANTES
# de arrancar una corrida que podía tardar horas, sin saber todavía qué iba a
# salir. PipelineRun sigue aceptando `export`, pero acá siempre va vacío.
@app.post("/api/missions/{mission}/start")
async def start_mission(
    mission: str,
    mode: str = Form(...),
    has_multispectral: bool = Form(False),
    dband: bool = Form(False),
    preset: str = Form("cartografico"),
    terreno: str = Form("escarpado"),
    subsample: int = Form(0),
    skip_odm: bool = Form(False),
    thermal_emissivity: Optional[str] = Form(None),
    thermal_humidity: Optional[str] = Form(None),
    thermal_distance: Optional[str] = Form(None),
    thermal_reflection: Optional[str] = Form(None),
    gcp_vertical_datum: Optional[str] = Form(None),
    gcp_on_insufficient: str = Form("ask"),
):
    global _state
    async with _start_lock:
        if _state is not None and not _state.done:
            raise HTTPException(409, f"Ya hay una misión procesándose: {_state.mission_name}")

        try:
            resolved_thermal = resolve_thermal_params(
                thermal_emissivity,
                thermal_humidity,
                thermal_distance,
                thermal_reflection,
            )
        except ValueError as exc:
            raise HTTPException(400, f"Parámetros térmicos inválidos: {exc}")

        skip_odm = bool(_unwrap_form(skip_odm))
        gcp_vertical_datum = _unwrap_form(gcp_vertical_datum)
        gcp_on_insufficient = _unwrap_form(gcp_on_insufficient)

        try:
            gcp_policy = normalize_on_insufficient(gcp_on_insufficient)
            gcp_vdatum_override = (
                normalize_vertical_datum(gcp_vertical_datum)
                if (gcp_vertical_datum is not None and gcp_vertical_datum.strip() != "")
                else None
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))

        safe, mission_dir = _mission_dir(mission, create=True)
        uploads = {k: _classify_mission_kind(mission_dir, k) for k in UPLOAD_KINDS}
        has_rgb = uploads["rgb_thermal"]["rgb"] > 0
        has_thermal = uploads["rgb_thermal"]["thermal"] > 0
        norm_mode = normalize_mode(mode)
        errors = _validate(norm_mode, has_multispectral, uploads)
        if norm_mode == "3d":
            try:
                # Valida preset Y terreno contra la tabla real (scripts/hardware.py)
                hw_preset(preset, terreno=terreno)
            except ValueError as exc:
                errors.append(str(exc))
            # Modo urgencia: procesar 1 de cada N fotos (ver scripts/subsample_photos.py).
            if subsample and not (2 <= subsample <= 10):
                errors.append(f"Submuestreo inválido: {subsample} (tiene que ser 0, o un entero 2-10).")

        gcp_path, gcp_meta_path = _gcp_paths(mission_dir)
        active_gcp_file: Optional[str] = None
        gcp_vdatum = gcp_vdatum_override if gcp_vdatum_override is not None else _read_gcp_vertical_datum(mission_dir)
        gcp_decision_payload = None

        if gcp_path.is_file():
            if norm_mode in ("2.5d", "thermal-convert"):
                errors.append(
                    "Hay un archivo gcp_list.txt adjunto, pero los GCP solo aplican al modo 3D ODM. "
                    "Cambiá a 3D o quitá el archivo GCP."
                )
            elif norm_mode == "3d":
                if skip_odm:
                    errors.append("No se puede reutilizar ODM previo cuando hay un archivo GCP adjunto.")
                else:
                    sensor_files, sensor_dirs = _mission_sensor_files(
                        mission_dir, include_ms=has_multispectral, include_dband=dband
                    )
                    raw_val = validate_gcp_for_mission(gcp_path, sensor_files, sensor_dirs=sensor_dirs)
                    val = _serialize_gcp_validation(raw_val)
                    if not raw_val["ok"]:
                        errors.extend(raw_val["errors"])
                    elif raw_val["needs_decision"]:
                        non_inc = list(raw_val.get("non_includible_insufficient_sensors") or [])
                        inc = list(raw_val.get("includible_insufficient_sensors") or [])
                        if gcp_policy == "include" and not raw_val["can_force_include"]:
                            if non_inc:
                                errors.append(
                                    f"No existen observaciones GCP utilizables para forzar inclusión en "
                                    f"[{', '.join(non_inc)}] (0 observaciones en banda primaria)."
                                )
                            else:
                                errors.append(
                                    "No existen observaciones GCP utilizables en ningún sensor activo; "
                                    "no se puede forzar su inclusión."
                                )
                        elif gcp_policy == "ask":
                            if raw_val["can_force_include"]:
                                detail_msg = (
                                    "Los GCP adjuntos tienen geometría insuficiente en al menos un sensor activo. "
                                    "Elegí continuar sin esos GCP (solo RTK) o incluirlos igualmente."
                                )
                                if non_inc:
                                    detail_msg += (
                                        f" Nota: [{', '.join(non_inc)}] tiene 0 observaciones utilizables en banda "
                                        "primaria y se omitirá siempre (solo RTK)."
                                    )
                            else:
                                detail_msg = (
                                    "No hay observaciones GCP utilizables para incluir en los sensores incompletos "
                                    "(o ninguna imagen activa coincide). Solo podés continuar omitiéndolos (RTK) o cancelar."
                                )
                            gcp_decision_payload = {
                                "needs_gcp_decision": True,
                                "can_force_include": bool(raw_val["can_force_include"]),
                                "includible_insufficient_sensors": inc,
                                "non_includible_insufficient_sensors": non_inc,
                                "gcp_validation": val,
                                "detail": detail_msg,
                            }
                        else:
                            active_gcp_file = str(gcp_path)
                    else:
                        active_gcp_file = str(gcp_path)

        if errors:
            raise HTTPException(400, " ".join(errors))
        if gcp_decision_payload is not None:
            return JSONResponse(status_code=409, content=gcp_decision_payload)
        if active_gcp_file is not None and gcp_vdatum_override is not None:
            _atomic_write_text(gcp_meta_path, json.dumps({"vertical_datum": gcp_vdatum}, ensure_ascii=False) + "\n")

        # Directorios de entrada
        source_dir = mission_dir / "raw" / "rgb_thermal"
        source_dir.mkdir(parents=True, exist_ok=True)
        ms_source_dir = mission_dir / "raw" / "multispectral" if has_multispectral else None

        _activate_mission_state(safe, mission_dir)
        progress_file = mission_dir / "progress.ndjson"
        run_obj = PipelineRun(
            mode=norm_mode,
            source_dir=source_dir,
            ms_source_dir=ms_source_dir,
            skip_odm=skip_odm,
            port=8080,
            progress_file=progress_file,
            export={},
            preset=preset,
            dband=dband,
            terreno=terreno,
            subsample=subsample,
            mission_name=safe,
            thermal_params=resolved_thermal,
            gcp_file=active_gcp_file,
            gcp_vertical_datum=gcp_vdatum,
            gcp_on_insufficient=gcp_policy,
        )
        await run_obj.start()
        _state = RunState(
            safe,
            mission_dir,
            run_obj,
            norm_mode,
            has_multispectral,
            dband,
            has_rgb=has_rgb,
            has_thermal=has_thermal,
        )
        asyncio.create_task(_state.consume())
        return {"ok": True, "mission": safe}


# ── Progreso en vivo (SSE): lee el mismo PROGRESS_FILE que escribe
# core/runner.py (PipelineRun._env) y reempaqueta cada línea como
# Server-Sent Events para el HUD del geovisor. ──
@app.get("/api/missions/{mission}/events")
async def events(mission: str):
    safe = sanitize_mission_name(mission)
    if _state is None or _state.mission_name != safe:
        raise HTTPException(404, "esa misión no está corriendo ni corrió en esta sesión")
    state = _state

    async def gen():
        pos = 0
        log_pos = 0  # índice ABSOLUTO (la ventana de log descarta las viejas)
        # Primer evento: el reloj del servidor y el plan real de la corrida,
        # para que una pestaña que se reengancha reconstruya la vista completa
        # (cronómetro incluido) sin depender de lo que tenía en memoria.
        has_rgb = getattr(state, "has_rgb", True)
        has_thermal = getattr(state, "has_thermal", True)
        if hasattr(state, "mission_dir") and state.mission_dir:
            c = _classify_mission_kind(state.mission_dir, "rgb_thermal")
            if c["total"] > 0:
                has_rgb = c["rgb"] > 0
                has_thermal = c["thermal"] > 0
        yield (
            "data: "
            + json.dumps(
                {
                    "kind": "hello",
                    "elapsed": round(state.elapsed()),
                    "mode": state.mode,
                    "has_multispectral": state.has_ms,
                    "dband": state.dband,
                    "has_rgb": has_rgb,
                    "has_thermal": has_thermal,
                    "done": state.done,
                }
            )
            + "\n\n"
        )
        while True:
            pos, evs = parse_progress_events(str(state.run.progress_file), pos)
            for ev in evs:
                yield f"data: {json.dumps({'kind': 'progress', **ev})}\n\n"
            if log_pos < state.log_total:
                start = max(log_pos, state.log_dropped)
                for line in state.log_lines[start - state.log_dropped :]:
                    yield f"data: {json.dumps({'kind': 'log', 'line': line})}\n\n"
                log_pos = state.log_total
            if state.done:
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "kind": "done",
                            "returncode": state.returncode,
                            "elapsed": round(state.elapsed()),
                            "error": state.error,
                        }
                    )
                    + "\n\n"
                )
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.post("/api/missions/{mission}/cancel")
def cancel_mission(mission: str):
    """Cancela la corrida en curso — ODM y el resto de las herramientas
    (opensfm, exiftool, gdal2tiles...) mueren de verdad, no solo el bash de
    entrypoint.sh (ver el comentario de PipelineRun.kill() en
    core/runner.py sobre por qué eso NO alcanzaba). El estado queda "done"
    apenas la tarea que lee la salida del proceso lo detecta (consume(),
    en su bloque finally) — no hace falta marcarlo acá."""
    safe = sanitize_mission_name(mission)
    if _state is None or _state.mission_name != safe:
        raise HTTPException(404, "esa misión no está procesándose ahora")
    if _state.done:
        raise HTTPException(409, "esa misión ya terminó")
    _state.run.kill()
    return {"ok": True}


def _is_raptor_mission_dir(mission_dir: Path) -> bool:
    """Verifica evidencia de que `mission_dir` es una misión Raptor (o carpeta vacía recién creada)."""
    try:
        entries = list(mission_dir.iterdir())
    except OSError:
        return False
    if not entries:
        return True
    for dname in _MISSION_EVIDENCE_DIRS:
        if (mission_dir / dname).exists() or (mission_dir / dname).is_symlink():
            return True
    for fname in _MISSION_EVIDENCE_FILES:
        if (mission_dir / fname).is_file():
            return True
    return False


def _activate_mission_state(safe: str, mission_dir: Path) -> None:
    """Actualiza la misión activa en memoria y delega a `activate_mission()`."""
    global _active_mission
    _active_mission = safe
    if runtime_mode() == "native":
        for sub in _MISSION_SUBDIRS:
            (mission_dir / sub).mkdir(parents=True, exist_ok=True)
    activate_mission(mission_dir)


@app.delete("/api/missions/{mission}")
def delete_mission(mission: str):
    """Borra por completo una misión (raw/, processing/, outputs/, tiles/).

    Renombra atómicamente a `.borrando_*` y borra en segundo plano. Si el
    rename falla por bloqueo de archivos (p. ej. Windows), responde HTTP 409.
    En modo nativo exige evidencia de estructura de misión Raptor antes de
    tocar el directorio.
    """
    global _active_mission
    safe = sanitize_mission_name(mission)
    if _state is not None and _state.mission_name == safe and not _state.done:
        raise HTTPException(409, "no se puede eliminar una misión que está procesándose")
    mission_dir = RUNS_ROOT / safe
    if not is_within_root(mission_dir, RUNS_ROOT):
        raise HTTPException(400, "ruta de misión inválida")
    if not mission_dir.is_dir():
        raise HTTPException(404, "esa misión no existe")
    if runtime_mode() == "native" and not _is_raptor_mission_dir(mission_dir):
        raise HTTPException(
            400,
            f"«{safe}» no contiene estructura de misión Raptor (raw/outputs/processing/tiles); borrado cancelado por seguridad.",
        )

    if (_state is not None and _state.mission_name == safe) or _active_mission == safe:
        deactivate_mission()
    if _active_mission == safe:
        _active_mission = None

    papelera = mission_dir.with_name(f".borrando_{safe}_{int(time.time())}")
    try:
        mission_dir.rename(papelera)
    except (PermissionError, OSError) as exc:
        raise HTTPException(
            409,
            f"No se pudo eliminar «{safe}» porque un archivo o carpeta está en uso o bloqueado: {exc}",
        )
    threading.Thread(target=shutil.rmtree, args=(papelera,), kwargs={"ignore_errors": True}, daemon=True).start()
    return {"ok": True}


@app.get("/api/missions/{mission}/log")
def run_log(mission: str, tail: int = 200):
    """Cola del log de la última corrida — para mostrar el motivo real de una
    falla al volver a la misión (o tras recargar), sin dejar al usuario
    adivinando qué pasó."""
    safe = sanitize_mission_name(mission)
    if _state is not None and _state.mission_name == safe:
        return {
            "lines": _state.log_lines[-tail:],
            "done": _state.done,
            "returncode": _state.returncode,
            "source": "memoria",
        }

    # Respaldo en DISCO: el estado en memoria solo cubre la última corrida de
    # ESTE proceso, así que tras reiniciar el servidor —o al mirar cualquier
    # misión que no sea la última— se perdía el motivo de la falla aunque el
    # log siguiera ahí. outputs/logs/ lo tiene: es el mismo destino al que
    # escribe run_odm() y run_quiet del Makefile.
    _safe, mission_dir = _mission_dir(safe)
    logs = mission_dir / "outputs" / "logs"
    if not logs.is_dir():
        raise HTTPException(404, "esa misión no tiene logs guardados")
    archivos = sorted(logs.glob("*.log"), key=lambda p: p.stat().st_mtime)
    if not archivos:
        raise HTTPException(404, "esa misión no tiene logs guardados")
    ultimo = archivos[-1]
    try:
        lineas = ultimo.read_text(errors="replace").splitlines()
    except OSError as exc:
        raise HTTPException(500, f"no se pudo leer {ultimo.name}: {exc}")
    return {"lines": lineas[-tail:], "done": True, "returncode": None, "source": f"outputs/logs/{ultimo.name}"}


@app.get("/api/missions/{mission}/sample")
def sample_point(mission: str, lat: float, lon: float):
    """Ficha 'qué significa este punto' del geovisor: valores REALES leídos
    de los rasters de la misión en (lat, lon), no aproximaciones calculadas
    en el navegador. Cada campo queda en null si ese producto no existe
    para la misión (p.ej. sin multiespectral) o el punto cae fuera de su
    cobertura — el frontend decide cómo mostrar esa ausencia, nunca se
    rellena acá con un valor inventado."""
    _safe, mission_dir = _mission_dir(mission)
    outputs = mission_dir / "outputs"
    temp_val = _sample_raster(outputs / "thermal_orthomosaic.tif", lat, lon)
    ndvi_val = _sample_raster(outputs / "indices" / "ndvi.tif", lat, lon)

    confianza = captura = None
    situation_path = outputs / "situation.json"
    if situation_path.is_file():
        try:
            s = json.loads(situation_path.read_text(encoding="utf-8"))
            confianza, captura = s.get("confianza"), s.get("captura")
        except (OSError, json.JSONDecodeError):
            pass

    return {
        "temperatura_c": round(temp_val, 1) if temp_val is not None else None,
        "ndvi": round(ndvi_val, 2) if ndvi_val is not None else None,
        "confianza": confianza,
        "captura": captura,
    }


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=str(path.parent), delete=False, encoding="utf-8") as tf:
        tmp_name = tf.name
        tf.write(content)
        tf.flush()
        os.fsync(tf.fileno())
    os.replace(tmp_name, str(path))


# ── Guardar Área Afectada Oficial (delimitada en el geovisor) ──
@app.post("/api/missions/{mission}/save-area")
async def save_mission_area(mission: str, data: dict = Body(...)):
    safe, mission_dir = _mission_dir(mission, create=False)
    if not mission_dir.is_dir():
        raise HTTPException(404, f"La misión «{safe}» no existe.")
    outputs_dir = mission_dir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    gj = data.get("geojson") or data
    if not isinstance(gj, dict) or "features" not in gj:
        if isinstance(gj, dict) and gj.get("type") == "Feature":
            gj = {"type": "FeatureCollection", "features": [gj]}
        elif isinstance(gj, dict) and gj.get("type") == "Polygon":
            gj = {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": gj, "properties": {}}]}
        else:
            raise HTTPException(400, "Formato GeoJSON inválido")

    # Calcular área métrica exacta en MAGNA-SIRGAS 9377
    wgs84 = osr.SpatialReference()
    wgs84.ImportFromEPSG(4326)
    wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    magna = osr.SpatialReference()
    magna.ImportFromEPSG(9377)
    magna.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    trans = osr.CoordinateTransformation(wgs84, magna)

    total_m2 = 0.0
    for feat in gj.get("features", []):
        geom_json = feat.get("geometry")
        if geom_json:
            g = ogr.CreateGeometryFromJson(json.dumps(geom_json))
            if g:
                try:
                    g.Transform(trans)
                    feat_area = g.GetArea()
                except Exception:
                    feat_area = 0.0
                feat.setdefault("properties", {})
                feat["properties"]["area_m2"] = round(feat_area, 1)
                feat["properties"]["area_ha"] = round(feat_area / 10000.0, 4)
                feat["properties"]["tipo"] = "Área Afectada (Delimitación Oficial)"
                feat["properties"]["origen"] = "Delimitación interactiva en Geovisor RAPTOR"
                total_m2 += feat_area

    total_ha = round(total_m2 / 10000.0, 4)
    gj.setdefault("properties", {})
    gj["properties"]["total_area_m2"] = round(total_m2, 1)
    gj["properties"]["total_area_ha"] = total_ha
    gj["properties"]["features_count"] = len(gj.get("features", []))
    gj["properties"]["origen"] = "Delimitación interactiva en Geovisor RAPTOR"
    gj["properties"]["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    # Guardar en outputs/ y en raíz de la misión de forma atómica
    content = json.dumps(gj, indent=2, ensure_ascii=False)
    exp_file = outputs_dir / "area_afectada_experto.geojson"
    _atomic_write_text(exp_file, content)

    root_exp = mission_dir / "area_afectada_experto.geojson"
    try:
        _atomic_write_text(root_exp, content)
    except Exception:
        pass

    return {
        "ok": True,
        "total_area_ha": total_ha,
        "total_area_m2": round(total_m2, 1),
        "features_count": len(gj.get("features", [])),
        "message": f"Área afectada guardada correctamente: {total_ha} ha ({round(total_m2, 1)} m²)",
    }


# ── Activar misión (symlinks) sin redirigir — la llama el propio geovisor
# ANTES de leer tiles/bounds.json. /view/{mission} activa y redirige, pero
# eso solo pasa al ENTRAR desde la webapp: un F5 sobre la URL ya redirigida
# (/geovisor/index.html?mission=X) es un GET directo a un archivo estático,
# nunca pasa por /view/ de nuevo — si mientras tanto se activó OTRA misión
# (o ninguna), el geovisor quedaba mostrando bounds.json de lo que sea que
# esté activo en ese momento, no el de la URL. Idempotente: activar la
# misión que ya está activa no hace nada raro.
@app.post("/api/missions/{mission}/activate")
def activate_mission_endpoint(mission: str):
    safe, mission_dir = _mission_dir(mission)
    _refuse_if_other_mission_running(safe)
    if not (mission_dir / "tiles" / "bounds.json").exists():
        raise HTTPException(404, "esta misión todavía no tiene tiles generados")
    _activate_mission_state(safe, mission_dir)
    return {"ok": True, "mission": safe}


# ── Endpoints de sistema (salud, ajustes nativos y diagnóstico de motores) ──
@app.get("/api/system/health")
def system_health(request: Request):
    """Comprobación de salud y verificación de identidad de token para Tauri/CLI."""
    mode = runtime_mode()
    desktop = os.environ.get("RAPTOR_DESKTOP", "").strip() == "1"
    provided = (request.headers.get("x-raptor-token") or "").strip()
    if mode == "native" and provided:
        if not hmac.compare_digest(provided, _session_token()):
            raise HTTPException(403, "Invalid X-Raptor-Token")
        token_valid = True
    elif mode != "native":
        token_valid = True
    else:
        token_valid = False
    return {
        "ok": True,
        "runtime": mode,
        "desktop": desktop,
        "token_valid": token_valid,
    }


def _build_settings_response() -> dict:
    mode = runtime_mode()
    cfg = load_config()
    eff_runs = str(RUNS_ROOT)
    eff_cache = (cfg.cache_dir or "").strip() or str(default_cache_dir())
    eff_export = EXPORT_HOST_DIR or (cfg.export_dir or "").strip()
    if IMPORT_ROOTS:
        eff_imports = list(IMPORT_ROOTS)
    elif IMPORT_HOST_DIR:
        eff_imports = [IMPORT_HOST_DIR]
    else:
        eff_imports = list(cfg.import_roots)
    return {
        "runtime": mode,
        "desktop": os.environ.get("RAPTOR_DESKTOP", "").strip() == "1",
        "editable": mode == "native",
        "config_path": str(config_file_path()),
        "config": cfg.to_dict(),
        "effective": {
            "runs_dir": eff_runs,
            "cache_dir": eff_cache,
            "export_dir": eff_export,
            "import_roots": eff_imports,
            "odm_native_path": cfg.odm_native_path,
            "dji_sdk_dir": cfg.dji_sdk_dir,
        },
        "disk_free_bytes": {
            "runs_dir": check_free_disk_bytes(eff_runs),
            "cache_dir": check_free_disk_bytes(eff_cache),
            "export_dir": check_free_disk_bytes(eff_export) if eff_export else None,
        },
    }


@app.get("/api/system/settings")
def get_system_settings():
    """Devuelve configuración actual, modo runtime, rutas efectivas y espacio libre."""
    return _build_settings_response()


@app.put("/api/system/settings")
def update_system_settings(payload: dict = Body(...)):
    """Valida y persiste `RaptorConfig` atómicamente (solo en modo nativo; 403 fuera de nativo)."""
    if runtime_mode() != "native":
        raise HTTPException(403, "Settings mutation is only available in native desktop/CLI mode")
    if not isinstance(payload, dict):
        raise HTTPException(400, "Se esperaba un objeto JSON de configuración.")
    unknown_keys = sorted(set(payload.keys()) - _ALLOWED_SETTINGS_KEYS)
    if unknown_keys:
        raise HTTPException(400, f"Campos de configuración no permitidos: {', '.join(unknown_keys)}")
    if _running_mission() is not None:
        raise HTTPException(409, "No se pueden cambiar las rutas mientras hay una misión en procesamiento.")

    current = load_config()
    if "import_roots" in payload:
        raw_imports = payload.get("import_roots")
        if not isinstance(raw_imports, list):
            raise HTTPException(400, "Campo 'import_roots' debe ser una lista de rutas.")
        import_roots = [str(x or "").strip() for x in raw_imports if str(x or "").strip()]
    else:
        import_roots = list(current.import_roots)

    def _str_field(key: str, default_val: str, fallback_if_empty: str = "") -> str:
        if key not in payload:
            return default_val
        raw = payload.get(key)
        if raw is None:
            return fallback_if_empty
        val = str(raw).strip()
        return val or fallback_if_empty

    new_cfg = RaptorConfig(
        runs_dir=_str_field("runs_dir", current.runs_dir, str(default_runs_dir())),
        cache_dir=_str_field("cache_dir", current.cache_dir, str(default_cache_dir())),
        export_dir=_str_field("export_dir", current.export_dir, ""),
        import_roots=import_roots,
        odm_native_path=_str_field("odm_native_path", current.odm_native_path, ""),
        dji_sdk_dir=_str_field("dji_sdk_dir", current.dji_sdk_dir, ""),
    )
    try:
        save_config(new_cfg, app_dir=APP_DIR)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"No se pudo guardar la configuración: {exc}")

    _apply_native_config(new_cfg)
    return {"ok": True, **_build_settings_response()}


@app.get("/api/system/backends")
def system_backends():
    """Sondea motores locales (Zenith, DJI Thermal SDK, ODM 3.6.2, GDAL/PDAL/ExifTool) y hardware."""
    cfg = load_config()
    zenith_bin = resolve_zenith_bin(APP_DIR)
    dji_bin, _dji_env = resolve_dji_irp(APP_DIR, custom_sdk_dir=cfg.dji_sdk_dir or None)
    pdal_bin = resolve_pdal_bin()
    exiftool_bin = resolve_exiftool_bin()
    odm_info = probe_odm_native(custom_path=cfg.odm_native_path or None)
    hw = detect_hardware()
    return {
        "runtime": runtime_mode(),
        "desktop": os.environ.get("RAPTOR_DESKTOP", "").strip() == "1",
        "zenith": {"available": zenith_bin is not None, "path": str(zenith_bin) if zenith_bin else None},
        "dji_irp": {"available": dji_bin is not None, "path": str(dji_bin) if dji_bin else None},
        "gdal": {
            "available": gdal is not None,
            "version": gdal.VersionInfo("RELEASE_NAME") if gdal is not None else None,
        },
        "pdal": {"available": pdal_bin is not None, "path": pdal_bin},
        "exiftool": {"available": exiftool_bin is not None, "path": exiftool_bin},
        "odm": odm_info,
        "hardware": hw,
    }


# ── Geovisor: activa la misión y redirige a /geovisor/index.html?mission=<nombre> ──
@app.get("/view/{mission}")
def view_mission(mission: str):
    safe, mission_dir = _mission_dir(mission)
    _refuse_if_other_mission_running(safe)
    running = _running_mission() == safe
    if not running and not (mission_dir / "tiles" / "bounds.json").exists():
        raise HTTPException(404, "esta misión todavía no tiene tiles generados")
    _activate_mission_state(safe, mission_dir)
    return RedirectResponse(url=f"/geovisor/index.html?mission={safe}")


# ── Rutas dinámicas ANTES de los mounts estáticos (M2, M3, O3) ──────────
_GEOVISOR_INDEX_CACHE: dict[str, object] = {"path": None, "mtime": None, "html": None}


def _resolve_subpath_in_base(base: Path, rel_path: str) -> Path:
    if not rel_path or "\x00" in rel_path or rel_path.startswith(("/", "\\")):
        raise HTTPException(403, "Ruta inválida")
    try:
        base_res = base.resolve()
        target = (base_res / rel_path).resolve()
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(403, "Ruta inválida")
    if not target.is_relative_to(base_res) or target == base_res:
        raise HTTPException(403, "Acceso fuera del directorio permitido")
    return target


def _serve_geovisor_index() -> HTMLResponse:
    p = GEOVISOR_DIR / "index.html"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        raise HTTPException(404, "geovisor/index.html no encontrado")
    p_str = str(p)
    if _GEOVISOR_INDEX_CACHE["path"] != p_str or _GEOVISOR_INDEX_CACHE["mtime"] != mtime:
        _GEOVISOR_INDEX_CACHE["html"] = p.read_text(encoding="utf-8")
        _GEOVISOR_INDEX_CACHE["mtime"] = mtime
        _GEOVISOR_INDEX_CACHE["path"] = p_str
    return HTMLResponse(_inject_raptor_token_meta(str(_GEOVISOR_INDEX_CACHE["html"])))


@app.get("/geovisor/", response_class=HTMLResponse)
def geovisor_index_slash():
    return _serve_geovisor_index()


@app.get("/geovisor/index.html", response_class=HTMLResponse)
def geovisor_index_html():
    return _serve_geovisor_index()


@app.get("/geovisor/outputs/{path:path}")
def geovisor_outputs(path: str):
    if _active_mission:
        base = RUNS_ROOT / _active_mission / "outputs"
        target = _resolve_subpath_in_base(base, path)
        if target.is_file():
            return FileResponse(str(target))
        raise HTTPException(404, "Archivo de salida no encontrado")

    fallback = _resolve_subpath_in_base(APP_DIR / "outputs", path)
    if fallback.is_file():
        return FileResponse(str(fallback))
    raise HTTPException(404, "Archivo de salida no encontrado")


@app.get("/geovisor/tiles/{path:path}")
def geovisor_tiles(path: str):
    if _active_mission:
        m_base = RUNS_ROOT / _active_mission / "tiles"
        m_target = _resolve_subpath_in_base(m_base, path)
        if m_target.is_file():
            return FileResponse(str(m_target))

    g_base = GEOVISOR_DIR / "tiles"
    g_target = _resolve_subpath_in_base(g_base, path)
    if g_target.is_file():
        return FileResponse(str(g_target))
    raise HTTPException(404, "Tile no encontrado")


@app.get("/static/fonts/{path:path}")
def static_fonts(path: str):
    g_target = _resolve_subpath_in_base(GEOVISOR_DIR / "fonts", path)
    if g_target.is_file():
        return FileResponse(str(g_target))
    s_target = _resolve_subpath_in_base(STATIC_DIR / "fonts", path)
    if s_target.is_file():
        return FileResponse(str(s_target))
    raise HTTPException(404, "Fuente no encontrada")


app.mount("/geovisor", StaticFiles(directory=str(GEOVISOR_DIR), html=True, follow_symlink=True), name="geovisor")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR), follow_symlink=True), name="static")


def _emit_readiness_json(actual_port: int) -> None:
    """Emite exactamente una línea JSON de arranque a stdout (contrato Tauri lib.rs)."""
    payload = {
        "raptor_ready": True,
        "port": int(actual_port),
        "token_sha256": hashlib.sha256(_session_token().encode("utf-8")).hexdigest(),
    }
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def serve_webapp(host: str | None = None, port: int | None = None) -> None:
    """Arranque unificado compatible con Tauri Desktop (`port=0`), CLI nativo y Docker."""
    import uvicorn

    global SESSION_TOKEN
    env_tok = os.environ.get("RAPTOR_SESSION_TOKEN", "").strip()
    if env_tok:
        SESSION_TOKEN = env_tok

    if host is None:
        env_host = os.environ.get("RAPTOR_HOST", "").strip()
        host = env_host or ("127.0.0.1" if runtime_mode() == "native" else "0.0.0.0")

    if port is None:
        env_port = os.environ.get("RAPTOR_PORT", "").strip()
        port = int(env_port) if env_port else 8080

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE") and is_windows():
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, int(port)))
    sock.listen(128)
    sock.set_inheritable(False)
    actual_port = int(sock.getsockname()[1])

    class _ReadyUvicornServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                _emit_readiness_json(actual_port)

    config = uvicorn.Config(app, host=host, port=actual_port, log_level="info")
    server = _ReadyUvicornServer(config)

    if os.environ.get("RAPTOR_WATCH_STDIN", "").strip() == "1":

        def _watch_stdin() -> None:
            try:
                while True:
                    chunk = sys.stdin.buffer.read(4096)
                    if not chunk:
                        break
            except Exception:
                pass
            try:
                if _state is not None and not _state.done and getattr(_state, "run", None) is not None:
                    _state.run.kill()
            except Exception:
                pass
            server.should_exit = True

        threading.Thread(target=_watch_stdin, daemon=True).start()

    if os.environ.get("RAPTOR_DESKTOP", "").strip() != "1":
        display_host = "localhost" if host in ("0.0.0.0", "127.0.0.1") else host
        print(
            f"\n"
            f"╔══════════════════════════════════════════════════╗\n"
            f"║  RAPTOR UAV photogrammetric pipeline             ║\n"
            f"║                                                  ║\n"
            f"║  Open in your browser:                           ║\n"
            f"║  -> http://{display_host}:{actual_port}          ║\n"
            f"╚══════════════════════════════════════════════════╝\n",
            file=sys.stderr,
        )

    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        try:
            sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    cli_port = int(sys.argv[1]) if len(sys.argv) > 1 else None
    serve_webapp(port=cli_port)
