"""Pipeline nativo multiplataforma de RAPTOR (Linux + Windows sin Docker).

Paridad con `docker/entrypoint.sh` (`57fd410` + `86b3551`): aislamiento por misión,
lockfile por misión, staging multiplataforma, ODM 3.6.2 vía shim en memoria,
reanudación stage-aware, escenas grandes y postproceso aislado por producto (O5).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Sequence
import zipfile

from core import config as cfg_mod, odm_native as odmn, platform_utils as pu, sources, staging, thermal_sensors as ts
from scripts import hardware as hw

APP_DIR = Path(os.environ.get("RAPTOR_APP_DIR") or Path(__file__).resolve().parent.parent).resolve()
MISSION_SUBDIRS = ("raw", "processing", "outputs", "preprocessing", "data", "tiles")
IMAGE_EXTS = (".jpg", ".jpeg", ".tif", ".tiff", ".png")
SENSOR_PROJECTS = {
    "rgb": "rgb_odm",
    "thermal": "thermal_native_odm",
    "multispectral": "multispectral_odm",
    "dband": "dband_odm",
}
_STAGE_RE = re.compile(r"Running ([A-Za-z0-9_]+) stage")
_TRUTHY, _FALSY = frozenset({"1", "true", "yes", "on"}), frozenset({"0", "false", "no", "off"})
_PREV_ARTS = (
    ".raptor_odm_ok .raptor_phase1_ok .raptor_sig .raptor_images.json.bak options.json images.json img_list.txt "
    "cameras.json opensfm openmvs odm_filterpoints odm_meshing odm_texturing odm_texturing_25d odm_georeferencing "
    "odm_orthophoto odm_dem odm_report entwine_pointcloud submodels"
).split()
_ORPHANS = _PREV_ARTS[9:19]
_CLEANUP_RELS = (
    "opensfm/features opensfm/matches opensfm/reports opensfm/tracks.csv opensfm/.tracks.csv.bak "
    "opensfm/reconstruction.backup.json opensfm/undistorted/tracks.csv opensfm/undistorted/images "
    "opensfm/undistorted/depthmaps opensfm/undistorted/openmvs/depthmaps odm_filterpoints/point_cloud.ply "
    "odm_meshing/odm_25dmesh.ply submodels"
).split()
_PURGE_RELS = (
    "opensfm/.tracks.csv.bak opensfm/undistorted opensfm/features opensfm/matches opensfm/reports "
    "opensfm/tracks.csv openmvs odm_filterpoints odm_texturing_25d submodels"
).split()
_LEEME = "RAPTOR - IMÁGENES TÉRMICAS RADIOMÉTRICAS CONVERTIDAS (Float32 / °C)\nDJI Thermal SDK v1.8 + EXIF/GPS.\n"


def parse_bool_env(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    low = str(val).strip().lower()
    return True if low in _TRUTHY else (False if low in _FALSY else default)


def _int_env(env: dict[str, str], key: str, default: int) -> int:
    raw = str(env.get(key, "") or "").strip()
    return int(raw) if raw.lstrip("-").isdigit() else default


def ensure_mission_dirs(mission_dir: Path) -> None:
    for sub in MISSION_SUBDIRS:
        (mission_dir / sub).mkdir(parents=True, exist_ok=True)


def _cache_dir(env: dict[str, str] | None = None) -> Path:
    raw = str((env if env is not None else os.environ).get("RAPTOR_CACHE_DIR", "") or "").strip()
    p = Path(raw) if raw else Path(cfg_mod.load_config().cache_dir.strip() or cfg_mod.default_cache_dir())
    p.mkdir(parents=True, exist_ok=True)
    return p


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pu.is_windows():
        h = None
        try:
            k32 = ctypes.windll.kernel32
            h, code = k32.OpenProcess(0x1000, False, int(pid)), ctypes.c_ulong()
            return bool(h and k32.GetExitCodeProcess(h, ctypes.byref(code)) and int(code.value) == 259)
        except Exception:
            return False
        finally:
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class MissionLock:
    """Lockfile exclusivo `mission_dir/.raptor_running.lock` con limpieza de huérfanos."""

    def __init__(self, mission_dir: Path):
        self.mission_dir = Path(mission_dir)
        self.lock_path = self.mission_dir / ".raptor_running.lock"
        self._acquired = False

    def _read_pid(self) -> int | None:
        try:
            d = json.loads(self.lock_path.read_text(encoding="utf-8", errors="replace").strip())
            return int(d["pid"]) if isinstance(d, dict) and "pid" in d else None
        except Exception:
            return None

    def acquire(self) -> None:
        self.mission_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = json.dumps({"pid": os.getpid(), "timestamp": now, "mission": self.mission_dir.name}) + "\n"
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(body)
                self._acquired = True
                return
            except FileExistsError:
                holder = self._read_pid()
                if holder is not None and holder != os.getpid() and _pid_alive(holder):
                    raise RuntimeError(f"La misión '{self.mission_dir.name}' ya está en ejecución (PID {holder}).")
                self.lock_path.unlink(missing_ok=True)
        raise RuntimeError(f"No se pudo adquirir lock exclusivo en '{self.lock_path}'.")

    def release(self) -> None:
        if self._acquired:
            self._acquired = False
            if self._read_pid() == os.getpid():
                self.lock_path.unlink(missing_ok=True)

    def __enter__(self) -> MissionLock:
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def mission_subprocess_env(
    mission_dir: Path,
    *,
    app_dir: Path = APP_DIR,
    cache_dir: Path | None = None,
    base_env: dict[str, str] | None = None,
    extra: dict[str, str | None] | None = None,
) -> dict[str, str]:
    env = pu.native_subprocess_env(base_env=base_env, cache_dir=cache_dir or _cache_dir(base_env))
    cfg_mod.apply_config_tool_env(env)
    env.pop("RAPTOR_SESSION_TOKEN", None)
    app_str = str(app_dir.resolve())
    pp = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if app_str not in pp:
        pp.insert(0, app_str)
    env["PYTHONPATH"] = os.pathsep.join(pp)
    env["RAPTOR_APP_DIR"] = app_str
    env["RAPTOR_TILES_DIR"] = str((mission_dir / "tiles").resolve())
    defaults = (
        ("ODM_RGB_DIR", "processing/rgb_odm"),
        ("ODM_MS_DIR", "processing/multispectral_odm"),
        ("ODM_THNAT_DIR", "processing/thermal_native_odm"),
        ("DSM_PATH", "outputs/dsm.tif"),
    )
    for k, v in defaults:
        env.setdefault(k, v)
    for k, v in (extra or {}).items():
        env.pop(k, None) if v is None else env.__setitem__(k, str(v))
    return env


@dataclass
class _Ctx:
    mdir: Path
    app: Path
    cache: Path
    env: dict[str, str]
    verbose: bool = False

    def sc(self, name: str, *args: str) -> list[str]:
        return [sys.executable, str(self.app / "scripts" / name), *args]

    def run(self, cmd: Sequence[str], *, env: dict[str, str] | None = None, timeout: int | None = None) -> int:
        kw = {"cwd": str(self.mdir), "env": env or self.env, "stdin": subprocess.DEVNULL, "timeout": timeout}
        return int(subprocess.run(list(cmd), **kw).returncode)

    def prog(self, *args: str) -> None:
        if (self.app / "scripts/progress.py").is_file():
            self.run(self.sc("progress.py", *args))

    def step(self, title: str, done: str, cmd: Sequence[str], log: str, *, env=None, timeout=None) -> int:
        self.prog("stage-header", title, "1", "1")
        e, lp = env or self.env, self.mdir / "outputs/logs" / f"{log}.log"
        lp.parent.mkdir(parents=True, exist_ok=True)
        if self.verbose:
            rc = self.run(cmd, env=e, timeout=timeout)
        else:
            with open(lp, "w", encoding="utf-8") as lf:
                kw = {"cwd": str(self.mdir), "env": e, "stdin": subprocess.DEVNULL, "stdout": lf, "timeout": timeout}
                rc = int(subprocess.run(list(cmd), stderr=subprocess.STDOUT, **kw).returncode)
            if rc != 0:
                print(f"❌ Falló {log} ({lp}):\n{lp.read_text(encoding='utf-8', errors='replace')}")
        if rc == 0:
            self.prog("done", done)
        return rc


def _hfile(path: Path, algo: str = "sha1") -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _nonempty(p: Path) -> bool:
    return p.is_file() and p.stat().st_size > 0


def _rm(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink(missing_ok=True)
    elif p.is_dir():
        shutil.rmtree(p)


def _rtxt(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace").strip() if p.is_file() else ""


def _count_imgs(pdir: Path) -> int:
    d = pdir / "images"
    return sum(1 for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS) if d.is_dir() else 0


def _eff_skip_3d(odm_args: Sequence[str], *, is_large: bool, env: dict[str, str]) -> bool:
    if "--use-3dmesh" in odm_args:
        return False
    if "--skip-3dmodel" in odm_args:
        return True
    b3d = str(env.get("RAPTOR_BUILD_3DMODEL", "") or "").strip().lower()
    s3d_raw = env.get("RAPTOR_SKIP_3DMODEL_LARGE_SCENE")
    s3d_off = str(s3d_raw or "1").strip().lower() in _FALSY
    want = b3d in _TRUTHY or (not b3d and s3d_raw is not None and s3d_off)
    return (not want) or (is_large and not s3d_off)


def build_odm_args(
    label: str,
    *,
    preset_cfg: dict,
    mission_dir: Path,
    fast_ortho_rgb: bool,
    fast_ortho_thermal: bool,
    env: dict[str, str] | None = None,
    gpu_available: bool | None = None,
    include_hybrid_ba: bool = True,
) -> list[str]:
    """Construye flags ODM con paridad exacta a `_odm_args` (`86b3551`)."""
    e = dict(os.environ if env is None else env)
    fq, pcq = str(preset_cfg["feature_quality"]), str(preset_cfg.get("pc_quality") or "medium")
    res, mf, mn = str(preset_cfg["res_cm"]), int(preset_cfg["min_features"]), int(preset_cfg["matcher_neighbors"])
    sfm, pname = str(preset_cfg["sfm_algorithm"]), str(preset_cfg.get("nombre") or "")
    ext = ["--mesh-size", "20000", "--mesh-octree-depth", "7"] if pname in ("vistazo", "tactico") else []

    gpu = gpu_available
    if gpu is None:
        g = e.get("GPU_DISPONIBLE", e.get("RAPTOR_GPU_AVAILABLE", "")).strip()
        gpu = (g == "1") if g else (False if e.get("ODM_NO_GPU") else bool(hw.gpu_info()[0]))
    ft_o = str(e.get("RAPTOR_FEATURE_TYPE", "") or "").strip().lower()
    ft = ["--feature-type", ft_o] if ft_o else (["--feature-type", "sift"] if gpu else [])
    b3d = str(e.get("RAPTOR_BUILD_3DMODEL", "")).strip().lower()
    s3d = str(e.get("RAPTOR_SKIP_3DMODEL_LARGE_SCENE", "")).strip().lower()
    want_3d = b3d in _TRUTHY or (not b3d and s3d in _FALSY)
    m3d = ([] if "--mesh-size" in ext else ["--mesh-size", "200000"]) if want_3d else ["--skip-3dmodel"]

    if label == "thermal":
        th_ft = str(e.get("RAPTOR_THERMAL_FEATURE_TYPE") or ft_o or "sift").strip().lower() or "sift"
        ft = ["--feature-type", th_ft]
        if not fast_ortho_thermal:
            pcq, mf, mn = "ultra", max(mf, 18000), max(mn, 16)
        mp = mission_dir / "processing/thermal_native_odm/.raptor_thermal_meta.json"
        allow = not parse_bool_env(e.get("RAPTOR_THERMAL_NO_AUTOTUNE"), False)
        if mp.is_file() and allow and parse_bool_env(e.get("RAPTOR_THERMAL_NON_DIRP"), True):
            try:
                d = json.loads(mp.read_text(encoding="utf-8"))
                nd = isinstance(d, dict) and d.get("backend") not in (None, "", "dji_dirp")
                ovr = d.get("recommended_odm_overrides") if nd else None
                if isinstance(ovr, dict):
                    cfq = str(ovr.get("feature_quality") or "").strip().lower()
                    fq = cfq if cfq in ("lowest", "low", "medium", "high", "ultra") else fq
                    mn = max(mn, int(ovr["matcher_neighbors"])) if "matcher_neighbors" in ovr else mn
                    rr = str(ovr.get("orthophoto_resolution_cm", "")).strip()
                    if re.fullmatch(r"\d+(?:\.\d+)?", rr) and math.isfinite(float(rr)) and float(rr) > float(res):
                        res = rr
            except Exception:
                pass
        ur = str(e.get("THERMAL_ORTHO_RES_CM", "") or "").strip()
        if ur and re.fullmatch(r"([0-9]+(\.[0-9]+)?|\.[0-9]+)", ur) and re.search(r"[1-9]", ur):
            res = ur
    elif label not in ("rgb", "multispectral", "dband"):
        raise ValueError(f"Sensor ODM desconocido: {label!r}")

    args = ["--feature-quality", fq, *ft, "--matcher-type", "flann"]
    if label == "rgb":
        args += f"--orthophoto-resolution {res} --dsm --dem-resolution {res} --crop 0 --dem-gapfill-steps 3".split()
    elif label == "thermal":
        args += "--radiometric-calibration camera --texturing-skip-global-seam-leveling".split()
        args += f"--orthophoto-resolution {res} --crop 0".split()
    elif label == "multispectral":
        args += (
            f"--radiometric-calibration camera+sun --dsm --dem-resolution {res} --crop 0 --dem-gapfill-steps 3".split()
        )
    else:
        args += f"--orthophoto-resolution {res} --crop 0".split()
    args += f"--min-num-features {mf} --matcher-neighbors {mn}".split()
    if label == "dband":
        args += f"--fast-orthophoto --sfm-algorithm {sfm} --skip-report".split()
    else:
        fast = fast_ortho_thermal if label == "thermal" else fast_ortho_rgb
        args += f"--pc-quality {pcq} --sfm-algorithm {sfm} --skip-report".split()
        args += (["--fast-orthophoto"] if fast else []) + m3d + ext
    if include_hybrid_ba and preset_cfg.get("hybrid_ba"):
        args.append("--use-hybrid-bundle-adjustment")
    return args


def compute_project_signature(proj_dir: Path, odm_args: Sequence[str], *, env: dict[str, str] | None = None) -> str:
    """Firma SHA-1 con paridad exacta a `_firma_proyecto_odm` (`86b3551`)."""
    e = dict(os.environ if env is None else env)
    parts = [f"flags={' '.join(str(a) for a in odm_args)}\n"]
    if (proj_dir / "images").is_dir():
        parts.extend(sorted(f"{p.name} {p.stat().st_size}\n" for p in (proj_dir / "images").iterdir() if p.is_file()))
    geo = proj_dir / "geo.txt"
    parts.append(f"geo={_hfile(geo)}\n" if geo.is_file() else "geo=none\n")
    if (proj_dir / ".exif_limpio_v1.json").is_file():
        parts.append(f"clean={_hfile(proj_dir / '.exif_limpio_v1.json')}\n")
    has_cam = any(a == "--cameras" or str(a).startswith("--cameras=") for a in odm_args)
    sf = proj_dir / ".raptor_camera_seed.json"
    if parse_bool_env(e.get("RAPTOR_CAMERA_SEED"), True) and not has_cam and _nonempty(sf):
        parts.append(f"camseed={_hfile(sf)}\n")
    if (proj_dir / "gcp_list.txt").is_file():
        parts.append(f"gcp={_hfile(proj_dir / 'gcp_list.txt')}\n")
    sp = _int_env(e, "RAPTOR_ODM_SPLIT", 0)
    if sp > 0:
        ov = _int_env(e, "RAPTOR_ODM_SPLIT_OVERLAP", 150)
        nb = str(e.get("RAPTOR_MERGE_SKIP_BLENDING", "0") or "0").strip().lower()
        ag = str(e.get("RAPTOR_ODM_SPLIT_ALLOW_GCP", "0") or "0").strip().lower()
        parts.append(f"split={sp}:{ov}:{nb}:{ag}\n")
    ls_t = _int_env(e, "RAPTOR_LARGE_SCENE_PHOTOS", hw.LARGE_SCENE_PHOTOS_DEFAULT)
    is_ls = ("--fast-orthophoto" not in odm_args) and (_count_imgs(proj_dir) > ls_t)
    if not _eff_skip_3d(odm_args, is_large=is_ls, env=e):
        parts.append("skip3d=0\n")
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


def odm_stage_finished(stage: str, logfile: Path | None = None, proj_dir: Path | None = None) -> bool:
    if proj_dir is not None and (proj_dir / f".raptor_stage_done_{stage}").is_file():
        return True
    if logfile is not None:
        pat = str(logfile.parent / f"{logfile.stem}.attempt*.log")
        for c in [logfile, *(Path(p) for p in sorted(glob.glob(pat)))]:
            if _nonempty(c) and f"Finished {stage} stage" in c.read_text(encoding="utf-8", errors="replace"):
                return True
    return False


def odm_tex_dir_ok(tex_dir: Path, proj_dir: Path, check_bands: bool = False) -> bool:
    if not (_nonempty(tex_dir / "odm_textured_model_geo.obj") and _nonempty(tex_dir / "odm_textured_model.mtl")):
        return False
    if check_bands:
        ud = proj_dir / "opensfm/undistorted"
        nvms = [p for p in ud.glob("reconstruction_*.nvm") if _nonempty(p)] if ud.is_dir() else []
        if len(nvms) > 1:
            o = [p for p in tex_dir.rglob("odm_textured_model_geo.obj") if len(p.relative_to(tex_dir).parts) <= 2]
            m = [p for p in tex_dir.rglob("odm_textured_model.mtl") if len(p.relative_to(tex_dir).parts) <= 2]
            if sum(_nonempty(p) for p in o) < len(nvms) or sum(_nonempty(p) for p in m) < len(nvms):
                return False
        for sub in tex_dir.iterdir():
            if sub.is_dir() and sub.name not in ("tmp", "packed"):
                if not (_nonempty(sub / "odm_textured_model_geo.obj") and _nonempty(sub / "odm_textured_model.mtl")):
                    return False
    return True


def detect_resume_stage(
    proj_dir: Path,
    *,
    fast_ortho: bool,
    needs_dsm: bool,
    needs_dtm: bool,
    skip_3dmodel: bool,
    use_3dmesh: bool = False,
    has_gcp: bool = False,
    logfile: Path | None = None,
) -> str:
    """Detecta etapa de reanudación ODM con paridad exacta a `57fd410`."""
    _ = has_gcp
    u3d, lf = bool(use_3dmesh), logfile
    skip_3d = True if (fast_ortho and not u3d) else skip_3dmodel
    ply = proj_dir / "opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply"
    omvs_ok = fast_ortho or (_nonempty(ply) and odm_stage_finished("openmvs", lf, proj_dir))
    flt_p = proj_dir / "odm_filterpoints/point_cloud.ply"
    flt_ok = _nonempty(flt_p) and odm_stage_finished("odm_filterpoints", lf, proj_dir)
    m25, m3d = proj_dir / "odm_meshing/odm_25dmesh.ply", proj_dir / "odm_meshing/odm_mesh.ply"
    m_art = _nonempty(m3d) if u3d else (_nonempty(m25) and (skip_3d or _nonempty(m3d)))
    mesh_ok = odm_stage_finished("odm_meshing", lf, proj_dir) and m_art
    t25, t3d = proj_dir / "odm_texturing_25d", proj_dir / "odm_texturing"
    t25_ok = odm_tex_dir_ok(t25, proj_dir, True) and (skip_3d or odm_tex_dir_ok(t3d, proj_dir, False))
    tex_ok = odm_stage_finished("mvs_texturing", lf, proj_dir) and (
        odm_tex_dir_ok(t3d, proj_dir, True) if u3d else t25_ok
    )
    if omvs_ok and flt_ok and mesh_ok and tex_ok:
        laz = proj_dir / "odm_georeferencing/odm_georeferenced_model.laz"
        if _nonempty(laz) and odm_stage_finished("odm_georeferencing", lf, proj_dir):
            dsm_ok = (not needs_dsm) or _nonempty(proj_dir / "odm_dem/dsm.tif")
            dtm_ok = (not needs_dtm) or _nonempty(proj_dir / "odm_dem/dtm.tif")
            if (needs_dsm or needs_dtm) and not (odm_stage_finished("odm_dem", lf, proj_dir) and dsm_ok and dtm_ok):
                return "odm_dem"
            ortho = proj_dir / "odm_orthophoto/odm_orthophoto.tif"
            if _nonempty(ortho) and odm_stage_finished("odm_orthophoto", lf, proj_dir):
                return "odm_report"
            return "odm_orthophoto"
        return "odm_georeferencing"
    u_imgs = proj_dir / "opensfm/undistorted/images"
    if not (u_imgs.is_dir() and any(u_imgs.iterdir())):
        return "needs_undistort"
    return (
        "openmvs"
        if not omvs_ok
        else ("odm_filterpoints" if not flt_ok else ("odm_meshing" if not mesh_ok else "mvs_texturing"))
    )


def odm_cleanup_intermediates(proj_dir: Path, skip_3dmodel: bool = True) -> None:
    if not proj_dir.is_dir():
        return
    omvs = proj_dir / "opensfm/undistorted/openmvs"
    targets = [*(proj_dir / r for r in _CLEANUP_RELS), *(omvs.glob("scene_dense*") if omvs.is_dir() else ())]
    if skip_3dmodel:
        targets.append(proj_dir / "odm_meshing/odm_mesh.ply")
    for t in targets:
        try:
            _rm(t)
        except OSError:
            pass


def purge_odm_intermediates_post_export(proj_dir: Path, *, optimize_disk: bool = True) -> None:
    if not optimize_disk or not (proj_dir / "opensfm").is_dir():
        return
    keep_3d = (proj_dir / ".raptor_keep_3dmodel").is_file()
    rels = [*_PURGE_RELS, "odm_meshing/odm_25dmesh.ply"] if keep_3d else [*_PURGE_RELS, "odm_meshing", "odm_texturing"]
    if any((t := proj_dir / r).exists() or t.is_symlink() for r in rels):
        for r in rels:
            _rm(proj_dir / r)
        (proj_dir / ".raptor_purgado").write_text("", encoding="utf-8")


def _write_odm_failure(
    lbl: str,
    st: int,
    last_st: str,
    att: int,
    lf: Path,
    fjson: Path,
    pf: Path | None,
    *,
    error: str | None = None,
) -> None:
    txt = lf.read_text(encoding="utf-8", errors="replace") if lf.is_file() else ""
    tail = "\n".join(txt.splitlines()[-200:])
    stage = m[-1] if (m := _STAGE_RE.findall(txt)) else last_st
    sig = {137: "SIGKILL", 143: "SIGTERM"}.get(st)
    if sig is None and 128 < st < 256:
        sig = {2: "SIGINT", 6: "SIGABRT", 9: "SIGKILL", 11: "SIGSEGV", 15: "SIGTERM"}.get(st - 128, f"SIG{st - 128}")
    oom = odmn.is_windows_oom_or_fatal(st, tail)
    if st == 1 and tail:
        if re.search(r"Child returned 137|signal 9", tail):
            sig, oom = "SIGKILL", True
        elif re.search(r"Child returned 143|signal 15|Caught TERM/INT|Terminated", tail):
            sig, oom = "SIGTERM", True
    avail, now = hw.mem_available_mb(), datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {"sensor": lbl, "exit_code": int(st), "signal": sig, "likely_oom": bool(oom), "stage": stage}
    payload.update(attempt=int(att), mem_snapshot="post_failure", timestamp=now)
    payload["mem_available_gb"] = round(avail / 1024.0, 2) if avail is not None else None
    if error:
        payload["error"] = str(error)
    fjson.parent.mkdir(parents=True, exist_ok=True)
    tmp = fjson.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, fjson)
    if pf is not None:
        ev = f"odm_failure\tt={int(time.time())}\tsensor={lbl}\texit_code={st}\tsignal={sig or 'none'}"
        with open(pf, "a", encoding="utf-8") as fh:
            fh.write(f"{ev}\tlikely_oom={'true' if oom else 'false'}\tstage={stage}\tattempt={att}\n")
    msg = f"❌ ODM ({lbl}) falló en '{stage}' (intento {att}, exit {st}, señal={sig or 'none'}, oom={oom}). Log: {lf}\n"
    print(msg, end="")
    with open(lf, "a", encoding="utf-8") as fh:
        fh.write("\n" + msg)


def _record_sensor_exception(ctx: _Ctx, lbl: str, exc: BaseException) -> int:
    """Registra una excepción inesperada de un sensor sin abortar a los demás sensores."""
    ldir = ctx.mdir / "outputs/logs"
    ldir.mkdir(parents=True, exist_ok=True)
    lf = ldir / f"odm_{lbl}.log"
    fjson = ldir / f"odm_{lbl}_failure.json"
    pf = Path(ctx.env["PROGRESS_FILE"]) if ctx.env.get("PROGRESS_FILE") else None
    err_str = f"{type(exc).__name__}: {exc}"
    with open(lf, "a", encoding="utf-8") as fh:
        fh.write(f"❌ Excepción inesperada en sensor {lbl}: {err_str}\n")
    _write_odm_failure(lbl, 1, "exception", 1, lf, fjson, pf, error=err_str)
    return 1


def _write_run_summary(ctx: _Ctx, exit_code: int, mode: str) -> None:
    """Ejecuta `scripts/run_summary.py`; si falla, escribe un `outputs/run_summary.json` mínimo."""
    rc = 1
    try:
        if (ctx.app / "scripts/run_summary.py").is_file():
            rc = ctx.run(ctx.sc("run_summary.py", str(int(exit_code))))
    except Exception:
        rc = 1
    if rc == 0:
        return

    out_dir = ctx.mdir / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    failures: dict[str, dict] = {}
    logs_dir = out_dir / "logs"
    if logs_dir.is_dir():
        for fp in sorted(logs_dir.glob("odm_*_failure.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    sensor = str(data.get("sensor") or fp.name[len("odm_") : -len("_failure.json")])
                    failures[sensor] = data
            except Exception:
                pass
    summary: dict = {
        "ok": int(exit_code) == 0,
        "exit_code": int(exit_code),
        "terminado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "modo": mode,
        "productos": {},
        "vectores": {},
    }
    if failures:
        summary["odm_failures"] = failures
    dst = out_dir / "run_summary.json"
    tmp = dst.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dst)


def _invoke_odm(
    name: str, conc: int, lf: Path, lbl: str, res_from: str, odm_args: Sequence[str], ctx: _Ctx, **opts
) -> int:
    runner, odm_dir = opts.get("runner"), opts.get("odm_dir")
    slot_idx, slots = int(opts.get("slot_idx", 0)), int(opts.get("slots", 1))
    full = [*odm_args, "--max-concurrency", str(conc)]
    if runner is not None:
        root = Path(odm_dir) if odm_dir is not None else Path("/code")
        py = odmn.find_odm_python(root) or Path(sys.executable)
    else:
        fb = Path("/code") if Path("/code/run.py").is_file() else None
        root = Path(odm_dir).resolve() if odm_dir is not None else (odmn.find_odm_native() or fb)
        if root is None:
            raise RuntimeError(f"ODM 3.6.2 no encontrado ({odmn.ODM_362_DOWNLOAD_URL}). Define RAPTOR_ODM_DIR.")
        py = odmn.find_odm_python(root) or (Path(sys.executable) if root == Path("/code") else None)
        if py is None:
            raise RuntimeError(f"No se encontró Python embebido en ODM ('{root}').")
    cmd = odmn.build_odm_command(root, py, ctx.mdir / "processing", name, full)
    oenv = odmn.build_odm_env(root, cache_dir=ctx.cache, base_env=ctx.env)
    oenv["OMP_NUM_THREADS"] = oenv["OPENBLAS_NUM_THREADS"] = oenv["MKL_NUM_THREADS"] = str(conc)
    if runner is not None:
        rkw = {"cmd": cmd, "env": oenv, "cwd": root, "logfile": lf, "label": lbl, "resume_from": res_from}
        return int(runner(conc=conc, args=full, **rkw))
    f_cmd = ctx.sc("odm_progress_filter.py", f"ODM {lbl.upper()}", str(lf), *([res_from] if res_from else []))
    pkw = {"cwd": str(root), "env": oenv, "stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE}
    op = subprocess.Popen(cmd, stderr=subprocess.STDOUT, **pkw, **pu.popen_new_group_kwargs())
    if res_from == "mvs_texturing" or slots > 1 or conc < (os.cpu_count() or 1):
        pu.apply_cpu_affinity(op.pid, pu.get_cpu_affinity_mask(slot_idx, slots, conc))
    fp = subprocess.Popen(f_cmd, cwd=str(ctx.mdir), env=ctx.env, stdin=op.stdout)
    if op.stdout is not None:
        op.stdout.close()
    rc = int(op.wait())
    fp.wait()
    return rc


def _verify_camera_seed(pdir: Path, lbl: str, cur_s: str, lf: Path) -> None:
    if cur_s == "none" or not (pdir / "cameras.json").is_file():
        return
    try:
        cams = json.loads((pdir / "cameras.json").read_text(encoding="utf-8"))
        seed = json.loads((pdir / ".raptor_camera_seed.json").read_text(encoding="utf-8"))
        if isinstance(cams, dict) and isinstance(seed, dict) and not (set(cams) & set(seed)):
            msg = f"⚠  ODM ({lbl}): cameras.json no coincide con .raptor_camera_seed.json (semilla ignorada).\n"
            with open(lf, "a", encoding="utf-8") as fh:
                fh.write(msg)
    except Exception:
        pass


def _prepare_odm_state(
    pdir: Path, lbl: str, args_l: list[str], e: dict[str, str], ldir: Path
) -> tuple[str, str, str, bool]:
    opt, force = e.get("RAPTOR_OPTIMIZE_DISK", "1") == "1", e.get("RAPTOR_FORCE_ODM", "0") == "1"
    has_cam = any(a == "--cameras" or a.startswith("--cameras=") for a in args_l)
    ok_m, sig_m, p1_m, purg_m = (
        pdir / n for n in (".raptor_odm_ok", ".raptor_sig", ".raptor_phase1_ok", ".raptor_purgado")
    )
    sf, sm = pdir / ".raptor_camera_seed.json", pdir / ".raptor_camseed_used"
    gf, gmeta = pdir / "gcp_list.txt", pdir / ".raptor_gcp_meta.json"
    gm, gjson = pdir / ".raptor_gcp_used", pdir / ".raptor_gcp_used.json"
    use_seed = parse_bool_env(e.get("RAPTOR_CAMERA_SEED"), True) and not has_cam and _nonempty(sf)
    cur_s, cur_g = (_hfile(sf) if use_seed else "none"), (_hfile(gf) if gf.is_file() else "none")
    firma = compute_project_signature(pdir, args_l, env=e)

    if opt and not force and _rtxt(ok_m) == firma:
        rec = _nonempty(pdir / "opensfm/reconstruction.json") or (pdir / "opensfm/split_done.txt").is_file()
        laz = _nonempty(pdir / "odm_georeferencing/odm_georeferenced_model.laz")
        req = rec and laz and _nonempty(pdir / "odm_orthophoto/odm_orthophoto.tif")
        dsm_ok = ("--dsm" not in args_l) or _nonempty(pdir / "odm_dem/dsm.tif")
        dtm_ok = ("--dtm" not in args_l) or _nonempty(pdir / "odm_dem/dtm.tif")
        if req and dsm_ok and dtm_ok:
            sig_m.write_text(firma + "\n", encoding="utf-8")
            if not (pdir / "images.json").is_file() and (pdir / ".raptor_images.json.bak").is_file():
                shutil.copy2(pdir / ".raptor_images.json.bak", pdir / "images.json")
            if gf.is_file() and gmeta.is_file():
                shutil.copy2(gmeta, gjson)
            elif not gf.is_file():
                gm.unlink(missing_ok=True)
                gjson.unlink(missing_ok=True)
            for fn in (f"odm_{lbl}_substages.json", f"odm_{lbl}_failure.json"):
                (ldir / fn).unlink(missing_ok=True)
            (ldir / f".reusado_{lbl}").write_text("", encoding="utf-8")
            print(f"♻  ODM ({lbl}): firma y artefactos íntegros — reusando {pdir.name}")
            return firma, cur_s, cur_g, True

    leg_s = "legacy_unseeded" if (pdir / "opensfm").is_dir() and cur_s != "none" else "none"
    prev_s = _rtxt(sm) if sm.is_file() else leg_s
    g_files = (".raptor_gcp_used.json", "odm_georeferencing/gcp_list_utm.txt", "opensfm/gcp_list.txt")
    prev_g = _rtxt(gm) if gm.is_file() else ("legacy_gcp" if any((pdir / r).is_file() for r in g_files) else "none")
    prev_arts = [pdir / n for n in _PREV_ARTS]
    has_p = pdir.is_dir() and (
        any(p.exists() or p.is_symlink() for p in prev_arts) or any(pdir.glob(".raptor_stage_done_*"))
    )
    p1_mis = p1_m.is_file() and _rtxt(p1_m) != firma
    changed = cur_s != prev_s or cur_g != prev_g or p1_mis or (has_p and _rtxt(sig_m) != firma)
    if pdir.is_dir() and (force or ok_m.is_file() or purg_m.exists() or purg_m.is_symlink() or changed):
        if purg_m.is_symlink() and not purg_m.exists():
            purg_m.unlink(missing_ok=True)
        if not purg_m.exists():
            purg_m.write_text("", encoding="utf-8")
        for a in [*prev_arts, sm, pdir / ".raptor_keep_3dmodel", *pdir.glob(".raptor_stage_done_*")]:
            _rm(a)
        gm.unlink(missing_ok=True)
        gjson.unlink(missing_ok=True)
        _rm(purg_m)

    pdir.mkdir(parents=True, exist_ok=True)
    sig_m.write_text(firma + "\n", encoding="utf-8")
    sm.write_text(cur_s + "\n", encoding="utf-8")
    if cur_g != "none":
        gm.write_text(cur_g + "\n", encoding="utf-8")
        if gmeta.is_file():
            shutil.copy2(gmeta, gjson)
        else:
            meta = {"schema": 1, "sensor": lbl, "applied": True, "vertical_datum": "unspecified"}
            meta["sha256"] = _hfile(gf, "sha256")
            gjson.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    else:
        gm.unlink(missing_ok=True)
        gjson.unlink(missing_ok=True)
    return firma, cur_s, cur_g, False


def run_odm_native(
    label: str,
    name: str,
    light_conc: int,
    heavy_conc: int,
    odm_args: Sequence[str],
    *,
    mission_dir: Path,
    app_dir: Path = APP_DIR,
    cache_dir: Path | None = None,
    env: dict[str, str] | None = None,
    odm_dir: Path | None = None,
    odm_runner=None,
    slot_idx: int = 0,
    total_slots: int = 1,
    attempt: int = 1,
    retry_signal: str = "",
    sensor_mp: float | None = None,
    progress_file: Path | None = None,
    force_windows_guard: bool = False,
) -> tuple[int, bool]:
    """Ejecuta un proyecto ODM con paridad exacta a `run_odm()` (`57fd410` + `86b3551`)."""
    app_dir = Path(app_dir)
    e = mission_subprocess_env(mission_dir, app_dir=app_dir, cache_dir=cache_dir, base_env=env)
    ctx = _Ctx(mission_dir, app_dir, cache_dir or _cache_dir(e), e)
    pf = progress_file or (Path(e["PROGRESS_FILE"]) if e.get("PROGRESS_FILE") else None)
    att, rsig, args_l = int(attempt), str(retry_signal), [str(a) for a in odm_args]

    pdir, ldir = mission_dir / "processing" / name, mission_dir / "outputs/logs"
    ldir.mkdir(parents=True, exist_ok=True)
    lf, fjson = ldir / f"odm_{label}.log", ldir / f"odm_{label}_failure.json"
    (ldir / f".reusado_{label}").unlink(missing_ok=True)
    if att > 1 and _nonempty(lf):
        shutil.copy2(lf, ldir / f"odm_{label}.attempt{att - 1}.log")
    elif att == 1:
        fjson.unlink(missing_ok=True)
        for old in ldir.glob(f"odm_{label}.attempt*.log"):
            old.unlink(missing_ok=True)
    lf.write_text("", encoding="utf-8")

    sp_val = _int_env(e, "RAPTOR_ODM_SPLIT", 0)
    if sp_val > 0 and (pu.is_windows() or bool(force_windows_guard)):
        err = f"RAPTOR_ODM_SPLIT={sp_val} (--split) no soportado en Windows nativo (saltaría core/odm_launch_shim.py)."
        lf.write_text(f"❌ {err}\n", encoding="utf-8")
        raise ValueError(err)

    firma, cur_s, cur_g, reused = _prepare_odm_state(pdir, label, args_l, e, ldir)
    if reused:
        return 0, True

    opt, fast, u3d = e.get("RAPTOR_OPTIMIZE_DISK", "1") == "1", "--fast-orthophoto" in args_l, "--use-3dmesh" in args_l
    need_dsm, need_dtm = "--dsm" in args_l, "--dtm" in args_l
    has_ms = any(a == "--mesh-size" or a.startswith("--mesh-size=") for a in args_l)
    pcount = _count_imgs(pdir)
    is_large = (not fast) and (pcount > _int_env(e, "RAPTOR_LARGE_SCENE_PHOTOS", hw.LARGE_SCENE_PHOTOS_DEFAULT))
    skip_3d = _eff_skip_3d(args_l, is_large=is_large, env=e)
    s3d_f = ["--skip-3dmodel"] if (skip_3d and "--skip-3dmodel" not in args_l) else []
    ms_f = ["--mesh-size", "200000"] if (not skip_3d and not fast and not has_ms) else []

    tex_c = heavy_conc
    if is_large:
        s_mp = sensor_mp
        mp = s_mp if s_mp is not None else {"thermal": 0.33, "multispectral": 5.0, "dband": 5.0}.get(label, 12.3)
        tex_c = hw.texturing_concurrency(mp, pcount, base_conc=heavy_conc)
    if rsig in ("137", "143", "SIGKILL", "SIGTERM", "OOM") and tex_c > 1:
        tex_c = max(1, tex_c // 2)
    tex_c = max(1, min(tex_c, heavy_conc))

    has_gcp, use_split, sp_flags = cur_g != "none", False, []
    if sp_val > 0 and pcount > sp_val:
        if has_gcp and not parse_bool_env(e.get("RAPTOR_ODM_SPLIT_ALLOW_GCP"), False):
            with open(lf, "a", encoding="utf-8") as fh:
                fh.write(f"⚠  ODM ({label}): --split {sp_val} desactivado por GCPs activos.\n")
        else:
            use_split = True
            sp_flags = ["--split", str(sp_val), "--split-overlap", str(_int_env(e, "RAPTOR_ODM_SPLIT_OVERLAP", 150))]
            if parse_bool_env(e.get("RAPTOR_MERGE_SKIP_BLENDING"), False):
                sp_flags.append("--merge-skip-blending")

    p1_m = pdir / ".raptor_phase1_ok"
    p1_ok = (not use_split) and _nonempty(pdir / "opensfm/reconstruction.json")
    p1_ok = p1_ok and (_rtxt(p1_m) == firma or odm_stage_finished("opensfm", lf, pdir))
    rkw = {"fast_ortho": fast, "needs_dsm": need_dsm, "needs_dtm": need_dtm, "skip_3dmodel": skip_3d}
    res = detect_resume_stage(pdir, use_3dmesh=u3d, has_gcp=has_gcp, logfile=lf, **rkw) if p1_ok else ""

    trk = pdir / "opensfm/tracks.csv"
    trk_sz = trk.stat().st_size if trk.is_file() else 0
    if res == "needs_undistort":
        _rm(pdir / "opensfm") if trk_sz <= 10 else [
            f.unlink(missing_ok=True) for f in (pdir / "opensfm/undistorted").glob("*_done.txt")
        ]
        res = ""
    elif not res and (pdir / "opensfm/reconstruction.json").is_file():
        if trk_sz <= 10:
            _rm(pdir / "opensfm")
        elif not fast:
            ud = pdir / "opensfm/undistorted"
            has_u = (ud / "images").is_dir() and any((ud / "images").iterdir())
            if not _nonempty(ud / "tracks.csv") or not has_u:
                for f in ud.glob("*_done.txt"):
                    f.unlink(missing_ok=True)
    if not res:
        miss = not _nonempty(pdir / "opensfm/reconstruction.json")
        orphs = [*(pdir / n for n in _ORPHANS), *pdir.glob(".raptor_stage_done_*")]
        has_o = any(p.exists() or p.is_symlink() for p in orphs)
        if has_o or (miss and ((pdir / "cameras.json").exists() or p1_m.is_file())):
            if miss:
                _rm(p1_m)
                _rm(pdir / "cameras.json")
            for o in orphs:
                _rm(o)

    cam_f = ["--cameras", str((pdir / ".raptor_camera_seed.json").resolve())] if cur_s != "none" else []
    gcp_f = ["--gcp", str((pdir / "gcp_list.txt").resolve()), "--force-gps"] if has_gcp else []
    ikw = {"slot_idx": slot_idx, "slots": total_slots, "odm_dir": odm_dir, "runner": odm_runner}

    def _call(conc: int, rlbl: str, cargs: Sequence[str]) -> int:
        (pdir / "options.json").unlink(missing_ok=True)
        return _invoke_odm(name, conc, lf, label, rlbl, cargs, ctx, **ikw)

    status, last_st = 0, "opensfm"
    if use_split:
        last_st, status = "split", _call(heavy_conc, "", [*args_l, *sp_flags, *s3d_f, *ms_f, *cam_f, *gcp_f])
        if status == 0 and not _nonempty(pdir / "opensfm/reconstruction.json"):
            msg = f"⚠  ODM ({label}): --split completó sin opensfm/reconstruction.json unificado.\n"
            with open(lf, "a", encoding="utf-8") as fh:
                fh.write(msg)
    elif not has_gcp and fast and not res:
        status = _call(light_conc, "", [*args_l, *s3d_f, *cam_f])
        if status == 0:
            _verify_camera_seed(pdir, label, cur_s, lf)
    else:
        p2, fr = res, res
        if not res:
            p1_a = [a for a in args_l if a != "--skip-report"] if has_gcp else list(args_l)
            (pdir / ".raptor_stage_done_opensfm").unlink(missing_ok=True)
            status = _call(light_conc, "", [*p1_a, *cam_f, *gcp_f, "--end-with", "opensfm"])
            if status == 0:
                _verify_camera_seed(pdir, label, cur_s, lf)
                p1_m.write_text(firma + "\n", encoding="utf-8")
                (pdir / ".raptor_stage_done_opensfm").write_text("", encoding="utf-8")
                p2, fr = ("odm_georeferencing", "odm_filterpoints") if (fast and has_gcp) else ("openmvs", "openmvs")
        if status == 0 and p2:
            bp2 = [*args_l, *s3d_f, *ms_f, *cam_f, *gcp_f]
            if fast:
                last_st, status = p2, _call(light_conc, fr, [*args_l, *s3d_f, *cam_f, *gcp_f, "--rerun-from", p2])
            elif is_large:
                if p2 in ("openmvs", "odm_filterpoints", "odm_meshing"):
                    clr = ["odm_meshing", "mvs_texturing"]
                    clr += (
                        ["openmvs", "odm_filterpoints"]
                        if p2 == "openmvs"
                        else (["odm_filterpoints"] if p2 == "odm_filterpoints" else [])
                    )
                    for st in clr:
                        (pdir / f".raptor_stage_done_{st}").unlink(missing_ok=True)
                    last_st, status = p2, _call(heavy_conc, fr, [*bp2, "--rerun-from", p2, "--end-with", "odm_meshing"])
                    if status == 0:
                        for st in ("openmvs", "odm_filterpoints", "odm_meshing"):
                            (pdir / f".raptor_stage_done_{st}").write_text("", encoding="utf-8")
                        if opt:
                            for rel in ("depthmaps", "scene_dense.mvs", "scene_dense.ply"):
                                _rm(pdir / "opensfm/undistorted/openmvs" / rel)
                        p2 = "mvs_texturing"
                if status == 0 and p2 == "mvs_texturing":
                    (pdir / ".raptor_stage_done_mvs_texturing").unlink(missing_ok=True)
                    mt = ["--rerun-from", "mvs_texturing", "--end-with", "mvs_texturing"]
                    last_st, status = "mvs_texturing", _call(tex_c, "mvs_texturing", [*bp2, *mt])
                    if status == 0:
                        (pdir / ".raptor_stage_done_mvs_texturing").write_text("", encoding="utf-8")
                        p2 = "odm_georeferencing"
                if status == 0:
                    last_st, status = p2, _call(heavy_conc, p2, [*bp2, "--rerun-from", p2])
            else:
                last_st, status = p2, _call(heavy_conc, fr, [*bp2, "--rerun-from", p2])

    if status != 0:
        _write_odm_failure(label, status, last_st, att, lf, fjson, pf)
        return status, False

    fjson.unlink(missing_ok=True)
    (pdir / ".raptor_sig").write_text(firma + "\n", encoding="utf-8")
    km = pdir / ".raptor_keep_3dmodel"
    km.write_text("", encoding="utf-8") if not skip_3d else km.unlink(missing_ok=True)
    if opt:
        odm_cleanup_intermediates(pdir, skip_3dmodel=skip_3d)
        (pdir / ".raptor_odm_ok").write_text(firma + "\n", encoding="utf-8")
        if (pdir / "images.json").is_file():
            shutil.copy2(pdir / "images.json", pdir / ".raptor_images.json.bak")
    return 0, False


def _count_sources(mdir: Path, src: Path, ms_src: Path | None) -> tuple[int, int, int]:
    has_rt = src.exists() or (mdir / "raw/linked_rgb_thermal.json").is_file()
    rt = sources.iter_source_files(src, mission_dir=mdir, kind="rgb_thermal") if has_rt else []
    rgb_p, th_p, _ = staging._classify_rgb_thermal_pairs(rt)
    ms_n = 0
    if ms_src is not None and (ms_src.exists() or (mdir / "raw/linked_multispectral.json").is_file()):
        pairs = sources.iter_source_files(ms_src, mission_dir=mdir, kind="multispectral")
        ms_n = sum(1 for _, p in pairs if p.name.upper().endswith("_MS_NIR.TIF"))
    return len(rgb_p), len(th_p), ms_n


def _sensor_mp(label: str, *, fast_rgb: bool, src: Path, env: dict[str, str]) -> float:
    if label != "rgb":
        return 0.33 if label == "thermal" else ((2.5 if fast_rgb else 5.0) if label == "multispectral" else 5.0)
    mp = 12.3
    if env.get("RGB_SENSOR_MP", "").strip():
        try:
            mp = float(env["RGB_SENSOR_MP"])
        except ValueError:
            pass
    else:
        for _, p in sources.iter_source_files(src):
            low = p.name.lower()
            if p.suffix.lower() in (".jpg", ".jpeg") and "_t." not in low and "_t_" not in low:
                try:
                    from PIL import Image

                    with Image.open(p) as im:
                        mp = round((im.size[0] * im.size[1]) / 1e6, 1)
                except Exception:
                    pass
                break
    return (22.0 if fast_rgb else 45.0) if mp >= 30.0 else (6.15 if fast_rgb else 12.3)


def _sdk_and_triage(ctx: _Ctx) -> int:
    (ctx.mdir / "preprocessing/thermal_dji_sdk").mkdir(parents=True, exist_ok=True)
    cmd = ctx.sc("convert_thermal_tiff.py", "data/termica_mosaico", "preprocessing/thermal_dji_sdk")
    if ctx.step("Conversión R-JPEG → °C (DJI SDK)", "Conversión completada", cmd, "sdk-convert") != 0:
        return 1
    ed = (ctx.env.get("EXTERNAL_DEM") or ctx.env.get("RAPTOR_EXTERNAL_DEM") or "").strip()
    ta = ["--input-dir", "preprocessing/thermal_dji_sdk", "--output-geojson", "outputs/triage_thermal_level0.geojson"]
    ta += ["--output-json", "outputs/situation_level0.json", *(["--external-dem", ed] if ed else [])]
    try:
        ctx.step(
            "Triage Térmico Nivel 0",
            "Triage completado",
            ctx.sc("thermal_triage_level0.py", *ta),
            "triage-thermal-level0",
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        pass
    return 0


def _prep_sensor(ctx: _Ctx, label: str, prep_split: int) -> int:
    if label == "rgb":
        cmd = ctx.sc("prepare_rgb_odm.py", "data/rgb_mosaico", "processing/rgb_odm/images")
        return ctx.step("Preparación RGB", "RGB listo", cmd, "prepare-rgb")
    if label in ("multispectral", "dband"):
        sn = "prepare_multispectral_odm.py" if label == "multispectral" else "prepare_dband_odm.py"
        e = {**ctx.env, "MAX_CONCURRENCY": str(prep_split)}
        return ctx.step(f"Preparación {label}", f"{label} listo", ctx.sc(sn), f"prepare-{label}", env=e)
    if label == "thermal":
        be = str(ctx.env.get("THERMAL_BACKEND", "") or "").strip().lower()
        if not ts.non_dirp_enabled():
            be = "dji_dirp" if be in ("", "auto") else be
        elif be in ("", "auto"):
            be = ts.detect_thermal_backend(ctx.mdir / "data/termica_mosaico")
        if be == "dji_dirp":
            if _sdk_and_triage(ctx) != 0:
                return 1
            if (
                ctx.step("Filtro bilateral", "Denoise listo", ctx.sc("denoise_thermal_frames.py"), "denoise-thermal")
                != 0
            ):
                return 1
            cmd = ctx.sc("prepare_thermal_native_odm.py")
            return ctx.step("Preparación térmica", "Térmicas listas", cmd, "prepare-thermal-native")
        if be in ("flir_rjpeg_native", "radiometric_tiff"):
            e = {**ctx.env, "THERMAL_BACKEND": be}
            return ctx.step(
                "Preparación térmica",
                "Térmicas listas",
                ctx.sc("prepare_thermal_native_odm.py"),
                "prepare-thermal-native",
                env=e,
            )
    return 1


def _postprocess_sensor(ctx: _Ctx, label: str, *, run_rgb: bool) -> int:
    """Postproceso aislado por producto (O5 — CERO invocación a `trim_low_overlap_edges.py` `__main__`)."""
    trim = lambda fn: [sys.executable, "-c", f"import scripts.trim_low_overlap_edges as t; t.{fn}()"]
    env = lambda **kv: {**ctx.env, **kv}
    steps: list[tuple[str, str, list[str], str, dict[str, str] | None]] = []
    if label == "rgb":
        ed = env(
            DSM_SRC="processing/rgb_odm/odm_dem/dsm.tif",
            DSM_OUT="outputs/dsm.tif",
            DSM_PATH="outputs/dsm.tif",
            ODM_RGB_DIR="processing/rgb_odm",
        )
        er = env(RGB_PATH="outputs/rgb_orthomosaic.tif", ODM_RGB_DIR="processing/rgb_odm")
        steps.append(("Limpieza DSM", "DSM limpio", ctx.sc("dsm_clean.py"), "clean-dsm", ed))
        steps.append(("Recorte DSM", "DSM recortado", trim("trim_dsm"), "trim-edges-dsm", ed))
        steps.append(("Recorte RGB", "RGB recortado", trim("trim_rgb"), "trim-edges-rgb", er))
    elif label == "thermal":
        et = env(ODM_THNAT_DIR="processing/thermal_native_odm")
        steps.append(("Recorte térmico", "Térmico recortado", trim("trim_thermal_native"), "trim-edges-thermal", et))
        steps.append(
            ("Hotspot térmico", "Hotspot listo", ctx.sc("compute_thermal_hotspot.py"), "compute-thermal-hotspot", None)
        )
        steps.append(
            ("Resumen situación", "Resumen listo", ctx.sc("compute_situation_summary.py"), "situation-summary", None)
        )
    elif label == "dband":
        edb = env(RGB_PATH="outputs/dband_orthomosaic.tif", ODM_RGB_DIR="processing/dband_odm")
        steps.append(("Recorte banda D", "Banda D recortada", trim("trim_rgb"), "trim-edges-dband", edb))
    elif label == "multispectral":
        if not run_rgb:
            em = env(
                DSM_SRC="processing/multispectral_odm/odm_dem/dsm.tif",
                DSM_OUT="outputs/dsm.tif",
                DSM_PATH="outputs/dsm.tif",
                ODM_RGB_DIR="processing/multispectral_odm",
            )
            steps.append(("Limpieza DSM", "DSM limpio", ctx.sc("dsm_clean.py"), "clean-dsm", em))
            steps.append(("Recorte DSM", "DSM recortado", trim("trim_dsm"), "trim-edges-dsm", em))
        (ctx.mdir / "outputs/indices").mkdir(parents=True, exist_ok=True)
        ems = env(ODM_MS_DIR="processing/multispectral_odm")
        steps.append(("Recorte MS", "MS recortado", trim("trim_multispectral"), "trim-edges-multispectral", ems))
        steps.append(
            ("Índices vegetación", "Índices listos", ctx.sc("compute_vegetation_indices.py"), "compute-indices", None)
        )
        steps.append(
            (
                "Clasificación",
                "Clasificación lista",
                ctx.sc("classify_vegetation_indices.py"),
                "classify-vegetation-indices",
                None,
            )
        )
    for title, done, cmd, lname, senv in steps:
        if (rc := ctx.step(title, done, cmd, lname, env=senv)) != 0:
            return rc
    if label == "thermal":
        ctx.run(ctx.sc("notify_alert.py"))
    return 0


def _export_sensor(ctx: _Ctx, label: str, *, run_rgb: bool) -> int:
    if label == "rgb":
        cogs = ["outputs/rgb_orthomosaic.tif", "outputs/dsm.tif"]
    elif label == "thermal":
        cogs = ["outputs/thermal_orthomosaic.tif"]
    elif label == "multispectral":
        idxs = sorted(str(Path("outputs/indices") / p.name) for p in (ctx.mdir / "outputs/indices").glob("*.tif"))
        cogs = ["outputs/multispectral_orthomosaic.tif", *(["outputs/dsm.tif"] if not run_rgb else []), *idxs]
    else:
        cogs = ["outputs/dband_orthomosaic.tif"]
    return 0 if (ctx.run(ctx.sc("export_cog.py", *cogs)) == 0 and ctx.run(ctx.sc("export_copc.py", label)) == 0) else 1


def _publish_partial(ctx: _Ctx) -> None:
    lp = ctx.mdir / "outputs/logs/tiles_parciales.log"
    lp.parent.mkdir(parents=True, exist_ok=True)
    e = {**ctx.env, "RAPTOR_TILES_PROCESSES": str(max(1, (os.cpu_count() or 2) // 2))}
    with open(lp, "a", encoding="utf-8") as lf:
        kw = {"cwd": str(ctx.mdir), "env": e, "stdin": subprocess.DEVNULL, "stdout": lf, "stderr": subprocess.STDOUT}
        subprocess.run(ctx.sc("generate_tiles.py"), **kw)


def run_quality_estimate(
    *,
    mission_dir: str | Path | None = None,
    mode: str | None = None,
    preset: str | None = None,
    terreno: str | None = None,
    source_dir: str | Path | None = None,
    ms_source_dir: str | Path | None = None,
    subsample: int | None = None,
) -> dict:
    e = dict(os.environ)
    m_dir = Path(mission_dir) if mission_dir else Path.cwd()
    pr = preset or e.get("PRESET") or e.get("QUALITY") or hw.PRESET_DEFAULT
    tr = terreno or e.get("TERRENO") or hw.TERRENO_DEFAULT
    md = (mode or e.get("MODE") or "rgb+thermal").strip().lower()
    sub = subsample if subsample is not None else _int_env(e, "SUB_SAMPLE", 0)
    src = Path(source_dir) if source_dir else Path(e.get("SOURCE_DIR") or (m_dir / "raw/rgb_thermal"))
    ms_e = e.get("MS_SOURCE_DIR", "").strip()
    ms = Path(ms_source_dir) if ms_source_dir else (Path(ms_e) if ms_e else (m_dir / "raw/multispectral"))
    nr, nt, nm = _count_sources(m_dir, src, ms)
    nr, nt = (0 if md in ("thermal", "none") else nr), (0 if md in ("rgb", "none") else nt)
    if sub > 1:
        nr, nt = nr // sub, nt // sub
    return hw.estimate_message(
        pr, nr + nt + nm * 4, terreno=tr, por_sensor={"rgb": nr, "thermal": nt, "multispectral": nm * 4}
    )


def _print_estimate(est: dict) -> None:
    h = est["hardware"]
    ram = f"{h['mem_available_mb'] / 1024:.0f} GB RAM libres" if h.get("mem_available_mb") else "RAM no detectada"
    gpu = (h.get("gpu_name") or "GPU disponible") if h.get("gpu") else "sin GPU (corre en CPU)"
    print(f"🖥️  Hardware: {h['cores']} núcleos, {ram} — {gpu}")
    print(f"🎚️  {est['modelo_texto']}\n📐 {est['resolucion_texto']}\n⏱️  {est['tiempo_texto']}")


def _run_thermal_convert(ctx: _Ctx, fp_proc: subprocess.Popen | None) -> int:
    conv = ctx.mdir / "outputs/thermal_converted"
    conv.mkdir(parents=True, exist_ok=True)
    if _sdk_and_triage(ctx) != 0:
        return 1
    tifs = sorted((ctx.mdir / "preprocessing/thermal_dji_sdk").glob("*.tif"))
    for tif in tifs:
        shutil.copy2(tif, conv / tif.name)
    if fp_proc is not None:
        fp_proc.wait()
    (conv / "LEEME_FOTOGRAMETRIA.txt").write_text(_LEEME, encoding="utf-8")
    zp = ctx.mdir / "outputs/termicas_convertidas_tiff.zip"
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(conv.iterdir()):
            if item.is_file():
                zf.write(item, arcname=f"thermal_converted/{item.name}")
    s = {
        "ok": True,
        "modo": "thermal-convert",
        "total_convertidos": len(tifs),
        "fecha": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    s["salidas"] = [
        "outputs/termicas_convertidas_tiff.zip",
        "outputs/thermal_converted/",
        "outputs/flight_path.geojson",
    ]
    (ctx.mdir / "outputs/run_summary.json").write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    exp = ctx.env.get("EXPORT_DIR", "").strip()
    if exp and Path(exp).is_dir():
        shutil.copy2(zp, Path(exp) / zp.name)
        shutil.copytree(conv, Path(exp) / "thermal_converted", dirs_exist_ok=True)
    return 0


def _run_sensor_chain(ctx: _Ctx, idx: int, lbl: str, st: dict) -> tuple[str, int]:
    try:
        pn, pd = SENSOR_PROJECTS[lbl], ctx.mdir / "processing" / SENSOR_PROJECTS[lbl]
        hl, hh = int(st["sinfo"]["hilos_light"][idx]), int(st["sinfo"]["hilos"][idx])
        if (rc_p := _prep_sensor(ctx, lbl, st["prep_sp"])) != 0:
            return lbl, rc_p
        if st["sub"] > 1 and lbl != "multispectral":
            sa = [f"processing/{pn}", str(st["sub"]), *(["--gcp", st["gcp_f"]] if st["gcp_f"] else [])]
            ctx.run(ctx.sc("subsample_photos.py", *sa))
        st["sem"].acquire()
        s_i = st["spool"].get()
        try:
            if st["fail_ev"].is_set() or (st["fp_p"].poll() is not None and st["fp_p"].returncode != 0):
                st["fail_ev"].set()
                return lbl, 1
            if st["gcp_f"]:
                ga = ["stage", "--gcp", st["gcp_f"], "--project-dir", f"processing/{pn}", "--sensor", lbl]
                ga += ["--on-insufficient", st["gcp_in"], "--vertical-datum", st["gcp_vd"]]
                if ctx.run(ctx.sc("gcp_utils.py", *ga)) != 0:
                    st["fail_ev"].set()
                    return lbl, 1
            else:
                (pd / "gcp_list.txt").unlink(missing_ok=True)
                (pd / ".raptor_gcp_meta.json").unlink(missing_ok=True)
            bkw = {"preset_cfg": st["pcfg"], "mission_dir": ctx.mdir, "fast_ortho_rgb": st["f_rgb"]}
            fargs = build_odm_args(lbl, fast_ortho_thermal=st["f_th"], env=ctx.env, **bkw)
            t0, lrc, reused, rsig = int(time.time()), 1, False, ""
            for att in (1, 2):
                ae = dict(ctx.env)
                if att > 1 and not (pd / ".raptor_odm_ok").exists():
                    ae["RAPTOR_FORCE_ODM"] = "0"
                okw = {"mission_dir": ctx.mdir, "app_dir": ctx.app, "cache_dir": ctx.cache, "env": ae}
                okw.update(odm_dir=st["odm_dir"], odm_runner=st["odm_runner"], slot_idx=s_i, total_slots=st["slots_n"])
                okw.update(attempt=att, retry_signal=rsig, sensor_mp=st["mps"][idx])
                try:
                    lrc, reused = run_odm_native(lbl, pn, hl, hh, fargs, **okw)
                except ValueError as exc:
                    print(f"❌ {exc}", file=sys.stderr)
                    st["fail_ev"].set()
                    return lbl, 2
                if lrc == 0:
                    break
                if att == 1:
                    lfp = ctx.mdir / f"outputs/logs/odm_{lbl}.log"
                    fjp = ctx.mdir / f"outputs/logs/odm_{lbl}_failure.json"
                    lt = (
                        "\n".join(lfp.read_text(encoding="utf-8", errors="replace").splitlines()[-200:])
                        if lfp.is_file()
                        else ""
                    )
                    fmeta = {}
                    if fjp.is_file():
                        try:
                            fmeta = json.loads(fjp.read_text(encoding="utf-8"))
                        except Exception:
                            pass
                    fsig = str(fmeta.get("signal") or "")
                    is_oom = (
                        odmn.is_windows_oom_or_fatal(lrc, lt)
                        or bool(fmeta.get("likely_oom"))
                        or fsig in ("SIGKILL", "SIGTERM")
                    )
                    rsig = (fsig or "OOM") if is_oom else ""
                    if is_oom:
                        hh, hl = max(1, hh // 2), max(1, hl // 2)
            if lrc != 0:
                fjp = ctx.mdir / f"outputs/logs/odm_{lbl}_failure.json"
                if lrc == 1 and fjp.is_file():
                    try:
                        fsig = str(json.loads(fjp.read_text(encoding="utf-8")).get("signal") or "")
                        lrc = 137 if fsig == "SIGKILL" else (143 if fsig == "SIGTERM" else lrc)
                    except Exception:
                        pass
                st["fail_ev"].set()
                return lbl, lrc
            if not reused:
                k = "MS" if lbl == "multispectral" else lbl.upper()
                st["timings"][f"T_ODM_{k}_START"], st["timings"][f"T_ODM_{k}_END"] = t0, int(time.time())
        finally:
            st["spool"].put(s_i)
            st["sem"].release()
        if lbl != "thermal":
            _publish_partial(ctx)
        if (rc_p := _postprocess_sensor(ctx, lbl, run_rgb=st["r_rgb"])) != 0:
            return lbl, rc_p
        _publish_partial(ctx)
        rc_e = _export_sensor(ctx, lbl, run_rgb=st["r_rgb"])
        purge_odm_intermediates_post_export(pd, optimize_disk=(ctx.env.get("RAPTOR_OPTIMIZE_DISK", "1") == "1"))
        return lbl, rc_e
    except Exception as exc:
        return lbl, _record_sensor_exception(ctx, lbl, exc)


def run_pipeline(
    mission_dir: str | Path,
    *,
    mode: str | None = None,
    preset: str | None = None,
    terreno: str | None = None,
    source_dir: str | Path | None = None,
    ms_source_dir: str | Path | None = None,
    skip_odm: bool | None = None,
    dband: bool | None = None,
    subsample: int | None = None,
    verbose: bool | None = None,
    app_dir: Path = APP_DIR,
    odm_dir: Path | None = None,
    odm_runner=None,
) -> int:
    t0_all, m_dir = int(time.time()), Path(mission_dir).resolve()
    ensure_mission_dirs(m_dir)
    app_dir, cache = Path(app_dir), _cache_dir()
    benv = mission_subprocess_env(m_dir, app_dir=app_dir, cache_dir=cache)
    verb = verbose if verbose is not None else (benv.get("VERBOSE", "0") == "1")
    ctx = _Ctx(m_dir, app_dir, cache, benv, verb)

    md = (mode or benv.get("MODE") or "rgb+thermal").strip().lower()
    pr = preset or benv.get("PRESET") or benv.get("QUALITY") or hw.PRESET_DEFAULT
    tr = terreno or benv.get("TERRENO") or hw.TERRENO_DEFAULT
    ctx.env["MODE"] = md
    skip_o = skip_odm if skip_odm is not None else (benv.get("SKIP_ODM", "0") == "1")
    db = dband if dband is not None else (benv.get("DBAND", "0") == "1")
    sub = subsample if subsample is not None else _int_env(benv, "SUB_SAMPLE", 0)
    src = Path(source_dir) if source_dir else Path(benv.get("SOURCE_DIR") or (m_dir / "raw/rgb_thermal"))
    ms_e = benv.get("MS_SOURCE_DIR", "").strip()
    ms_d = Path(ms_source_dir) if ms_source_dir else (Path(ms_e) if ms_e else (m_dir / "raw/multispectral"))
    gcp_f = benv.get("GCP_FILE", "").strip()
    gcp_vd = benv.get("GCP_VERTICAL_DATUM", "unspecified").strip() or "unspecified"
    gcp_in = benv.get("GCP_ON_INSUFFICIENT", "ask").strip() or "ask"

    with MissionLock(m_dir):
        exit_c, wrote_sum = 1, False
        fpf = None
        fp_p = None
        try:
            pcfg = hw.preset(pr, terreno=tr)
            f_rgb = f_th = bool(pcfg["fast_orthophoto"])
            if md in ("2.5d", "zenith"):
                md = "2.5d"
            elif md == "3d":
                nr, nt, _ = _count_sources(m_dir, src, None)
                md = "rgb+thermal" if (nr and nt) else ("rgb" if nr else ("thermal" if nt else "none"))
            elif md not in ("rgb", "rgb+thermal", "thermal", "thermal-convert", "none"):
                print(f"❌ ERROR: MODE inválido: {md!r}", file=sys.stderr)
                exit_c = 1
                return 1
            ctx.env["MODE"] = md

            has_ms = ms_d.is_dir() or (m_dir / "raw/linked_multispectral.json").is_file()
            if has_ms and ms_d == (m_dir / "raw/multispectral") and not ms_e and not ms_source_dir:
                has_ms = _count_sources(m_dir, src, ms_d)[2] > 0
            r_rgb = md not in ("none", "thermal", "thermal-convert", "2.5d")
            r_th = md in ("rgb+thermal", "thermal")
            r_ms = has_ms and md not in ("2.5d", "thermal-convert")
            if not (r_rgb or r_th or r_ms) and md not in ("2.5d", "thermal-convert"):
                print("❌ ERROR: MODE=none requiere vuelo multiespectral.", file=sys.stderr)
                exit_c = 1
                return 1
            if gcp_f:
                if md in ("2.5d", "thermal-convert") or skip_o:
                    print(f"❌ ERROR: --gcp incompatible con MODE={md!r} o SKIP_ODM=1.", file=sys.stderr)
                    exit_c = 2
                    return 2
                va = ["validate-syntax", "--gcp", gcp_f, "--vertical-datum", gcp_vd, "--on-insufficient", gcp_in]
                if ctx.run(ctx.sc("gcp_utils.py", *va)) != 0:
                    exit_c = 2
                    return 2

            if md == "2.5d":
                from core.zenith_runner import run_zenith_25d

                crs = benv.get("EXPORT_EPSG") or None
                zkw = {"source_dir": src, "output_dir": m_dir / "outputs"}
                zkw["progress_file"] = Path(benv["PROGRESS_FILE"]) if benv.get("PROGRESS_FILE") else None
                zkw["external_dem"] = Path(benv["EXTERNAL_DEM"]) if benv.get("EXTERNAL_DEM") else None
                zkw["flat_elevation"] = float(benv["FLAT_ELEVATION"]) if benv.get("FLAT_ELEVATION") else None
                zkw["crs"] = None if (crs and crs.lower() == "source") else crs
                run_zenith_25d(**zkw)
                wrote_sum, exit_c = True, 0
                return 0

            rt_st, ms_st = {"rgb_total": 0, "thermal_total": 0}, {"band_counts": {}, "dband_total": 0}
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = (
                    pool.submit(staging.stage_rgb_thermal, m_dir, src_dir=src)
                    if (r_rgb or r_th or md == "thermal-convert")
                    else None
                )
                f2 = pool.submit(staging.stage_multispectral, m_dir, src_dir=ms_d) if r_ms else None
                rt_st, ms_st = (f1.result() if f1 else rt_st), (f2.result() if f2 else ms_st)
            rgb_c, th_c = int(rt_st.get("rgb_total", 0)), int(rt_st.get("thermal_total", 0))
            ms_c, d_c = int((ms_st.get("band_counts") or {}).get("NIR", 0)), int(ms_st.get("dband_total", 0))
            do_db = bool(db and d_c > 0)
            bad = (md == "thermal-convert" and th_c == 0) or (r_rgb and rgb_c == 0) or (r_th and th_c == 0)
            if bad or (r_ms and ms_c == 0):
                print("❌ ERROR: Faltan imágenes válidas para los sensores solicitados.", file=sys.stderr)
                exit_c = 1
                return 1

            if gcp_f:
                gdirs = []
                gm = ((r_rgb, "--rgb-dir", "data/rgb_mosaico"), (r_th, "--thermal-dir", "data/termica_mosaico"))
                gm += ((r_ms, "--ms-dir", "data/multiespectral_mosaico"), (do_db, "--dband-dir", "data/dband_mosaico"))
                for ok, fl, rel in gm:
                    if ok and (m_dir / rel).is_dir():
                        gdirs += [fl, rel]
                fd, dtmp = tempfile.mkstemp(prefix=".gcp_dec_", dir=str(cache))
                os.close(fd)
                try:
                    ga = ["validate-staged", "--gcp", gcp_f, *gdirs, "--on-insufficient", gcp_in]
                    ga += ["--vertical-datum", gcp_vd, "--decision-out", dtmp]
                    if ctx.run(ctx.sc("gcp_utils.py", *ga)) != 0 or (dec := _rtxt(Path(dtmp))) not in (
                        "skip",
                        "include",
                    ):
                        exit_c = 2
                        return 2
                    gcp_in = benv["GCP_ON_INSUFFICIENT"] = dec
                finally:
                    Path(dtmp).unlink(missing_ok=True)

            fpl = m_dir / "outputs/logs/flight-path.log"
            fpl.parent.mkdir(parents=True, exist_ok=True)
            fpf = open(fpl, "w", encoding="utf-8")
            pkw = {
                "cwd": str(m_dir),
                "env": benv,
                "stdin": subprocess.DEVNULL,
                "stdout": fpf,
                "stderr": subprocess.STDOUT,
            }
            fp_p = subprocess.Popen(ctx.sc("export_flight_path.py"), **pkw)

            if md == "thermal-convert":
                rc = _run_thermal_convert(ctx, fp_p)
                fp_p = None
                fpf.close()
                fpf = None
                exit_c = rc
                wrote_sum = rc == 0
                return rc

            qkw = {"mission_dir": m_dir, "mode": md, "preset": pr, "terreno": tr, "source_dir": src, "subsample": sub}
            _print_estimate(run_quality_estimate(ms_source_dir=ms_d if r_ms else None, **qkw))
            ctx.prog("pipeline-header", md)

            n_ps = max(1, int(r_ms) + int(do_db))
            prep_sp = max(1, (hw.safe_concurrency(5) + n_ps - 1) // n_ps)
            do_ent, ep = bool(benv.get("EXPORT_DIR", "").strip()), "," + benv.get("EXPORT_PRODUCTS", "all") + ","
            do_conf = bool(r_rgb and r_th and do_ent and (",all," in ep or ",confidence," in ep))
            order = [
                s for s, on in (("rgb", r_rgb), ("thermal", r_th), ("multispectral", r_ms), ("dband", do_db)) if on
            ]
            do_trim, tot_st, st_n = bool(order), sum(int(x) for x in (bool(order), do_conf, True, True, do_ent)), 0

            def st_begin(name: str) -> None:
                nonlocal st_n
                st_n += 1
                ctx.prog("stage-header", name, str(st_n), str(tot_st))

            if do_trim:
                st_begin("Preparación + reconstrucción + recorte, por sensor")
            s_ok, s_rc, timings, failed, fail_ev = {}, {}, {}, False, threading.Event()

            if not skip_o and order:
                for old_fj in (m_dir / "outputs/logs").glob("odm_*_failure.json"):
                    old_fj.unlink(missing_ok=True)
                mps = [_sensor_mp(s, fast_rgb=f_rgb, src=src, env=benv) for s in order]
                ls_t = _int_env(benv, "RAPTOR_LARGE_SCENE_PHOTOS", hw.LARGE_SCENE_PHOTOS_DEFAULT)
                ec = {"rgb": rgb_c // sub if sub > 1 else rgb_c, "thermal": th_c // sub if sub > 1 else th_c}
                ec.update(multispectral=ms_c * 4, dband=d_c // sub if sub > 1 else d_c)
                has_lg = any(ec[s] > ls_t for s in order)
                mpe, mce = benv.get("RAPTOR_ODM_PARALELO", "").strip(), benv.get("MAX_CONCURRENCY", "").strip()
                mpar = int(mpe) if mpe.isdigit() else (1 if has_lg else None)
                sinfo = hw.odm_slots(mps, override=int(mce) if mce.isdigit() else None, max_paralelo=mpar)
                slots_n = 1 if (has_lg and not mpe) else max(1, int(sinfo["slots"]))
                sem, spool = threading.Semaphore(slots_n), queue.Queue()
                for i in range(slots_n):
                    spool.put(i)
                st = {"pcfg": pcfg, "f_rgb": f_rgb, "f_th": f_th, "r_rgb": r_rgb, "prep_sp": prep_sp, "sub": sub}
                st.update(gcp_f=gcp_f, gcp_in=gcp_in, gcp_vd=gcp_vd, sinfo=sinfo, mps=mps, slots_n=slots_n)
                st.update(sem=sem, spool=spool, fail_ev=fail_ev, fp_p=fp_p, timings=timings)
                st.update(odm_dir=odm_dir, odm_runner=odm_runner)
                with ThreadPoolExecutor(max_workers=len(order)) as pool:
                    futs = [(s, pool.submit(_run_sensor_chain, ctx, i, s, st)) for i, s in enumerate(order)]
                    for s_orig, fut in futs:
                        try:
                            s, rc = fut.result()
                        except Exception as exc:
                            s, rc = s_orig, _record_sensor_exception(ctx, s_orig, exc)
                        s_rc[s], s_ok[s], failed = rc, rc == 0, failed or (rc != 0)
            elif do_trim:
                with ThreadPoolExecutor(max_workers=len(order)) as pool:

                    def _rw(s: str) -> tuple[str, int]:
                        if (rc := _postprocess_sensor(ctx, s, run_rgb=r_rgb)) != 0:
                            return s, rc
                        _publish_partial(ctx)
                        return s, _export_sensor(ctx, s, run_rgb=r_rgb)

                    futs = [(s, pool.submit(_rw, s)) for s in order]
                    for s_orig, fut in futs:
                        try:
                            s, rc = fut.result()
                        except Exception as exc:
                            s, rc = s_orig, _record_sensor_exception(ctx, s_orig, exc)
                        s_rc[s], s_ok[s], failed = rc, rc == 0, failed or (rc != 0)

            if do_trim:
                ctx.prog("done", "Reconstrucción y recortes listos")
            t_post = int(time.time())
            fp_rc = fp_p.wait()
            fp_p = None
            fpf.close()
            fpf = None
            failed = failed or (fp_rc != 0)
            if order and not any(s_ok.values()):
                fb = next((c for c in s_rc.values() if c != 0), 1)
                exit_c = next((c for c in (137, 143) if c in s_rc.values()), fb)
                return exit_c

            if do_conf:
                st_begin("Máscara de confianza")
                deps = s_ok.get("rgb") and s_ok.get("thermal")
                ok_c = (
                    deps
                    and ctx.step("Máscara confianza", "Máscara lista", ctx.sc("confidence_mask.py"), "confidence-mask")
                    == 0
                )
                if ok_c and ctx.run(ctx.sc("export_cog.py", "outputs/confidence_mask.tif")) == 0:
                    ctx.prog("done", "Máscara de confianza lista")
                else:
                    failed = True
            if any(s_ok.values()):
                if (
                    ctx.step("Calidad vuelo", "Calidad lista", ctx.sc("compute_flight_quality.py"), "flight-quality")
                    != 0
                ):
                    failed = True
            if r_th and s_ok.get("thermal"):
                xsteps = (
                    ("Hotspot térmico", "Hotspot listo", "compute_thermal_hotspot.py", "compute-thermal-hotspot"),
                    ("Resumen situación", "Resumen listo", "compute_situation_summary.py", "situation-summary"),
                )
                for t, d, sn, ln in xsteps:
                    failed = failed or (ctx.step(t, d, ctx.sc(sn), ln) != 0)

            benv.setdefault("RAPTOR_MISSION", m_dir.name)
            g_col = ctx.sc(
                "gcp_utils.py", "collect-summary", "--processing-dir", "processing", "--outputs-dir", "outputs"
            )
            for cmd in (ctx.sc("compute_coverage.py"), ctx.sc("notify_alert.py"), g_col, ctx.sc("export_report.py")):
                if Path(cmd[1]).is_file():
                    ctx.run(cmd)

            st_begin("Generación de tiles XYZ")
            if ctx.step("Tiles XYZ", "Tiles generados", ctx.sc("generate_tiles.py"), "tiles") == 0:
                ctx.prog("done", "Tiles listos")
            else:
                failed = True

            st_begin("Exportación cloud-optimized (COG + COPC)")
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(ctx.step, "COG", "COG listos", ctx.sc("export_cog.py"), "export-cog")
                f2 = pool.submit(ctx.step, "COPC", "COPC listas", ctx.sc("export_copc.py"), "export-copc")
                if f1.result() == 0 and f2.result() == 0:
                    ctx.prog("done", "COG y COPC listos")
                else:
                    failed = True

            if do_ent:
                st_begin("Exportación a carpeta de entrega")
                if ctx.step("Entrega", "Entrega exportada", ctx.sc("export_products.py"), "export-products") == 0:
                    ctx.prog("done", f"Entrega exportada a {benv['EXPORT_DIR']}")
                else:
                    failed = True

            t_end = int(time.time())
            t_env = {**benv, "T_MISSION_START": str(t0_all), "T_MISSION_END": str(t_end), "T_POST_START": str(t_post)}
            t_env.update(T_POST_END=str(t_end), **{k: str(v) for k, v in timings.items()})
            ctx.run(ctx.sc("print_timings.py"), env=t_env)
            exit_c = 1 if failed else 0
            _write_run_summary(ctx, exit_c, md)
            wrote_sum = True
            return exit_c
        finally:
            if fp_p is not None and fp_p.poll() is None:
                try:
                    fp_p.wait(timeout=5)
                except Exception:
                    try:
                        fp_p.kill()
                    except Exception:
                        pass
            if fpf is not None:
                try:
                    fpf.close()
                except Exception:
                    pass
            if not wrote_sum:
                eff_rc = exit_c if exit_c != 0 else 1
                _write_run_summary(ctx, eff_rc, md)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m core.pipeline", description="Pipeline nativo multiplataforma")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, req_m in (("run", True), ("quality-estimate", False)):
        p = sub.add_parser(name)
        p.add_argument("--mission-dir", required=req_m, default=None)
        for fl in ("--mode", "--preset", "--terreno", "--source-dir", "--ms-source-dir"):
            p.add_argument(fl, default=None)
        p.add_argument("--subsample", type=int, default=None)
        if name == "run":
            for fl in ("--skip-odm", "--dband", "--verbose"):
                p.add_argument(fl, action="store_true", default=None)
        else:
            p.add_argument("--json", action="store_true", dest="as_json")
    a = vars(parser.parse_args(list(argv) if argv is not None else None))
    cmd = a.pop("command")
    if cmd == "run":
        return run_pipeline(a.pop("mission_dir"), **a)
    as_json = a.pop("as_json")
    est = run_quality_estimate(**a)
    print(json.dumps(est, ensure_ascii=False, indent=2)) if as_json else _print_estimate(est)
    return 0


if __name__ == "__main__":
    sys.exit(main())
