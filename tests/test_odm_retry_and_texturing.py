"""Tests de reanudación 100% nativa en ODM 3.6.2 (Opción 1), integridad de etapas
(_odm_stage_finished + _odm_tex_dir_ok), firmas estrictas (.raptor_sig + .raptor_phase1_ok),
división 2a -> 2b -> 2c en escenas grandes con purga temprana de depthmaps/, step-down
de tex_conc ante señal/OOM, propagación de 137/143 hasta el exit final y pruebas de
integración reales contra /code/stages de raptor:latest.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO / "docker" / "entrypoint.sh"
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hardware  # noqa: E402
from tests.test_run_odm_optimize_disk import (  # noqa: E402
    _correr_bash,
    _correr_despacho_real,
    _extraer_funcion,
    _preparar_proyecto,
)

HAS_REAL_ODM_STAGES = Path("/code/stages/odm_app.py").is_file()


def _crear_fotos(proj: Path, count: int) -> None:
    img_dir = proj / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, count + 1):
        (img_dir / f"DJI_{i:05d}.JPG").write_bytes(b"x")


def _firma(tmp_path: Path, rel_proj: str, flags: str = "") -> str:
    r = _correr_bash(tmp_path, f"_firma_proyecto_odm {rel_proj} {flags}\n")
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


class TestOptionsJsonStageIntegrityAndStrictSignatures:
    def test_options_json_con_priors_se_elimina_antes_de_invocar_odm(self, tmp_path):
        """options.json con claves *_prior presentes antes de un reintento (bajo firma
        .raptor_sig + .raptor_phase1_ok válida) se elimina antes de cada invocación
        para evitar cameras [changed] -> rmtree(opensfm)."""
        proj = _preparar_proyecto(tmp_path)
        firma = _firma(tmp_path, "processing/rgb_odm", "--dsm")
        (proj / ".raptor_sig").write_text(firma + "\n", encoding="utf-8")
        (proj / ".raptor_phase1_ok").write_text(firma + "\n", encoding="utf-8")
        (proj / "opensfm" / "undistorted" / "images").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text('[{"shots": {"a": {}}}]', encoding="utf-8")
        (proj / "opensfm" / "tracks.csv").write_text("tracks_content_long_enough\n", encoding="utf-8")
        (proj / "opensfm" / "undistorted" / "images" / "DJI_0001.JPG").write_bytes(b"u")
        (proj / "opensfm" / "sentinel_opensfm.txt").write_text("keep_me", encoding="utf-8")
        (proj / "options.json").write_text(
            json.dumps({"cameras": {"dji": {"focal_x": 0.72, "focal_x_prior": 0.72}}}),
            encoding="utf-8",
        )

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$name|$conc|$resume|$*" >> calls.log
  [[ ! -e "$p/options.json" ]] || { echo "OPTIONS_JSON_STILL_PRESENT" >&2; return 77; }
  [[ -f "$p/opensfm/sentinel_opensfm.txt" ]] || { echo "OPENSFM_WIPED" >&2; return 78; }
  mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  echo '{"cameras": {"focal_x_prior": 0.72}}' > "$p/options.json"
  return 0
}
"""
        r = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 1
        assert "--rerun-from openmvs" in calls[0]
        assert "--end-with opensfm" not in calls[0]
        assert "--optimize-disk-space" not in calls[0]
        assert (proj / "opensfm" / "sentinel_opensfm.txt").is_file()

    def test_sin_phase1_ok_ni_raptor_sig_purga_datos_heredados_incluso_con_tracks_bak(self, tmp_path):
        """Sin .raptor_sig coincidente (ni .raptor_phase1_ok), un directorio con opensfm/
        y .tracks.csv.bak heredados NO se reutiliza: se purga completo antes de Fase 1."""
        proj = _preparar_proyecto(tmp_path)
        (proj / "opensfm" / "undistorted" / "images").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text('[{"shots": {"legacy": {}}}]', encoding="utf-8")
        (proj / "opensfm" / "tracks.csv").write_text("legacy_tracks_long_enough\n", encoding="utf-8")
        (proj / "opensfm" / ".tracks.csv.bak").write_text("legacy_tracks_long_enough\n", encoding="utf-8")
        (proj / "opensfm" / "undistorted" / "images" / "DJI_0001.JPG").write_bytes(b"u")
        (proj / "opensfm" / "legacy_canary.txt").write_text("must_be_purged", encoding="utf-8")

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$resume|$*" >> calls.log
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm/legacy_canary.txt" ]] || { echo "LEGACY_NOT_PURGED" >&2; return 71; }
    mkdir -p "$p/opensfm/undistorted/images"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    return 0
  fi
  mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        assert "--end-with opensfm" in calls[0]
        assert not (proj / "opensfm" / "legacy_canary.txt").exists()
        assert (proj / ".raptor_sig").is_file()

        # Caso 2: .raptor_sig coincide, pero solo existe .tracks.csv.bak SIN .raptor_phase1_ok
        # ni Finished opensfm stage -> NO salta Fase 1
        (tmp_path / "calls.log").unlink()
        firma = _firma(tmp_path, "processing/rgb_odm", "--dsm")
        (proj / ".raptor_odm_ok").unlink(missing_ok=True)
        (proj / ".raptor_phase1_ok").unlink(missing_ok=True)
        (proj / ".raptor_stage_done_opensfm").unlink(missing_ok=True)
        (proj / ".raptor_sig").write_text(firma + "\n", encoding="utf-8")
        (proj / "opensfm" / "undistorted" / "images").mkdir(parents=True, exist_ok=True)
        (proj / "opensfm" / "tracks.csv").write_text("tracks_line_ok_12345\n", encoding="utf-8")
        (proj / "opensfm" / ".tracks.csv.bak").write_text("tracks_line_ok_12345\n", encoding="utf-8")
        (proj / "opensfm" / "undistorted" / "images" / "DJI_0001.JPG").write_bytes(b"u")
        r2 = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r2.returncode == 0, r2.stdout + r2.stderr
        calls2 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls2) == 2
        assert "--end-with opensfm" in calls2[0]

    @pytest.mark.parametrize("opt_disk", ["0", "1"])
    def test_raptor_sig_detecta_cambio_de_parametros_en_fast_ortho_y_opt_disk_0(self, tmp_path, opt_disk):
        """Incluso con RAPTOR_OPTIMIZE_DISK=0 o --fast-orthophoto (y borrando options.json),
        .raptor_sig detecta cualquier cambio de flags/fotos/geo y ejecuta purga completa."""
        proj = _preparar_proyecto(tmp_path, name="fast_odm")
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$*" >> calls.log
  if [[ -f expect_clean ]]; then
    [[ ! -e "$p/opensfm/old_flight_marker.txt" ]] || { echo "OLD_FLIGHT_MIXED" >&2; return 72; }
  fi
  mkdir -p "$p/opensfm" "$p/odm_orthophoto" "$p/odm_georeferencing"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  return 0
}
"""
        r1 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm dband fast_odm 4 2 --fast-orthophoto --orthophoto-resolution 10\n",
            env_extra={"RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        assert (proj / ".raptor_sig").is_file()
        sig1 = (proj / ".raptor_sig").read_text(encoding="utf-8").strip()

        (proj / "opensfm" / "old_flight_marker.txt").write_text("flight1", encoding="utf-8")
        (tmp_path / "expect_clean").write_text("1", encoding="utf-8")
        r2 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm dband fast_odm 4 2 --fast-orthophoto --orthophoto-resolution 4\n",
            env_extra={"RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        sig2 = (proj / ".raptor_sig").read_text(encoding="utf-8").strip()
        assert sig2 != sig1
        assert not (proj / "opensfm" / "old_flight_marker.txt").exists()

    def test_fallo_en_mvs_texturing_reanuda_directo_en_mvs_texturing(self, tmp_path):
        """Intento 1 completa Fase 1 + openmvs/filterpoints/meshing (con Finished <stage> stage)
        y falla en mvs_texturing -> intento 2 retoma directo con --rerun-from mvs_texturing."""
        proj = _preparar_proyecto(tmp_path)
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "${RAPTOR_ODM_ATTEMPT:-1}|$conc|$resume|$*" >> calls.log
  [[ ! -e "$p/options.json" ]] || { echo "OPTIONS_JSON_PRESENT" >&2; return 77; }
  if [[ "$resume" == "" ]]; then
    mkdir -p "$p/opensfm/undistorted/images" "$p/opensfm/features" "$p/opensfm/matches"
    echo '[{"shots": {}}]' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    echo "[INFO]    Finished opensfm stage" >> "$logfile"
    echo '{"cameras": {"focal_x_prior": 0.72}}' > "$p/options.json"
    return 0
  fi
  if [[ ! -f tex_failed_once ]]; then
    : > tex_failed_once
    mkdir -p "$p/opensfm/undistorted/openmvs" "$p/odm_filterpoints" "$p/odm_meshing" "$p/odm_texturing_25d"
    echo "ply_dense" > "$p/opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply"
    echo "ply_filtered" > "$p/odm_filterpoints/point_cloud.ply"
    echo "mesh_25d" > "$p/odm_meshing/odm_25dmesh.ply"
    echo "mesh_3d" > "$p/odm_meshing/odm_mesh.ply"
    # Deja un .obj truncado de 1 byte por OOM sin Finished mvs_texturing stage
    printf 'x' > "$p/odm_texturing_25d/odm_textured_model_geo.obj"
    {
      echo "[INFO]    Finished openmvs stage"
      echo "[INFO]    Finished odm_filterpoints stage"
      echo "[INFO]    Finished odm_meshing stage"
      echo "[INFO]    Running mvs_texturing stage"
    } >> "$logfile"
    return 143
  fi
  mkdir -p "$p/odm_texturing" "$p/odm_texturing_25d" "$p/odm_georeferencing" "$p/odm_dem" "$p/odm_orthophoto"
  echo "obj" > "$p/odm_texturing/odm_textured_model_geo.obj"
  echo "mtl" > "$p/odm_texturing/odm_textured_model.mtl"
  echo "obj25d" > "$p/odm_texturing_25d/odm_textured_model_geo.obj"
  echo "mtl25d" > "$p/odm_texturing_25d/odm_textured_model.mtl"
  echo "laz" > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo "dsm" > "$p/odm_dem/dsm.tif"
  echo "tif" > "$p/odm_orthophoto/odm_orthophoto.tif"
  return 0
}
"""
        r1 = _correr_bash(
            tmp_path,
            stub + "\nset +e\nRAPTOR_ODM_ATTEMPT=1 run_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r1.returncode == 143
        assert (proj / ".raptor_phase1_ok").is_file()
        assert (proj / ".raptor_sig").is_file()
        assert (tmp_path / "outputs" / "logs" / "odm_rgb_failure.json").is_file()

        r2 = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_ODM_ATTEMPT=2 run_odm rgb rgb_odm 4 2 --dsm\n",
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert "reanudando desde etapa 'mvs_texturing' sin re-ejecutar OpenSfM" in r2.stdout

        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 3, calls
        assert calls[0].startswith("1|8||") and "--end-with opensfm" in calls[0]
        assert calls[1].startswith("1|4|openmvs|") and "--rerun-from openmvs" in calls[1]
        assert calls[2].startswith("2|2|mvs_texturing|") and "--rerun-from mvs_texturing" in calls[2]
        assert "--end-with opensfm" not in calls[2]
        assert all("--optimize-disk-space" not in c for c in calls)
        assert (tmp_path / "outputs" / "logs" / "odm_rgb.attempt1.log").is_file()
        assert not (tmp_path / "outputs" / "logs" / "odm_rgb_failure.json").exists()

        # Una nueva corrida en intento 1 limpia odm_rgb.attempt*.log viejos para no contaminar _odm_stage_finished
        r3 = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_FORCE_ODM=1 RAPTOR_ODM_ATTEMPT=1 run_odm rgb rgb_odm 8 4 --dsm\n",
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr
        assert not (tmp_path / "outputs" / "logs" / "odm_rgb.attempt1.log").exists()

    @pytest.mark.parametrize(
        "scenario,expected_stage",
        [
            ("only_opensfm", "openmvs"),
            ("openmvs_done", "odm_filterpoints"),
            ("openmvs_truncated_no_log", "openmvs"),
            ("filterpoints_done", "odm_meshing"),
            ("filterpoints_truncated_no_log", "odm_filterpoints"),
            ("meshing_done", "mvs_texturing"),
            ("meshing_done_skip_3d", "mvs_texturing"),
            ("meshing_truncated_no_log", "odm_meshing"),
            ("texturing_done", "odm_georeferencing"),
            ("texturing_obj_1byte_no_log", "mvs_texturing"),
            ("texturing_obj_without_mtl", "mvs_texturing"),
            ("texturing_ms_incomplete", "mvs_texturing"),
            ("texturing_ms_missing_band_mtl", "mvs_texturing"),
            ("texturing_ms_complete", "odm_georeferencing"),
            ("georef_laz_1byte_no_log", "odm_georeferencing"),
            ("georef_done_without_tex_ok", "mvs_texturing"),
            ("georef_done_needs_dsm", "odm_dem"),
            ("georef_done_dsm_1byte_no_log", "odm_dem"),
            ("georef_done_needs_dtm", "odm_dem"),
            ("georef_and_dem_done", "odm_orthophoto"),
            ("orthophoto_1byte_no_log", "odm_orthophoto"),
            ("orthophoto_done", "odm_report"),
            ("fast_ortho_georef", "odm_georeferencing"),
            ("fast_ortho_dem", "odm_dem"),
            ("missing_undistorted_before_texturing", "needs_undistort"),
        ],
    )
    def test_detect_resume_stage_exige_artefacto_y_finished_stage(self, tmp_path, scenario, expected_stage):
        proj = _preparar_proyecto(tmp_path)
        logfile = tmp_path / "outputs" / "logs" / "odm_rgb.log"
        (proj / "opensfm").mkdir(parents=True, exist_ok=True)
        (proj / "opensfm" / "reconstruction.json").write_text('[{"shots": {}}]', encoding="utf-8")

        fast_ortho = 0
        needs_dsm = 1
        needs_dtm = 0
        skip_3d = 0
        use_3d = 0
        has_gcp = 0

        def _mark_done(stage: str) -> None:
            with logfile.open("a", encoding="utf-8") as fh:
                fh.write(f"[INFO]    Finished {stage} stage\n")

        def _add_undist() -> None:
            (proj / "opensfm" / "undistorted" / "images").mkdir(parents=True, exist_ok=True)
            (proj / "opensfm" / "undistorted" / "images" / "DJI_0001.JPG").write_bytes(b"u")

        def _add_openmvs(finished: bool = True) -> None:
            (proj / "opensfm" / "undistorted" / "openmvs").mkdir(parents=True, exist_ok=True)
            (proj / "opensfm" / "undistorted" / "openmvs" / "scene_dense_dense_filtered.ply").write_bytes(b"p")
            if finished:
                _mark_done("openmvs")

        def _add_filter(finished: bool = True) -> None:
            (proj / "odm_filterpoints").mkdir(parents=True, exist_ok=True)
            (proj / "odm_filterpoints" / "point_cloud.ply").write_bytes(b"p")
            if finished:
                _mark_done("odm_filterpoints")

        def _add_mesh(with_3d: bool = True, finished: bool = True) -> None:
            (proj / "odm_meshing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_meshing" / "odm_25dmesh.ply").write_bytes(b"m")
            if with_3d:
                (proj / "odm_meshing" / "odm_mesh.ply").write_bytes(b"m")
            if finished:
                _mark_done("odm_meshing")

        def _add_tex(with_3d: bool = True, with_mtl: bool = True, finished: bool = True) -> None:
            (proj / "odm_texturing_25d").mkdir(parents=True, exist_ok=True)
            (proj / "odm_texturing_25d" / "odm_textured_model_geo.obj").write_bytes(b"o")
            if with_mtl:
                (proj / "odm_texturing_25d" / "odm_textured_model.mtl").write_bytes(b"m")
            if with_3d:
                (proj / "odm_texturing").mkdir(parents=True, exist_ok=True)
                (proj / "odm_texturing" / "odm_textured_model_geo.obj").write_bytes(b"o")
                if with_mtl:
                    (proj / "odm_texturing" / "odm_textured_model.mtl").write_bytes(b"m")
            if finished:
                _mark_done("mvs_texturing")

        if scenario == "only_opensfm":
            _add_undist()
        elif scenario == "openmvs_done":
            _add_undist()
            _add_openmvs(finished=True)
        elif scenario == "openmvs_truncated_no_log":
            _add_undist()
            _add_openmvs(finished=False)
        elif scenario == "filterpoints_done":
            _add_undist()
            _add_openmvs()
            _add_filter(finished=True)
        elif scenario == "filterpoints_truncated_no_log":
            _add_undist()
            _add_openmvs()
            _add_filter(finished=False)
        elif scenario == "meshing_done":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh(with_3d=True, finished=True)
        elif scenario == "meshing_done_skip_3d":
            skip_3d = 1
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh(with_3d=False, finished=True)
        elif scenario == "meshing_truncated_no_log":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh(with_3d=True, finished=False)
        elif scenario == "texturing_done":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex(with_3d=True, with_mtl=True, finished=True)
        elif scenario == "texturing_obj_1byte_no_log":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex(with_3d=True, with_mtl=True, finished=False)
        elif scenario == "texturing_obj_without_mtl":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex(with_3d=True, with_mtl=False, finished=True)
        elif scenario in ("texturing_ms_incomplete", "texturing_ms_missing_band_mtl", "texturing_ms_complete"):
            _add_undist()
            for band in ("green", "red", "rededge", "nir"):
                (proj / "opensfm" / "undistorted" / f"reconstruction_{band}.nvm").write_text("nvm", encoding="utf-8")
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex(with_3d=True, with_mtl=True, finished=True)
            if scenario in ("texturing_ms_missing_band_mtl", "texturing_ms_complete"):
                for sub in ("red", "rededge", "nir"):
                    (proj / "odm_texturing_25d" / sub).mkdir(parents=True, exist_ok=True)
                    (proj / "odm_texturing_25d" / sub / "odm_textured_model_geo.obj").write_bytes(b"o")
                    if scenario == "texturing_ms_complete":
                        (proj / "odm_texturing_25d" / sub / "odm_textured_model.mtl").write_bytes(b"m")
        elif scenario == "georef_laz_1byte_no_log":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex()
            (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"x")
        elif scenario == "georef_done_without_tex_ok":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
            _mark_done("odm_georeferencing")
        elif scenario == "georef_done_needs_dsm":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex()
            (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
            _mark_done("odm_georeferencing")
        elif scenario == "georef_done_dsm_1byte_no_log":
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex()
            (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
            _mark_done("odm_georeferencing")
            (proj / "odm_dem").mkdir(parents=True, exist_ok=True)
            (proj / "odm_dem" / "dsm.tif").write_bytes(b"x")
        elif scenario == "georef_done_needs_dtm":
            needs_dsm = 0
            needs_dtm = 1
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex()
            (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
            _mark_done("odm_georeferencing")
        elif scenario in ("georef_and_dem_done", "orthophoto_1byte_no_log", "orthophoto_done"):
            _add_undist()
            _add_openmvs()
            _add_filter()
            _add_mesh()
            _add_tex()
            (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
            (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
            _mark_done("odm_georeferencing")
            (proj / "odm_dem").mkdir(parents=True, exist_ok=True)
            (proj / "odm_dem" / "dsm.tif").write_bytes(b"dsm")
            _mark_done("odm_dem")
            if scenario in ("orthophoto_1byte_no_log", "orthophoto_done"):
                (proj / "odm_orthophoto").mkdir(parents=True, exist_ok=True)
                (proj / "odm_orthophoto" / "odm_orthophoto.tif").write_bytes(b"x")
                if scenario == "orthophoto_done":
                    _mark_done("odm_orthophoto")
        elif scenario in ("fast_ortho_georef", "fast_ortho_dem"):
            # --fast-orthophoto pasa skip_3d=0 en CLI pero ODM 3.6.2 fuerza skip_3dmodel=True
            fast_ortho = 1
            skip_3d = 0
            _add_undist()
            _add_filter()
            _add_mesh(with_3d=False)
            _add_tex(with_3d=False)
            if scenario == "fast_ortho_dem":
                (proj / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
                (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
                _mark_done("odm_georeferencing")
        elif scenario == "missing_undistorted_before_texturing":
            _add_openmvs()
            _add_filter()

        r = _correr_bash(
            tmp_path,
            f"_odm_detect_resume_stage processing/rgb_odm {fast_ortho} {needs_dsm} {needs_dtm} {skip_3d} {use_3d} {has_gcp}\n",
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout.strip() == expected_stage

    def test_fast_orthophoto_reintento_1pass_retoma_en_odm_dem_sin_repetir_opensfm(self, tmp_path):
        """En --fast-orthophoto (1-pass sin GCP), si intento 1 completa hasta odm_georeferencing
        y falla en odm_dem, intento 2 detecta Finished opensfm..odm_georeferencing bajo .raptor_sig
        y reanuda directo con --rerun-from odm_dem."""
        _preparar_proyecto(tmp_path)
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "${RAPTOR_ODM_ATTEMPT:-1}|$resume|$*" >> calls.log
  if [[ ! -f fast_failed_once ]]; then
    : > fast_failed_once
    mkdir -p "$p/opensfm/undistorted/images" "$p/odm_filterpoints" "$p/odm_meshing" "$p/odm_texturing_25d" "$p/odm_georeferencing" "$p/odm_dem"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    echo "pc" > "$p/odm_filterpoints/point_cloud.ply"
    echo "m25" > "$p/odm_meshing/odm_25dmesh.ply"
    echo "obj" > "$p/odm_texturing_25d/odm_textured_model_geo.obj"
    echo "mtl" > "$p/odm_texturing_25d/odm_textured_model.mtl"
    echo "laz" > "$p/odm_georeferencing/odm_georeferenced_model.laz"
    printf 'x' > "$p/odm_dem/dsm.tif"
    {
      echo "[INFO]    Finished opensfm stage"
      echo "[INFO]    Finished odm_filterpoints stage"
      echo "[INFO]    Finished odm_meshing stage"
      echo "[INFO]    Finished mvs_texturing stage"
      echo "[INFO]    Finished odm_georeferencing stage"
      echo "[INFO]    Running odm_dem stage"
    } >> "$logfile"
    return 137
  fi
  mkdir -p "$p/odm_dem" "$p/odm_orthophoto"
  echo "dsm_ok" > "$p/odm_dem/dsm.tif"
  echo "tif_ok" > "$p/odm_orthophoto/odm_orthophoto.tif"
  return 0
}
"""
        r1 = _correr_bash(
            tmp_path, stub + "\nset +e\nRAPTOR_ODM_ATTEMPT=1 run_odm rgb rgb_odm 6 3 --fast-orthophoto --dsm\n"
        )
        assert r1.returncode == 137
        r2 = _correr_bash(tmp_path, stub + "\nRAPTOR_ODM_ATTEMPT=2 run_odm rgb rgb_odm 3 2 --fast-orthophoto --dsm\n")
        assert r2.returncode == 0, r2.stdout + r2.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        assert "--rerun-from" not in calls[0]
        assert "--rerun-from odm_dem" in calls[1]

    def test_cambio_de_firma_en_phase1_ok_dispara_purga_completa(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text("OLD_RECON", encoding="utf-8")
        (proj / "opensfm" / "stale_file.txt").write_text("stale", encoding="utf-8")
        (proj / "odm_meshing").mkdir(parents=True)
        (proj / "odm_meshing" / "odm_25dmesh.ply").write_text("stale_mesh", encoding="utf-8")
        (proj / "options.json").write_text('{"cameras": {}}', encoding="utf-8")
        (proj / ".raptor_phase1_ok").write_text("firma_distinta_vieja\n", encoding="utf-8")

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$resume|$*" >> calls.log
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm/stale_file.txt" ]] || { echo "STALE_OPENSFM" >&2; return 81; }
    [[ ! -e "$p/odm_meshing/odm_25dmesh.ply" ]] || { echo "STALE_MESH" >&2; return 82; }
    [[ ! -e "$p/options.json" ]] || { echo "STALE_OPTIONS" >&2; return 83; }
    mkdir -p "$p/opensfm/undistorted/images"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    return 0
  fi
  mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "firma cambió respecto a .raptor_phase1_ok" in r.stdout
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        assert "--end-with opensfm" in calls[0]
        assert "--rerun-from openmvs" in calls[1]
        assert not (proj / "opensfm" / "stale_file.txt").exists()

    def test_purga_artefactos_huerfanos_despues_de_invalidar_opensfm(self, tmp_path):
        """Si opensfm/ se invalida dentro de run_odm (p. ej. tracks.csv truncado <= 10 B
        bajo firma .raptor_sig coincidente), la purga de huérfanos ubicada DESPUÉS de ese
        bloque elimina odm_filterpoints, odm_meshing, cameras.json, .raptor_phase1_ok y .raptor_stage_done_*."""
        proj = _preparar_proyecto(tmp_path)
        firma = _firma(tmp_path, "processing/rgb_odm", "--dsm")
        (proj / ".raptor_sig").write_text(firma + "\n", encoding="utf-8")
        (proj / "opensfm").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (proj / "opensfm" / "tracks.csv").write_text("#\n", encoding="utf-8")
        (proj / "odm_filterpoints").mkdir(parents=True)
        (proj / "odm_filterpoints" / "point_cloud.ply").write_text("orphan_6gb", encoding="utf-8")
        (proj / "odm_meshing").mkdir(parents=True)
        (proj / "odm_meshing" / "odm_mesh.ply").write_text("orphan_mesh", encoding="utf-8")
        (proj / "cameras.json").write_text("{}", encoding="utf-8")
        (proj / ".raptor_stage_done_odm_meshing").write_text("", encoding="utf-8")

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/odm_filterpoints/point_cloud.ply" ]] || { echo "ORPHAN_PC" >&2; return 84; }
    [[ ! -e "$p/odm_meshing/odm_mesh.ply" ]] || { echo "ORPHAN_MESH" >&2; return 85; }
    [[ ! -e "$p/cameras.json" ]] || { echo "ORPHAN_CAMERAS" >&2; return 86; }
    [[ ! -e "$p/.raptor_stage_done_odm_meshing" ]] || { echo "ORPHAN_STAGE_DONE" >&2; return 87; }
    mkdir -p "$p/opensfm/undistorted/images"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    return 0
  fi
  mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r = _correr_bash(tmp_path, stub + "\nrun_odm rgb rgb_odm 8 4 --dsm\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "artefactos aguas abajo huérfanos" in r.stdout
        assert not (proj / "odm_filterpoints" / "point_cloud.ply").exists()
        assert not (proj / "odm_meshing" / "odm_mesh.ply").exists()
        assert not (proj / "cameras.json").exists()


class TestLargeSceneThreeSubphasesAndStepDown:
    def test_escena_grande_divide_fase2_en_2a_2b_2c_purga_depthmaps_y_no_estrangula_2c(self, tmp_path):
        """Escena grande (> 1000 fotos):
        - Fase 1: light_conc=8, --end-with opensfm
        - Fase 2a: heavy_conc=4, --rerun-from openmvs --end-with odm_meshing --skip-3dmodel
          (y purga depthmaps + scene_dense.mvs/ply conservando scene_dense_dense_filtered.ply)
        - Fase 2b: tex_conc=1, --rerun-from mvs_texturing --end-with mvs_texturing --skip-3dmodel
        - Fase 2c: heavy_conc=4, --rerun-from odm_georeferencing --skip-3dmodel (sin estrangular!)
        - Cierre status == 0: _odm_cleanup_intermediates limpia intermedios."""
        proj_big = _preparar_proyecto(tmp_path, name="big_odm", n_imgs=0)
        _crear_fotos(proj_big, 1005)
        (tmp_path / "scripts").symlink_to(SCRIPTS_DIR)

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$name|$conc|$resume|$*" >> calls.log
  if [[ "$*" == *"--end-with opensfm"* ]]; then
    mkdir -p "$p/opensfm/undistorted/images" "$p/opensfm/features" "$p/opensfm/matches"
    echo '{}' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_00001.JPG"
  elif [[ "$*" == *"--end-with odm_meshing"* ]]; then
    mkdir -p "$p/opensfm/undistorted/openmvs/depthmaps" "$p/odm_filterpoints" "$p/odm_meshing"
    echo "dmap" > "$p/opensfm/undistorted/openmvs/depthmaps/d0.dmap"
    echo "mvs" > "$p/opensfm/undistorted/openmvs/scene_dense.mvs"
    echo "ply_raw" > "$p/opensfm/undistorted/openmvs/scene_dense.ply"
    echo "ply_filt" > "$p/opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply"
    echo "pc" > "$p/odm_filterpoints/point_cloud.ply"
    echo "m25" > "$p/odm_meshing/odm_25dmesh.ply"
  elif [[ "$*" == *"--end-with mvs_texturing"* ]]; then
    # Al entrar a 2b, depthmaps/scene_dense.{mvs,ply} ya deben haberse purgado, pero scene_dense_dense_filtered.ply sigue vivo!
    [[ ! -e "$p/opensfm/undistorted/openmvs/depthmaps" ]] || { echo "DEPTHMAPS_NOT_PURGED_AFTER_2A" >&2; return 61; }
    [[ ! -e "$p/opensfm/undistorted/openmvs/scene_dense.mvs" ]] || { echo "SCENE_DENSE_MVS_LEFT" >&2; return 62; }
    [[ ! -e "$p/opensfm/undistorted/openmvs/scene_dense.ply" ]] || { echo "SCENE_DENSE_PLY_LEFT" >&2; return 63; }
    [[ -s "$p/opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply" ]] || { echo "FILTERED_PLY_LOST_IN_2A" >&2; return 64; }
    [[ -d "$p/opensfm/undistorted/images" ]] || { echo "UNDIST_LOST_BEFORE_2B" >&2; return 65; }
    mkdir -p "$p/odm_texturing_25d"
    echo "obj" > "$p/odm_texturing_25d/odm_textured_model_geo.obj"
    echo "mtl" > "$p/odm_texturing_25d/odm_textured_model.mtl"
  else
    mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
    echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
    echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
    echo 'dsm' > "$p/odm_dem/dsm.tif"
  fi
  return 0
}
"""
        r_big = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb big_odm 8 4 --dsm\n",
            env_extra={"RAPTOR_TEXTURING_CONCURRENCY": "1"},
        )
        assert r_big.returncode == 0, r_big.stdout + r_big.stderr
        calls_big = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_big) == 4, calls_big
        p1, p2a, p2b, p2c = calls_big
        assert p1.startswith("big_odm|8||") and "--end-with opensfm" in p1
        assert (
            p2a.startswith("big_odm|4|openmvs|")
            and "--rerun-from openmvs" in p2a
            and "--end-with odm_meshing" in p2a
            and "--skip-3dmodel" in p2a
        )
        assert (
            p2b.startswith("big_odm|1|mvs_texturing|")
            and "--rerun-from mvs_texturing" in p2b
            and "--end-with mvs_texturing" in p2b
            and "--skip-3dmodel" in p2b
        )
        assert (
            p2c.startswith("big_odm|4|odm_georeferencing|")
            and "--rerun-from odm_georeferencing" in p2c
            and "--end-with" not in p2c
            and "--skip-3dmodel" in p2c
        )
        assert all("--optimize-disk-space" not in c for c in calls_big)
        assert not (proj_big / "opensfm" / "undistorted" / "openmvs" / "scene_dense_dense_filtered.ply").exists()
        assert not (proj_big / "opensfm" / "undistorted" / "images").exists()
        assert (proj_big / "odm_orthophoto" / "odm_orthophoto.tif").is_file()
        assert (proj_big / ".raptor_odm_ok").is_file()

        # Escena normal (<= 1000 fotos): flujo 2-fases (sin 2a/2b/2c), pasa --skip-3dmodel por defecto (B1)
        (tmp_path / "calls.log").unlink()
        proj_small = _preparar_proyecto(tmp_path, name="small_odm", n_imgs=5)
        assert proj_small.is_dir()
        r_small = _correr_bash(tmp_path, stub + "\nrun_odm rgb small_odm 8 4 --dsm\n")
        assert r_small.returncode == 0, r_small.stdout + r_small.stderr
        calls_small = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_small) == 2, calls_small
        assert "--end-with opensfm" in calls_small[0]
        assert "--rerun-from openmvs" in calls_small[1]
        assert "--end-with odm_meshing" not in calls_small[1]
        assert "--skip-3dmodel" in calls_small[1]

    def test_retry_signal_143_reduce_tex_conc_de_2_a_1_y_acota_a_heavy_conc(self, tmp_path):
        """RAPTOR_ODM_RETRY_SIGNAL=143 reduce tex_conc de 2 a 1 (y acota tex_conc <= heavy_conc
        antes de loguear el valor efectivo)."""
        proj = _preparar_proyecto(tmp_path, name="big_sig_odm", n_imgs=0)
        _crear_fotos(proj, 15)

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$conc|$resume|$*" >> calls.log
  mkdir -p "$p/opensfm/undistorted/images" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
  echo "u" > "$p/opensfm/undistorted/images/DJI_00001.JPG"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb big_sig_odm 8 4 --dsm\n",
            env_extra={
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_TEXTURING_CONCURRENCY": "2",
                "RAPTOR_ODM_RETRY_SIGNAL": "143",
            },
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "mvs_texturing=1 hilo(s) CPU/RAM" in r.stdout
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 4, calls
        assert calls[1].startswith("4|openmvs|")
        assert calls[2].startswith("1|mvs_texturing|")
        assert calls[3].startswith("4|odm_georeferencing|")

        # Acota tex_conc <= heavy_conc incluso si RAPTOR_TEXTURING_CONCURRENCY > heavy_conc
        (tmp_path / "calls.log").unlink()
        r_cap = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_FORCE_ODM=1 run_odm rgb big_sig_odm 4 2 --dsm\n",
            env_extra={
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_TEXTURING_CONCURRENCY": "6",
            },
        )
        assert r_cap.returncode == 0, r_cap.stdout + r_cap.stderr
        assert "mvs_texturing=2 hilo(s) CPU/RAM" in r_cap.stdout
        calls_cap = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert calls_cap[2].startswith("2|mvs_texturing|")


class TestTexturingConcurrencyHardware:
    def test_escena_chica_mantiene_base_conc(self, monkeypatch):
        monkeypatch.delenv("RAPTOR_TEXTURING_CONCURRENCY", raising=False)
        monkeypatch.delenv("RAPTOR_LARGE_SCENE_PHOTOS", raising=False)
        monkeypatch.setattr(hardware, "cpu_count", lambda: 16)
        assert hardware.texturing_concurrency(12.3, 400, ram_gb=32, base_conc=4) == 4
        assert hardware.texturing_concurrency(12.3, 1000, ram_gb=32, base_conc=4) == 4
        # Si base_conc vino inflado por GPU_DENSE_RAM_FACTOR (8 vs 4 CPU-only en 32 GB), lo acota a 4
        assert hardware.texturing_concurrency(12.3, 400, ram_gb=32, base_conc=8) == 4

    def test_1200_fotos_segun_ram_y_resolucion(self, monkeypatch):
        monkeypatch.delenv("RAPTOR_TEXTURING_CONCURRENCY", raising=False)
        monkeypatch.delenv("RAPTOR_LARGE_SCENE_PHOTOS", raising=False)
        monkeypatch.setattr(hardware, "cpu_count", lambda: 16)
        assert hardware.texturing_concurrency(12.3, 1200, ram_gb=32, base_conc=4) == 1
        assert hardware.texturing_concurrency(12.3, 1200, ram_gb=64, base_conc=4) == 2
        assert hardware.texturing_concurrency(45.0, 1200, ram_gb=64, base_conc=4) == 1
        assert hardware.texturing_concurrency(12.3, 1200, ram_gb=128, base_conc=1) == 1

    def test_1767_fotos_horus_siempre_1_salvo_override(self, monkeypatch):
        monkeypatch.delenv("RAPTOR_TEXTURING_CONCURRENCY", raising=False)
        monkeypatch.delenv("RAPTOR_LARGE_SCENE_PHOTOS", raising=False)
        monkeypatch.setattr(hardware, "cpu_count", lambda: 16)
        assert hardware.texturing_concurrency(12.3, 1767, ram_gb=32, base_conc=4) == 1
        assert hardware.texturing_concurrency(12.3, 1767, ram_gb=128, base_conc=8) == 1
        monkeypatch.setenv("RAPTOR_TEXTURING_CONCURRENCY", "3")
        assert hardware.texturing_concurrency(12.3, 1767, ram_gb=32, base_conc=4) == 3

    def test_cli_texturing_conc(self):
        r = subprocess.run(
            ["python3", str(SCRIPTS_DIR / "hardware.py"), "texturing-conc", "12.3", "1767", "4", "--ram-gb", "32"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "1"


class TestSignalDiagnosticsExitPropagationAndRunSummary:
    @pytest.mark.parametrize("exit_code,expected_signal", [(143, "SIGTERM"), (137, "SIGKILL")])
    def test_fallo_143_y_137_preserva_log_baja_concurrencia_y_registra_failure_json(
        self, tmp_path, exit_code, expected_signal
    ):
        _preparar_proyecto(tmp_path)
        progress_file = tmp_path / "progress.ndjson"
        stub = f"""
_odm_invocar() {{
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  echo "attempt=${{RAPTOR_ODM_ATTEMPT:-1}}|sig=${{RAPTOR_ODM_RETRY_SIGNAL:-}}|conc=$conc|resume=$resume" >> calls.log
  echo "[INFO] Running mvs_texturing stage (attempt=${{RAPTOR_ODM_ATTEMPT:-1}})" >> "$logfile"
  return {exit_code}
}}
"""
        r = _correr_despacho_real(
            tmp_path,
            stub,
            env_extra={"PROGRESS_FILE": str(progress_file)},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"SENSOR_RGB_STATUS={exit_code}" in r.stdout, r.stdout + r.stderr
        assert "bajando concurrencia (8→4 SfM, 4→2 densa)" in r.stdout, r.stdout

        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2, calls
        assert calls[0].startswith("attempt=1|sig=|conc=8|")
        assert calls[1].startswith(f"attempt=2|sig={expected_signal}|conc=4|")

        att1 = tmp_path / "outputs" / "logs" / "odm_rgb.attempt1.log"
        assert att1.is_file()
        assert "attempt=1" in att1.read_text(encoding="utf-8")

        fail_path = tmp_path / "outputs" / "logs" / "odm_rgb_failure.json"
        assert fail_path.is_file()
        fail_data = json.loads(fail_path.read_text(encoding="utf-8"))
        assert fail_data["sensor"] == "rgb"
        assert fail_data["exit_code"] == exit_code
        assert fail_data["signal"] == expected_signal
        assert fail_data["likely_oom"] is True
        assert fail_data["stage"] == "mvs_texturing"
        assert fail_data["attempt"] == 2
        assert fail_data["mem_snapshot"] == "post_failure"
        assert isinstance(fail_data["mem_available_gb"], float)
        assert fail_data["loadavg"]

        prog_lines = progress_file.read_text(encoding="utf-8").splitlines()
        assert any(
            line.startswith("odm_failure\t")
            and f"exit_code={exit_code}" in line
            and f"signal={expected_signal}" in line
            and "likely_oom=true" in line
            and "stage=mvs_texturing" in line
            for line in prog_lines
        ), prog_lines

    def test_status_1_con_patrones_oom_de_odm_y_locale_coma_genera_json_valido(self, tmp_path):
        """Cuando /code/opendm/system.py atrapa SIGTERM y sale con exit 1 (o loguea
        Child returned 143 / 137 / Terminated / ran out of memory), run_odm detecta la
        señal/OOM, escribe JSON válido con LC_ALL=C y el despacho propaga 143/137."""
        _preparar_proyecto(tmp_path)
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  echo "attempt=${RAPTOR_ODM_ATTEMPT:-1}|sig=${RAPTOR_ODM_RETRY_SIGNAL:-}|conc=$conc" >> calls.log
  {
    echo "[INFO]    Running mvs_texturing stage"
    echo "[WARNING] Caught TERM/INT signal, attempting to exit gracefully..."
    echo "SubprocessException: Child returned 143"
  } >> "$logfile"
  return 1
}
"""
        r = _correr_despacho_real(
            tmp_path,
            stub,
            env_extra={"LC_ALL": "C"},
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "SENSOR_RGB_STATUS=143" in r.stdout, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        assert calls[1].startswith("attempt=2|sig=SIGTERM|conc=4")
        fail_data = json.loads((tmp_path / "outputs" / "logs" / "odm_rgb_failure.json").read_text(encoding="utf-8"))
        assert fail_data["exit_code"] == 1
        assert fail_data["signal"] == "SIGTERM"
        assert fail_data["likely_oom"] is True
        assert fail_data["mem_snapshot"] == "post_failure"

    def test_corrida_nueva_limpia_failure_json_viejos_y_run_summary_no_los_hereda(self, tmp_path, monkeypatch):
        """Una corrida nueva con SKIP_ODM=0 borra outputs/logs/odm_*_failure.json viejos
        (incluyendo de sensores que no corren en esta misión), evitando que run_summary.py
        herede fallos obsoletos."""
        pytest.importorskip("osgeo")
        import run_summary

        _preparar_proyecto(tmp_path)
        logs_dir = tmp_path / "outputs" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "odm_thermal_failure.json").write_text(
            json.dumps({"sensor": "thermal", "exit_code": 137, "signal": "SIGKILL", "likely_oom": True}),
            encoding="utf-8",
        )
        (logs_dir / "odm_rgb_failure.json").write_text(
            json.dumps({"sensor": "rgb", "exit_code": 143, "signal": "SIGTERM", "likely_oom": True}),
            encoding="utf-8",
        )
        stub_ok = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  mkdir -p "$p/opensfm/undistorted/images" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
  echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r = _correr_despacho_real(tmp_path, stub_ok)
        assert r.returncode == 0, r.stdout + r.stderr
        assert not (logs_dir / "odm_thermal_failure.json").exists()
        assert not (logs_dir / "odm_rgb_failure.json").exists()

        monkeypatch.chdir(tmp_path)
        for k in list(os.environ):
            if k.startswith("EXPORT_"):
                monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(sys, "argv", ["run_summary.py", "0"])
        assert run_summary.main() == 0
        summary = json.loads((tmp_path / "outputs" / "run_summary.json").read_text(encoding="utf-8"))
        assert summary["ok"] is True
        assert summary["exit_code"] == 0
        assert "odm_failures" not in summary

    @pytest.mark.parametrize("signal_code", [137, 143])
    def test_wait_sensor_y_barrera_fatal_propagan_137_y_143_a_exit_y_run_summary(self, tmp_path, signal_code):
        """Cuando _ANY_SENSOR_OK -eq 0 (p. ej. rgb muere por 137/143 y thermal aborta con 1
        por FALLOFLAG), la barrera fatal termina con 137/143 y trap resumen_al_salir escribe
        run_summary.json['exit_code'] == 137/143."""
        src = ENTRYPOINT.read_text(encoding="utf-8")
        fn_resumen = _extraer_funcion(src, "resumen_al_salir")
        ini = src.index("declare -A _SENSOR_OK=()")
        fin = src.index('elif [[ "$DO_TRIM" -eq 1 ]]; then', ini)
        wait_defs = src[ini : src.index('if [[ "$SKIP_ODM" -eq 0', ini)]
        barrier_ini = src.index('for _label in "${ODM_ORDEN[@]}"; do _wait_sensor "$_label"; done')
        barrier_fin = src.index("\nfi\n", src.index('if [[ "$_ANY_SENSOR_OK" -eq 0', barrier_ini)) + 4
        barrier_block = src[barrier_ini:barrier_fin]

        (tmp_path / "outputs" / "logs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
        (tmp_path / "scripts" / "run_summary.py").write_text(
            textwrap.dedent(
                """\
                import json, os, sys
                os.makedirs("outputs", exist_ok=True)
                code = int(sys.argv[1])
                with open("outputs/run_summary.json", "w", encoding="utf-8") as f:
                    json.dump({"ok": code == 0, "exit_code": code}, f)
                """
            ),
            encoding="utf-8",
        )
        assert fin > ini
        (tmp_path / "outputs" / "logs" / ".sensor_estado_rgb").write_text(f"{signal_code}\n", encoding="utf-8")
        (tmp_path / "outputs" / "logs" / ".sensor_estado_thermal").write_text("1\n", encoding="utf-8")

        script = tmp_path / "test_barrier.sh"
        script.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
cd "{tmp_path}"
RAPTOR_EN_RUN=1
{fn_resumen}
trap resumen_al_salir EXIT
ODM_ORDEN=(rgb thermal)
{wait_defs}
{barrier_block}
""",
            encoding="utf-8",
        )
        r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        assert r.returncode == signal_code, r.stdout + r.stderr
        summary = json.loads((tmp_path / "outputs" / "run_summary.json").read_text(encoding="utf-8"))
        assert summary["ok"] is False
        assert summary["exit_code"] == signal_code

    def test_run_summary_incluye_odm_failures_y_mem_snapshot(self, tmp_path, monkeypatch):
        pytest.importorskip("osgeo")
        import run_summary

        monkeypatch.chdir(tmp_path)
        logs_dir = tmp_path / "outputs" / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "odm_rgb_failure.json").write_text(
            json.dumps(
                {
                    "sensor": "rgb",
                    "exit_code": 143,
                    "signal": "SIGTERM",
                    "likely_oom": True,
                    "stage": "mvs_texturing",
                    "attempt": 2,
                    "mem_snapshot": "post_failure",
                    "mem_available_gb": 1.25,
                    "swap_free_gb": 0.4,
                    "loadavg": "4.10 3.80 3.20",
                    "timestamp": "2026-12-30T22:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        for k in list(os.environ):
            if k.startswith("EXPORT_"):
                monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(sys, "argv", ["run_summary.py", "143"])
        assert run_summary.main() == 0

        summary = json.loads((tmp_path / "outputs" / "run_summary.json").read_text(encoding="utf-8"))
        assert summary["ok"] is False
        assert summary["exit_code"] == 143
        rgb_fail = summary["odm_failures"]["rgb"]
        assert rgb_fail["exit_code"] == 143
        assert rgb_fail["signal"] == "SIGTERM"
        assert rgb_fail["likely_oom"] is True
        assert rgb_fail["stage"] == "mvs_texturing"
        assert rgb_fail["mem_snapshot"] == "post_failure"
        assert rgb_fail["mem_available_gb"] == 1.25
        assert rgb_fail["loadavg"] == "4.10 3.80 3.20"


@pytest.mark.skipif(not HAS_REAL_ODM_STAGES, reason="Requiere /code/stages real de raptor:latest")
class TestRealOdm362StagesIntegration:
    """Ejecuta run_odm() + odm_progress_filter.py contra las clases REALES de
    /code/stages/*.py, /code/opendm/osfm.py y find_rerun_stage/save_opts de ODM 3.6.2,
    interceptando únicamente los binarios C++ externos."""

    def _instalar_driver_odm_real(self, tmp_path: Path) -> tuple[Path, str]:
        driver = tmp_path / "real_odm_driver.py"
        driver.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                import re
                import shutil
                import sys
                from pathlib import Path

                sys.path.insert(0, "/code")
                import opendm.context as ctx

                for p in ctx.python_packages_paths:
                    if p not in sys.path:
                        sys.path.insert(0, p)

                from opendm import camera, config, gsd, log, mesh, orthophoto, osfm, point_cloud, system, types
                from opendm.arghelpers import find_rerun_stage, save_opts
                from opendm.dem import commands
                from stages.odm_app import ODMApp

                PLY_STUB = "ply\\nformat ascii 1.0\\nelement vertex 4\\nproperty float x\\nproperty float y\\nproperty float z\\nend_header\\n0 0 0\\n1 0 0\\n0 1 0\\n1 1 1\\n"

                def _record(ev_file: str, action: str, conc: int) -> None:
                    with open(ev_file, "a", encoding="utf-8") as fh:
                        fh.write(f"{action}|conc={conc}\\n")

                def main() -> int:
                    ev_file = os.environ["REAL_ODM_EVENTS"]
                    fail_once_stage = os.environ.get("REAL_ODM_FAIL_STAGE", "")
                    fail_marker = os.environ.get("REAL_ODM_FAIL_MARKER", "")

                    args = config.config(sys.argv[1:])
                    proj_root = os.path.join(args.project_path, args.name)
                    args.project_path = proj_root
                    opts_json = os.path.join(proj_root, "options.json")

                    auto_rerun_stage, _ = find_rerun_stage(opts_json, args, config.rerun_stages, config.processopts)
                    if auto_rerun_stage:
                        args.rerun_from = auto_rerun_stage

                    # Simula mutación real de ODM 3.6.2 camera.py añadiendo *_prior en args.cameras
                    if args.cameras:
                        args.cameras = {"dji_stub": {"focal_x": 0.72, "focal_x_prior": 0.72}}

                    _record(ev_file, f"INVOCATION:rerun_from={args.rerun_from}:end_with={args.end_with}:skip_3d={args.skip_3dmodel}", args.max_concurrency)

                    # Parches ligeros solo sobre binarios C++ externos / EXIF binario
                    class _FakePhoto:
                        def __init__(self, path):
                            self.filename = os.path.basename(path)
                            self.width = 4000
                            self.height = 3000
                            self.band_name = "RGB"
                            self.band_index = 0
                            self.latitude = 6.24
                            self.longitude = -75.56
                            self.altitude = 1800.0
                            self.mask = None
                            self.camera_make = "DJI"
                            self.camera_model = "M3T"

                        def set_mask(self, m):
                            self.mask = m

                        def update_with_geo_entry(self, entry):
                            self.longitude, self.latitude, self.altitude = entry.x, entry.y, entry.z

                        def compute_opk(self):
                            pass

                        def camera_id(self):
                            return "v2 dji m3t 4000 3000 brown 0.66"

                        def is_thermal(self):
                            return False

                    types.ODM_Photo = _FakePhoto
                    osfm.find_largest_photo_dims = lambda photos: (4000, 3000)
                    gsd.image_max_size = lambda *a, **kw: 2048
                    gsd.cap_resolution = lambda *a, **kw: 5.0
                    gsd.opensfm_reconstruction_average_gsd = lambda *a, **kw: 2.0
                    commands.get_dem_radius_steps = lambda *a, **kw: [0.5, 1.0]

                    def _fake_photos_to_metadata(self, photos, rs, rsr, rerun=False):
                        mdir = self.path("exif")
                        if os.path.isdir(mdir) and not rerun:
                            return
                        os.makedirs(mdir, exist_ok=True)
                        for p in photos:
                            Path(mdir, f"{p.filename}.exif").write_text("{}", encoding="utf-8")
                        Path(self.path("camera_models.json")).write_text(
                            json.dumps({"v2 dji m3t 4000 3000 brown 0.66": {"focal_x": 0.72}}),
                            encoding="utf-8",
                        )

                    osfm.OSFMContext.photos_to_metadata = _fake_photos_to_metadata
                    camera.get_cameras_from_opensfm = lambda *a, **kw: {"v2 dji m3t 4000 3000 brown 0.66": {"focal_x": 0.72}}

                    def _fake_undistort_run_dataset(ds, recon_name, *a, **kw):
                        _record(ev_file, "opensfm:undistort", args.max_concurrency)
                        udir = Path(proj_root, "opensfm", "undistorted", "images")
                        udir.mkdir(parents=True, exist_ok=True)
                        for img in sorted(Path(proj_root, "images").iterdir()):
                            (udir / f"{img.stem}.tif").write_bytes(b"undist_tif")
                        Path(proj_root, "opensfm", "undistorted", "tracks.csv").write_text("0\\t1\\t2\\n", encoding="utf-8")
                        Path(proj_root, "opensfm", "undistorted", "reconstruction.json").write_text('[{"shots":{}}]', encoding="utf-8")

                    osfm.undistort.run_dataset = _fake_undistort_run_dataset

                    def _should_fail(stage_tag: str, partial_path: Path) -> bool:
                        if fail_once_stage == stage_tag and fail_marker and not os.path.exists(fail_marker):
                            Path(fail_marker).write_text(stage_tag, encoding="utf-8")
                            partial_path.parent.mkdir(parents=True, exist_ok=True)
                            partial_path.write_bytes(b"x")  # archivo truncado de 1 byte por OOM
                            return True
                        return False

                    def _fake_point_cloud_filter(in_ply, out_ply, stats_json, **kw):
                        assert os.path.isfile(in_ply), f"Falta inputPointCloud: {in_ply}"
                        _record(ev_file, "odm_filterpoints:filter", kw.get("max_concurrency", args.max_concurrency))
                        Path(out_ply).parent.mkdir(parents=True, exist_ok=True)
                        Path(out_ply).write_text(PLY_STUB, encoding="utf-8")
                        Path(stats_json).write_text(json.dumps({"spacing": 0.05}), encoding="utf-8")

                    point_cloud.filter = _fake_point_cloud_filter

                    def _fake_poisson(in_ply, out_ply, **kw):
                        assert os.path.isfile(in_ply), f"Falta filtered_point_cloud: {in_ply}"
                        _record(ev_file, "odm_meshing:mesh_3d", args.max_concurrency)
                        Path(out_ply).parent.mkdir(parents=True, exist_ok=True)
                        Path(out_ply).write_text(PLY_STUB, encoding="utf-8")

                    def _fake_25dmesh(in_ply, out_ply, *a, **kw):
                        assert os.path.isfile(in_ply), f"Falta filtered_point_cloud: {in_ply}"
                        _record(ev_file, "odm_meshing:mesh_25d", kw.get("available_cores", args.max_concurrency))
                        Path(out_ply).parent.mkdir(parents=True, exist_ok=True)
                        Path(out_ply).write_text(PLY_STUB, encoding="utf-8")

                    mesh.screened_poisson_reconstruction = _fake_poisson
                    mesh.create_25dmesh = _fake_25dmesh

                    def _fake_create_dem(dem_input, product, **kw):
                        assert os.path.isfile(dem_input), f"Falta LAZ para DEM: {dem_input}"
                        _record(ev_file, f"odm_dem:{product}", kw.get("max_workers", args.max_concurrency))
                        out_tif = Path(kw["outdir"], f"{product}.tif")
                        if _should_fail("odm_dem", out_tif):
                            raise system.SubprocessException("Child returned 143", 143)
                        out_tif.write_bytes(b"VALID_DEM_TIF_DATA")

                    commands.create_dem = _fake_create_dem
                    import stages.odm_dem as st_dem
                    st_dem.add_raster_meta_tags = lambda *a, **kw: None
                    orthophoto.post_orthophoto_steps = lambda *a, **kw: None

                    def _fake_system_run(cmd, *a, **kw):
                        osfm_dir = Path(proj_root, "opensfm")
                        if 'opensfm" detect_features' in cmd:
                            _record(ev_file, "opensfm:detect_features", args.max_concurrency)
                            (osfm_dir / "features").mkdir(parents=True, exist_ok=True)
                            (osfm_dir / "features" / "f.npz").write_bytes(b"feat")
                        elif 'opensfm" match_features' in cmd:
                            _record(ev_file, "opensfm:match_features", args.max_concurrency)
                            (osfm_dir / "matches").mkdir(parents=True, exist_ok=True)
                            (osfm_dir / "matches" / "m.pkl").write_bytes(b"match")
                        elif 'opensfm" create_tracks' in cmd:
                            _record(ev_file, "opensfm:create_tracks", args.max_concurrency)
                            from opensfm import pymap

                            tm = pymap.TracksManager()
                            tm.add_observation("DJI_00001.JPG", "1", pymap.Observation(100.0, 200.0, 1.0, 128, 128, 128, 0))
                            tm.add_observation("DJI_00002.JPG", "1", pymap.Observation(110.0, 205.0, 1.0, 128, 128, 128, 1))
                            tm.write_to_file(str(osfm_dir / "tracks.csv"))
                        elif 'opensfm" reconstruct' in cmd:
                            _record(ev_file, "opensfm:reconstruct", args.max_concurrency)
                            cam_id = "v2 dji m3t 4000 3000 brown 0.66"
                            (osfm_dir / "reconstruction.json").write_text(
                                json.dumps(
                                    [
                                        {
                                            "cameras": {
                                                cam_id: {
                                                    "projection_type": "perspective",
                                                    "width": 4000,
                                                    "height": 3000,
                                                    "focal": 0.72,
                                                    "k1": 0.0,
                                                    "k2": 0.0,
                                                }
                                            },
                                            "shots": {
                                                "DJI_00001.JPG": {
                                                    "camera": cam_id,
                                                    "rotation": [0.0, 0.0, 0.0],
                                                    "translation": [0.0, 0.0, -50.0],
                                                }
                                            },
                                            "points": {
                                                "1": {
                                                    "coordinates": [0.0, 0.0, 0.0],
                                                    "color": [128, 128, 128],
                                                }
                                            },
                                        }
                                    ]
                                ),
                                encoding="utf-8",
                            )
                        elif 'opensfm" compute_statistics' in cmd:
                            (osfm_dir / "stats").mkdir(parents=True, exist_ok=True)
                            (osfm_dir / "stats" / "stats.json").write_text("{}", encoding="utf-8")
                        elif 'opensfm" export_geocoords' in cmd:
                            _record(ev_file, "opensfm:export_geocoords", args.max_concurrency)
                            shutil.copyfile(osfm_dir / "reconstruction.json", osfm_dir / "reconstruction.geocoords.json")
                        elif 'opensfm" export_visualsfm' in cmd:
                            _record(ev_file, "opensfm:export_visualsfm", args.max_concurrency)
                            (osfm_dir / "undistorted").mkdir(parents=True, exist_ok=True)
                            (osfm_dir / "undistorted" / "reconstruction.nvm").write_text("NVM_V3\\n", encoding="utf-8")
                        elif 'opensfm" export_ply' in cmd:
                            _record(ev_file, "opensfm:export_ply", args.max_concurrency)
                            (osfm_dir / "reconstruction.ply").write_text(PLY_STUB, encoding="utf-8")
                        elif 'opensfm" export_openmvs' in cmd:
                            _record(ev_file, "openmvs:export_openmvs", args.max_concurrency)
                            omvs = osfm_dir / "undistorted" / "openmvs"
                            omvs.mkdir(parents=True, exist_ok=True)
                            (omvs / "scene.mvs").write_bytes(b"mvs")
                        elif "DensifyPointCloud" in cmd:
                            omvs = osfm_dir / "undistorted" / "openmvs"
                            if "--filter-point-cloud" in cmd:
                                _record(ev_file, "openmvs:filter_dense", args.max_concurrency)
                                (omvs / "scene_dense_dense_filtered.ply").write_text(PLY_STUB, encoding="utf-8")
                            else:
                                _record(ev_file, "openmvs:densify", args.max_concurrency)
                                (omvs / "depthmaps").mkdir(parents=True, exist_ok=True)
                                (omvs / "depthmaps" / "d0.dmap").write_bytes(b"dmap_huge")
                                (omvs / "scene_dense.mvs").write_bytes(b"dense_mvs")
                                (omvs / "scene_dense.ply").write_text(PLY_STUB, encoding="utf-8")
                        elif "texrecon" in cmd:
                            udir = osfm_dir / "undistorted" / "images"
                            assert udir.is_dir() and any(udir.iterdir()), "mvs_texturing requiere undistorted/images intacto!"
                            is_nadir = "--nadir_mode" in cmd
                            tag = "mvs_texturing:tex_25d" if is_nadir else "mvs_texturing:tex_3d"
                            m_th = re.search(r"--num_threads=(\\d+)", cmd)
                            th = int(m_th.group(1)) if m_th else args.max_concurrency
                            _record(ev_file, tag, th)
                            out_dir = Path(proj_root, "odm_texturing_25d" if is_nadir else "odm_texturing")
                            out_obj = out_dir / "odm_textured_model_geo.obj"
                            if _should_fail("mvs_texturing", out_obj):
                                raise system.SubprocessException("Child returned 143", 143)
                            out_dir.mkdir(parents=True, exist_ok=True)
                            out_obj.write_text("v 0 0 0\\n", encoding="utf-8")
                            (out_dir / "odm_textured_model_geo.mtl").write_text("newmtl m\\n", encoding="utf-8")
                        elif cmd.startswith("pdal translate"):
                            m_in = re.search(r'-i "([^"]+)"', cmd)
                            m_out = re.search(r'-o "([^"]+)"', cmd)
                            assert m_in and os.path.isfile(m_in.group(1)), f"Falta input PDAL: {cmd}"
                            out_laz = Path(m_out.group(1))
                            _record(ev_file, "odm_georeferencing:pdal", args.max_concurrency)
                            if _should_fail("odm_georeferencing", out_laz):
                                raise system.SubprocessException("Child returned 143", 143)
                            out_laz.parent.mkdir(parents=True, exist_ok=True)
                            out_laz.write_bytes(b"VALID_LAZ_BINARY")
                        elif "odm_orthophoto" in cmd:
                            m_in = re.search(r"-inputFiles ([^ ]+)", cmd)
                            assert m_in, cmd
                            for mf in m_in.group(1).replace('"', "").split(","):
                                assert os.path.isfile(mf), f"Falta modelo texturizado para ortofoto: {mf}"
                            m_out = re.search(r'-outputFile "([^"]+)"', cmd)
                            out_ortho = Path(m_out.group(1))
                            _record(ev_file, "odm_orthophoto:render", args.max_concurrency)
                            if _should_fail("odm_orthophoto", out_ortho):
                                raise system.SubprocessException("Child returned 143", 143)
                            out_ortho.parent.mkdir(parents=True, exist_ok=True)
                            out_ortho.write_bytes(b"VALID_ORTHO_TIF")

                    system.run = _fake_system_run

                    app = ODMApp(args)
                    ret = app.execute()
                    if ret == 0:
                        save_opts(opts_json, args)
                    return ret

                if __name__ == "__main__":
                    sys.exit(main())
                """
            ),
            encoding="utf-8",
        )
        driver.chmod(0o755)
        filter_py = SCRIPTS_DIR / "odm_progress_filter.py"
        stub = f"""
_odm_invocar() {{
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local filtro=(python3 "{filter_py}" "ODM ${{label^^}}" "$logfile")
  [[ -n "$resume" ]] && filtro+=("$resume")
  python3 "{driver}" --project-path "{tmp_path}/processing" "$name" "$@" --max-concurrency "$conc" 2>&1 | "${{filtro[@]}}"
  return "${{PIPESTATUS[0]}}"
}}
"""
        return driver, stub

    def test_real_stages_escena_grande_2a_2b_2c_cero_recalculo_y_purga_final(self, tmp_path):
        proj = _preparar_proyecto(tmp_path, name="rgb_odm", n_imgs=0)
        _crear_fotos(proj, 12)
        (proj / "geo.txt").write_text(
            "EPSG:4326\n" + "\n".join(f"DJI_{i:05d}.JPG -75.560{i} 6.240{i} 1800" for i in range(1, 13)) + "\n",
            encoding="utf-8",
        )
        events_file = tmp_path / "events.log"
        _, stub = self._instalar_driver_odm_real(tmp_path)

        r = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb rgb_odm 8 4 --dsm --skip-report\n",
            env_extra={
                "REAL_ODM_EVENTS": str(events_file),
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_TEXTURING_CONCURRENCY": "1",
            },
        )
        assert r.returncode == 0, r.stdout + r.stderr
        events = events_file.read_text(encoding="utf-8").splitlines()

        # Particionar eventos por invocación de ODM (Fase 1, 2a, 2b, 2c)
        chunks: list[list[str]] = []
        for ev in events:
            if ev.startswith("INVOCATION:"):
                chunks.append([ev])
            else:
                chunks[-1].append(ev)
        assert len(chunks) == 4, events

        inv1, inv2a, inv2b, inv2c = chunks
        # Fase 1: OpenSfM a 8 hilos
        assert "end_with=opensfm" in inv1[0] and "|conc=8" in inv1[0]
        assert "opensfm:detect_features|conc=8" in inv1
        assert "opensfm:reconstruct|conc=8" in inv1
        assert "opensfm:undistort|conc=8" in inv1

        # Fase 2a: openmvs..odm_meshing a 4 hilos con --skip-3dmodel; CERO recálculo de OpenSfM ni mesh_3d
        assert "end_with=odm_meshing:skip_3d=True|conc=4" in inv2a[0]
        assert not any(e.startswith("opensfm:") for e in inv2a), inv2a
        assert "openmvs:densify|conc=4" in inv2a
        assert "odm_filterpoints:filter|conc=4" in inv2a
        assert "odm_meshing:mesh_25d|conc=4" in inv2a
        assert not any("mesh_3d" in e for e in inv2a), inv2a

        # Fase 2b: SOLO mvs_texturing 2.5D a 1 hilo; CERO recálculo de opensfm/openmvs/filterpoints/meshing
        assert "end_with=mvs_texturing:skip_3d=True|conc=1" in inv2b[0]
        assert inv2b[1:] == ["mvs_texturing:tex_25d|conc=1"], inv2b

        # Fase 2c: odm_georeferencing + odm_dem + odm_orthophoto a 4 hilos (heavy_conc!); CERO recálculo previo
        assert "end_with=odm_postprocess:skip_3d=True|conc=4" in inv2c[0]
        assert inv2c[1:] == [
            "odm_georeferencing:pdal|conc=4",
            "odm_dem:dsm|conc=4",
            "odm_orthophoto:render|conc=4",
        ], inv2c

        # Purga final _odm_cleanup_intermediates ejecutada al cerrar con status == 0
        assert not (proj / "opensfm" / "features").exists()
        assert not (proj / "opensfm" / "matches").exists()
        assert not (proj / "opensfm" / "tracks.csv").exists()
        assert not (proj / "opensfm" / "undistorted" / "images").exists()
        assert not (proj / "opensfm" / "undistorted" / "openmvs" / "depthmaps").exists()
        assert not (proj / "opensfm" / "undistorted" / "openmvs" / "scene_dense_dense_filtered.ply").exists()
        assert not (proj / "odm_filterpoints" / "point_cloud.ply").exists()
        assert not (proj / "odm_meshing" / "odm_25dmesh.ply").exists()
        assert (proj / "opensfm" / "reconstruction.json").is_file()
        assert (proj / "odm_orthophoto" / "odm_orthophoto.tif").is_file()
        assert (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").is_file()
        assert (proj / "odm_dem" / "dsm.tif").is_file()
        assert (proj / ".raptor_odm_ok").is_file()
        assert (proj / ".raptor_sig").is_file()

    @pytest.mark.parametrize(
        "fail_stage",
        ["mvs_texturing", "odm_georeferencing", "odm_dem", "odm_orthophoto"],
    )
    def test_real_stages_reintento_tras_fallo_con_archivo_truncado_no_repite_opensfm_ni_openmvs(
        self, tmp_path, fail_stage
    ):
        """Contra /code/stages real: un fallo con exit 143 que deja un archivo truncado de 1 byte
        en mvs_texturing, odm_georeferencing, odm_dem u odm_orthophoto NO se da por bueno en el
        intento 2, y el reintento completa sin repetir opensfm ni openmvs y sin perder undistorted/images."""
        proj = _preparar_proyecto(tmp_path, name="rgb_odm", n_imgs=0)
        _crear_fotos(proj, 12)
        (proj / "geo.txt").write_text(
            "EPSG:4326\n" + "\n".join(f"DJI_{i:05d}.JPG -75.560{i} 6.240{i} 1800" for i in range(1, 13)) + "\n",
            encoding="utf-8",
        )
        events_file = tmp_path / "events.log"
        fail_marker = tmp_path / "failed_once.flag"
        _, stub = self._instalar_driver_odm_real(tmp_path)
        common_env = {
            "REAL_ODM_EVENTS": str(events_file),
            "REAL_ODM_FAIL_STAGE": fail_stage,
            "REAL_ODM_FAIL_MARKER": str(fail_marker),
            "RAPTOR_LARGE_SCENE_PHOTOS": "10",
            "RAPTOR_TEXTURING_CONCURRENCY": "2",
        }

        r1 = _correr_bash(
            tmp_path,
            stub + "\nset +e\nRAPTOR_ODM_ATTEMPT=1 run_odm rgb rgb_odm 8 4 --dsm --skip-report\n",
            env_extra=common_env,
        )
        assert r1.returncode == 143
        assert fail_marker.is_file()
        events_att1 = events_file.read_text(encoding="utf-8").splitlines()
        events_file.write_text("", encoding="utf-8")

        r2 = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_ODM_ATTEMPT=2 RAPTOR_ODM_RETRY_SIGNAL=143 run_odm rgb rgb_odm 4 2 --dsm --skip-report\n",
            env_extra=common_env,
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert f"reanudando desde etapa '{fail_stage}' sin re-ejecutar OpenSfM" in r2.stdout

        events_att2 = events_file.read_text(encoding="utf-8").splitlines()
        assert any(e.startswith("opensfm:") for e in events_att1)
        assert any(e.startswith("openmvs:") for e in events_att1)
        # CERO repetición de opensfm, openmvs, filterpoints o meshing en el intento 2
        assert not any(
            e.startswith(("opensfm:", "openmvs:", "odm_filterpoints:", "odm_meshing:")) for e in events_att2
        ), events_att2
        # La etapa fallida (con archivo truncado de 1 byte) SÍ se re-ejecutó y reemplazó el truncado
        assert any(e.startswith(f"{fail_stage}:") for e in events_att2), events_att2
        if fail_stage == "mvs_texturing":
            # Verifica step-down de tex_conc 2 -> 1 en el reintento real
            assert "mvs_texturing:tex_25d|conc=1" in events_att2
        else:
            # Si falló después de mvs_texturing, tampoco re-ejecutó mvs_texturing
            assert not any(e.startswith("mvs_texturing:") for e in events_att2), events_att2

        assert (proj / "odm_orthophoto" / "odm_orthophoto.tif").read_bytes() == b"VALID_ORTHO_TIF"
        assert (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").read_bytes() == b"VALID_LAZ_BINARY"
        assert (proj / "odm_dem" / "dsm.tif").read_bytes() == b"VALID_DEM_TIF_DATA"
        assert (proj / ".raptor_odm_ok").is_file()

    @pytest.mark.parametrize(
        "fail_stage,rel_artifact,expected_bytes",
        [
            ("mvs_texturing", "odm_texturing_25d/odm_textured_model_geo.obj", b"v 0 0 0\n"),
            ("odm_georeferencing", "odm_georeferencing/odm_georeferenced_model.laz", b"VALID_LAZ_BINARY"),
            ("odm_dem", "odm_dem/dsm.tif", b"VALID_DEM_TIF_DATA"),
            ("odm_orthophoto", "odm_orthophoto/odm_orthophoto.tif", b"VALID_ORTHO_TIF"),
        ],
    )
    def test_real_stages_fast_orthophoto_attempt1_relanzado_purga_truncados_y_conserva_opensfm(
        self, tmp_path, fail_stage, rel_artifact, expected_bytes
    ):
        """Contra /code/stages real: en --fast-orthophoto (sin GCP), si la corrida 1
        (RAPTOR_ODM_ATTEMPT=1) falla con 143 dejando un archivo truncado de 1 byte en
        mvs_texturing, odm_georeferencing, odm_dem u odm_orthophoto, relanzar como
        corrida nueva (RAPTOR_ODM_ATTEMPT=1, misma firma) purga los artefactos aguas
        abajo huérfanos, los regenera con contenido válido (!= b'x'), conserva
        opensfm/reconstruction.json intacto y termina exit 0."""
        proj = _preparar_proyecto(tmp_path, name="rgb_odm", n_imgs=0)
        _crear_fotos(proj, 5)
        (proj / "geo.txt").write_text(
            "EPSG:4326\n" + "\n".join(f"DJI_{i:05d}.JPG -75.560{i} 6.240{i} 1800" for i in range(1, 6)) + "\n",
            encoding="utf-8",
        )
        events_file = tmp_path / "events.log"
        fail_marker = tmp_path / "failed_once.flag"
        _, stub = self._instalar_driver_odm_real(tmp_path)
        common_env = {
            "REAL_ODM_EVENTS": str(events_file),
            "REAL_ODM_FAIL_STAGE": fail_stage,
            "REAL_ODM_FAIL_MARKER": str(fail_marker),
        }

        r1 = _correr_bash(
            tmp_path,
            stub + "\nset +e\nRAPTOR_ODM_ATTEMPT=1 run_odm rgb rgb_odm 6 3 --fast-orthophoto --dsm --skip-report\n",
            env_extra=common_env,
        )
        assert r1.returncode == 143
        assert fail_marker.is_file()
        assert (proj / rel_artifact).read_bytes() == b"x"
        recon_path = proj / "opensfm" / "reconstruction.json"
        assert recon_path.is_file()
        recon_before = recon_path.read_bytes()
        recon_ino_before = recon_path.stat().st_ino
        events_file.write_text("", encoding="utf-8")

        r2 = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_ODM_ATTEMPT=1 run_odm rgb rgb_odm 6 3 --fast-orthophoto --dsm --skip-report\n",
            env_extra=common_env,
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert "purgando artefactos aguas abajo huérfanos" in r2.stdout
        assert recon_path.read_bytes() == recon_before
        assert recon_path.stat().st_ino == recon_ino_before

        events_att2 = events_file.read_text(encoding="utf-8").splitlines()
        assert not any(e.startswith("opensfm:reconstruct|") for e in events_att2), events_att2
        assert any(e.startswith(f"{fail_stage}:") for e in events_att2), events_att2

        artifact_bytes = (proj / rel_artifact).read_bytes()
        assert artifact_bytes != b"x"
        assert artifact_bytes == expected_bytes
        assert (proj / "odm_orthophoto" / "odm_orthophoto.tif").read_bytes() == b"VALID_ORTHO_TIF"
        assert (proj / "odm_georeferencing" / "odm_georeferenced_model.laz").read_bytes() == b"VALID_LAZ_BINARY"
        assert (proj / "odm_dem" / "dsm.tif").read_bytes() == b"VALID_DEM_TIF_DATA"
        assert (proj / ".raptor_odm_ok").is_file()


class TestB1Build3dTasksetAndSafeSplit:
    """Tests unitarios específicos de hardening B1:
    - Opt-in 3D + techo --mesh-size 200000 + armonización RAPTOR_SKIP_3DMODEL_LARGE_SCENE.
    - Contención real de texrecon.cpp:59 vía taskset + OMP/OPENBLAS/MKL en _odm_invocar.
    - --split / --split-overlap en pasada única sin GCP, desactivación fail-safe ante GCP
      y compatibilidad intacta con 57fd410 (2a/2b/2c y resume) cuando --split está inactivo.
    """

    def test_opt_in_3d_y_armonizacion_con_large_scene_y_use_3dmesh(self, tmp_path):
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$name|$conc|$resume|$*" >> calls.log
  mkdir -p "$p/opensfm/undistorted/images" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
  echo "u" > "$p/opensfm/undistorted/images/DJI_00001.JPG"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        # 1) Escena normal + RAPTOR_BUILD_3DMODEL=1 -> sin --skip-3dmodel y con techo --mesh-size 200000
        _preparar_proyecto(tmp_path, name="s3d_odm", n_imgs=4)
        r1 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb s3d_odm 8 4 --dsm\n",
            env_extra={"RAPTOR_BUILD_3DMODEL": "1"},
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        calls1 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls1) == 2
        assert "--skip-3dmodel" not in calls1[1]
        assert "--mesh-size 200000" in calls1[1]

        # 2) Escena grande + RAPTOR_BUILD_3DMODEL=1 + default RAPTOR_SKIP_3DMODEL_LARGE_SCENE=1 -> protegida
        (tmp_path / "calls.log").unlink()
        proj_big = _preparar_proyecto(tmp_path, name="big3d_odm", n_imgs=0)
        _crear_fotos(proj_big, 15)
        r2 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb big3d_odm 8 4 --dsm\n",
            env_extra={"RAPTOR_LARGE_SCENE_PHOTOS": "10", "RAPTOR_BUILD_3DMODEL": "1"},
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        calls2 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls2) == 4
        assert all("--skip-3dmodel" in c for c in calls2[1:])

        # 3) Escena grande + RAPTOR_BUILD_3DMODEL=1 + RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0 -> 3D con techo 200000
        (tmp_path / "calls.log").unlink()
        r3 = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_FORCE_ODM=1 run_odm rgb big3d_odm 8 4 --dsm\n",
            env_extra={
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_BUILD_3DMODEL": "1",
                "RAPTOR_SKIP_3DMODEL_LARGE_SCENE": "0",
            },
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr
        calls3 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls3) == 4
        assert all("--skip-3dmodel" not in c and "--mesh-size 200000" in c for c in calls3[1:])

        # 4) --use-3dmesh en args solicita 3D + techo --mesh-size 200000 sin duplicar si ya se pasó
        (tmp_path / "calls.log").unlink()
        r4 = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_FORCE_ODM=1 run_odm rgb s3d_odm 8 4 --dsm --use-3dmesh\n",
        )
        assert r4.returncode == 0, r4.stdout + r4.stderr
        calls4 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert "--skip-3dmodel" not in calls4[1]
        assert "--mesh-size 200000" in calls4[1]

    def test_odm_invocar_acota_omp_openblas_mkl_y_taskset_con_fallback(self, tmp_path):
        src = ENTRYPOINT.read_text(encoding="utf-8")
        fn_ts = _extraer_funcion(src, "_odm_taskset_cpus")
        fn_inv = _extraer_funcion(src, "_odm_invocar")
        probe_out = tmp_path / "probe.txt"
        script = tmp_path / "test_inv.sh"
        script.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
cd "{tmp_path}"
mkdir -p outputs/logs
{fn_ts}
{fn_inv}
cd() {{ [[ "$1" == "/code" ]] && return 0; builtin cd "$@"; }}
python3() {{
  if [[ "$1" == "run.py" ]]; then
    local aff
    aff="$(command python3 -c 'import os; print(len(os.sched_getaffinity(0)))')"
    echo "ENV:$OMP_NUM_THREADS|$OPENBLAS_NUM_THREADS|$MKL_NUM_THREADS|AFF=$aff" > "{probe_out}"
    return 0
  fi
  cat >/dev/null
}}
_odm_invocar rgb_odm 1 outputs/logs/odm_rgb.log rgb mvs_texturing --dsm
""",
            encoding="utf-8",
        )
        r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stdout + r.stderr
        out = probe_out.read_text(encoding="utf-8").strip()
        assert out.startswith("ENV:1|1|1|AFF="), out
        if os.path.exists("/usr/bin/taskset"):
            assert out == "ENV:1|1|1|AFF=1", out

        # Fallback silencioso si taskset falla (simula cgroup/seccomp restringido)
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        fake_ts = fake_bin / "taskset"
        fake_ts.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        fake_ts.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        r_fb = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=15)
        assert r_fb.returncode == 0, r_fb.stdout + r_fb.stderr

    def test_split_activo_en_escena_grande_sin_gcp_corre_pasada_unica(self, tmp_path):
        """(a) Con RAPTOR_ODM_SPLIT > 0 y photo_count > split sin GCP:
        pasada única a heavy_conc con --split, --split-overlap, --skip-3dmodel
        y --merge-skip-blending (si se pide), SIN --end-with opensfm ni --rerun-from."""
        proj = _preparar_proyecto(tmp_path, name="split_odm", n_imgs=0)
        _crear_fotos(proj, 25)
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$name|$conc|$resume|$*" >> calls.log
  mkdir -p "$p/opensfm" "$p/submodels/submodel_0000" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  : > "$p/opensfm/split_done.txt"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb split_odm 8 4 --dsm\n",
            env_extra={
                "RAPTOR_ODM_SPLIT": "20",
                "RAPTOR_ODM_SPLIT_OVERLAP": "180",
                "RAPTOR_MERGE_SKIP_BLENDING": "1",
            },
        )
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 1, calls
        call = calls[0]
        assert call.startswith("split_odm|4||"), call
        assert "--split 20 --split-overlap 180" in call
        assert "--merge-skip-blending" in call
        assert "--skip-3dmodel" in call
        assert "--end-with" not in call
        assert "--rerun-from" not in call
        assert not (proj / "submodels").exists(), "submodels/ debe limpiarse en _odm_cleanup_intermediates"
        assert (proj / ".raptor_odm_ok").is_file()
        assert "opensfm/reconstruction.json" in r.stdout
        assert "trim_low_overlap_edges" in r.stdout
        assert "compute_flight_quality" in r.stdout
        log_txt = (tmp_path / "outputs" / "logs" / "odm_rgb.log").read_text(encoding="utf-8")
        assert "opensfm/reconstruction.json" in log_txt

        # Reuso inmediato tras split exitoso (reconoce split_done.txt)
        (tmp_path / "calls.log").unlink()
        r_reuse = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb split_odm 8 4 --dsm\n",
            env_extra={
                "RAPTOR_ODM_SPLIT": "20",
                "RAPTOR_ODM_SPLIT_OVERLAP": "180",
                "RAPTOR_MERGE_SKIP_BLENDING": "1",
            },
        )
        assert r_reuse.returncode == 0, r_reuse.stdout + r_reuse.stderr
        assert not (tmp_path / "calls.log").exists()
        assert (tmp_path / "outputs" / "logs" / ".reusado_rgb").is_file()

    def test_split_se_desactiva_automaticamente_con_gcp_y_respeta_57fd410(self, tmp_path):
        """(b) Con has_gcp == 1 y RAPTOR_ODM_SPLIT > 0: guarda fail-safe desactiva
        --split automáticamente con advertencia de splitmerge.py y corre 2a/2b/2c + GCP.
        (c) Con RAPTOR_ODM_SPLIT_ALLOW_GCP=1 explícito, permite --split en pasada única."""
        proj = _preparar_proyecto(tmp_path, name="gcp_split_odm", n_imgs=0)
        _crear_fotos(proj, 25)
        (proj / "gcp_list.txt").write_text(
            "EPSG:32618\n466000 708900 1500 10 20 DJI_00001.JPG P1\n",
            encoding="utf-8",
        )
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$name|$conc|$resume|$*" >> calls.log
  mkdir -p "$p/opensfm/undistorted/images" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
  echo "u" > "$p/opensfm/undistorted/images/DJI_00001.JPG"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        r_safe = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb gcp_split_odm 8 4 --dsm --skip-report\n",
            env_extra={
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_TEXTURING_CONCURRENCY": "1",
                "RAPTOR_ODM_SPLIT": "20",
            },
        )
        assert r_safe.returncode == 0, r_safe.stdout + r_safe.stderr
        assert "splitmerge.py" in r_safe.stdout and "desactivado automáticamente" in r_safe.stdout
        calls_safe = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_safe) == 4, calls_safe
        assert all("--split" not in c for c in calls_safe)
        assert "--end-with opensfm" in calls_safe[0]
        assert "--rerun-from openmvs" in calls_safe[1] and "--end-with odm_meshing" in calls_safe[1]
        assert "--rerun-from mvs_texturing" in calls_safe[2] and "--end-with mvs_texturing" in calls_safe[2]
        assert "--rerun-from odm_georeferencing" in calls_safe[3]

        # Escape hatch explícito: RAPTOR_ODM_SPLIT_ALLOW_GCP=1
        (tmp_path / "calls.log").unlink()
        r_allow = _correr_bash(
            tmp_path,
            stub + "\nRAPTOR_FORCE_ODM=1 run_odm rgb gcp_split_odm 8 4 --dsm --skip-report\n",
            env_extra={
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_ODM_SPLIT": "20",
                "RAPTOR_ODM_SPLIT_ALLOW_GCP": "1",
            },
        )
        assert r_allow.returncode == 0, r_allow.stdout + r_allow.stderr
        calls_allow = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls_allow) == 1, calls_allow
        assert "--split 20 --split-overlap 150" in calls_allow[0]
        assert "--gcp" in calls_allow[0]
        assert "--end-with" not in calls_allow[0]
        assert "--rerun-from" not in calls_allow[0]

    def test_odm_taskset_cpus_respeta_cpuset_parcial_cores_fisicos_y_slots_disjuntos(self, tmp_path):
        """_odm_taskset_cpus() debe elegir solo CPUs dentro de la afinidad real
        (--cpuset-cpus=2-9), priorizar 1 hilo por core físico sobre hermanos HT y
        asignar rangos disjuntos por slot cuando slots > 1."""
        if not os.path.exists("/usr/bin/taskset") and not os.path.exists("/bin/taskset"):
            pytest.skip("taskset no disponible en este entorno")
        avail_cpus = sorted(os.sched_getaffinity(0))
        if not set(range(2, 10)).issubset(avail_cpus):
            pytest.skip(f"Se requieren CPUs 2-9 disponibles para cpuset parcial (disponibles: {avail_cpus})")

        src = ENTRYPOINT.read_text(encoding="utf-8")
        fn_ts = _extraer_funcion(src, "_odm_taskset_cpus")
        fn_inv = _extraer_funcion(src, "_odm_invocar")

        def _make_topo(root: Path, mapping: dict[int, tuple[int, int]]) -> Path:
            for cpu, (pkg, core) in mapping.items():
                tdir = root / f"cpu{cpu}" / "topology"
                tdir.mkdir(parents=True, exist_ok=True)
                (tdir / "physical_package_id").write_text(f"{pkg}\n", encoding="utf-8")
                (tdir / "core_id").write_text(f"{core}\n", encoding="utf-8")
            return root

        # Layout 1: pares HT contiguos (2,3)->core 1, (4,5)->core 2, (6,7)->core 3, (8,9)->core 4
        topo_paired = _make_topo(
            tmp_path / "topo_paired",
            {2: (0, 1), 3: (0, 1), 4: (0, 2), 5: (0, 2), 6: (0, 3), 7: (0, 3), 8: (0, 4), 9: (0, 4)},
        )
        # Layout 2: hermanos HT separados (2,6)->core 10, (3,7)->core 11, (4,8)->core 12, (5,9)->core 13
        topo_split = _make_topo(
            tmp_path / "topo_split",
            {2: (0, 10), 6: (0, 10), 3: (0, 11), 7: (0, 11), 4: (0, 12), 8: (0, 12), 5: (0, 13), 9: (0, 13)},
        )

        script = tmp_path / "test_ts.sh"
        script.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
{fn_ts}
printf 'paired_4=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}" _odm_taskset_cpus 4 0 1)"
printf 'paired_6=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}" _odm_taskset_cpus 6 0 1)"
printf 'split_4=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_split}" _odm_taskset_cpus 4 0 1)"
printf 'slot0_4=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}" _odm_taskset_cpus 4 0 2)"
printf 'slot1_4=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}" _odm_taskset_cpus 4 1 2)"
printf 'slot0_2=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}" _odm_taskset_cpus 2 0 2)"
printf 'slot1_2=%s\\n' "$(RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}" _odm_taskset_cpus 2 1 2)"
""",
            encoding="utf-8",
        )
        r = subprocess.run(["taskset", "-c", "2-9", "bash", str(script)], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stdout + r.stderr
        vals = dict(line.split("=", 1) for line in r.stdout.strip().splitlines())

        assert vals["paired_4"] == "2,4,6,8", vals
        assert vals["paired_6"] == "2,4,6,8,3,5", vals
        assert vals["split_4"] == "2,3,4,5", vals

        s0_4 = {int(x) for x in vals["slot0_4"].split(",")}
        s1_4 = {int(x) for x in vals["slot1_4"].split(",")}
        assert s0_4.issubset(set(range(2, 10))) and len(s0_4) == 4
        assert s1_4.issubset(set(range(2, 10))) and len(s1_4) == 4
        assert s0_4.isdisjoint(s1_4), f"slots=2 no pueden solaparse: {s0_4} vs {s1_4}"
        assert s0_4 | s1_4 == set(range(2, 10))

        s0_2 = {int(x) for x in vals["slot0_2"].split(",")}
        s1_2 = {int(x) for x in vals["slot1_2"].split(",")}
        assert s0_2 == {2, 6} and s1_2 == {4, 8}, vals

        # Verifica afinidad real recibida por _odm_invocar en 2 slots paralelos dentro de 2-9
        inv_script = tmp_path / "test_inv_slots.sh"
        inv_script.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
cd "{tmp_path}"
mkdir -p outputs/logs
{fn_ts}
{fn_inv}
cd() {{ [[ "$1" == "/code" ]] && return 0; builtin cd "$@"; }}
python3() {{
  if [[ "$1" == "run.py" ]]; then
    command python3 -c 'import os; print(",".join(str(c) for c in sorted(os.sched_getaffinity(0))))' >> "{tmp_path}/slot_affs.txt"
    return 0
  fi
  cat >/dev/null
}}
export RAPTOR_CPU_TOPOLOGY_DIR="{topo_paired}"
RAPTOR_ODM_SLOTS=2 RAPTOR_ODM_SLOT_IDX=0 _odm_invocar rgb_odm 2 outputs/logs/odm_rgb.log rgb "" --dsm
RAPTOR_ODM_SLOTS=2 RAPTOR_ODM_SLOT_IDX=1 _odm_invocar th_odm 2 outputs/logs/odm_th.log thermal "" --dsm
""",
            encoding="utf-8",
        )
        r_inv = subprocess.run(
            ["taskset", "-c", "2-9", "bash", str(inv_script)], capture_output=True, text=True, timeout=15
        )
        assert r_inv.returncode == 0, r_inv.stdout + r_inv.stderr
        aff_lines = (tmp_path / "slot_affs.txt").read_text(encoding="utf-8").strip().splitlines()
        assert len(aff_lines) == 2, aff_lines
        a0 = {int(x) for x in aff_lines[0].split(",")}
        a1 = {int(x) for x in aff_lines[1].split(",")}
        assert a0 == {2, 6} and a1 == {4, 8}, aff_lines

    def test_reintento_congela_odm_args_ante_caida_transitoria_nvidia_smi(self, tmp_path):
        """_odm_args se evalúa una sola vez antes del while de reintentos: si
        nvidia-smi falla transitoriamente durante el intento 2, los args/firma
        permanecen idénticos (--feature-type sift) y opensfm/ NO se purga."""
        proj = _preparar_proyecto(tmp_path)
        fake_bin = tmp_path / "fake_gpu_bin"
        fake_bin.mkdir()
        smi_count = tmp_path / "nvidia_smi_calls.txt"
        fake_smi = fake_bin / "nvidia-smi"
        fake_smi.write_text(
            f"""#!/usr/bin/env bash
echo 1 >> "{smi_count}"
n="$(wc -l < "{smi_count}" | tr -d '[:space:]')"
if [[ "$n" -eq 1 ]]; then
  echo "GPU 0: Fake NVIDIA"
  exit 0
fi
exit 1
""",
            encoding="utf-8",
        )
        fake_smi.chmod(0o755)

        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "${RAPTOR_ODM_ATTEMPT:-1}|$resume|$*" >> calls.log
  if [[ "$resume" == "" ]]; then
    mkdir -p "$p/opensfm/undistorted/images"
    echo '[{"shots": {}}]' > "$p/opensfm/reconstruction.json"
    echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
    echo "u" > "$p/opensfm/undistorted/images/DJI_0001.JPG"
    echo "intact_phase1" > "$p/opensfm/canary.txt"
    echo "[INFO]    Finished opensfm stage" >> "$logfile"
    return 0
  fi
  if [[ "${RAPTOR_ODM_ATTEMPT:-1}" == "1" ]]; then
    echo "[INFO]    Running openmvs stage" >> "$logfile"
    return 1
  fi
  [[ -f "$p/opensfm/canary.txt" ]] || { echo "OPENSFM_PURGED_ON_RETRY" >&2; return 88; }
  mkdir -p "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        env_extra = {
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "GPU_DISPONIBLE": "",
            "RAPTOR_GPU_AVAILABLE": "",
            "ODM_NO_GPU": "",
        }
        r = _correr_despacho_real(tmp_path, stub, env_extra=env_extra)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "SENSOR_RGB_STATUS=0" in r.stdout, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        # Intento 1: Fase 1 (opensfm) + Fase 2 (openmvs, falla). Intento 2: retoma directo en openmvs.
        assert len(calls) == 3, calls
        assert all("--feature-type sift" in c for c in calls), calls
        assert "--end-with opensfm" in calls[0]
        assert "--rerun-from openmvs" in calls[1]
        assert "--rerun-from openmvs" in calls[2]
        assert "--end-with opensfm" not in calls[2]
        assert (proj / "opensfm" / "canary.txt").is_file()
        assert len(smi_count.read_text(encoding="utf-8").splitlines()) == 1

    def test_build_3dmodel_y_use_3dmesh_preservan_artefactos_3d_en_cleanup_y_purga(self, tmp_path):
        """Cuando skip_3dmodel == 0 (RAPTOR_BUILD_3DMODEL=1 o --use-3dmesh), ni
        _odm_cleanup_intermediates ni _purgar_intermedios_odm deben borrar
        odm_meshing/odm_mesh.ply ni odm_texturing/."""
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  mkdir -p "$p/opensfm/features" "$p/opensfm/undistorted/images" \
           "$p/odm_filterpoints" "$p/odm_meshing" "$p/odm_texturing" "$p/odm_texturing_25d" \
           "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo 'f' > "$p/opensfm/features/f.npz"
  echo 'tracks_line_ok_12345' > "$p/opensfm/tracks.csv"
  echo 'u' > "$p/opensfm/undistorted/images/DJI_0001.JPG"
  echo 'pc' > "$p/odm_filterpoints/point_cloud.ply"
  echo 'mesh3d_data' > "$p/odm_meshing/odm_mesh.ply"
  echo 'mesh25d_data' > "$p/odm_meshing/odm_25dmesh.ply"
  echo 'tex3d_obj' > "$p/odm_texturing/odm_textured_model_geo.obj"
  echo 'tex3d_mtl' > "$p/odm_texturing/odm_textured_model.mtl"
  echo 'tex25d_obj' > "$p/odm_texturing_25d/odm_textured_model_geo.obj"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        # Caso 1: RAPTOR_BUILD_3DMODEL=1 con RAPTOR_OPTIMIZE_DISK=1
        proj1 = _preparar_proyecto(tmp_path, name="b3d_odm", n_imgs=3)
        r1 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb b3d_odm 8 4 --dsm\n_purgar_intermedios_odm processing/b3d_odm\n",
            env_extra={"RAPTOR_BUILD_3DMODEL": "1", "RAPTOR_OPTIMIZE_DISK": "1"},
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        assert (proj1 / "odm_meshing" / "odm_mesh.ply").read_text(encoding="utf-8").strip() == "mesh3d_data"
        assert (proj1 / "odm_texturing" / "odm_textured_model_geo.obj").is_file()
        assert (proj1 / "odm_texturing" / "odm_textured_model.mtl").is_file()
        assert not (proj1 / "odm_meshing" / "odm_25dmesh.ply").exists()
        assert not (proj1 / "odm_texturing_25d").exists()
        assert not (proj1 / "odm_filterpoints").exists()
        assert not (proj1 / "opensfm" / "features").exists()

        # Caso 2: --use-3dmesh (sin RAPTOR_BUILD_3DMODEL=1) con RAPTOR_OPTIMIZE_DISK=1
        proj2 = _preparar_proyecto(tmp_path, name="u3d_odm", n_imgs=3)
        r2 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb u3d_odm 8 4 --dsm --use-3dmesh\n_purgar_intermedios_odm processing/u3d_odm\n",
            env_extra={"RAPTOR_BUILD_3DMODEL": "0", "RAPTOR_OPTIMIZE_DISK": "1"},
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert (proj2 / "odm_meshing" / "odm_mesh.ply").is_file()
        assert (proj2 / "odm_texturing" / "odm_textured_model_geo.obj").is_file()
        assert not (proj2 / "odm_meshing" / "odm_25dmesh.ply").exists()
        assert not (proj2 / "odm_texturing_25d").exists()

        # Caso 3: default (RAPTOR_BUILD_3DMODEL=0 sin --use-3dmesh) sigue purgando 3D
        proj3 = _preparar_proyecto(tmp_path, name="no3d_odm", n_imgs=3)
        r3 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb no3d_odm 8 4 --dsm\n_purgar_intermedios_odm processing/no3d_odm\n",
            env_extra={"RAPTOR_BUILD_3DMODEL": "0", "RAPTOR_OPTIMIZE_DISK": "1"},
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr
        assert not (proj3 / "odm_meshing").exists()
        assert not (proj3 / "odm_texturing").exists()

    def test_firma_incluye_skip_3dmodel_efectivo_e_invalida_reuso_sin_force(self, tmp_path):
        """Cambiar RAPTOR_BUILD_3DMODEL=0->1 o RAPTOR_SKIP_3DMODEL_LARGE_SCENE=1->0
        debe cambiar _firma_proyecto_odm() e invalidar .raptor_sig/.raptor_odm_ok
        SIN RAPTOR_FORCE_ODM=1, reconstruyendo en lugar de reusar."""
        stub = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local p="processing/$name"
  echo "$name|$resume|$*" >> calls.log
  mkdir -p "$p/opensfm/undistorted/images" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo 'tracks_line_ok_12345' > "$p/opensfm/tracks.csv"
  echo 'u' > "$p/opensfm/undistorted/images/DJI_00001.JPG"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""
        # 1) Escena normal: default (skip3d=1) -> RAPTOR_BUILD_3DMODEL=1 (skip3d=0) sin RAPTOR_FORCE_ODM
        proj_norm = _preparar_proyecto(tmp_path, name="sig3d_norm", n_imgs=4)
        r1 = _correr_bash(tmp_path, stub + "\nrun_odm rgb sig3d_norm 8 4 --dsm\n")
        assert r1.returncode == 0, r1.stdout + r1.stderr
        sig1 = (proj_norm / ".raptor_sig").read_text(encoding="utf-8").strip()

        (tmp_path / "calls.log").unlink()
        r2 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb sig3d_norm 8 4 --dsm\n",
            env_extra={"RAPTOR_BUILD_3DMODEL": "1"},
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert not (tmp_path / "outputs" / "logs" / ".reusado_rgb").exists()
        assert "reusando" not in r2.stdout
        sig2 = (proj_norm / ".raptor_sig").read_text(encoding="utf-8").strip()
        assert sig2 != sig1
        calls2 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls2) == 2
        assert "--skip-3dmodel" not in calls2[1]
        assert "--mesh-size 200000" in calls2[1]

        # 2) Escena grande: RAPTOR_BUILD_3DMODEL=1 + default LARGE_SCENE=1 (skip3d=1) ->
        #    RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0 (skip3d=0) SIN RAPTOR_FORCE_ODM
        (tmp_path / "calls.log").unlink()
        proj_big = _preparar_proyecto(tmp_path, name="sig3d_big", n_imgs=0)
        _crear_fotos(proj_big, 15)
        r3 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb sig3d_big 8 4 --dsm\n",
            env_extra={"RAPTOR_LARGE_SCENE_PHOTOS": "10", "RAPTOR_BUILD_3DMODEL": "1"},
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr
        sig3 = (proj_big / ".raptor_sig").read_text(encoding="utf-8").strip()

        (tmp_path / "calls.log").unlink()
        r4 = _correr_bash(
            tmp_path,
            stub + "\nrun_odm rgb sig3d_big 8 4 --dsm\n",
            env_extra={
                "RAPTOR_LARGE_SCENE_PHOTOS": "10",
                "RAPTOR_BUILD_3DMODEL": "1",
                "RAPTOR_SKIP_3DMODEL_LARGE_SCENE": "0",
            },
        )
        assert r4.returncode == 0, r4.stdout + r4.stderr
        assert not (tmp_path / "outputs" / "logs" / ".reusado_rgb").exists()
        assert "reusando" not in r4.stdout
        sig4 = (proj_big / ".raptor_sig").read_text(encoding="utf-8").strip()
        assert sig4 != sig3
        calls4 = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls4) == 4
        assert all("--skip-3dmodel" not in c and "--mesh-size 200000" in c for c in calls4[1:])
