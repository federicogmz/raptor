"""CLI unificado multiplataforma de RAPTOR (`python -m core.cli` / `raptor-cli`).

Subcomandos:
  - `webapp`: inicia la aplicación web local en modo nativo (`RAPTOR_RUNTIME=native`).
  - `run`: ejecuta el pipeline nativo (`core/pipeline.py`) sobre una misión.
  - `doctor`: verifica dependencias, binarios externos, ODM 3.6.2, GPU, RAM y disco.
  - `config`: consulta o actualiza `config.json` con validación estricta.
  - `quality-estimate`: imprime la estimación de resolución y tiempo (`scripts/hardware.py`).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
from typing import Sequence

from core.config import apply_config_tool_env, config_file_path, load_config, save_config
from core.odm_native import probe_odm_native
from core.pipeline import APP_DIR, _print_estimate, run_pipeline, run_quality_estimate
from core.platform_utils import (
    check_free_disk_bytes,
    resolve_dji_irp,
    resolve_exiftool_bin,
    resolve_pdal_bin,
    resolve_zenith_bin,
    runtime_mode,
)
from scripts import hardware as hw


def _probe_cmd_version(cmd: Sequence[str], timeout: int = 5) -> str | None:
    try:
        res = subprocess.run(
            list(cmd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = (res.stdout or res.stderr or "").strip()
        if res.returncode == 0 and out:
            for line in out.splitlines():
                cleaned = line.strip()
                if cleaned and cleaned.strip("-=*_ "):
                    return cleaned
            return out.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def collect_doctor_report() -> dict:
    """Recolecta el estado real del entorno Python, binarios, ODM, GPU, RAM y disco."""
    cfg = load_config()
    apply_config_tool_env(os.environ)

    gdal_ok = False
    gdal_version = None
    try:
        from osgeo import gdal

        gdal_ok = True
        gdal_version = gdal.__version__
    except Exception:
        pass

    pdal_bin = resolve_pdal_bin()
    pdal_version = _probe_cmd_version([pdal_bin, "--version"]) if pdal_bin else None

    exiftool_bin = resolve_exiftool_bin()
    exiftool_version = _probe_cmd_version([exiftool_bin, "-ver"]) if exiftool_bin else None

    zenith_bin = resolve_zenith_bin(APP_DIR)
    zenith_version = _probe_cmd_version([str(zenith_bin), "--version"]) if zenith_bin else None

    dji_bin, _ = resolve_dji_irp(APP_DIR, custom_sdk_dir=cfg.dji_sdk_dir or None)
    odm_info = probe_odm_native(custom_path=cfg.odm_native_path or None)

    has_gpu, gpu_name, vram_mb = hw.gpu_info()
    ram_mb = hw.mem_available_mb()
    cores = hw.cpu_count()

    runs_free = check_free_disk_bytes(cfg.runs_dir) if cfg.runs_dir else None
    cache_free = check_free_disk_bytes(cfg.cache_dir) if cfg.cache_dir else None

    return {
        "ok": bool(gdal_ok),
        "runtime_mode": runtime_mode(),
        "platform": platform.platform(),
        "python": {
            "available": True,
            "executable": sys.executable,
            "version": platform.python_version(),
        },
        "gdal": {"available": gdal_ok, "version": gdal_version},
        "pdal": {"available": pdal_bin is not None, "path": pdal_bin, "version": pdal_version},
        "exiftool": {"available": exiftool_bin is not None, "path": exiftool_bin, "version": exiftool_version},
        "zenith": {
            "available": zenith_bin is not None,
            "path": str(zenith_bin) if zenith_bin is not None else None,
            "version": zenith_version,
        },
        "dji_irp": {
            "available": dji_bin is not None,
            "path": str(dji_bin) if dji_bin is not None else None,
        },
        "odm_native": odm_info,
        "gpu": {"available": has_gpu, "name": gpu_name, "vram_mb": vram_mb},
        "hardware": {
            "cores": cores,
            "ram_available_mb": ram_mb,
            "ram_available_gb": round(ram_mb / 1024.0, 2) if ram_mb is not None else None,
        },
        "storage": {
            "runs_dir": cfg.runs_dir,
            "runs_free_bytes": runs_free,
            "runs_free_gb": round(runs_free / (1024**3), 2) if runs_free is not None else None,
            "cache_dir": cfg.cache_dir,
            "cache_free_bytes": cache_free,
            "cache_free_gb": round(cache_free / (1024**3), 2) if cache_free is not None else None,
        },
        "config_file": str(config_file_path()),
    }


def _print_doctor_report(rep: dict) -> None:
    def _mark(ok: bool) -> str:
        return "OK" if ok else "FALTA"

    py = rep["python"]
    gd = rep["gdal"]
    pd = rep["pdal"]
    ex = rep["exiftool"]
    zn = rep["zenith"]
    dj = rep["dji_irp"]
    od = rep["odm_native"]
    gp = rep["gpu"]
    hw_info = rep["hardware"]
    st = rep["storage"]

    def _ver_suffix(ver: str | None) -> str:
        return f" ({ver})" if ver else ""

    print(f"RAPTOR Doctor ({rep['runtime_mode']} — {rep['platform']})")
    print(f"  [OK]    Python:    {py['version']} ({py['executable']})")
    print(f"  [{_mark(gd['available']):5}] GDAL:      {gd['version'] or 'no instalado'}")
    print(f"  [{_mark(pd['available']):5}] PDAL:      {pd['path'] or 'no encontrado'}{_ver_suffix(pd['version'])}")
    print(f"  [{_mark(ex['available']):5}] ExifTool:  {ex['path'] or 'no encontrado'}{_ver_suffix(ex['version'])}")
    print(f"  [{_mark(zn['available']):5}] Zenith:    {zn['path'] or 'no encontrado'}{_ver_suffix(zn['version'])}")
    print(f"  [{_mark(dj['available']):5}] dji_irp:   {dj['path'] or 'no encontrado'}")
    odm_detail = (
        f"{od['path']} (v{od['version'] or '?'}, patch={od['multispectral_patch_status']})"
        if od["available"]
        else f"no encontrado (descarga: {od['download_url']})"
    )
    print(f"  [{_mark(od['available']):5}] ODM 3.6.2: {odm_detail}")
    gpu_detail = (
        f"{gp['name']} ({gp['vram_mb']} MiB VRAM)"
        if gp["available"] and gp["vram_mb"]
        else (gp["name"] if gp["available"] else "no detectada (CPU)")
    )
    print(f"  [{'OK' if gp['available'] else 'INFO ':5}] GPU:       {gpu_detail}")
    ram_txt = f"{hw_info['ram_available_gb']} GB libres" if hw_info["ram_available_gb"] is not None else "no detectada"
    print(f"  [INFO ] Hardware:  {hw_info['cores']} núcleos · RAM {ram_txt}")
    print(
        f"  [INFO ] runs_dir:  {st['runs_dir']} ({st['runs_free_gb']} GB libres)"
        if st["runs_free_gb"] is not None
        else f"  [INFO ] runs_dir:  {st['runs_dir']}"
    )
    print(
        f"  [INFO ] cache_dir: {st['cache_dir']} ({st['cache_free_gb']} GB libres)"
        if st["cache_free_gb"] is not None
        else f"  [INFO ] cache_dir: {st['cache_dir']}"
    )


def _cmd_webapp(args: argparse.Namespace) -> int:
    os.environ["RAPTOR_RUNTIME"] = "native"
    os.environ["PYTHONUTF8"] = "1"
    if args.runs_dir:
        os.environ["RAPTOR_RUNS_ROOT"] = str(Path(args.runs_dir).resolve())

    host = args.host or os.environ.get("RAPTOR_HOST", "127.0.0.1")
    port = args.port if args.port is not None else int(os.environ.get("RAPTOR_PORT", "8080"))

    import webapp.main as webapp_main

    if hasattr(webapp_main, "serve_webapp"):
        webapp_main.serve_webapp(host=host, port=port)
        return 0

    import uvicorn

    uvicorn.run(webapp_main.app, host=host, port=port)
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    action = args.config_action or "show"
    if action == "show":
        cfg = load_config()
        payload = {"config_file": str(config_file_path()), **cfg.to_dict()}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if action == "set":
        cfg = load_config()
        if args.runs_dir is not None:
            cfg.runs_dir = args.runs_dir
        if args.cache_dir is not None:
            cfg.cache_dir = args.cache_dir
        if args.export_dir is not None:
            cfg.export_dir = args.export_dir
        if args.odm_dir is not None:
            cfg.odm_native_path = args.odm_dir
        if args.dji_sdk_dir is not None:
            cfg.dji_sdk_dir = args.dji_sdk_dir
        try:
            saved = save_config(cfg, validate=True, app_dir=APP_DIR)
        except ValueError as exc:
            print(f"❌ Configuración inválida: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"saved": str(saved), **cfg.to_dict()}, ensure_ascii=False, indent=2))
        return 0

    print(f"❌ Acción de configuración desconocida: {action!r}", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="raptor-cli", description="CLI unificado multiplataforma de RAPTOR")
    sub = parser.add_subparsers(dest="command", required=True)

    p_web = sub.add_parser("webapp", help="Inicia la webapp local en modo nativo")
    p_web.add_argument("--host", default=None, help="Host de escucha (default: 127.0.0.1 o RAPTOR_HOST)")
    p_web.add_argument("--port", type=int, default=None, help="Puerto de escucha (default: 8080 o RAPTOR_PORT)")
    p_web.add_argument("--runs-dir", default=None, help="Directorio raíz de misiones (RAPTOR_RUNS_ROOT)")

    p_run = sub.add_parser("run", help="Ejecuta el pipeline nativo sobre una misión")
    p_run.add_argument("--mission-dir", required=True, help="Directorio raíz de la misión")
    p_run.add_argument("--mode", default=None, help="Modo: 2.5d, 3d, rgb, thermal, rgb+thermal, thermal-convert, none")
    p_run.add_argument("--preset", default=None, help="Preset de calidad: tactico, cartografico, forense")
    p_run.add_argument("--terreno", default=None, help="Terreno: plano o escarpado")
    p_run.add_argument("--source-dir", default=None, help="Carpeta fuente RGB/térmica")
    p_run.add_argument("--ms-source-dir", default=None, help="Carpeta fuente multiespectral")
    p_run.add_argument("--skip-odm", action="store_true", default=None, help="Reutiliza processing/ existente")
    p_run.add_argument("--dband", action="store_true", default=None, help="Procesar banda D (M3M)")
    p_run.add_argument("--subsample", type=int, default=None, help="Submuestreo de emergencia (1 de cada N)")
    p_run.add_argument("--verbose", action="store_true", default=None, help="Mostrar salida completa en vivo")

    p_doc = sub.add_parser("doctor", help="Verifica el entorno, binarios, ODM, GPU, RAM y disco")
    p_doc.add_argument("--json", action="store_true", dest="as_json", help="Salida estructurada en JSON")

    p_cfg = sub.add_parser("config", help="Consulta o actualiza la configuración persistente de RAPTOR")
    cfg_sub = p_cfg.add_subparsers(dest="config_action")
    cfg_sub.add_parser("show", help="Muestra la configuración activa")
    p_set = cfg_sub.add_parser("set", help="Actualiza y valida campos de configuración")
    p_set.add_argument("--runs-dir", default=None, help="Directorio de corridas")
    p_set.add_argument("--cache-dir", default=None, help="Directorio de cachés y temporales")
    p_set.add_argument("--export-dir", default=None, help="Directorio por defecto de entregas")
    p_set.add_argument("--odm-dir", default=None, help="Ruta de instalación de ODM 3.6.2 nativo")
    p_set.add_argument("--dji-sdk-dir", default=None, help="Ruta del DJI Thermal SDK")

    p_qe = sub.add_parser("quality-estimate", help="Estima hardware, resolución y tiempo esperado")
    p_qe.add_argument("--mission-dir", default=None, help="Directorio de misión")
    p_qe.add_argument("--mode", default=None, help="Modo de ejecución")
    p_qe.add_argument("--preset", default=None, help="Preset de calidad")
    p_qe.add_argument("--terreno", default=None, help="Terreno (plano|escarpado)")
    p_qe.add_argument("--source-dir", default=None, help="Carpeta fuente RGB/térmica")
    p_qe.add_argument("--ms-source-dir", default=None, help="Carpeta fuente multiespectral")
    p_qe.add_argument("--subsample", type=int, default=None, help="Submuestreo (N)")
    p_qe.add_argument("--json", action="store_true", dest="as_json", help="Salida en JSON")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "webapp":
        return _cmd_webapp(args)
    if args.command == "run":
        apply_config_tool_env(os.environ)
        return run_pipeline(
            args.mission_dir,
            mode=args.mode,
            preset=args.preset,
            terreno=args.terreno,
            source_dir=args.source_dir,
            ms_source_dir=args.ms_source_dir,
            skip_odm=args.skip_odm,
            dband=args.dband,
            subsample=args.subsample,
            verbose=args.verbose,
        )
    if args.command == "doctor":
        rep = collect_doctor_report()
        if args.as_json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            _print_doctor_report(rep)
        return 0 if rep["ok"] else 1
    if args.command == "config":
        return _cmd_config(args)
    if args.command == "quality-estimate":
        est = run_quality_estimate(
            mission_dir=Path(args.mission_dir) if args.mission_dir else None,
            mode=args.mode,
            preset=args.preset,
            terreno=args.terreno,
            source_dir=Path(args.source_dir) if args.source_dir else None,
            ms_source_dir=Path(args.ms_source_dir) if args.ms_source_dir else None,
            subsample=args.subsample,
        )
        if args.as_json:
            print(json.dumps(est, ensure_ascii=False, indent=2))
        else:
            _print_estimate(est)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
