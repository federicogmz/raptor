"""Tests de ciclo de vida en disco para ``run_odm``, ``_firma_proyecto_odm`` y ``_purgar_intermedios_odm``.

Extrae las funciones reales de ``docker/entrypoint.sh`` (igual que
``test_odm_paralelo.py``) y las ejecuta en bash estricto (``set -euo pipefail``)
con ``_odm_invocar`` stubbeado que registra las llamadas y simula artefactos ODM.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO / "docker" / "entrypoint.sh"


def _extraer_funcion(texto: str, nombre: str) -> str:
    """Extrae una función bash de nivel superior contando llaves ``{``/``}``."""
    lineas = texto.splitlines()
    inicio = None
    cabecera = f"{nombre}() {{"
    for i, ln in enumerate(lineas):
        if ln.startswith(cabecera):
            inicio = i
            break
    assert inicio is not None, f"No se encontró {nombre}() en docker/entrypoint.sh"

    profundidad = 0
    for j in range(inicio, len(lineas)):
        for ch in lineas[j]:
            if ch == "{":
                profundidad += 1
            elif ch == "}":
                profundidad -= 1
                if profundidad == 0:
                    return "\n".join(lineas[inicio : j + 1])
    raise AssertionError(f"Función {nombre}() sin llave de cierre en docker/entrypoint.sh")


def _cargar_funciones_disk() -> str:
    txt = ENTRYPOINT.read_text(encoding="utf-8")
    partes = [
        _extraer_funcion(txt, "_firma_proyecto_odm"),
        _extraer_funcion(txt, "_verificar_semilla_camara"),
        _extraer_funcion(txt, "_odm_stage_finished"),
        _extraer_funcion(txt, "_odm_tex_dir_ok"),
        _extraer_funcion(txt, "_odm_detect_resume_stage"),
        _extraer_funcion(txt, "_odm_cleanup_intermediates"),
        _extraer_funcion(txt, "run_odm"),
        _extraer_funcion(txt, "_purgar_intermedios_odm"),
    ]
    return "\n\n".join(partes)


def _bloque_despacho() -> str:
    """Extrae el bloque real de despacho/reintentos de ``docker/entrypoint.sh``."""
    src = ENTRYPOINT.read_text(encoding="utf-8")
    ini = src.index("_odm_mp() {")
    fin = src.index('[[ "$DO_TRIM" -eq 1 ]] && pipeline_progress_done "Reconstrucción y recortes listos"', ini)
    return src[ini:fin]


def _correr_despacho_real(tmp_path: Path, body_extra: str, env_extra: dict[str, str] | None = None):
    """Ejecuta el bucle real de reintentos de ``docker/entrypoint.sh`` con ``run_odm`` real."""
    funciones = _cargar_funciones_disk()
    despacho = _bloque_despacho()
    script = tmp_path / "run_despacho.sh"
    script.write_text(
        f"""#!/usr/bin/env bash
set -uo pipefail
cd "{tmp_path}"
SKIP_ODM=0
DO_TRIM=0
PRESET=estandar; PRESET_NOMBRE=estandar; PRESET_TITULO=Estándar
PC_QUALITY=medium; FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000
SFM_ALGORITHM=incremental; MATCHER_NEIGHBORS=8
HYBRID_BA=1; HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
FAST_ORTHOPHOTO_RGB=0
PREP_SPLIT=4
RUN_RGB=1; RUN_THERMAL=0; RUN_MULTISPECTRAL=0; DO_DBAND=0
DO_THERMAL=0; DO_MS=0
nproc() {{ echo 20; }}
publish_partial() {{ :; }}
make() {{ :; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '1\\n4\\n8\\n'
    return 0
  fi
  if [[ "$1" == scripts/export_* ]]; then
    return 0
  fi
  command python3 "$@"
}}
{funciones}
{body_extra}
{despacho}
_wait_sensor rgb
echo "SENSOR_RGB_STATUS=$(cat "$(_sensor_status_file rgb)" 2>/dev/null || echo missing)"
""",
        encoding="utf-8",
    )
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=30)


def _preparar_proyecto(tmp_path: Path, name: str = "rgb_odm", n_imgs: int = 2) -> Path:
    proj = tmp_path / "processing" / name
    (proj / "images").mkdir(parents=True, exist_ok=True)
    for idx in range(1, n_imgs + 1):
        (proj / "images" / f"DJI_{idx:04d}.JPG").write_bytes(b"img" * idx)
    (proj / "geo.txt").write_text("EPSG:4326\nDJI_0001.JPG -75.5 6.2 1800\n", encoding="utf-8")
    (tmp_path / "outputs" / "logs").mkdir(parents=True, exist_ok=True)
    return proj


def _correr_bash(tmp_path: Path, body: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    funciones = _cargar_funciones_disk()
    script = tmp_path / "run_case.sh"
    script.write_text(
        f'#!/usr/bin/env bash\nset -euo pipefail\ncd "{tmp_path}"\n{funciones}\n{body}\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=30)


STUB_INVOCAR_COMPLETO = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  echo "$name|$conc|$label|$resume|$*" >> calls.log
  local p="processing/$name"
  mkdir -p "$p/opensfm/undistorted/images" "$p/opensfm/undistorted/openmvs/depthmaps"
  mkdir -p "$p/opensfm/features" "$p/opensfm/matches" "$p/opensfm/reports"
  mkdir -p "$p/odm_filterpoints" "$p/odm_meshing" "$p/odm_texturing" "$p/odm_texturing_25d"
  mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo "run:${label}:${resume}:$$" > "$p/opensfm/reconstruction.json"
  # Simula ODM stages/dataset.py: solo escribe images.json si NO existe ya en disco
  if [[ ! -f "$p/images.json" ]]; then
    if [[ -f "$p/geo.txt" ]]; then
      cp "$p/geo.txt" "$p/images.json"
    else
      echo '{}' > "$p/images.json"
    fi
  fi
  echo "feat" > "$p/opensfm/features/DJI_0001.JPG.features.npz"
  echo "match" > "$p/opensfm/matches/DJI_0001.JPG_matches.pkl.gz"
  echo "header_tracks_line_ok" > "$p/opensfm/tracks.csv"
  echo "undist_tracks_ok" > "$p/opensfm/undistorted/tracks.csv"
  echo "done" > "$p/opensfm/undistorted/nominal_done.txt"
  echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
  echo "dmap" > "$p/opensfm/undistorted/openmvs/depthmaps/depth0.dmap"
  echo "mvs" > "$p/opensfm/undistorted/openmvs/scene_dense.mvs"
  echo "ply" > "$p/opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply"
  echo "pc" > "$p/odm_filterpoints/point_cloud.ply"
  echo "m3d" > "$p/odm_meshing/odm_mesh.ply"
  echo "m25" > "$p/odm_meshing/odm_25dmesh.ply"
  echo "obj" > "$p/odm_texturing_25d/odm_textured_model_geo.obj"
  echo "mtl" > "$p/odm_texturing_25d/odm_textured_model.mtl"
  echo "tif" > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo "laz" > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo "dsm" > "$p/odm_dem/dsm.tif"
  return 0
}
"""


class TestRunOdmOptimizeDisk:
    def test_dense_2pass_sin_optimize_durante_ejecucion_y_purga_al_cierre(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        r = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm --orthophoto-resolution 5\n",
        )
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").strip().splitlines()
        assert len(calls) == 2
        assert "--end-with opensfm" in calls[0]
        assert "--optimize-disk-space" not in calls[0], "Fase 1 NO debe llevar --optimize-disk-space"
        assert "--rerun-from openmvs" in calls[1]
        assert "--optimize-disk-space" not in calls[1], "Fase 2 NO debe llevar --optimize-disk-space (Opción 1)"
        assert (proj / ".raptor_odm_ok").is_file()
        assert (proj / ".raptor_sig").is_file()
        # _odm_cleanup_intermediates eliminó intermedios al cerrar con status == 0
        for purged in (
            proj / "opensfm" / "features",
            proj / "opensfm" / "matches",
            proj / "opensfm" / "tracks.csv",
            proj / "opensfm" / "undistorted" / "tracks.csv",
            proj / "opensfm" / "undistorted" / "images",
            proj / "opensfm" / "undistorted" / "openmvs" / "depthmaps",
            proj / "opensfm" / "undistorted" / "openmvs" / "scene_dense.mvs",
            proj / "opensfm" / "undistorted" / "openmvs" / "scene_dense_dense_filtered.ply",
            proj / "odm_filterpoints" / "point_cloud.ply",
            proj / "odm_meshing" / "odm_mesh.ply",
            proj / "odm_meshing" / "odm_25dmesh.ply",
        ):
            assert not purged.exists(), f"{purged} debió limpiarse en _odm_cleanup_intermediates"
        # Productos finales intactos
        for kept in (
            proj / "opensfm" / "reconstruction.json",
            proj / "odm_orthophoto" / "odm_orthophoto.tif",
            proj / "odm_georeferencing" / "odm_georeferenced_model.laz",
            proj / "odm_dem" / "dsm.tif",
        ):
            assert kept.is_file(), f"{kept} debe conservarse intacto"

    def test_fast_ortho_limpia_opensfm_si_tracks_falta_y_no_pasa_optimize(self, tmp_path):
        proj = _preparar_proyecto(tmp_path, name="dband_odm")
        # Simula estado roto previo: reconstruction.json presente pero sin tracks.csv
        (proj / "opensfm" / "features").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (proj / "opensfm" / "stale_marker.txt").write_text("stale", encoding="utf-8")

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  echo "$name|$conc|$label|$resume|$*" >> calls.log
  [[ ! -e "processing/$name/opensfm/stale_marker.txt" ]] || { echo "STALE_NOT_CLEANED"; return 9; }
  mkdir -p "processing/$name/opensfm/features" "processing/$name/odm_orthophoto" "processing/$name/odm_georeferencing"
  echo '{}' > "processing/$name/opensfm/reconstruction.json"
  echo 'f' > "processing/$name/opensfm/features/f.npz"
  echo 'tif' > "processing/$name/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "processing/$name/odm_georeferencing/odm_georeferenced_model.laz"
  return 0
}
"""
        r = _correr_bash(
            tmp_path,
            stub + "\nrun_odm dband dband_odm 8 4 --fast-orthophoto\n",
        )
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").strip().splitlines()
        assert len(calls) == 1
        assert "--fast-orthophoto" in calls[0]
        assert "--optimize-disk-space" not in calls[0]
        assert not (proj / "opensfm" / "features").exists()
        assert (proj / ".raptor_odm_ok").is_file()
        assert (proj / ".raptor_sig").is_file()

    def test_raptor_optimize_disk_0_preserva_comportamiento_legacy_y_no_purga(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        r = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO
            + "\nrun_odm rgb rgb_odm 8 4 --dsm\n"
            + "_purgar_intermedios_odm processing/rgb_odm\n",
            env_extra={"RAPTOR_OPTIMIZE_DISK": "0"},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").strip().splitlines()
        assert len(calls) == 2
        assert all("--optimize-disk-space" not in c for c in calls)
        assert not (proj / ".raptor_odm_ok").exists()
        assert (proj / ".raptor_sig").is_file()
        assert not (proj / ".raptor_purgado").exists()
        assert (proj / "opensfm" / "undistorted" / "images" / "DJI_0001.JPG").is_file()
        assert (proj / "opensfm" / "tracks.csv").is_file()
        assert (proj / "odm_filterpoints" / "point_cloud.ply").is_file()

    def test_reintento_tras_fallo_fase2_conserva_centinelas_nativos_y_reanuda_openmvs(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        # Intento 1: Fase 1 ok, Fase 2 falla (sin haber borrado tracks.csv ni undistorted/images);
        # Intento 2: salta Fase 1 nativamente gracias a .raptor_phase1_ok + .raptor_sig y retoma en openmvs.
        stub_intentos = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  local attempt_num=1
  [[ -f phase2_started.flag ]] && attempt_num=2
  echo "attempt=${attempt_num}|resume=${resume}|$*" >> calls.log
  if [[ "$resume" == "" ]]; then
    mkdir -p "$p/opensfm/undistorted/images" "$p/opensfm/features" "$p/opensfm/matches"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "real_tracks_12345" > "$p/opensfm/tracks.csv"
    echo "u_tracks" > "$p/opensfm/undistorted/tracks.csv"
    echo "done" > "$p/opensfm/undistorted/nominal_done.txt"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    return 0
  else
    if [[ ! -f phase2_started.flag ]]; then
      : > phase2_started.flag
      return 1
    fi
    [[ -s "$p/opensfm/tracks.csv" ]] || { echo "TRACKS_MISSING"; return 12; }
    [[ -d "$p/opensfm/features" ]] || { echo "FEATURES_MISSING"; return 14; }
    [[ -f "$p/opensfm/undistorted/images/DJI_0001.JPG" ]] || { echo "UNDIST_MISSING"; return 15; }
    mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
    echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
    echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
    echo 'dsm' > "$p/odm_dem/dsm.tif"
    return 0
  fi
}
"""
        r1 = _correr_bash(
            tmp_path,
            stub_intentos + "\nset +e\nrun_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r1.returncode == 1
        assert not (proj / ".raptor_odm_ok").exists()
        assert (proj / ".raptor_phase1_ok").is_file()
        assert (proj / ".raptor_sig").is_file()
        assert (proj / "opensfm" / "tracks.csv").is_file()
        assert (proj / "opensfm" / "undistorted" / "images" / "DJI_0001.JPG").is_file()

        r2 = _correr_bash(
            tmp_path,
            stub_intentos + "\nRAPTOR_ODM_ATTEMPT=2 run_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert (proj / ".raptor_odm_ok").is_file()
        calls_txt = (tmp_path / "calls.log").read_text(encoding="utf-8")
        assert "attempt=2|resume=openmvs|" in calls_txt
        assert "attempt=2|resume=|" not in calls_txt

        # Si tracks.csv quedó truncado (<= 10 B) bajo firma coincidente, limpia opensfm/ en lugar de chocar
        proj_bad = _preparar_proyecto(tmp_path, name="thermal_odm")
        sig_bad = _correr_bash(tmp_path, "_firma_proyecto_odm processing/thermal_odm\n").stdout.strip()
        (proj_bad / ".raptor_sig").write_text(sig_bad + "\n", encoding="utf-8")
        (proj_bad / "opensfm").mkdir(parents=True)
        (proj_bad / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (proj_bad / "opensfm" / "tracks.csv").write_text("#\n", encoding="utf-8")
        (proj_bad / "opensfm" / "canary.txt").write_text("old", encoding="utf-8")
        r3 = _correr_bash(
            tmp_path,
            r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  if [[ "$resume" == "" ]]; then
    [[ ! -e "processing/$name/opensfm/canary.txt" ]] || return 21
  fi
  mkdir -p "processing/$name/opensfm" "processing/$name/odm_orthophoto" "processing/$name/odm_georeferencing"
  echo '{}' > "processing/$name/opensfm/reconstruction.json"
  echo "header_tracks_line_ok" > "processing/$name/opensfm/tracks.csv"
  echo 'tif' > "processing/$name/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "processing/$name/odm_georeferencing/odm_georeferenced_model.laz"
  return 0
}
run_odm thermal thermal_odm 8 4
""",
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr

    def test_firma_reusa_e_invalida_por_geo_fotos_flags_y_force(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        # 1. Corrida inicial + purga
        r1 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n_purgar_intermedios_odm processing/rgb_odm\n",
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        assert (proj / ".raptor_odm_ok").is_file()
        assert (proj / ".raptor_purgado").is_file()
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2

        # 2. Reuso tras purga (0 llamadas nuevas a _odm_invocar, toca .reusado_rgb)
        (tmp_path / "calls.log").unlink()
        r2 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert not (tmp_path / "calls.log").exists()
        assert (tmp_path / "outputs" / "logs" / ".reusado_rgb").is_file()

        # 3. Invalidación por cambio en geo.txt (además limpia .raptor_purgado e images.json)
        (proj / "geo.txt").write_text("EPSG:4326\nDJI_0001.JPG -75.5 6.2 1805\n", encoding="utf-8")
        r3 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
        assert not (tmp_path / "outputs" / "logs" / ".reusado_rgb").exists()
        assert not (proj / ".raptor_purgado").exists()
        assert "1805" in (proj / "images.json").read_text(encoding="utf-8"), (
            "images.json viejo debe borrarse al cambiar la firma para cargar el nuevo geo.txt"
        )

        # 4. Invalidación por cambio en images/
        (tmp_path / "calls.log").unlink()
        (proj / "images" / "DJI_0003.JPG").write_bytes(b"new_photo")
        r4 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r4.returncode == 0, r4.stdout + r4.stderr
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2

        # 5. RAPTOR_FORCE_ODM=1 fuerza reconstrucción incluso en proyecto NO purgado y limpia images.json/reconstrucción previa
        (tmp_path / "calls.log").unlink()
        (proj / "images.json").write_text("STALE_IMAGES_JSON", encoding="utf-8")
        (proj / "opensfm" / "reconstruction.json").write_text("STALE_RECON", encoding="utf-8")
        r5 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
            env_extra={"RAPTOR_FORCE_ODM": "1"},
        )
        assert r5.returncode == 0, r5.stdout + r5.stderr
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
        assert "STALE_IMAGES_JSON" not in (proj / "images.json").read_text(encoding="utf-8")
        assert "STALE_RECON" not in (proj / "opensfm" / "reconstruction.json").read_text(encoding="utf-8")

        # 6. Artefacto faltante (dsm.tif borrado cuando se pide --dsm) invalida reuso
        (tmp_path / "calls.log").unlink()
        (proj / "odm_dem" / "dsm.tif").unlink()
        r6 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r6.returncode == 0, r6.stdout + r6.stderr
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2

    def test_purgar_intermedios_whitelist_y_blacklist(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        r = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO
            + "\nrun_odm rgb rgb_odm 8 4 --dsm\n_purgar_intermedios_odm processing/rgb_odm\n_purgar_intermedios_odm processing/no_existe\n",
            env_extra={"VERBOSE": "1"},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert not (tmp_path / "processing" / "no_existe" / ".raptor_purgado").exists()

        # Blacklist borrada
        for borrado in [
            proj / "opensfm" / ".tracks.csv.bak",
            proj / "opensfm" / "undistorted",
            proj / "opensfm" / "features",
            proj / "opensfm" / "matches",
            proj / "opensfm" / "reports",
            proj / "opensfm" / "tracks.csv",
            proj / "odm_filterpoints",
            proj / "odm_meshing",
            proj / "odm_texturing",
            proj / "odm_texturing_25d",
        ]:
            assert not borrado.exists(), f"{borrado} debería haberse purgado"

        # Whitelist conservada
        for conservado in [
            proj / "opensfm" / "reconstruction.json",
            proj / "images.json",
            proj / "images" / "DJI_0001.JPG",
            proj / "geo.txt",
            proj / "odm_orthophoto" / "odm_orthophoto.tif",
            proj / "odm_dem" / "dsm.tif",
            proj / "odm_georeferencing" / "odm_georeferenced_model.laz",
            proj / ".raptor_odm_ok",
            proj / ".raptor_purgado",
        ]:
            assert conservado.exists(), f"{conservado} NO debería haberse borrado"
        assert "Purga disco" in r.stdout

    def test_reintento_fase2_con_tracks_intacto_invalida_done_txt(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        # Escenario real --rerun-from openmvs --optimize-disk-space: tracks.csv sobrevive,
        # mvstex borra undistorted/images y luego georeferencing/DEM falla.
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  local attempt_num=1
  [[ -f phase2_failed.flag ]] && attempt_num=2
  echo "attempt=${attempt_num}|resume=${resume}" >> calls.log
  if [[ "$resume" == "" ]]; then
    if [[ "$attempt_num" -eq 2 ]]; then
      [[ -s "$p/opensfm/tracks.csv" ]] || return 12
      [[ ! -e "$p/opensfm/undistorted/nominal_done.txt" ]] || return 13
      [[ ! -e "$p/opensfm/undistorted/primary_done.txt" ]] || return 14
    fi
    mkdir -p "$p/opensfm/undistorted/images" "$p/opensfm/features" "$p/opensfm/matches"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "real_tracks_intact_12345" > "$p/opensfm/tracks.csv"
    echo "u_tracks" > "$p/opensfm/undistorted/tracks.csv"
    echo "done" > "$p/opensfm/undistorted/nominal_done.txt"
    echo "done" > "$p/opensfm/undistorted/primary_done.txt"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    return 0
  else
    if [[ ! -f phase2_failed.flag ]]; then
      : > phase2_failed.flag
      rm -rf "$p/opensfm/undistorted/images"
      return 1
    fi
    mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
    echo '{}' > "$p/images.json"
    echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
    echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
    echo 'dsm' > "$p/odm_dem/dsm.tif"
    return 0
  fi
}
"""
        r1 = _correr_bash(tmp_path, stub + "\nset +e\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r1.returncode == 1
        assert (proj / "opensfm" / "tracks.csv").is_file()
        assert not (proj / "opensfm" / "undistorted" / "images").exists()

        r2 = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert (proj / ".raptor_odm_ok").is_file()

    def test_reuso_tolera_mtime_termico_y_subsample_restaurando_images_json_y_flags_no_numericos(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        r1 = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n_purgar_intermedios_odm processing/rgb_odm\n",
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        assert (proj / ".raptor_odm_ok").is_file()
        assert (proj / ".raptor_images.json.bak").is_file()
        assert (proj / ".raptor_purgado").is_file()

        # Simula prepare_thermal_native_odm.py re-etiquetando mtime y
        # subsample_photos.py / copiar_y_limpiar_exif borrando images.json.
        img1 = proj / "images" / "DJI_0001.JPG"
        st = img1.stat()
        os.utime(img1, (st.st_atime + 3600, st.st_mtime + 3600))
        (proj / "images.json").unlink()
        (tmp_path / "calls.log").unlink()

        r2 = _correr_bash(tmp_path, STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert not (tmp_path / "calls.log").exists(), (
            "Cambio de mtime o borrado de images.json NO debe invalidar ni purgar"
        )
        assert (tmp_path / "outputs" / "logs" / ".reusado_rgb").is_file()
        assert (proj / "images.json").is_file(), "Debe restaurar images.json desde .raptor_images.json.bak"
        assert (proj / "odm_orthophoto" / "odm_orthophoto.tif").is_file()
        assert (proj / "odm_dem" / "dsm.tif").is_file()

        # Valores no numéricos ("yes", "1.0") no deben romper con error de sintaxis de bash -eq
        for bad_val in ("yes", "1.0"):
            (tmp_path / "calls.log").unlink(missing_ok=True)
            r3 = _correr_bash(
                tmp_path,
                STUB_INVOCAR_COMPLETO + "\nrun_odm rgb rgb_odm 8 4 --dsm\n_purgar_intermedios_odm processing/rgb_odm\n",
                env_extra={"RAPTOR_OPTIMIZE_DISK": bad_val, "VERBOSE": bad_val},
            )
            assert r3.returncode == 0, f"Valor {bad_val} falló: {r3.stdout + r3.stderr}"
            assert all(
                "--optimize-disk-space" not in c
                for c in (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
            )

    def test_camseed_se_pasa_en_ambas_fases_y_controla_reuso(self, tmp_path):
        import json

        proj = _preparar_proyecto(tmp_path)
        seed_path = proj / ".raptor_camera_seed.json"
        cam_full = {
            "dji m3t 4000 3000 brown 0.6666": {
                "projection_type": "brown",
                "width": 4000,
                "height": 3000,
                "focal_x": 0.7225,
                "focal_y": 0.7225,
                "c_x": 0.0,
                "c_y": 0.0,
                "k1": 0.17285197,
                "k2": -0.42744389,
                "p1": -0.00014433,
                "p2": -0.00014340,
                "k3": 0.21868222,
            }
        }
        seed_path.write_text(json.dumps(cam_full) + "\n", encoding="utf-8")
        stub = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  _odm_base "$@"
  local p="processing/$1"
  cat > "$p/opensfm/camera_models.json" <<'CM'
{"v2 dji m3t 4000 3000 brown 0.6666": {"focal_x": 0.7225}}
CM
  cat > "$p/opensfm/reconstruction.json" <<'REC'
[{"cameras": {"v2 dji m3t 4000 3000 brown 0.6666": {"focal_x": 0.7210}}, "shots": {}}]
REC
}
"""
        )
        r1 = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r1.returncode == 0, r1.stdout + r1.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        expected_arg = f"--cameras {seed_path}"
        assert expected_arg in calls[0]
        assert expected_arg in calls[1]
        assert "Semilla intrínseca aplicada en OpenSfM" in r1.stdout
        assert "focal_x final SfM=0.7210" in r1.stdout

        # Reuso inmediato (firma incluye camseed)
        (tmp_path / "calls.log").unlink()
        r_reuse = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r_reuse.returncode == 0, r_reuse.stdout + r_reuse.stderr
        assert not (tmp_path / "calls.log").exists()
        assert "reusando" in r_reuse.stdout

        # Cambio en .raptor_camera_seed.json (o firma vieja sin camseed=) invalida .raptor_odm_ok
        (proj / ".raptor_odm_ok").write_text("firma_legacy_sin_camseed\n", encoding="utf-8")
        r_legacy = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r_legacy.returncode == 0, r_legacy.stdout + r_legacy.stderr
        assert (tmp_path / "calls.log").exists()

        # Al desaparecer la semilla (cambio de cámara) con .raptor_odm_ok ya ausente, limpia opensfm/ previo
        (proj / ".raptor_odm_ok").unlink()
        seed_path.unlink()
        (proj / "opensfm" / "image_list.txt").write_text("seeded_old\n", encoding="utf-8")
        (tmp_path / "calls.log").unlink()
        stub_no_stale = (
            stub
            + r"""
_orig2="$(declare -f _odm_invocar)"
eval "${_orig2/_odm_invocar/_odm_base2}"
_odm_invocar() {
  local p="processing/$1"
  if [[ "$5" == "" ]]; then
    [[ ! -e "$p/opensfm/image_list.txt" ]] || return 94
  fi
  _odm_base2 "$@"
}
"""
        )
        r_removed = _correr_bash(tmp_path, stub_no_stale + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r_removed.returncode == 0, r_removed.stdout + r_removed.stderr
        assert (proj / ".raptor_camseed_used").read_text(encoding="utf-8").strip() == "none"

        # Vuelve a sembrar y prueba divergencia + RAPTOR_CAMERA_SEED=0
        cam_diff = json.loads(json.dumps(cam_full))
        cam_diff["dji m3t 4000 3000 brown 0.6666"]["focal_x"] = 0.7235
        seed_path.write_text(json.dumps(cam_diff) + "\n", encoding="utf-8")
        (tmp_path / "calls.log").unlink()
        r_chg = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r_chg.returncode == 0, r_chg.stdout + r_chg.stderr
        assert "divergió de semilla" in r_chg.stdout

        (tmp_path / "calls.log").unlink()
        r_off = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
            env_extra={"RAPTOR_CAMERA_SEED": "0"},
        )
        assert r_off.returncode == 0, r_off.stdout + r_off.stderr
        calls_off = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_off) == 2
        assert all("--cameras" not in c for c in calls_off)

    def test_camseed_limpia_opensfm_parcial_si_cambia_semilla_sin_ok_marker(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        # Simula corrida previa interrumpida sin .raptor_odm_ok ni .raptor_purgado
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "image_list.txt").write_text("stale\n", encoding="utf-8")
        (proj / "cameras.json").write_text("stale", encoding="utf-8")
        (proj / "images.json").write_text("stale", encoding="utf-8")

        seed_path = proj / ".raptor_camera_seed.json"
        seed_path.write_text('{"dji m3t 4000 3000 brown 0.6666": {"focal_x": 0.7225}}\n', encoding="utf-8")

        stub = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  local resume="$5"
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm/image_list.txt" ]] || { echo "STALE_IMAGE_LIST" >&2; return 91; }
    [[ ! -e "$p/cameras.json" ]] || { echo "STALE_CAMERAS" >&2; return 92; }
    [[ ! -e "$p/images.json" ]] || { echo "STALE_IMAGES" >&2; return 93; }
  fi
  _odm_base "$@"
}
"""
        )
        r = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert (proj / ".raptor_camseed_used").is_file()
        assert (proj / ".raptor_camseed_used").read_text(encoding="utf-8").strip() != "none"

    def test_camseed_fast_orthophoto_usuario_cameras_y_preserva_parcial_sin_semilla(self, tmp_path):
        proj = _preparar_proyecto(tmp_path, name="thermal_native_odm")
        # Proyecto parcial con firma coincidente y sin semilla ni ok_marker (p. ej. térmico interrumpido) NO debe borrarse
        sig_th = _correr_bash(tmp_path, "_firma_proyecto_odm processing/thermal_native_odm\n").stdout.strip()
        (proj / ".raptor_sig").write_text(sig_th + "\n", encoding="utf-8")
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text('[{"shots": {}}]', encoding="utf-8")
        (proj / "opensfm" / "tracks.csv").write_text("0\t1\t2\t3\n" * 5, encoding="utf-8")

        stub = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  [[ -s "$p/opensfm/tracks.csv" ]] || return 95
  _odm_base "$@"
}
"""
        )
        r_th = _correr_bash(tmp_path, stub + "\nrun_odm thermal thermal_native_odm 4 2\n")
        assert r_th.returncode == 0, r_th.stdout + r_th.stderr

        # En --fast-orthophoto con semilla se pasa --cameras y corre la verificación
        proj2 = _preparar_proyecto(tmp_path, name="dband_odm")
        seed2 = proj2 / ".raptor_camera_seed.json"
        seed2.write_text(
            '{"dji m3m 5280 3956 brown 0.6666": {"projection_type": "brown", "width": 5280, "height": 3956, "focal_x": 0.7033, "focal_y": 0.7033, "c_x": 0.0, "c_y": 0.0, "k1": -0.11, "k2": 0.01, "p1": 0.0, "p2": 0.0, "k3": -0.02}}\n',
            encoding="utf-8",
        )
        stub2 = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  _odm_base "$@"
  local p="processing/$1"
  cat > "$p/opensfm/camera_models.json" <<'CM'
{"v2 dji m3m 5280 3956 brown 0.6666": {"focal_x": 0.7033}}
CM
}
"""
        )
        (tmp_path / "calls.log").unlink(missing_ok=True)
        r_fast = _correr_bash(tmp_path, stub2 + "\nrun_odm dband dband_odm 4 2 --fast-orthophoto\n")
        assert r_fast.returncode == 0, r_fast.stdout + r_fast.stderr
        calls_fast = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_fast) == 1
        assert f"--cameras {seed2}" in calls_fast[0]
        assert "Semilla intrínseca aplicada en OpenSfM" in r_fast.stdout

        # Si el usuario pasa --cameras explícito, no se duplica ni se inyecta seed2
        (tmp_path / "calls.log").unlink(missing_ok=True)
        user_cam = tmp_path / "custom.json"
        user_cam.write_text("{}", encoding="utf-8")
        r_usr = _correr_bash(
            tmp_path, stub2 + f"\nrun_odm dband dband_odm 4 2 --fast-orthophoto --cameras {user_cam}\n"
        )
        assert r_usr.returncode == 0, r_usr.stdout + r_usr.stderr
        calls_usr = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_usr) == 1
        assert calls_usr[0].count("--cameras") == 1
        assert str(user_cam) in calls_usr[0]

        # Con RAPTOR_OPTIMIZE_DISK=0 (sin .raptor_odm_ok) un cambio de semilla igual limpia opensfm/
        (proj2 / ".raptor_odm_ok").unlink(missing_ok=True)
        seed2.write_text(
            '{"dji m3m 5280 3956 brown 0.6666": {"projection_type": "brown", "width": 5280, "height": 3956, "focal_x": 0.7055, "focal_y": 0.7055, "c_x": 0.0, "c_y": 0.0, "k1": -0.11, "k2": 0.01, "p1": 0.0, "p2": 0.0, "k3": -0.02}}\n',
            encoding="utf-8",
        )
        (proj2 / "opensfm" / "image_list.txt").write_text("old_unopt\n", encoding="utf-8")
        r_noopt = _correr_bash(
            tmp_path,
            stub2
            + r"""
_orig_noopt="$(declare -f _odm_invocar)"
eval "${_orig_noopt/_odm_invocar/_odm_base_noopt}"
_odm_invocar() {
  local p="processing/$1"
  if [[ "$5" == "" ]]; then
    [[ ! -e "$p/opensfm/image_list.txt" ]] || return 96
  fi
  _odm_base_noopt "$@"
}
run_odm dband dband_odm 4 2 --fast-orthophoto
""",
            env_extra={"RAPTOR_OPTIMIZE_DISK": "0"},
        )
        assert r_noopt.returncode == 0, r_noopt.stdout + r_noopt.stderr

    @pytest.mark.parametrize("opt_disk", ["1", "0"])
    def test_force_odm_purga_corrida_interrumpida_con_y_sin_optimize_disk(self, tmp_path, opt_disk):
        proj = _preparar_proyecto(tmp_path)
        # Corrida interrumpida previa: sin .raptor_odm_ok, sin .raptor_purgado y sin cambio de camseed
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text("STALE_RECON", encoding="utf-8")
        (proj / "opensfm" / "stale_marker.txt").write_text("stale", encoding="utf-8")
        (proj / "odm_texturing").mkdir(parents=True)
        (proj / "odm_texturing" / "stale_tex.obj").write_text("stale", encoding="utf-8")
        (proj / "images.json").write_text("STALE_IMAGES_JSON", encoding="utf-8")

        stub = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  local resume="$5"
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm" ]] || { echo "STALE_OPENSFM" >&2; return 81; }
    [[ ! -e "$p/odm_texturing" ]] || { echo "STALE_TEXTURING" >&2; return 82; }
    [[ ! -e "$p/images.json" ]] || { echo "STALE_IMAGES_JSON" >&2; return 83; }
    [[ ! -e "$p/.raptor_purgado" ]] || { echo "PURGADO_NOT_REMOVED" >&2; return 84; }
    [[ -f "$p/images/DJI_0001.JPG" ]] || { echo "IMAGES_LOST" >&2; return 85; }
    [[ -f "$p/geo.txt" ]] || { echo "GEO_LOST" >&2; return 86; }
  fi
  _odm_base "$@"
}
"""
        )
        r = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n",
            env_extra={"RAPTOR_FORCE_ODM": "1", "RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
        assert not (proj / ".raptor_purgado").exists()
        assert not (proj / "opensfm" / "stale_marker.txt").exists()
        assert not (proj / "odm_texturing" / "stale_tex.obj").exists()
        assert "STALE_IMAGES_JSON" not in (proj / "images.json").read_text(encoding="utf-8")
        assert (proj / ".raptor_odm_ok").is_file() is (opt_disk == "1")

        # Corrida limpia sin proj_dir previo + RAPTOR_FORCE_ODM=1 no debe fallar en touch antes de mkdir -p
        r_fresh = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nrun_odm fresh fresh_odm 4 2 --fast-orthophoto\n",
            env_extra={"RAPTOR_FORCE_ODM": "1", "RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r_fresh.returncode == 0, r_fresh.stdout + r_fresh.stderr
        assert not (tmp_path / "processing" / "fresh_odm" / ".raptor_purgado").exists()

    @pytest.mark.parametrize("trigger", ["ok_marker", "force_odm"])
    def test_purga_crash_safe_preserva_raptor_purgado_y_completa_en_siguiente_corrida(self, tmp_path, trigger):
        proj = _preparar_proyecto(tmp_path)
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "stale_marker.txt").write_text("stale", encoding="utf-8")
        (proj / "odm_texturing").mkdir(parents=True)
        (proj / "odm_texturing" / "stale_tex.obj").write_text("stale", encoding="utf-8")
        (proj / "images.json").write_text("STALE_IMAGES_JSON", encoding="utf-8")

        env_fail: dict[str, str] = {"RAPTOR_OPTIMIZE_DISK": "1"}
        if trigger == "ok_marker":
            # Firma desactualizada -> dispara purga por .raptor_odm_ok sin .raptor_purgado previo
            (proj / ".raptor_odm_ok").write_text("firma_vieja\n", encoding="utf-8")
            env_fail["RAPTOR_FORCE_ODM"] = "0"
        else:
            # Corrida interrumpida sin .raptor_odm_ok ni .raptor_purgado -> dispara purga por RAPTOR_FORCE_ODM=1
            env_fail["RAPTOR_FORCE_ODM"] = "1"

        real_rm = shutil.which("rm")
        assert real_rm is not None
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        fake_rm = fake_bin / "rm"
        fake_rm.write_text(
            f"""#!/usr/bin/env bash
for arg in "$@"; do
  if [[ "$arg" == *"/opensfm" ]]; then
    for prev in "$@"; do
      [[ "$prev" == *"/.raptor_odm_ok" ]] && "{real_rm}" -rf "$prev"
    done
    echo "simulated rm failure on $arg" >&2
    exit 1
  fi
done
exec "{real_rm}" "$@"
""",
            encoding="utf-8",
        )
        fake_rm.chmod(0o755)
        env_fail["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"

        # 1) Falla a mitad de rm -rf invocando run_odm exactamente como en producción
        #    (`if ( run_odm ... )`, donde Bash desactiva errexit):
        #    .raptor_odm_ok puede haberse borrado ya, pero .raptor_purgado sobrevive y ODM no corre.
        r_fail = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nif ( run_odm rgb rgb_odm 8 4 --dsm ); then exit 0; else exit 1; fi\n",
            env_extra=env_fail,
        )
        assert r_fail.returncode != 0
        assert "simulated rm failure" in r_fail.stderr
        assert "Purga incompleta" in r_fail.stdout
        assert not (proj / ".raptor_odm_ok").exists()
        assert (proj / ".raptor_purgado").is_file(), ".raptor_purgado debe sobrevivir si la purga falla a mitad"
        assert (proj / "opensfm" / "stale_marker.txt").is_file()
        assert (proj / "odm_texturing" / "stale_tex.obj").is_file()
        assert not (tmp_path / "calls.log").exists()

        # 2) Siguiente corrida SIN RAPTOR_FORCE_ODM=1: .raptor_purgado fuerza completar la purga y luego se elimina
        stub_verify = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  local resume="$5"
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm/stale_marker.txt" ]] || { echo "STALE_OPENSFM_LEFT" >&2; return 87; }
    [[ ! -e "$p/odm_texturing/stale_tex.obj" ]] || { echo "STALE_TEX_LEFT" >&2; return 88; }
    [[ ! -e "$p/images.json" ]] || { echo "STALE_IMAGES_LEFT" >&2; return 89; }
    [[ ! -e "$p/.raptor_purgado" ]] || { echo "PURGADO_STILL_EXISTS" >&2; return 90; }
  fi
  _odm_base "$@"
}
"""
        )
        r_recover = _correr_bash(
            tmp_path,
            stub_verify + "\nif ( run_odm rgb rgb_odm 8 4 --dsm ); then exit 0; else exit 1; fi\n",
            env_extra={"RAPTOR_FORCE_ODM": "0", "RAPTOR_OPTIMIZE_DISK": "1"},
        )
        assert r_recover.returncode == 0, r_recover.stdout + r_recover.stderr
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
        assert not (proj / ".raptor_purgado").exists()
        assert not (proj / "opensfm" / "stale_marker.txt").exists()
        assert not (proj / "odm_texturing" / "stale_tex.obj").exists()
        assert "STALE_IMAGES_JSON" not in (proj / "images.json").read_text(encoding="utf-8")
        assert (proj / ".raptor_odm_ok").is_file()

    def test_purga_maneja_symlink_roto_en_raptor_purgado(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "stale_marker.txt").write_text("stale", encoding="utf-8")
        (proj / ".raptor_purgado").symlink_to(tmp_path / "no_existe" / "target")

        r = _correr_bash(
            tmp_path,
            STUB_INVOCAR_COMPLETO + "\nif ( run_odm rgb rgb_odm 8 4 --dsm ); then exit 0; else exit 1; fi\n",
            env_extra={"RAPTOR_FORCE_ODM": "0", "RAPTOR_OPTIMIZE_DISK": "1"},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert not (proj / ".raptor_purgado").exists() and not (proj / ".raptor_purgado").is_symlink()
        assert not (proj / "opensfm" / "stale_marker.txt").exists()
        assert (proj / ".raptor_odm_ok").is_file()

    def test_reintento_real_con_force_odm_preserva_fase1_tras_fallo_transitorio_fase2(self, tmp_path):
        """Caso A: con RAPTOR_FORCE_ODM=1, si el intento 1 purga restos previos,
        completa Fase 1 (opensfm/reconstruction.json + centinela) y sufre un fallo
        transitorio en Fase 2, el intento 2 del bucle real NO debe re-purgar opensfm/."""
        proj = _preparar_proyecto(tmp_path)
        (proj / ".raptor_odm_ok").write_text("firma_vieja\n", encoding="utf-8")
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "stale_pre_run.txt").write_text("stale", encoding="utf-8")

        stub = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  local resume="$5"
  if [[ "$resume" == "" ]]; then
    if [[ ! -f "attempt1_fase1_done" ]]; then
      [[ ! -e "$p/opensfm/stale_pre_run.txt" ]] || { echo "STALE_NOT_PURGED_ON_ATTEMPT1" >&2; return 91; }
      _odm_base "$@"
      echo "fase1_ok" > "$p/opensfm/fase1_sentinel.txt"
      : > attempt1_fase1_done
      return 0
    fi
    # Intento 2: Fase 1 NO debe re-ejecutarse ni purgarse si ya está íntegra
    echo "PHASE1_RERAN_UNEXPECTEDLY" >&2
    return 92
  fi
  if [[ ! -f "fase2_failed_once" ]]; then
    : > fase2_failed_once
    echo "$1|$2|$4|$resume|FAIL_ONCE" >> calls.log
    # Simula fallo transitorio en Fase 2 tras --optimize-disk-space haber borrado tracks.csv
    rm -f "$p/opensfm/tracks.csv"
    return 1
  fi
  [[ -f "$p/opensfm/fase1_sentinel.txt" ]] || { echo "FASE1_LOST_BEFORE_FASE2_RETRY" >&2; return 94; }
  [[ -f "$p/opensfm/reconstruction.json" ]] || { echo "RECON_WAS_REPURGED_ON_RETRY" >&2; return 93; }
  echo "PRESERVED_IN_RETRY" > retry_check.txt
  _odm_base "$@"
}
"""
        )
        r = _correr_despacho_real(
            tmp_path,
            stub,
            env_extra={"RAPTOR_FORCE_ODM": "1", "RAPTOR_OPTIMIZE_DISK": "1"},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "SENSOR_RGB_STATUS=0" in r.stdout, r.stdout + r.stderr
        assert "reintentando" in r.stdout, r.stdout
        assert (tmp_path / "retry_check.txt").read_text(encoding="utf-8").strip() == "PRESERVED_IN_RETRY"
        assert (proj / "opensfm" / "fase1_sentinel.txt").is_file()
        assert not (proj / "opensfm" / "stale_pre_run.txt").exists()
        assert (proj / ".raptor_odm_ok").is_file()

    def test_reintento_real_con_force_odm_completa_purga_si_intento1_fallo_en_rm(self, tmp_path):
        """Caso B: con RAPTOR_FORCE_ODM=1, si rm falla durante la purga en el
        intento 1, .raptor_purgado sobrevive y el intento 2 (aun forzando
        RAPTOR_FORCE_ODM=0 en subshell) completa la purga del opensfm/ antiguo
        antes de correr Fase 1."""
        proj = _preparar_proyecto(tmp_path)
        (proj / ".raptor_odm_ok").write_text("firma_vieja\n", encoding="utf-8")
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "stale_old.txt").write_text("stale", encoding="utf-8")
        (proj / "odm_texturing").mkdir(parents=True)
        (proj / "odm_texturing" / "stale_old.obj").write_text("stale", encoding="utf-8")
        (proj / "images.json").write_text("STALE_IMAGES_JSON", encoding="utf-8")

        real_rm = shutil.which("rm")
        assert real_rm is not None
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        fail_flag = tmp_path / "rm_failed_once"
        fake_rm = fake_bin / "rm"
        fake_rm.write_text(
            f"""#!/usr/bin/env bash
if [[ ! -f "{fail_flag}" ]]; then
  for arg in "$@"; do
    if [[ "$arg" == *"/opensfm" ]]; then
      for prev in "$@"; do
        [[ "$prev" == *"/.raptor_odm_ok" ]] && "{real_rm}" -rf "$prev"
      done
      : > "{fail_flag}"
      echo "simulated transient rm failure on $arg" >&2
      exit 1
    fi
  done
fi
exec "{real_rm}" "$@"
""",
            encoding="utf-8",
        )
        fake_rm.chmod(0o755)

        stub = (
            STUB_INVOCAR_COMPLETO
            + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  local resume="$5"
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm/stale_old.txt" ]] || { echo "STALE_OPENSFM_NOT_PURGED_ON_RETRY" >&2; return 95; }
    [[ ! -e "$p/odm_texturing/stale_old.obj" ]] || { echo "STALE_TEX_NOT_PURGED_ON_RETRY" >&2; return 96; }
    [[ ! -e "$p/images.json" ]] || { echo "STALE_IMAGES_NOT_PURGED_ON_RETRY" >&2; return 97; }
    [[ ! -e "$p/.raptor_purgado" ]] || { echo "PURGADO_STILL_EXISTS_ON_RETRY" >&2; return 98; }
  fi
  _odm_base "$@"
}
"""
        )
        r = _correr_despacho_real(
            tmp_path,
            stub,
            env_extra={
                "RAPTOR_FORCE_ODM": "1",
                "RAPTOR_OPTIMIZE_DISK": "1",
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            },
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "SENSOR_RGB_STATUS=0" in r.stdout, r.stdout + r.stderr
        assert "simulated transient rm failure" in r.stderr
        assert "Purga incompleta" in r.stdout
        assert "reintentando" in r.stdout
        assert fail_flag.is_file()
        # 0 llamadas a ODM en intento 1 + 2 llamadas (Fase 1 y Fase 2) en intento 2
        assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
        assert not (proj / "opensfm" / "stale_old.txt").exists()
        assert not (proj / "odm_texturing" / "stale_old.obj").exists()
        assert "STALE_IMAGES_JSON" not in (proj / "images.json").read_text(encoding="utf-8")
        assert (proj / ".raptor_odm_ok").is_file()
