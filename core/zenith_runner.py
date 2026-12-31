"""Motor de ejecución para el Modo 2.5D de RAPTOR empleando Zenith.

Orquesta la ortorrectificación directa por rayos en Rust (Zenith), la
extracción radiométrica con dji_irp (DJI Thermal SDK), y la integración
con los productos post-procesados del Geovisor (hotspots, resumen de
situación y teselas XYZ).
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from core.config import apply_config_tool_env, load_config
from core.platform_utils import (
    check_free_disk_bytes,
    kill_process_tree,
    native_subprocess_env,
    popen_new_group_kwargs,
    resolve_dji_irp,
    resolve_zenith_bin,
    runtime_mode,
)
from core.sources import disambiguate_virtual_paths, iter_source_files
from core.thermal_params import (
    SIATA_DISTANCE,
    SIATA_EMISSIVITY,
    SIATA_HUMIDITY,
    SIATA_REFLECTION,
    build_dji_irp_cmd,
    resolve_thermal_params,
    run_dji_irp_extract,
)

_BASE_DIR = Path(__file__).resolve().parent.parent
SDK_LIB_DIR = _BASE_DIR / "dji_thermal_sdk" / "tsdk-core" / "lib" / "linux" / "release_x64"
DJI_IRP = _BASE_DIR / "dji_thermal_sdk" / "utility" / "bin" / "linux" / "release_x64" / "dji_irp"

# Parámetros ambientales por defecto (estándar operativo SIATA para calibración con dji_irp).
EMISSIVITY = SIATA_EMISSIVITY
HUMIDITY = SIATA_HUMIDITY
DISTANCE = SIATA_DISTANCE
REFLECTION = SIATA_REFLECTION

ZENITH_RGB_STAGE = "Zenith RGB"
ZENITH_THERMAL_STAGE = "Zenith THERMAL"

# Dimensiones nominales del arreglo térmico (512x640 estándar; 1024x1280 en super-resolución)
IMAGE_HEIGHT = 512
IMAGE_WIDTH = 640

_build_dji_irp_cmd = build_dji_irp_cmd


def _emit_progress(
    progress_file: Optional[Path],
    event: str,
    stage: str,
    detail: str = "",
    channel_stage: Optional[str] = None,
    step_n: Optional[int] = None,
    step_total: Optional[int] = None,
):
    if not progress_file:
        return
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{ts}\t{event}\t{stage}\t{detail}\n"
    if channel_stage:
        n_part = f"\tn={step_n}" if step_n is not None else ""
        tot_part = f"\ttotal={step_total}" if step_total is not None else ""
        ch_line = f"stage\tt={int(time.time())}\tname={channel_stage}{n_part}{tot_part}\n"
        line = line + ch_line
    try:
        with open(progress_file, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as exc:
        print(f"  ⚠ Aviso al escribir progreso: {exc}")


def _run_zenith_streaming(
    cmd: List[str],
    log_path: Path,
    progress_file: Optional[Path],
    channel_stage: str,
    step_total: int = 100,
    timeout: int = 900,
) -> int:
    """Ejecuta un comando de Zenith capturando salida en streaming continuo a log_path y emitiendo progreso SSE."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _emit_progress(
        progress_file,
        "start",
        "thermal_ortho" if "thermal" in channel_stage.lower() else "rgb_odm",
        channel_stage,
        channel_stage=channel_stage,
        step_n=1,
        step_total=step_total,
    )

    t0 = time.time()
    z_env = apply_config_tool_env(native_subprocess_env())
    z_env.pop("RAPTOR_SESSION_TOKEN", None)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=z_env,
        **popen_new_group_kwargs(),
    )

    last_step = 1
    with open(log_path, "a", encoding="utf-8") as log_file:
        log_file.write(f"\n--- Invocando: {' '.join(cmd)} (PID: {proc.pid}) ---\n")
        log_file.flush()

        try:
            while True:
                line = proc.stdout.readline() if proc.stdout else ""
                if not line:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue

                log_file.write(line)
                log_file.flush()

                if time.time() - t0 > timeout:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

                # Detección heurística de progreso (e.g. [15/50])
                if "/" in line:
                    for token in line.strip().split():
                        clean_tok = token.strip("[](),")
                        if "/" in clean_tok:
                            parts = clean_tok.split("/")
                            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                                cur = int(parts[0])
                                tot = int(parts[1])
                                if tot > 0 and cur <= tot:
                                    step_n = max(1, min(step_total, int((cur / tot) * step_total)))
                                    if step_n != last_step:
                                        last_step = step_n
                                        _emit_progress(
                                            progress_file,
                                            "progress",
                                            "thermal_ortho" if "thermal" in channel_stage.lower() else "rgb_odm",
                                            f"{channel_stage} ({cur}/{tot})",
                                            channel_stage=channel_stage,
                                            step_n=last_step,
                                            step_total=step_total,
                                        )

            proc.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            log_file.write(f"\n❌ TIMEOUT ({timeout}s) en {channel_stage}\n")
            log_file.flush()
            try:
                kill_process_tree(proc.pid)
            except Exception:
                pass
            raise exc

    if proc.returncode == 0:
        _emit_progress(
            progress_file,
            "done",
            "thermal_ortho" if "thermal" in channel_stage.lower() else "rgb_odm",
            channel_stage,
            channel_stage=channel_stage,
            step_n=step_total,
            step_total=step_total,
        )

    return proc.returncode


def write_zenith_flight_quality(
    manifests: dict,
    output_dir: Path,
    flight_path_json: Optional[Path] = None,
    thermal_params: Optional[dict] = None,
) -> Path:
    """Genera output_dir / flight_quality.json con métricas consolidadas del vuelo y ortorrectificación 2.5D."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    dst_file = output_dir / "flight_quality.json"

    if flight_path_json is None:
        cand_fp = output_dir / "flight_path.geojson"
        if cand_fp.exists():
            flight_path_json = cand_fp

    thermal_m = manifests.get("thermal", {})
    rgb_m = manifests.get("rgb", {})

    has_thermal = bool(thermal_m)
    has_rgb = bool(rgb_m)
    status = "ok" if (has_thermal or has_rgb) else "degraded"

    gsds = []
    gsd_cm = {}
    if "gsd_m" in thermal_m and thermal_m["gsd_m"]:
        try:
            val_m = float(thermal_m["gsd_m"])
            gsds.append(val_m)
            gsd_cm["thermal"] = round(val_m * 100.0, 2)
        except (ValueError, TypeError):
            pass
    if "gsd_m" in rgb_m and rgb_m["gsd_m"]:
        try:
            val_m = float(rgb_m["gsd_m"])
            gsds.append(val_m)
            gsd_cm["rgb"] = round(val_m * 100.0, 2)
        except (ValueError, TypeError):
            pass

    effective_gsd_cm = round(min(gsds) * 100.0, 2) if gsds else None
    crs = thermal_m.get("crs") or rgb_m.get("crs") or "EPSG:4326"

    # Photo counts: mapped nadir frames and total frames
    reconstruccion = {}
    thermal_mapped = thermal_m.get("frames_nadir_mapped", thermal_m.get("images_count", 0))
    thermal_total = thermal_m.get("frames_total", thermal_mapped)
    if has_thermal:
        pct_th = round(100.0 * thermal_mapped / thermal_total, 1) if thermal_total > 0 else 0.0
        reconstruccion["thermal"] = {"usadas": thermal_mapped, "total": thermal_total, "pct": pct_th}

    rgb_mapped = rgb_m.get("frames_nadir_mapped", rgb_m.get("images_count", 0))
    rgb_total = rgb_m.get("frames_total", rgb_mapped)
    if has_rgb:
        pct_rgb = round(100.0 * rgb_mapped / rgb_total, 1) if rgb_total > 0 else 0.0
        reconstruccion["rgb"] = {"usadas": rgb_mapped, "total": rgb_total, "pct": pct_rgb}

    # Calidad cualitativa ("buena" / "regular" / "baja")
    if reconstruccion:
        min_pct = min(v["pct"] for v in reconstruccion.values())
        if min_pct < 70:
            calidad = "baja"
        elif min_pct < 90:
            calidad = "regular"
        else:
            calidad = "buena"
    else:
        calidad = "baja" if status == "degraded" else "buena"

    quality_report = {
        "schema_version": "1.0",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "engine": "Zenith 2.5D Direct Ortho Engine",
        "crs": crs,
        "gsd_estimated_cm": effective_gsd_cm,
        "thermal_params": thermal_params,
        "sensors": {
            "thermal": {
                "processed": has_thermal,
                "photos_count": thermal_mapped,
                "manifest": thermal_m,
            },
            "rgb": {
                "processed": has_rgb,
                "photos_count": rgb_mapped,
                "manifest": rgb_m,
            },
        },
        "flight_path_available": flight_path_json is not None and Path(flight_path_json).exists(),
        "gsd_cm": gsd_cm,
        "reconstruccion": reconstruccion,
        "solape_p50": None,
        "velocidad_media_ms": None,
        "velocidad_max_ms": None,
        "calidad": calidad,
    }

    with tempfile.NamedTemporaryFile("w", dir=str(output_dir), delete=False, encoding="utf-8") as tmp:
        json.dump(quality_report, tmp, indent=2, ensure_ascii=False)
        tmp_name = tmp.name

    os.replace(tmp_name, dst_file)
    return dst_file


def _configured_dji_sdk_dir() -> Optional[str]:
    env_dir = os.environ.get("RAPTOR_DJI_SDK_DIR", "").strip()
    if env_dir:
        return env_dir
    try:
        cfg_dir = load_config().dji_sdk_dir.strip()
        return cfg_dir or None
    except Exception:
        return None


def _extract_one_raw(
    src_jpg: str,
    dst_raw: str,
    env: dict,
    emissivity: float = EMISSIVITY,
    humidity: float = HUMIDITY,
    distance: float = DISTANCE,
    reflection: float = REFLECTION,
    dji_irp_bin: Optional[str] = None,
) -> Tuple[bool, float]:
    resolved_bin = dji_irp_bin
    if not resolved_bin:
        custom_sdk = (env or {}).get("RAPTOR_DJI_SDK_DIR") or _configured_dji_sdk_dir()
        found_bin, _ = resolve_dji_irp(_BASE_DIR, custom_sdk_dir=custom_sdk)
        resolved_bin = str(found_bin) if found_bin is not None else str(DJI_IRP)
    return run_dji_irp_extract(
        src_jpg,
        dst_raw,
        emissivity=emissivity,
        humidity=humidity,
        distance=distance,
        reflection=reflection,
        env=env,
        dji_irp_bin=resolved_bin,
        run_fn=subprocess.run,
    )


def extract_thermal_raw_batch(
    thermal_images: List[str],
    raw_dir: Path,
    max_workers: int = 8,
    emissivity: Optional[float] = None,
    humidity: Optional[float] = None,
    distance: Optional[float] = None,
    reflection: Optional[float] = None,
) -> Tuple[int, int]:
    """Extrae datos float32 crudos (°C) usando dji_irp en paralelo y guarda sidecar thermal_params.json."""
    cfg = resolve_thermal_params(emissivity, humidity, distance, reflection)
    eff_emissivity = cfg["emissivity"]
    eff_humidity = cfg["humidity"]
    eff_distance = cfg["distance"]
    eff_reflection = cfg["reflection"]
    source_label = cfg["source"]

    raw_dir.mkdir(parents=True, exist_ok=True)
    custom_sdk = _configured_dji_sdk_dir()
    irp_bin, irp_env = resolve_dji_irp(_BASE_DIR, custom_sdk_dir=custom_sdk)
    env = apply_config_tool_env(native_subprocess_env(irp_env if irp_env else os.environ.copy()))
    env.pop("RAPTOR_SESSION_TOKEN", None)
    irp_bin_str = str(irp_bin) if irp_bin is not None else None

    ok_count = 0
    fail_count = 0
    clamped_count = 0
    eff_humidity_val = float(eff_humidity)
    tasks = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for img in thermal_images:
            raw_name = Path(img).stem + ".raw"
            dst_raw = str(raw_dir / raw_name)
            if os.path.exists(dst_raw) and os.path.getsize(dst_raw) > 0:
                ok_count += 1
                continue
            tasks.append(
                pool.submit(
                    _extract_one_raw,
                    img,
                    dst_raw,
                    env,
                    eff_emissivity,
                    eff_humidity,
                    eff_distance,
                    eff_reflection,
                    irp_bin_str,
                )
            )

        for fut in as_completed(tasks):
            res_val = fut.result()
            if isinstance(res_val, tuple):
                ok, eff_h = res_val
            else:
                ok, eff_h = bool(res_val), float(eff_humidity)
            if ok:
                ok_count += 1
                if eff_h != float(eff_humidity):
                    clamped_count += 1
                    eff_humidity_val = eff_h
            else:
                fail_count += 1

    if clamped_count > 0:
        print(
            f"  ⚠ Aviso: sensor R-JPEG v1 detectado en {clamped_count} imágenes; humedad ajustada ({eff_humidity}% -> {eff_humidity_val}%)."
        )

    sidecar = {
        "sdk": "DJI Thermal SDK v1.8 dji_irp (DIRP API 0x13)",
        "format": "Float32 apparent temperature (°C)",
        "emissivity": float(eff_emissivity),
        "humidity_requested_pct": float(eff_humidity),
        "humidity_effective_pct": eff_humidity_val,
        "distance_m": float(eff_distance),
        "reflection_c": float(eff_reflection),
        "parameter_source": source_label,
        "rjpeg_v1_humidity_clamped": clamped_count > 0,
        "clamped_images_count": clamped_count,
    }
    try:
        (raw_dir / "thermal_params.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"  ⚠ Aviso al escribir thermal_params.json: {exc}")

    return ok_count, fail_count


def _stage_flat_readonly(pairs: List[Tuple[str, Path]], dst_dir: Path) -> List[Path]:
    """Crea staging plano read-only (`os.link` -> `os.symlink` -> chequeo disco R5 + `copy2`) sin mutar originales."""
    if dst_dir.exists() and not dst_dir.is_symlink():
        shutil.rmtree(dst_dir, ignore_errors=True)
    dst_dir.mkdir(parents=True, exist_ok=True)
    if not pairs:
        return []

    name_map = disambiguate_virtual_paths(pairs)
    staged: List[Path] = []
    checked_copy_disk = False
    for idx, (_vrel, src) in enumerate(pairs):
        dst = dst_dir / name_map[src]
        if not dst.exists() and not dst.is_symlink():
            try:
                os.link(src, dst)
            except OSError:
                try:
                    os.symlink(src.resolve(), dst)
                except OSError:
                    if not checked_copy_disk:
                        bytes_needed = 0
                        for _rv, rsrc in pairs[idx:]:
                            try:
                                bytes_needed += os.stat(rsrc).st_size
                            except OSError:
                                continue
                        free_bytes = check_free_disk_bytes(dst_dir)
                        if free_bytes is not None and free_bytes < bytes_needed:
                            need_mb = bytes_needed / (1024 * 1024)
                            free_mb = free_bytes / (1024 * 1024)
                            raise OSError(
                                f"Espacio insuficiente en disco para staging 2.5D en '{dst_dir}': "
                                f"se requieren {need_mb:.1f} MB y solo hay {free_mb:.1f} MB libres."
                            )
                        checked_copy_disk = True
                    shutil.copy2(src, dst)
        staged.append(dst)
    return staged


def _build_postprocess_env(app_dir: Path, mission_dir: Path, is_native: bool) -> dict:
    env = apply_config_tool_env(native_subprocess_env())
    env.pop("RAPTOR_SESSION_TOKEN", None)
    existing_pp = env.get("PYTHONPATH", "")
    app_str = str(app_dir)
    if existing_pp:
        parts = existing_pp.split(os.pathsep)
        if app_str not in parts:
            env["PYTHONPATH"] = app_str + os.pathsep + existing_pp
    else:
        env["PYTHONPATH"] = app_str
    env["RAPTOR_APP_DIR"] = app_str
    if not env.get("RAPTOR_TILES_DIR") and is_native:
        env["RAPTOR_TILES_DIR"] = str(mission_dir / "tiles")
    return env


def _run_postprocess_step(
    step_name: str,
    cmd: List[str],
    cwd: Path,
    zenith_log: Path,
    postprocess_errors: List[dict],
    env: Optional[dict] = None,
) -> bool:
    zenith_log.parent.mkdir(parents=True, exist_ok=True)
    if env is None:
        eff_env = apply_config_tool_env(native_subprocess_env())
        eff_env.pop("RAPTOR_SESSION_TOKEN", None)
    else:
        eff_env = env
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=eff_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        with open(zenith_log, "a", encoding="utf-8") as lf:
            lf.write(f"\n--- Postproceso: {step_name} ({' '.join(cmd)}) ---\n")
            if proc.stdout:
                lf.write(proc.stdout)
            if proc.stderr:
                lf.write(proc.stderr)
        if proc.returncode != 0:
            err_msg = f"{step_name} falló con código {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}"
            print(f"  ❌ {err_msg}", file=sys.stderr)
            postprocess_errors.append(
                {
                    "step": step_name,
                    "cmd": cmd,
                    "returncode": proc.returncode,
                    "error": err_msg,
                }
            )
            return False
        return True
    except Exception as exc:
        err_msg = f"{step_name} lanzó excepción: {exc}"
        print(f"  ❌ {err_msg}", file=sys.stderr)
        with open(zenith_log, "a", encoding="utf-8") as lf:
            lf.write(f"\n--- Postproceso ERROR: {err_msg} ---\n")
        postprocess_errors.append(
            {
                "step": step_name,
                "cmd": cmd,
                "returncode": -1,
                "error": err_msg,
            }
        )
        return False


def run_zenith_25d(
    source_dir: Path,
    output_dir: Path,
    progress_file: Optional[Path] = None,
    dem_source: str = "auto",
    external_dem: Optional[Path] = None,
    flat_elevation: Optional[float] = None,
    emissivity: Optional[float] = None,
    humidity: Optional[float] = None,
    distance: Optional[float] = None,
    reflection: Optional[float] = None,
    crs: Optional[str] = None,
) -> Dict:
    """Ejecuta el pipeline completo de ortorrectificación directa 2.5D con Zenith."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass
    t0 = time.time()
    source_dir = Path(source_dir)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    mission_dir = output_dir.resolve().parent
    prep_dir = output_dir.parent / "preprocessing"
    prep_dir.mkdir(parents=True, exist_ok=True)

    is_native = runtime_mode() == "native"
    post_cwd = mission_dir if is_native else _BASE_DIR
    post_env = _build_postprocess_env(_BASE_DIR, mission_dir, is_native)
    if is_native:
        (mission_dir / "tiles").mkdir(parents=True, exist_ok=True)

    thermal_cfg = resolve_thermal_params(emissivity, humidity, distance, reflection)

    # 1. Clasificación recursiva y deduplicada (subcarpetas + raw/linked_rgb_thermal.json)
    all_source_pairs = iter_source_files(source_dir)
    jpg_pairs = [(v, p) for v, p in all_source_pairs if p.suffix.lower() in (".jpg", ".jpeg")]
    thermal_pairs = [(v, p) for v, p in jpg_pairs if p.stem.upper().endswith("_T") or "_T_" in p.stem.upper()]
    thermal_paths_set = {p for _, p in thermal_pairs}
    rgb_pairs = [(v, p) for v, p in jpg_pairs if p not in thermal_paths_set]
    all_jpgs = [str(p) for _, p in jpg_pairs]
    thermal_jpgs = [str(p) for _, p in thermal_pairs]
    rgb_jpgs = [str(p) for _, p in rgb_pairs]

    print("════════════════════════════════════════════════════════════")
    print("  RAPTOR MODO 2.5D (ZENITH DIRECT ORTHO ENGINE)")
    print("════════════════════════════════════════════════════════════")
    print(f"  Fuente: {source_dir}")
    print(f"  Total JPG: {len(all_jpgs)} | RGB: {len(rgb_jpgs)} | Térmicas: {len(thermal_jpgs)}")
    print(f"  Política DEM: {dem_source} (DEM externo: {external_dem})")
    print(
        f"  Parámetros radiométricos: emisividad={thermal_cfg['emissivity']}, "
        f"humedad={thermal_cfg['humidity']}%, dist={thermal_cfg['distance']}m, "
        f"refl={thermal_cfg['reflection']}°C ({thermal_cfg['source']})"
    )

    if not rgb_jpgs and not thermal_jpgs:
        raise ValueError(
            f"No se encontraron imágenes RGB ni térmicas válidas en {source_dir} para procesar en 2.5D. "
            "Si este vuelo es multiespectral (DJI M3M), debe procesarse en Modo 3D (ODM)."
        )

    _emit_progress(progress_file, "start", "preprocessing", "Preparación y telemetría de vuelo")

    # Exportar ruta de vuelo preliminar si está disponible
    flight_path_script = _BASE_DIR / "scripts" / "export_flight_path.py"
    if flight_path_script.exists():
        try:
            subprocess.run(
                [sys.executable, str(flight_path_script)],
                cwd=str(post_cwd),
                env=post_env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except Exception as e:
            print(f"  ⚠ Aviso en flight_path: {e}")

    # Resolver binario de zenith multiplataforma (ZENITH_BIN, sidecar, PATH, target/release)
    resolved_zenith = resolve_zenith_bin(_BASE_DIR)
    if resolved_zenith is None:
        raise FileNotFoundError(
            "Binario 'zenith' no encontrado en ZENITH_BIN, PATH ni en builds locales (target/release/zenith)."
        )
    zenith_bin = str(resolved_zenith)

    zenith_timeout = int(os.environ.get("ZENITH_TIMEOUT", 900))
    zenith_log = output_dir / "logs" / "zenith.log"

    dem_args = []
    used_local_va = False
    if external_dem and Path(external_dem).exists():
        dem_args.extend(["--dem", str(external_dem)])
    elif flat_elevation is not None:
        dem_args.extend(["--flat-elevation", str(flat_elevation)])
    elif dem_source == "auto":
        local_va_candidates = [
            _BASE_DIR / "DEM_VA" / "dem_VA.tif",
            Path("/home/fdgmz/raptor/DEM_VA/dem_VA.tif"),
            Path("/app/DEM_VA/dem_VA.tif"),
            Path("/mnt/f/onedrive/OneDrive - Universidad EAFIT/2025_2_drones_incendios/DEM_VA/dem_VA.tif"),
        ]
        local_va_dem = None
        for cand in local_va_candidates:
            if cand.exists():
                local_va_dem = cand
                break
        if local_va_dem is not None:
            dem_args.extend(["--dem", str(local_va_dem)])
            used_local_va = True
            print(f"  DEM local regional detectado: {local_va_dem}")
        else:
            dem_args.extend(["--dem-source", "auto"])
    else:
        dem_args.extend(["--dem-source", dem_source])

    if crs:
        dem_args.extend(["--crs", str(crs)])

    products_generated = []
    zenith_manifests = {}
    thermal_ok = False
    rgb_ok = False

    _emit_progress(progress_file, "done", "preprocessing", "Preparación y telemetría de vuelo")

    # 2. Ortorrectificación Térmica (si hay fotos térmicas)
    if thermal_pairs:
        _emit_progress(
            progress_file,
            "start",
            "thermal_ortho",
            "Ortorrectificación térmica 2.5D",
            channel_stage=ZENITH_THERMAL_STAGE,
            step_n=1,
            step_total=100,
        )
        print("\n── [2/4] Procesando sensor térmico con Zenith ──")
        raw_dir = prep_dir / "thermal_raw"
        thermal_staged_dir = prep_dir / "thermal_images"
        thermal_raw_out = output_dir / "thermal_orthomosaic.raw"
        thermal_manifest = output_dir / "manifest_thermal_zenith.json"
        try:
            staged_thermal = _stage_flat_readonly(thermal_pairs, thermal_staged_dir)
            ok_raw, fail_raw = extract_thermal_raw_batch(
                [str(p) for p in staged_thermal],
                raw_dir,
                emissivity=thermal_cfg["emissivity"],
                humidity=thermal_cfg["humidity"],
                distance=thermal_cfg["distance"],
                reflection=thermal_cfg["reflection"],
            )
            print(f"  Extracción radiométrica (°C): {ok_raw} OK, {fail_raw} fallos")

            feather_args = []
            try:
                help_check = subprocess.run(
                    [zenith_bin, "ortho-thermal", "--help"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if "--feather-px" in help_check.stdout:
                    feather_args = ["--feather-px", "10.0", "--max-blend-temp-diff", "3.5"]
            except Exception as exc:
                print(f"  ⚠ Aviso: {exc}")

            cmd_thermal = (
                [
                    zenith_bin,
                    "ortho-thermal",
                    "--images",
                    str(thermal_staged_dir),
                    "--raw-dir",
                    str(raw_dir),
                    "--output",
                    str(thermal_raw_out),
                    "--manifest",
                    str(thermal_manifest),
                ]
                + feather_args
                + dem_args
            )

            print(f"  Invocando: {' '.join(cmd_thermal)}")
            try:
                ret = _run_zenith_streaming(
                    cmd_thermal, zenith_log, progress_file, ZENITH_THERMAL_STAGE, timeout=zenith_timeout
                )
                if ret != 0 and used_local_va:
                    print(
                        "  ⚠ Falló la ejecución con DEM regional local. Reintentando con DEM Copernicus GLO-30 auto..."
                    )
                    cmd_thermal_fb = (
                        [
                            zenith_bin,
                            "ortho-thermal",
                            "--images",
                            str(thermal_staged_dir),
                            "--raw-dir",
                            str(raw_dir),
                            "--output",
                            str(thermal_raw_out),
                            "--manifest",
                            str(thermal_manifest),
                        ]
                        + feather_args
                        + ["--dem-source", "auto"]
                    )
                    if crs:
                        cmd_thermal_fb.extend(["--crs", str(crs)])
                    ret = _run_zenith_streaming(
                        cmd_thermal_fb, zenith_log, progress_file, ZENITH_THERMAL_STAGE, timeout=zenith_timeout
                    )

                if ret == 0:
                    thermal_tif = output_dir / "thermal_orthomosaic.tif"
                    if thermal_tif.exists():
                        products_generated.append(str(thermal_tif))
                        thermal_ok = True
                        if thermal_manifest.exists():
                            try:
                                zenith_manifests["thermal"] = json.loads(thermal_manifest.read_text(encoding="utf-8"))
                            except Exception as exc:
                                print(f"  ⚠ Aviso: {exc}")
                else:
                    print("  ❌ Falló la generación del ortomosaico térmico con Zenith")
            except subprocess.TimeoutExpired as exc:
                print(f"  ❌ Timeout ({zenith_timeout}s) en ortorrectificación térmica con Zenith: {exc}")
        finally:
            # Limpiar raw_dir y staging plano temporal tras generación (sin tocar originales)
            shutil.rmtree(raw_dir, ignore_errors=True)
            shutil.rmtree(thermal_staged_dir, ignore_errors=True)
            for intermediate in [thermal_raw_out, thermal_raw_out.with_suffix(".hdr")]:
                if intermediate.exists():
                    try:
                        intermediate.unlink()
                    except Exception as exc:
                        print(f"  ⚠ Aviso: {exc}")

        _emit_progress(
            progress_file,
            "done",
            "thermal_ortho",
            "Ortorrectificación térmica 2.5D",
            channel_stage=ZENITH_THERMAL_STAGE,
            step_n=100,
            step_total=100,
        )

    # 3. Ortorrectificación RGB (si hay fotos visuales)
    if rgb_pairs:
        _emit_progress(
            progress_file,
            "start",
            "rgb_odm",
            "Ortorrectificación visual RGB 2.5D",
            channel_stage=ZENITH_RGB_STAGE,
            step_n=1,
            step_total=100,
        )
        print("\n── [3/4] Procesando sensor visual RGB con Zenith ──")
        rgb_raw_out = output_dir / "rgb_orthomosaic.raw"
        rgb_manifest = output_dir / "manifest_rgb_zenith.json"

        # Staging plano read-only en preprocessing/rgb_images (soporta subcarpetas + linked_rgb_thermal.json)
        rgb_filtered_dir = prep_dir / "rgb_images"
        _stage_flat_readonly(rgb_pairs, rgb_filtered_dir)
        rgb_input_dir = rgb_filtered_dir

        rgb_blend_args = []
        try:
            help_check_rgb = subprocess.run(
                [zenith_bin, "ortho-rgb", "--help"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if "--blend-mode" in help_check_rgb.stdout:
                blend_mode = os.environ.get("ZENITH_BLEND_MODE", "micro-feather")
                feather_px = os.environ.get("ZENITH_FEATHER_PX", "25.0")
                rgb_blend_args = ["--blend-mode", blend_mode, "--feather-px", feather_px]
        except Exception as exc:
            print(f"  ⚠ Aviso: {exc}")

        cmd_rgb = (
            [
                zenith_bin,
                "ortho-rgb",
                "--images",
                str(rgb_input_dir),
                "--output",
                str(rgb_raw_out),
                "--manifest",
                str(rgb_manifest),
            ]
            + rgb_blend_args
            + dem_args
        )

        print(f"  Invocando: {' '.join(cmd_rgb)}")
        try:
            ret = _run_zenith_streaming(cmd_rgb, zenith_log, progress_file, ZENITH_RGB_STAGE, timeout=zenith_timeout)
            if ret != 0 and used_local_va:
                print(
                    "  ⚠ Falló la ejecución RGB con DEM regional local. Reintentando con DEM Copernicus GLO-30 auto..."
                )
                cmd_rgb_fb = (
                    [
                        zenith_bin,
                        "ortho-rgb",
                        "--images",
                        str(rgb_input_dir),
                        "--output",
                        str(rgb_raw_out),
                        "--manifest",
                        str(rgb_manifest),
                    ]
                    + rgb_blend_args
                    + ["--dem-source", "auto"]
                )
                if crs:
                    cmd_rgb_fb.extend(["--crs", str(crs)])
                ret = _run_zenith_streaming(
                    cmd_rgb_fb, zenith_log, progress_file, ZENITH_RGB_STAGE, timeout=zenith_timeout
                )

            if ret == 0:
                rgb_tif = output_dir / "rgb_orthomosaic.tif"
                if rgb_tif.exists():
                    products_generated.append(str(rgb_tif))
                    rgb_ok = True
                    if rgb_manifest.exists():
                        try:
                            zenith_manifests["rgb"] = json.loads(rgb_manifest.read_text(encoding="utf-8"))
                        except Exception as exc:
                            print(f"  ⚠ Aviso: {exc}")
            else:
                print("  ❌ Falló la generación del ortomosaico RGB con Zenith")
        except subprocess.TimeoutExpired as exc:
            print(f"  ❌ Timeout ({zenith_timeout}s) en ortorrectificación RGB con Zenith: {exc}")

        # Limpiar archivos .raw/.hdr intermedios de RGB
        for intermediate in [rgb_raw_out, rgb_raw_out.with_suffix(".hdr")]:
            if intermediate.exists():
                try:
                    intermediate.unlink()
                except Exception as exc:
                    print(f"  ⚠ Aviso: {exc}")

        # Limpieza condicional y segura de imágenes RGB aisladas
        keep_prep_rgb = os.environ.get("RAPTOR_KEEP_PREP_RGB", "0") in ("1", "true", "True")
        rgb_tif_path = output_dir / "rgb_orthomosaic.tif"
        if rgb_ok and not keep_prep_rgb and rgb_tif_path.exists() and rgb_tif_path.stat().st_size > 0:
            if (
                rgb_filtered_dir.exists()
                and not rgb_filtered_dir.is_symlink()
                and os.path.realpath(rgb_filtered_dir).startswith(str(prep_dir.resolve()))
            ):
                try:
                    freed_bytes = sum(
                        f.stat().st_size for f in rgb_filtered_dir.glob("*") if f.is_file() and not f.is_symlink()
                    )
                    shutil.rmtree(rgb_filtered_dir, ignore_errors=True)
                    zenith_log.parent.mkdir(parents=True, exist_ok=True)
                    with open(zenith_log, "a", encoding="utf-8") as lf:
                        lf.write(
                            f"  ✓ Limpieza segura de imágenes RGB intermedias (prep_dir/rgb_images, {freed_bytes / (1024 * 1024):.1f} MB liberados)\n"
                        )
                except Exception as exc:
                    print(f"  ⚠ Aviso al limpiar rgb_images: {exc}")
        elif keep_prep_rgb:
            with open(zenith_log, "a", encoding="utf-8") as lf:
                lf.write("  ℹ RAPTOR_KEEP_PREP_RGB activo: se preservan imágenes intermedias en prep_dir/rgb_images\n")

        _emit_progress(
            progress_file,
            "done",
            "rgb_odm",
            "Ortorrectificación visual RGB 2.5D",
            channel_stage=ZENITH_RGB_STAGE,
            step_n=100,
            step_total=100,
        )

    if not thermal_ok and not rgb_ok:
        raise RuntimeError("Zenith no pudo generar ningún ortomosaico (RGB ni térmico).")

    postprocess_errors: List[dict] = []

    # 4. Post-procesamiento estándar y generación de teselas
    _emit_progress(progress_file, "start", "hotspots", "Detección de focos de calor y análisis situacional")
    print("\n── [4/4] Ejecutando análisis cruzado y generación de teselas ──")

    # Hotspots térmicos
    th_script = _BASE_DIR / "scripts" / "compute_thermal_hotspot.py"
    if thermal_ok and th_script.exists():
        _run_postprocess_step(
            "compute_thermal_hotspot",
            [sys.executable, str(th_script)],
            post_cwd,
            zenith_log,
            postprocess_errors,
            env=post_env,
        )

    # Resumen de situación
    sit_script = _BASE_DIR / "scripts" / "compute_situation_summary.py"
    if thermal_ok and sit_script.exists():
        _run_postprocess_step(
            "compute_situation_summary",
            [sys.executable, str(sit_script)],
            post_cwd,
            zenith_log,
            postprocess_errors,
            env=post_env,
        )

    _emit_progress(progress_file, "done", "hotspots", "Detección de focos de calor y análisis situacional")

    _emit_progress(progress_file, "start", "tiles", "Generación de teselas cartográficas")

    # Teselas para geovisor Leaflet
    tiles_script = _BASE_DIR / "scripts" / "generate_tiles.py"
    if tiles_script.exists():
        _run_postprocess_step(
            "generate_tiles",
            [sys.executable, str(tiles_script)],
            post_cwd,
            zenith_log,
            postprocess_errors,
            env=post_env,
        )

    # Exportación COG
    cog_script = _BASE_DIR / "scripts" / "export_cog.py"
    if cog_script.exists() and products_generated:
        _run_postprocess_step(
            "export_cog",
            [sys.executable, str(cog_script)] + products_generated,
            post_cwd,
            zenith_log,
            postprocess_errors,
            env=post_env,
        )

    _emit_progress(progress_file, "done", "tiles", "Generación de teselas cartográficas")

    # Sincronización legado _BASE_DIR -> output_dir solo en modo Docker (O1)
    if not is_native:
        std_out = _BASE_DIR / "outputs"
        if output_dir.resolve() != std_out.resolve() and std_out.exists():
            for extra in ["situation.json", "hotspots.geojson", "termico_hotspot_class.tif", "flight_path.geojson"]:
                src_f = std_out / extra
                if src_f.exists():
                    try:
                        shutil.copy2(src_f, output_dir / extra)
                    except Exception as exc:
                        print(f"  ⚠ Aviso: {exc}")

        mission_tiles = output_dir.parent / "tiles"
        std_tiles = _BASE_DIR / "geovisor" / "tiles"
        if mission_tiles.exists() and std_tiles.exists() and mission_tiles.resolve() != std_tiles.resolve():
            try:
                for item in std_tiles.iterdir():
                    dst = mission_tiles / item.name
                    if item.is_dir():
                        shutil.copytree(item, dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item, dst)
            except Exception as exc:
                print(f"  ⚠ Aviso: {exc}")

    # Generar reporte de calidad de vuelo y cobertura
    write_zenith_flight_quality(zenith_manifests, output_dir, thermal_params=thermal_cfg)

    _emit_progress(progress_file, "done", "pipeline", "Misión 2.5D completada")

    elapsed = time.time() - t0
    ok = len(postprocess_errors) == 0
    run_summary = {
        "ok": ok,
        "mode": "2.5d",
        "engine": "Zenith 2.5D Direct Photogrammetry",
        "elapsed_seconds": round(elapsed, 2),
        "products": products_generated,
        "thermal_processed": thermal_ok,
        "rgb_processed": rgb_ok,
        "zenith_manifests": zenith_manifests,
        "thermal_params": thermal_cfg,
        "postprocess_errors": postprocess_errors,
    }

    summary_path = output_dir / "run_summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(run_summary, f, indent=2, ensure_ascii=False)

    if not ok:
        err_details = "; ".join(e["error"] for e in postprocess_errors)
        raise RuntimeError(f"Falla en postprocesamiento de Zenith 2.5D: {err_details}")

    print("\n════════════════════════════════════════════════════════════")
    print(f"  ✅ RAPTOR MODO 2.5D COMPLETADO EN {elapsed:.1f} s")
    print(f"  Productos: {products_generated}")
    print("════════════════════════════════════════════════════════════\n")
    return run_summary
