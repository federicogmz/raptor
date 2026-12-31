"""Adaptador para ODM 3.6.2 nativo en Windows (M6, R2, R4).

Resuelve la instalación local de ODM 3.6.2, replica el entorno aislado de
`win32env.bat` (limpiando overrides de pixi/conda como `PROJ_DATA` y
`PYTHONHOME`, y aislando `__pycache__` y temporales en `cache_dir`), construye
el comando de lanzamiento vía `core/odm_launch_shim.py` (`-X utf8`), expone
sonda de diagnóstico (`probe_odm_native`) y clasifica códigos/trazas OOM o
fatales de POSIX y Windows.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import subprocess
from typing import Sequence

from core.config import load_config
from core.odm_launch_shim import ANCLA_FIN, ANCLA_INICIO, MARKER
from core.platform_utils import is_unc_path, is_windows

ODM_362_DOWNLOAD_URL = "https://github.com/OpenDroneMap/ODM/releases/download/v3.6.2/ODM_Setup_3.6.2.exe"

_SHIM_PATH = Path(__file__).resolve().parent / "odm_launch_shim.py"

# Variables heredadas de pixi/conda/entorno padre que contaminan el Python y
# GDAL/PROJ/PDAL embebidos de ODM.
_CONDA_PIXI_ENV_KEYS_TO_STRIP = (
    "PROJ_DATA",
    "PROJ_LIB",
    "GDAL_DATA",
    "GDAL_DRIVER_PATH",
    "PDAL_DRIVER_PATH",
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_SHLVL",
    "CONDA_PYTHON_EXE",
    "CONDA_EXE",
    "PIXI_ENVIRONMENT_NAME",
    "PIXI_PROJECT_ROOT",
    "PIXI_PROJECT_NAME",
    "PIXI_PROJECT_MANIFEST",
    "PIXI_IN_SHELL",
)

# Códigos de salida fatales/OOM: POSIX (137 SIGKILL, 143 SIGTERM) y Windows
# NTSTATUS / MSVC C++ exception (tanto signed como unsigned 32-bit).
_FATAL_EXIT_CODES = frozenset(
    {
        137,
        143,
        -9,
        0xC0000017,  # STATUS_NO_MEMORY (3221225495)
        -1073741801,
        0xE06D7363,  # MSVC C++ EH exception, p.ej. std::bad_alloc (3765269347)
        -529697949,
        0xC0000409,  # STATUS_STACK_BUFFER_OVERRUN / fastfail (3221226505)
        -1073740791,
        0xC0000005,  # STATUS_ACCESS_VIOLATION (3221225477)
        -1073741819,
    }
)

_OOM_LOG_MARKERS = (
    "std::bad_alloc",
    "bad_alloc",
    "memoryerror",
    "ran out of memory",
    "winerror 1455",
    "out of memory",
    "cannot allocate memory",
)


def is_valid_odm_dir(path: str | Path) -> bool:
    """True si `path` es un directorio ODM válido (`run.py`, `opendm/`, `stages/`)."""
    if not path or is_unc_path(path):
        return False
    p = Path(path)
    return p.is_dir() and (p / "run.py").is_file() and (p / "opendm").is_dir() and (p / "stages").is_dir()


def find_odm_python(odm_dir: str | Path) -> Path | None:
    """Localiza el intérprete Python embebido dentro de una instalación de ODM."""
    root = Path(odm_dir)
    candidates = [
        root / "venv" / "Scripts" / "python.exe",
        root / "python" / "python.exe",
        root / "venv" / "bin" / "python3",
        root / "venv" / "bin" / "python",
        root / "python" / "python",
        root / "python" / "bin" / "python3",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_odm_native(custom_path: str | Path | None = None) -> Path | None:
    """Descubre la instalación nativa de ODM 3.6.2 siguiendo el orden de prioridad."""
    candidates: list[str] = []
    if custom_path and str(custom_path).strip():
        candidates.append(str(custom_path).strip())

    try:
        cfg_odm = load_config().odm_native_path.strip()
        if cfg_odm:
            candidates.append(cfg_odm)
    except Exception:
        pass

    env_odm = os.environ.get("RAPTOR_ODM_DIR", "").strip()
    if env_odm:
        candidates.append(env_odm)

    candidates.extend([r"C:\ODM", r"D:\ODM", r"E:\ODM"])

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        candidates.append(os.path.join(local_appdata, "ODM"))

    program_files = os.environ.get("ProgramFiles", "").strip()
    if program_files:
        candidates.append(os.path.join(program_files, "ODM"))

    seen: set[str] = set()
    for raw in candidates:
        if not raw or is_unc_path(raw):
            continue
        key = os.path.normcase(raw)
        if key in seen:
            continue
        seen.add(key)
        p = Path(raw)
        if is_valid_odm_dir(p):
            return p.resolve()
    return None


def _strip_env_keys(env: dict[str, str], keys: Sequence[str]) -> None:
    upper_targets = {k.upper() for k in keys}
    to_del = [k for k in env if k.upper() in upper_targets]
    for k in to_del:
        del env[k]


def build_odm_env(
    odm_dir: str | Path,
    cache_dir: str | Path | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construye el entorno aislado de ODM replicando `win32env.bat` (R2, R4).

    - Limpia `PROJ_DATA`, `PYTHONHOME` y overrides de pixi/conda.
    - Configura `PATH`, `GDAL_DATA`, `GDAL_DRIVER_PATH`, `PROJ_LIB`,
      `PDAL_DRIVER_PATH`, `OSFMBASE`, `VIRTUAL_ENV`, `PYTHONPATH` y `PYTHONUTF8=1`.
    - Redirige `PYTHONPYCACHEPREFIX` a `<cache_dir>/odm_pycache` (cero
      escrituras de `__pycache__` en `C:\\ODM`) y `TEMP`/`TMP`/`TMPDIR`/`CPL_TMPDIR`
      hacia `cache_dir`.
    """
    odm_root = Path(odm_dir).resolve()
    env = dict(os.environ if base_env is None else base_env)

    _strip_env_keys(env, _CONDA_PIXI_ENV_KEYS_TO_STRIP)
    env.pop("RAPTOR_SESSION_TOKEN", None)

    sb_install = odm_root / "SuperBuild" / "install"
    sb_bin = sb_install / "bin"
    sb_lib = sb_install / "lib"
    sb_data = sb_bin / "data"
    sb_opensfm = sb_bin / "opensfm"
    sb_opensfm_bin = sb_opensfm / "bin"
    venv_dir = odm_root / "venv"
    venv_scripts = venv_dir / "Scripts"
    venv_bin = venv_dir / "bin"
    python_dir = odm_root / "python"

    # Coincide con `win32env.bat` de ODM 3.6.2: venv\Scripts antes de SuperBuild\install\bin y opensfm\bin
    path_prefix: list[str] = [str(venv_scripts), str(sb_bin), str(sb_opensfm_bin), str(sb_lib)]
    if venv_bin.is_dir():
        path_prefix.append(str(venv_bin))
    if python_dir.is_dir():
        path_prefix.append(str(python_dir))

    existing_path = env.get("PATH") or env.get("Path") or ""
    # Mantener una única clave PATH limpia (en Windows pueden coexistir Path/PATH en dicts)
    for k in [k for k in env if k.upper() == "PATH"]:
        del env[k]
    sep = os.pathsep
    path_parts = list(path_prefix)
    if existing_path:
        path_parts.append(existing_path)
    env["PATH"] = sep.join(path_parts)

    # Rutas reales del instalador ODM 3.6.2 (`win32env.bat` / `innosetup.iss`), con fallback a share/ y lib/
    gdal_data_bin = sb_data / "gdal"
    gdal_data_share = sb_install / "share" / "gdal"
    env["GDAL_DATA"] = str(gdal_data_bin if gdal_data_bin.is_dir() or not gdal_data_share.is_dir() else gdal_data_share)

    gdal_plugins_bin = sb_bin / "gdalplugins"
    gdal_plugins_lib = sb_lib / "gdalplugins"
    gdal_plugins = gdal_plugins_bin if gdal_plugins_bin.is_dir() or not gdal_plugins_lib.is_dir() else gdal_plugins_lib
    env["GDAL_DRIVER_PATH"] = str(gdal_plugins)

    proj_bin = sb_data / "proj"
    proj_share = sb_install / "share" / "proj"
    env["PROJ_LIB"] = str(proj_bin if proj_bin.is_dir() or not proj_share.is_dir() else proj_share)

    pdal_plugins = sb_bin if sb_data.is_dir() or not (sb_lib / "pdal").is_dir() else (sb_lib / "pdal")
    env["PDAL_DRIVER_PATH"] = str(pdal_plugins)

    env["OSFMBASE"] = str(sb_opensfm_bin if sb_opensfm_bin.is_dir() or not sb_opensfm.is_dir() else sb_opensfm)
    env["VIRTUAL_ENV"] = str(venv_dir)
    pyvenv_cfg = venv_dir / "pyvenv.cfg"
    if pyvenv_cfg.is_file():
        env["PYENVCFG"] = str(pyvenv_cfg)

    py_paths = [str(odm_root), str(venv_dir), str(sb_opensfm), str(sb_lib / "python")]
    if sb_lib.is_dir():
        for py_sub in sorted(sb_lib.glob("python3*")):
            if py_sub.is_dir() and str(py_sub) not in py_paths:
                py_paths.append(str(py_sub))
    env["PYTHONPATH"] = sep.join(py_paths)
    env["PYTHONUTF8"] = "1"

    if cache_dir is not None and str(cache_dir).strip():
        cache_p = Path(cache_dir)
        env["PYTHONPYCACHEPREFIX"] = str(cache_p / "odm_pycache")
        cstr = str(cache_p)
        for key in ("TEMP", "TMP", "TMPDIR", "CPL_TMPDIR"):
            env[key] = cstr

    return env


def build_odm_command(
    odm_dir: str | Path,
    python_bin: str | Path,
    project_parent: str | Path,
    project_name: str,
    odm_args: Sequence[str] = (),
) -> list[str]:
    """Construye el comando para lanzar ODM 3.6.2 vía `core/odm_launch_shim.py` + `-X utf8`."""
    run_py = Path(odm_dir) / "run.py"
    return [
        str(python_bin),
        "-X",
        "utf8",
        str(_SHIM_PATH),
        str(run_py),
        "--project-path",
        str(project_parent),
        str(project_name),
        *[str(a) for a in odm_args],
    ]


def _detect_odm_version(odm_dir: Path) -> str | None:
    for fname in ("VERSION", "version.txt"):
        p = odm_dir / fname
        if p.is_file():
            try:
                text = p.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text.splitlines()[0].strip()
            except OSError:
                continue
    return None


def _detect_multispectral_patch_status(odm_dir: Path) -> str:
    run_opensfm = odm_dir / "stages" / "run_opensfm.py"
    if not run_opensfm.is_file():
        return "missing_file"
    try:
        content = run_opensfm.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return "unreadable"
    if MARKER in content:
        return "already_patched"
    if ANCLA_INICIO in content and ANCLA_FIN in content:
        return "shim_ready"
    return "unknown_anchors"


def _probe_gpu_cuda() -> tuple[bool, str | None, bool]:
    """Detecta GPU NVIDIA (`nvidia-smi -L`) y disponibilidad CUDA (`nvcuda.dll` en Windows)."""
    gpu_available = False
    gpu_name: str | None = None
    cuda_available = False

    nvsmi = shutil.which("nvidia-smi")
    if nvsmi:
        try:
            r = subprocess.run([nvsmi, "-L"], capture_output=True, text=True, timeout=5, check=False)
            if r.returncode == 0 and r.stdout.strip():
                first = r.stdout.strip().splitlines()[0].strip()
                if first:
                    gpu_available = True
                    gpu_name = first
        except (OSError, subprocess.SubprocessError):
            pass

    if is_windows():
        nvcuda_ok = False
        try:
            ctypes.WinDLL("nvcuda.dll")
            nvcuda_ok = True
        except OSError:
            sys_root = os.environ.get("SystemRoot", r"C:\Windows")
            nvcuda_ok = os.path.isfile(os.path.join(sys_root, "System32", "nvcuda.dll"))
        cuda_available = gpu_available and nvcuda_ok
    else:
        cuda_available = gpu_available

    return gpu_available, gpu_name, cuda_available


def probe_odm_native(custom_path: str | Path | None = None) -> dict:
    """Diagnostica disponibilidad, versión, GPU/CUDA y estado del parche de ODM 3.6.2 nativo."""
    errors: list[str] = []
    odm_dir = find_odm_native(custom_path=custom_path)
    gpu_available, gpu_name, cuda_available = _probe_gpu_cuda()

    if odm_dir is None:
        errors.append("No se encontró una instalación válida de ODM 3.6.2 nativa.")
        return {
            "available": False,
            "path": None,
            "python_bin": None,
            "version": None,
            "gpu_available": gpu_available,
            "gpu_name": gpu_name,
            "cuda_available": cuda_available,
            "multispectral_patch_status": "unavailable",
            "download_url": ODM_362_DOWNLOAD_URL,
            "errors": errors,
        }

    py_bin = find_odm_python(odm_dir)
    if py_bin is None:
        errors.append(f"No se encontró el Python embebido dentro de '{odm_dir}'.")

    version = _detect_odm_version(odm_dir)
    patch_status = _detect_multispectral_patch_status(odm_dir)

    return {
        "available": py_bin is not None,
        "path": str(odm_dir),
        "python_bin": str(py_bin) if py_bin is not None else None,
        "version": version,
        "gpu_available": gpu_available,
        "gpu_name": gpu_name,
        "cuda_available": cuda_available,
        "multispectral_patch_status": patch_status,
        "download_url": ODM_362_DOWNLOAD_URL,
        "errors": errors,
    }


def is_windows_oom_or_fatal(returncode: int | None, log_text: str = "") -> bool:
    """True si `returncode` o `log_text` indican OOM o crash nativo (POSIX o Windows)."""
    if returncode == 0:
        return False
    if returncode is not None and int(returncode) in _FATAL_EXIT_CODES:
        return True
    if log_text:
        low = log_text.lower()
        if any(marker in low for marker in _OOM_LOG_MARKERS):
            return True
    return False
