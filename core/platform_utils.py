"""Utilidades multiplataforma (Linux + Windows) basadas únicamente en stdlib y ctypes.

Provee detección de sistema operativo y modo de ejecución, lectura de RAM en
Windows, afinidad de CPU, terminación de árboles de procesos, validación segura
de rutas y resolución de binarios/herramientas externas (DJI Thermal SDK,
Zenith, PDAL, ExifTool y grillas PROJ/EGM96).
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from typing import Any, Sequence

_WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]")


def is_windows() -> bool:
    """True si el proceso corre sobre Windows nativo."""
    return sys.platform == "win32"


def is_linux() -> bool:
    """True si el proceso corre sobre Linux."""
    return sys.platform.startswith("linux")


def in_docker() -> bool:
    """True si el proceso corre dentro de un contenedor Docker (`/.dockerenv`)."""
    return os.path.exists("/.dockerenv")


def runtime_mode() -> str:
    """Determina el modo de ejecución efectivo (`"docker"` o `"native"`).

    Precedencia:
      1. `RAPTOR_RUNTIME=docker` -> `"docker"`, `RAPTOR_RUNTIME=native` -> `"native"`.
      2. Presencia de `/.dockerenv` -> `"docker"`.
      3. Windows -> `"native"`.
      4. Linux/POSIX fuera de Docker sin override -> `"native"`.
    """
    env_val = os.environ.get("RAPTOR_RUNTIME", "").strip().lower()
    if env_val == "docker":
        return "docker"
    if env_val == "native":
        return "native"
    if in_docker():
        return "docker"
    if is_windows():
        return "native"
    return "native"


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def get_available_ram_mb() -> int | None:
    """RAM física disponible en MiB en Windows vía `GlobalMemoryStatusEx`.

    En Linux devuelve `None` para que `scripts/hardware.py` conserve su lógica
    `/proc/meminfo` + cgroup v2/v1 sin alteraciones.
    """
    if not is_windows():
        return None
    try:
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        if not ok:
            return None
        return int(status.ullAvailPhys // (1024 * 1024))
    except Exception:
        return None


def get_cpu_affinity_mask(slot_idx: int, slots: int, conc: int) -> list[int]:
    """Calcula la lista de CPUs lógicas para un slot de procesamiento paralelo.

    En Linux respeta `os.sched_getaffinity(0)` y prioriza 1 hilo por núcleo
    físico antes de hermanos SMT/HT; en Windows particiona los núcleos lógicos
    disponibles (acotados a 64 para la máscara de afinidad de grupo único).
    """
    conc_n = max(1, int(conc))
    total_slots = max(1, int(slots))
    idx = max(0, int(slot_idx)) % total_slots

    allowed: list[int] = []
    if not is_windows():
        try:
            allowed = sorted(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            allowed = []
    if not allowed:
        n_cpus = os.cpu_count() or 1
        if is_windows():
            n_cpus = min(n_cpus, 64)
        allowed = list(range(n_cpus))

    ordered = list(allowed)
    if is_linux():
        topo_dir = os.environ.get("RAPTOR_CPU_TOPOLOGY_DIR", "/sys/devices/system/cpu")
        by_core: dict[tuple[str, str], list[int]] = {}
        for cpu in allowed:
            core_id = str(cpu)
            pkg_id = "0"
            try:
                with open(os.path.join(topo_dir, f"cpu{cpu}", "topology", "core_id"), encoding="utf-8") as fh:
                    v = fh.read().strip()
                    if v:
                        core_id = v
            except OSError:
                pass
            try:
                with open(
                    os.path.join(topo_dir, f"cpu{cpu}", "topology", "physical_package_id"),
                    encoding="utf-8",
                ) as fh:
                    v = fh.read().strip()
                    if v:
                        pkg_id = v
            except OSError:
                pass
            by_core.setdefault((pkg_id, core_id), []).append(cpu)

        ordered = []
        queues = list(by_core.values())
        while queues:
            nxt: list[list[int]] = []
            for q in queues:
                ordered.append(q.pop(0))
                if q:
                    nxt.append(q)
            queues = nxt

    pool = ordered[idx::total_slots] if total_slots > 1 else ordered
    if not pool:
        pool = ordered
    return pool[:conc_n]


def apply_cpu_affinity(pid: int, cpu_ids: Sequence[int]) -> bool:
    """Aplica afinidad de CPU best-effort sobre `pid` en Linux o Windows."""
    ids = [int(c) for c in cpu_ids if int(c) >= 0]
    if not ids or pid is None or int(pid) <= 0:
        return False

    if is_windows():
        mask = 0
        for c in ids:
            if 0 <= c < 64:
                mask |= 1 << c
        if mask == 0:
            return False
        PROCESS_SET_INFORMATION = 0x0200
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = None
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION,
                False,
                int(pid),
            )
            if not handle:
                return False
            res = kernel32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask))
            return bool(res)
        except Exception:
            return False
        finally:
            if handle:
                try:
                    ctypes.windll.kernel32.CloseHandle(handle)
                except Exception:
                    pass

    try:
        os.sched_setaffinity(int(pid), set(ids))
        return True
    except (AttributeError, OSError, ValueError):
        return False


def _posix_descendant_pids(pid: int) -> list[int]:
    """Recolecta descendientes vía `/proc/{p}/task/*/children` (bottom-up seguro)."""
    seen: set[int] = {pid}
    descendants: list[int] = []
    frontier: list[int] = [pid]
    while frontier:
        p = frontier.pop()
        children: list[int] = []
        task_dir = f"/proc/{p}/task"
        try:
            tids = os.listdir(task_dir)
        except OSError:
            tids = [str(p)]
        for tid in tids:
            try:
                with open(f"/proc/{p}/task/{tid}/children", encoding="utf-8") as fh:
                    for tok in fh.read().split():
                        cpid = int(tok)
                        if cpid not in seen:
                            seen.add(cpid)
                            children.append(cpid)
            except (OSError, ValueError):
                continue
        descendants.extend(children)
        frontier.extend(children)
    return descendants


def kill_process_tree(pid: int) -> None:
    """Termina forzosamente un proceso y todo su árbol de hijos en POSIX o Windows."""
    if pid is None or int(pid) <= 0:
        return
    target = int(pid)

    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(target), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return

    sigkill = getattr(signal, "SIGKILL", 9)
    descendants = _posix_descendant_pids(target)
    for child_pid in reversed(descendants):
        try:
            os.kill(child_pid, sigkill)
        except OSError:
            pass
    try:
        os.kill(target, sigkill)
    except OSError:
        pass
    try:
        pgid = os.getpgid(target)
        if pgid > 0 and pgid != os.getpgrp():
            os.killpg(pgid, sigkill)
    except OSError:
        pass


def popen_new_group_kwargs() -> dict[str, Any]:
    """Kwargs portables para lanzar un subproceso en un grupo/sesión propia."""
    if is_windows():
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def safe_chmod(path: str | Path, mode: int) -> None:
    """Aplica `os.chmod` en POSIX; no-op seguro en Windows."""
    if is_windows():
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def is_unc_path(path: str | Path) -> bool:
    """True si `path` es una ruta UNC/dispositivo de red (`\\\\...` o `//...`)."""
    raw = str(path).strip()
    if not raw:
        return False
    if raw.startswith(("\\\\", "//")):
        return True
    low = raw.lower()
    return low.startswith(("\\\\?\\unc\\", "//?/unc/"))


def is_within_root(path: str | Path, root: str | Path) -> bool:
    """True si `path` resuelto cae dentro de `root` resuelto (o es igual a `root`).

    Rechaza rutas UNC, maneja diferencias de letra de unidad en Windows y
    raíces tipo `D:\\` sin lanzar excepciones.
    """
    if is_unc_path(path) or is_unc_path(root):
        return False
    try:
        p_res = Path(path).resolve()
        r_res = Path(root).resolve()
    except (OSError, ValueError, RuntimeError):
        return False

    try:
        return p_res.is_relative_to(r_res)
    except (ValueError, OSError):
        return False


def _prepend_env_paths(existing: str, dirs: Sequence[Path], sep: str) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for d in dirs:
        s = str(d)
        key = os.path.normcase(s)
        if s and key not in seen:
            seen.add(key)
            parts.append(s)
    if existing:
        for tok in existing.split(sep):
            if tok and os.path.normcase(tok) not in seen:
                seen.add(os.path.normcase(tok))
                parts.append(tok)
    return sep.join(parts)


def resolve_dji_irp(
    app_dir: str | Path,
    custom_sdk_dir: str | Path | None = None,
) -> tuple[Path | None, dict[str, str]]:
    """Resuelve el binario `dji_irp(.exe)` del DJI Thermal SDK y su entorno de librerías.

    Respeta `custom_sdk_dir` y `RAPTOR_DJI_SDK_DIR`. En Windows antepone el
    directorio de DLLs a `PATH`; en Linux antepone `tsdk-core/lib/linux/release_x64`
    (y el directorio del binario si aplica) a `LD_LIBRARY_PATH`.
    """
    candidates_roots: list[Path] = []
    for raw in (custom_sdk_dir, os.environ.get("RAPTOR_DJI_SDK_DIR", "")):
        if raw and str(raw).strip() and not is_unc_path(raw):
            candidates_roots.append(Path(str(raw).strip()))
    app_p = Path(app_dir)
    candidates_roots.append(app_p / "dji_thermal_sdk")
    candidates_roots.append(app_p)

    win = is_windows()
    exe_name = "dji_irp.exe" if win else "dji_irp"
    plat_sub = "windows" if win else "linux"

    for root in candidates_roots:
        if not root.is_dir():
            continue
        bin_candidates = [
            (
                root / "utility" / "bin" / plat_sub / "release_x64" / exe_name,
                [
                    root / "tsdk-core" / "lib" / plat_sub / "release_x64",
                    root / "utility" / "bin" / plat_sub / "release_x64",
                ],
            ),
            (
                root / plat_sub / "release_x64" / exe_name,
                [root / plat_sub / "release_x64"],
            ),
            (
                root / exe_name,
                [root],
            ),
        ]
        for bin_path, lib_dirs in bin_candidates:
            if bin_path.is_file():
                existing_lib_dirs = [d for d in lib_dirs if d.is_dir()]
                if not existing_lib_dirs:
                    existing_lib_dirs = [bin_path.parent]
                env = os.environ.copy()
                if win:
                    env["PATH"] = _prepend_env_paths(env.get("PATH", ""), existing_lib_dirs, ";")
                else:
                    env["LD_LIBRARY_PATH"] = _prepend_env_paths(
                        env.get("LD_LIBRARY_PATH", ""),
                        existing_lib_dirs,
                        ":",
                    )
                return bin_path, env

    return None, {}


def resolve_zenith_bin(app_dir: str | Path) -> Path | None:
    """Resuelve el binario `zenith` (`ZENITH_BIN`, sidecar, `PATH`, builds locales)."""
    exe_name = "zenith.exe" if is_windows() else "zenith"
    app_p = Path(app_dir).resolve()

    env_bin = os.environ.get("ZENITH_BIN", "").strip()
    if env_bin and not is_unc_path(env_bin):
        p = Path(env_bin)
        if p.is_file():
            return p

    sidecar_candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        sidecar_candidates.append(Path(sys.executable).resolve().parent / exe_name)
    sidecar_candidates.extend([app_p / exe_name, app_p / "bin" / exe_name])
    for cand in sidecar_candidates:
        if cand.is_file():
            return cand

    which_bin = shutil.which("zenith")
    if which_bin:
        return Path(which_bin)

    for rel_cand in (
        app_p.parent / "zenith" / "target" / "release" / exe_name,
        app_p / "zenith" / "target" / "release" / exe_name,
    ):
        if rel_cand.is_file():
            return rel_cand

    return None


def resolve_pdal_bin() -> str | None:
    """Resuelve el binario `pdal` (`RAPTOR_PDAL_BIN`, `PATH`, Conda/Pixi, ODM SuperBuild)."""
    env_bin = os.environ.get("RAPTOR_PDAL_BIN", "").strip()
    if env_bin and not is_unc_path(env_bin) and os.path.isfile(env_bin):
        return env_bin

    found = shutil.which("pdal")
    if found:
        return found if is_windows() else "pdal"

    candidates: list[Path] = []
    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if conda_prefix:
        cp = Path(conda_prefix)
        if is_windows():
            candidates.append(cp / "Library" / "bin" / "pdal.exe")
        else:
            candidates.append(cp / "bin" / "pdal")

    odm_dir = os.environ.get("RAPTOR_ODM_DIR", "").strip()
    if odm_dir and not is_unc_path(odm_dir):
        exe = "pdal.exe" if is_windows() else "pdal"
        candidates.append(Path(odm_dir) / "SuperBuild" / "install" / "bin" / exe)

    if not is_windows():
        candidates.append(Path("/code/SuperBuild/install/bin/pdal"))

    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def resolve_exiftool_bin() -> str | None:
    """Resuelve el binario `exiftool` (`RAPTOR_EXIFTOOL_BIN`, `PATH`, Conda/Pixi, ODM)."""
    env_bin = os.environ.get("RAPTOR_EXIFTOOL_BIN", "").strip()
    if env_bin and not is_unc_path(env_bin) and os.path.isfile(env_bin):
        return env_bin

    if is_windows():
        for name in ("exiftool", "exiftool.exe", "exiftool(-k).exe"):
            found = shutil.which(name)
            if found:
                return found
    else:
        if shutil.which("exiftool"):
            return "exiftool"

    candidates: list[Path] = []
    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if conda_prefix:
        cp = Path(conda_prefix)
        if is_windows():
            candidates.extend(
                [
                    cp / "Library" / "bin" / "exiftool.exe",
                    cp / "Library" / "bin" / "exiftool.bat",
                    cp / "Scripts" / "exiftool.exe",
                ]
            )
        else:
            candidates.append(cp / "bin" / "exiftool")

    odm_dir = os.environ.get("RAPTOR_ODM_DIR", "").strip()
    if odm_dir and not is_unc_path(odm_dir):
        exe = "exiftool.exe" if is_windows() else "exiftool"
        candidates.append(Path(odm_dir) / "SuperBuild" / "install" / "bin" / exe)

    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def find_egm96_grid() -> str | None:
    """Localiza la grilla vertical EGM96 (`us_nga_egm96_15.tif` o `egm96_15.gtx`)."""
    explicit = os.environ.get("RAPTOR_EGM96_GRID", "").strip()
    if explicit and os.path.isfile(explicit):
        return explicit

    proj_dirs: list[str] = []
    for env_key in ("PROJ_DATA", "PROJ_LIB"):
        val = os.environ.get(env_key, "").strip()
        if val:
            proj_dirs.extend(p for p in val.split(os.pathsep) if p)

    conda_prefix = os.environ.get("CONDA_PREFIX", "").strip()
    if conda_prefix:
        proj_dirs.append(os.path.join(conda_prefix, "Library", "share", "proj"))
        proj_dirs.append(os.path.join(conda_prefix, "share", "proj"))

    proj_dirs.extend(["/usr/share/proj", "/code/SuperBuild/install/share/proj"])

    try:
        import pyproj

        pdir = pyproj.datadir.get_data_dir()
        if pdir:
            proj_dirs.append(pdir)
    except Exception:
        pass

    grid_names = ("us_nga_egm96_15.tif", "egm96_15.gtx")
    for pdir in proj_dirs:
        if not pdir:
            continue
        for gname in grid_names:
            cand = os.path.join(pdir, gname)
            if os.path.isfile(cand):
                return cand
    return None


def native_subprocess_env(
    base_env: dict[str, str] | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, str]:
    """Construye un entorno seguro para subprocesos nativos (UTF-8 + tempdir aislado)."""
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUTF8"] = "1"
    if cache_dir is not None and str(cache_dir).strip():
        cstr = str(cache_dir)
        for key in ("TEMP", "TMP", "TMPDIR", "CPL_TMPDIR"):
            env[key] = cstr
    return env


def check_free_disk_bytes(path: str | Path) -> int | None:
    """Devuelve bytes libres en el volumen de `path` (sube al ancestro existente si no existe)."""
    try:
        p = Path(path)
        while not p.exists():
            parent = p.parent
            if parent == p:
                break
            p = parent
        if not p.exists():
            return None
        return int(shutil.disk_usage(p).free)
    except OSError:
        return None
