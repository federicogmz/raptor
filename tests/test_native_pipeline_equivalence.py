"""Pruebas de equivalencia del pipeline nativo (`core/pipeline.py` vs contrato
`docker/entrypoint.sh` `57fd410` + `86b3551`), shim en memoria R1
(`core/odm_launch_shim.py`), entorno ODM nativo (`core/odm_native.py`) y CLI
(`core/cli.py`).

Corren en Linux/Docker y en `windows-latest` sin exigir GDAL ni ejecutar ODM real.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import queue
import sys
import threading
import types

import pytest

from core import cli as core_cli
from core import config as cfg_mod
from core import odm_launch_shim as shim
from core import odm_native as odmn
from core import pipeline as pl
from core import runner as core_runner
from core import staging as core_staging
from core import zenith_runner
from scripts import hardware as hw


def _populate_images(proj_dir: Path, count: int) -> None:
    img_dir = proj_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (img_dir / f"DJI_{i:04d}_V.JPG").write_bytes(b"x")


def _create_final_odm_artifacts(proj_dir: Path, *, with_dsm: bool = True) -> None:
    (proj_dir / "opensfm").mkdir(parents=True, exist_ok=True)
    (proj_dir / "opensfm" / "reconstruction.json").write_text("[{}]", encoding="utf-8")
    (proj_dir / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
    (proj_dir / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"LAZ")
    (proj_dir / "odm_orthophoto").mkdir(parents=True, exist_ok=True)
    (proj_dir / "odm_orthophoto" / "odm_orthophoto.tif").write_bytes(b"TIF")
    if with_dsm:
        (proj_dir / "odm_dem").mkdir(parents=True, exist_ok=True)
        (proj_dir / "odm_dem" / "dsm.tif").write_bytes(b"DSM")


# ───────────────────────────────────────────────────────────────────────────
# 1. Equivalencia core/pipeline.py vs docker/entrypoint.sh
# ───────────────────────────────────────────────────────────────────────────


class TestPipelineTwoPhaseAndMarkers:
    def test_two_phases_options_deleted_markers_and_gcp_strips_skip_report(self, tmp_path):
        mdir = tmp_path / "mission_gcp"
        pl.ensure_mission_dirs(mdir)
        pdir = mdir / "processing" / "rgb_odm"
        _populate_images(pdir, 5)
        (pdir / "gcp_list.txt").write_text("EPSG:4326\n-75.5 6.2 1500 10 10 DJI_0000_V.JPG\n", encoding="utf-8")
        # options.json preexistente antes de Fase 1
        (pdir / "options.json").write_text('{"stale":true}', encoding="utf-8")

        calls = []

        def _stub_runner(*, cmd, env, cwd, logfile, label, resume_from, conc, args):
            # options.json SIEMPRE debe haberse borrado antes de invocar run.py
            assert not (pdir / "options.json").exists(), "options.json no fue borrado antes de run.py"
            # Simula que ODM escribe su propio options.json en cada fase
            (pdir / "options.json").write_text('{"written_by_odm":true}', encoding="utf-8")
            calls.append({"args": list(args), "conc": conc, "resume_from": resume_from})
            if "--end-with" in args and args[args.index("--end-with") + 1] == "opensfm":
                (pdir / "opensfm").mkdir(parents=True, exist_ok=True)
                (pdir / "opensfm" / "reconstruction.json").write_text("[{}]", encoding="utf-8")
                (pdir / "opensfm" / "tracks.csv").write_text("0\t1\t2\t3\t4\t5\t6\n" * 5, encoding="utf-8")
                (pdir / "opensfm" / "undistorted" / "images").mkdir(parents=True, exist_ok=True)
                (pdir / "opensfm" / "undistorted" / "images" / "a.jpg").write_bytes(b"u")
                (pdir / "opensfm" / "undistorted" / "tracks.csv").write_text("tracks\n", encoding="utf-8")
            else:
                _create_final_odm_artifacts(pdir, with_dsm=True)
            return 0

        odm_args = ["--dsm", "--skip-report", "--skip-3dmodel"]
        rc, reused = pl.run_odm_native(
            "rgb",
            "rgb_odm",
            light_conc=8,
            heavy_conc=4,
            odm_args=odm_args,
            mission_dir=mdir,
            cache_dir=tmp_path / "cache",
            odm_runner=_stub_runner,
        )

        assert rc == 0 and reused is False
        assert len(calls) == 2

        # Fase 1: --end-with opensfm, sin --skip-report porque hay GCP, y con --gcp + --force-gps
        c1 = calls[0]["args"]
        assert c1[c1.index("--end-with") + 1] == "opensfm"
        assert "--skip-report" not in c1
        assert "--gcp" in c1 and "--force-gps" in c1
        assert calls[0]["conc"] == 8

        # Fase 2: --rerun-from openmvs
        c2 = calls[1]["args"]
        assert c2[c2.index("--rerun-from") + 1] == "openmvs"
        assert calls[1]["conc"] == 4

        # Marcadores
        sig = (pdir / ".raptor_sig").read_text(encoding="utf-8").strip()
        assert sig
        assert (pdir / ".raptor_phase1_ok").read_text(encoding="utf-8").strip() == sig
        assert (pdir / ".raptor_odm_ok").read_text(encoding="utf-8").strip() == sig

        # Reuso en segunda ejecución sin invocar odm_runner
        rc2, reused2 = pl.run_odm_native(
            "rgb",
            "rgb_odm",
            light_conc=8,
            heavy_conc=4,
            odm_args=odm_args,
            mission_dir=mdir,
            cache_dir=tmp_path / "cache",
            odm_runner=_stub_runner,
        )
        assert rc2 == 0 and reused2 is True
        assert len(calls) == 2

        # Purga post-exportación genera .raptor_purgado
        (pdir / "odm_filterpoints").mkdir(exist_ok=True)
        (pdir / "odm_filterpoints" / "dummy.ply").write_bytes(b"p")
        pl.purge_odm_intermediates_post_export(pdir, optimize_disk=True)
        assert (pdir / ".raptor_purgado").is_file()
        assert not (pdir / "odm_filterpoints").exists()


class TestPipelineLargeSceneAndRetries:
    def test_large_scene_2a_early_purge_2b_texturing_and_2c_georef(self, tmp_path, monkeypatch):
        mdir = tmp_path / "mission_large"
        pl.ensure_mission_dirs(mdir)
        pdir = mdir / "processing" / "rgb_odm"
        _populate_images(pdir, 1005)

        # Fijar RAM=64 GB y 16 núcleos para verificar texturing_concurrency determinista
        monkeypatch.setattr(hw, "mem_available_mb", lambda: 64 * 1024)
        monkeypatch.setattr(hw, "cpu_count", lambda: 16)
        expected_tex_c = hw.texturing_concurrency(12.3, 1005, base_conc=4)
        assert expected_tex_c <= 2

        calls = []
        early_purge_verified = []

        def _stub_runner(*, cmd, env, cwd, logfile, label, resume_from, conc, args):
            calls.append({"args": list(args), "conc": conc, "resume_from": resume_from})
            omvs_dir = pdir / "opensfm" / "undistorted" / "openmvs"
            if "--end-with" in args and args[args.index("--end-with") + 1] == "opensfm":
                (pdir / "opensfm" / "undistorted" / "images").mkdir(parents=True, exist_ok=True)
                (pdir / "opensfm" / "reconstruction.json").write_text("[{}]", encoding="utf-8")
            elif "--end-with" in args and args[args.index("--end-with") + 1] == "odm_meshing":
                # Fase 2a crea depthmaps y scene_dense.* que deben purgarse antes de 2b
                (omvs_dir / "depthmaps").mkdir(parents=True, exist_ok=True)
                (omvs_dir / "depthmaps" / "0001.dmap").write_bytes(b"depth")
                (omvs_dir / "scene_dense.mvs").write_bytes(b"mvs")
                (omvs_dir / "scene_dense.ply").write_bytes(b"ply")
            elif "--end-with" in args and args[args.index("--end-with") + 1] == "mvs_texturing":
                # Fase 2b: verificar que 2a purgó depthmaps y scene_dense.*
                early_purge_verified.append(
                    not (omvs_dir / "depthmaps").exists()
                    and not (omvs_dir / "scene_dense.mvs").exists()
                    and not (omvs_dir / "scene_dense.ply").exists()
                )
            else:
                _create_final_odm_artifacts(pdir, with_dsm=True)
            return 0

        rc, reused = pl.run_odm_native(
            "rgb",
            "rgb_odm",
            light_conc=8,
            heavy_conc=4,
            odm_args=["--dsm", "--skip-report", "--skip-3dmodel"],
            mission_dir=mdir,
            cache_dir=tmp_path / "cache",
            odm_runner=_stub_runner,
            sensor_mp=12.3,
        )

        assert rc == 0 and reused is False
        assert len(calls) == 4
        # 1: opensfm
        assert calls[0]["args"][calls[0]["args"].index("--end-with") + 1] == "opensfm"
        # 2a: openmvs..odm_meshing
        assert calls[1]["args"][calls[1]["args"].index("--rerun-from") + 1] == "openmvs"
        assert calls[1]["args"][calls[1]["args"].index("--end-with") + 1] == "odm_meshing"
        # 2b: mvs_texturing con texturing_concurrency y purga temprana verificada
        assert calls[2]["args"][calls[2]["args"].index("--rerun-from") + 1] == "mvs_texturing"
        assert calls[2]["args"][calls[2]["args"].index("--end-with") + 1] == "mvs_texturing"
        assert calls[2]["conc"] == expected_tex_c
        assert early_purge_verified == [True]
        # 2c: odm_georeferencing+
        assert calls[3]["args"][calls[3]["args"].index("--rerun-from") + 1] == "odm_georeferencing"
        assert "--end-with" not in calls[3]["args"]

    @pytest.mark.parametrize(
        "fail_code,log_msg",
        [
            (137, "Running mvs_texturing stage\nKilled\n"),
            (143, "Running mvs_texturing stage\nTerminated\n"),
            (0xC0000017, "Running mvs_texturing stage\n"),
            (0xE06D7363, "Running mvs_texturing stage\n"),
            (3221226505, "Running mvs_texturing stage\n"),
            (3221225477, "Running mvs_texturing stage\n"),
            (1, "Running mvs_texturing stage\nterminate called after throwing an instance of 'std::bad_alloc'\n"),
        ],
    )
    def test_step_down_retry_on_posix_and_windows_oom_codes(self, tmp_path, monkeypatch, fail_code, log_msg):
        # Verificación directa del detector
        assert odmn.is_windows_oom_or_fatal(fail_code, log_msg) is True
        assert odmn.is_windows_oom_or_fatal(0, "std::bad_alloc") is False
        assert odmn.is_windows_oom_or_fatal(1, "normal syntax error") is False

        mdir = tmp_path / f"mission_retry_{fail_code}"
        pl.ensure_mission_dirs(mdir)
        pdir = mdir / "processing" / "rgb_odm"
        _populate_images(pdir, 1005)

        monkeypatch.setattr(hw, "mem_available_mb", lambda: 96 * 1024)
        monkeypatch.setattr(hw, "cpu_count", lambda: 16)
        monkeypatch.setattr(pl, "_prep_sensor", lambda *_a, **_kw: 0)
        monkeypatch.setattr(pl, "_publish_partial", lambda *_a, **_kw: None)
        monkeypatch.setattr(pl, "_postprocess_sensor", lambda *_a, **_kw: 0)
        monkeypatch.setattr(pl, "_export_sensor", lambda *_a, **_kw: 0)

        attempt_tex_concs = []
        attempt_heavy_concs = []
        failed_once = {"done": False}

        def _stub_runner(*, cmd, env, cwd, logfile, label, resume_from, conc, args):
            if "--end-with" in args and args[args.index("--end-with") + 1] == "opensfm":
                (pdir / "opensfm" / "undistorted" / "images").mkdir(parents=True, exist_ok=True)
                (pdir / "opensfm" / "undistorted" / "images" / "a.jpg").write_bytes(b"u")
                (pdir / "opensfm" / "tracks.csv").write_text("0\t1\t2\t3\t4\t5\t6\n" * 5, encoding="utf-8")
                (pdir / "opensfm" / "undistorted" / "tracks.csv").write_text("tracks\n", encoding="utf-8")
                (pdir / "opensfm" / "reconstruction.json").write_text("[{}]", encoding="utf-8")
                return 0
            if "--end-with" in args and args[args.index("--end-with") + 1] == "odm_meshing":
                attempt_heavy_concs.append(conc)
                (pdir / "opensfm" / "undistorted" / "openmvs").mkdir(parents=True, exist_ok=True)
                (pdir / "opensfm" / "undistorted" / "openmvs" / "scene_dense_dense_filtered.ply").write_bytes(b"p")
                (pdir / "odm_filterpoints").mkdir(exist_ok=True)
                (pdir / "odm_filterpoints" / "point_cloud.ply").write_bytes(b"p")
                (pdir / "odm_meshing").mkdir(exist_ok=True)
                (pdir / "odm_meshing" / "odm_25dmesh.ply").write_bytes(b"m")
                return 0
            if "--end-with" in args and args[args.index("--end-with") + 1] == "mvs_texturing":
                attempt_tex_concs.append(conc)
                if not failed_once["done"]:
                    failed_once["done"] = True
                    logfile.write_text(log_msg, encoding="utf-8")
                    return fail_code
                (pdir / "odm_texturing_25d").mkdir(exist_ok=True)
                (pdir / "odm_texturing_25d" / "odm_textured_model_geo.obj").write_text("o\n", encoding="utf-8")
                (pdir / "odm_texturing_25d" / "odm_textured_model.mtl").write_text("m\n", encoding="utf-8")
                return 0
            attempt_heavy_concs.append(conc)
            _create_final_odm_artifacts(pdir, with_dsm=True)
            return 0

        e = pl.mission_subprocess_env(mdir, cache_dir=tmp_path / "cache")
        ctx = pl._Ctx(mdir, pl.APP_DIR, tmp_path / "cache", e)
        spool: queue.Queue = queue.Queue()
        spool.put(0)
        dummy_fp = types.SimpleNamespace(poll=lambda: None, returncode=0)
        st = {
            "pcfg": hw.preset("cartografico", terreno="plano"),
            "f_rgb": False,
            "f_th": False,
            "r_rgb": True,
            "prep_sp": 2,
            "sub": 0,
            "gcp_f": "",
            "gcp_in": "ask",
            "gcp_vd": "unspecified",
            "sinfo": {"slots": 1, "hilos": [4], "hilos_light": [8]},
            "mps": [12.3],
            "slots_n": 1,
            "sem": threading.Semaphore(1),
            "spool": spool,
            "fail_ev": threading.Event(),
            "fp_p": dummy_fp,
            "timings": {},
            "odm_dir": None,
            "odm_runner": _stub_runner,
        }

        lbl, rc = pl._run_sensor_chain(ctx, 0, "rgb", st)
        assert lbl == "rgb" and rc == 0
        # 2 intentos en mvs_texturing: 1.º con 2 hilos (96 GB, 1005 fotos), 2.º step-down /2 -> 1 hilo
        assert attempt_tex_concs == [2, 1]
        # Fase 2c tras el reintento también corrió con heavy_conc reducido a la mitad (4 -> 2)
        assert attempt_heavy_concs == [4, 2]


class TestDefaultsB1SplitGuardAndForensics:
    def test_b1_defaults_3dmodel_optin_popsift_and_ram_slots(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_b1"
        pl.ensure_mission_dirs(mdir)
        pcfg = hw.preset("cartografico", terreno="plano")

        # Default B1: --skip-3dmodel activo y PopSift --feature-type sift con GPU
        args_default = pl.build_odm_args(
            "rgb",
            preset_cfg=pcfg,
            mission_dir=mdir,
            fast_ortho_rgb=False,
            fast_ortho_thermal=False,
            env={},
            gpu_available=True,
        )
        assert "--skip-3dmodel" in args_default
        assert "--feature-type" in args_default
        assert args_default[args_default.index("--feature-type") + 1] == "sift"

        # Opt-in RAPTOR_BUILD_3DMODEL=1: omite --skip-3dmodel e incluye --mesh-size 200000
        args_3d = pl.build_odm_args(
            "rgb",
            preset_cfg=pcfg,
            mission_dir=mdir,
            fast_ortho_rgb=False,
            fast_ortho_thermal=False,
            env={"RAPTOR_BUILD_3DMODEL": "1"},
            gpu_available=True,
        )
        assert "--skip-3dmodel" not in args_3d
        assert args_3d[args_3d.index("--mesh-size") + 1] == "200000"

        # slots=1 cuando RAM <= 72 GB (64 GB) vs >= 2 con 128 GB
        monkeypatch.setattr(hw, "cpu_count", lambda: 16)
        monkeypatch.setattr(hw, "mem_available_mb", lambda: 64 * 1024)
        assert hw.odm_slots([12.3, 0.33])["slots"] == 1

        monkeypatch.setattr(hw, "mem_available_mb", lambda: 128 * 1024)
        assert hw.odm_slots([12.3, 0.33])["slots"] >= 2

        # En escena grande (>1000 fotos), max_paralelo=1 fuerza slots=1 incluso con 128 GB
        assert hw.odm_slots([12.3, 0.33], max_paralelo=1)["slots"] == 1

    def test_split_guard_windows_and_gcp_auto_disable(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_split"
        pl.ensure_mission_dirs(mdir)
        pdir = mdir / "processing" / "rgb_odm"
        _populate_images(pdir, 12)

        # R2: rechazado explícitamente en Windows nativo (force_windows_guard=True)
        with pytest.raises(ValueError, match="Windows"):
            pl.run_odm_native(
                "rgb",
                "rgb_odm",
                4,
                2,
                ["--skip-report"],
                mission_dir=mdir,
                cache_dir=tmp_path / "cache",
                env={"RAPTOR_ODM_SPLIT": "5"},
                odm_runner=lambda **_kw: 0,
                force_windows_guard=True,
            )

        monkeypatch.setattr(pl.pu, "is_windows", lambda: False)
        # Con GCP y sin RAPTOR_ODM_SPLIT_ALLOW_GCP=1 -> auto-desactivado
        (pdir / "gcp_list.txt").write_text("EPSG:4326\n-75.5 6.2 1500 10 10 DJI_0000_V.JPG\n", encoding="utf-8")
        seen_no_allow = []

        def _cap_runner(*, args, **_kw):
            seen_no_allow.append(list(args))
            _create_final_odm_artifacts(pdir, with_dsm=False)
            return 0

        rc, _ = pl.run_odm_native(
            "rgb",
            "rgb_odm",
            4,
            2,
            ["--skip-report"],
            mission_dir=mdir,
            cache_dir=tmp_path / "cache",
            env={"RAPTOR_ODM_SPLIT": "5", "RAPTOR_FORCE_ODM": "1"},
            odm_runner=_cap_runner,
            force_windows_guard=False,
        )
        # Si corre en Windows real, la guarda bloquea antes; esta sub-verificación corre en no-Windows
        if not pl.pu.is_windows():
            assert rc == 0
            assert all("--split" not in a for a in seen_no_allow)
            log_txt = (mdir / "outputs" / "logs" / "odm_rgb.log").read_text(encoding="utf-8")
            assert "--split 5 desactivado por GCPs activos" in log_txt

            # Con RAPTOR_ODM_SPLIT_ALLOW_GCP=1 sí se activa --split
            seen_allow = []

            def _cap_allow(*, args, **_kw):
                seen_allow.append(list(args))
                _create_final_odm_artifacts(pdir, with_dsm=False)
                return 0

            rc2, _ = pl.run_odm_native(
                "rgb",
                "rgb_odm",
                4,
                2,
                ["--skip-report"],
                mission_dir=mdir,
                cache_dir=tmp_path / "cache",
                env={"RAPTOR_ODM_SPLIT": "5", "RAPTOR_ODM_SPLIT_ALLOW_GCP": "1", "RAPTOR_FORCE_ODM": "1"},
                odm_runner=_cap_allow,
                force_windows_guard=False,
            )
            assert rc2 == 0
            assert any("--split" in a for a in seen_allow)

    def test_forensic_failure_json_and_tsv_event(self, tmp_path):
        mdir = tmp_path / "m_fail"
        pl.ensure_mission_dirs(mdir)
        pdir = mdir / "processing" / "rgb_odm"
        _populate_images(pdir, 3)
        prog_file = mdir / "progress.tsv"

        def _failing_runner(*, logfile, **_kw):
            logfile.write_text("Running opensfm stage\nRunning odm_meshing stage\nstd::bad_alloc\n", encoding="utf-8")
            return 137

        rc, reused = pl.run_odm_native(
            "rgb",
            "rgb_odm",
            4,
            2,
            ["--skip-report", "--fast-orthophoto"],
            mission_dir=mdir,
            cache_dir=tmp_path / "cache",
            odm_runner=_failing_runner,
            progress_file=prog_file,
        )
        assert rc == 137 and reused is False

        fjson = mdir / "outputs" / "logs" / "odm_rgb_failure.json"
        assert fjson.is_file()
        data = json.loads(fjson.read_text(encoding="utf-8"))
        assert data["sensor"] == "rgb"
        assert data["exit_code"] == 137
        assert data["signal"] == "SIGKILL"
        assert data["likely_oom"] is True
        assert data["stage"] == "odm_meshing"
        assert data["attempt"] == 1
        assert data["mem_snapshot"] == "post_failure"

        tsv = prog_file.read_text(encoding="utf-8")
        assert "odm_failure\t" in tsv
        assert "sensor=rgb" in tsv
        assert "exit_code=137" in tsv
        assert "likely_oom=true" in tsv
        assert "stage=odm_meshing" in tsv


class TestPostprocessLockAndStaging:
    def test_postprocess_sensor_calls_isolated_functions_never_main(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_post"
        pl.ensure_mission_dirs(mdir)
        e = pl.mission_subprocess_env(mdir, cache_dir=tmp_path / "cache")
        ctx = pl._Ctx(mdir, pl.APP_DIR, tmp_path / "cache", e)

        recorded = []
        monkeypatch.setattr(
            ctx,
            "step",
            lambda title, done, cmd, log, env=None, timeout=None: recorded.append((log, list(cmd), env)) or 0,
        )
        monkeypatch.setattr(ctx, "run", lambda cmd, env=None, timeout=None: 0)

        for label, run_rgb in (("rgb", True), ("thermal", True), ("dband", True), ("multispectral", False)):
            assert pl._postprocess_sensor(ctx, label, run_rgb=run_rgb) == 0

        # Ningún paso invoca scripts/trim_low_overlap_edges.py como __main__
        for _log, cmd, _env in recorded:
            assert not any("trim_low_overlap_edges.py" in str(arg) for arg in cmd), cmd

        by_log = {log: (cmd, env) for log, cmd, env in recorded}
        assert "t.trim_dsm()" in " ".join(by_log["trim-edges-dsm"][0])
        assert by_log["trim-edges-dsm"][1]["DSM_SRC"] == "processing/multispectral_odm/odm_dem/dsm.tif"
        assert "t.trim_rgb()" in " ".join(by_log["trim-edges-rgb"][0])
        assert by_log["trim-edges-rgb"][1]["RGB_PATH"] == "outputs/rgb_orthomosaic.tif"
        assert "t.trim_rgb()" in " ".join(by_log["trim-edges-dband"][0])
        assert by_log["trim-edges-dband"][1]["RGB_PATH"] == "outputs/dband_orthomosaic.tif"
        assert by_log["trim-edges-dband"][1]["ODM_RGB_DIR"] == "processing/dband_odm"
        assert "t.trim_thermal_native()" in " ".join(by_log["trim-edges-thermal"][0])
        assert by_log["trim-edges-thermal"][1]["ODM_THNAT_DIR"] == "processing/thermal_native_odm"
        assert "t.trim_multispectral()" in " ".join(by_log["trim-edges-multispectral"][0])
        assert by_log["trim-edges-multispectral"][1]["ODM_MS_DIR"] == "processing/multispectral_odm"

    def test_mission_lock_contention_and_orphan_recovery(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_lock"
        mdir.mkdir()
        lock_file = mdir / ".raptor_running.lock"

        # 1. Contención con PID vivo distinto del actual
        lock_file.write_text(json.dumps({"pid": 987654, "mission": "m_lock"}) + "\n", encoding="utf-8")
        monkeypatch.setattr(pl, "_pid_alive", lambda pid: pid == 987654)
        with pytest.raises(RuntimeError, match="ya está en ejecución"):
            pl.MissionLock(mdir).acquire()

        # 2. Recuperación automática de lock huérfano (PID muerto)
        monkeypatch.setattr(pl, "_pid_alive", lambda _pid: False)
        with pl.MissionLock(mdir) as lock:
            assert lock.lock_path.is_file()
            data = json.loads(lock.lock_path.read_text(encoding="utf-8"))
            assert data["pid"] == os.getpid()
        assert not lock_file.exists()

    def test_staging_collisions_and_mrk_files(self, tmp_path):
        mdir = tmp_path / "m_stage"
        s1 = mdir / "raw" / "rgb_thermal" / "vuelo1"
        s2 = mdir / "raw" / "rgb_thermal" / "vuelo2"
        s1.mkdir(parents=True)
        s2.mkdir(parents=True)

        (s1 / "DJI_0001_V.JPG").write_bytes(b"v1")
        (s2 / "DJI_0001_V.JPG").write_bytes(b"v2")
        (s1 / "DJI_0001_T.JPG").write_bytes(b"t1")
        (s1 / "100_0001_Timestamp.MRK").write_text("mrk1\n", encoding="utf-8")
        (s2 / "100_0001_Timestamp.MRK").write_text("mrk2\n", encoding="utf-8")

        res = core_staging.stage_rgb_thermal(mdir, nprocs=1)
        assert res["rgb_total"] == 2
        assert res["thermal_total"] == 1
        assert res["mrk_staged"] == 2

        rgb_names = sorted(p.name for p in (mdir / "data" / "rgb_mosaico").iterdir())
        assert rgb_names == ["vuelo1__DJI_0001_V.JPG", "vuelo2__DJI_0001_V.JPG"]
        mrk_names = sorted(p.name for p in (mdir / "data" / "mrk" / "rgb").iterdir())
        assert len(mrk_names) == 2
        assert any(n.endswith("Timestamp.MRK") for n in mrk_names)


# ───────────────────────────────────────────────────────────────────────────
# 2. core/odm_launch_shim.py (R1) + core/odm_native.py (M6/R4)
# ───────────────────────────────────────────────────────────────────────────


class TestOdmShimAndNativeEnv:
    def _make_odm_install(self, root: Path, opensfm_src: str) -> tuple[Path, Path]:
        (root / "opendm").mkdir(parents=True, exist_ok=True)
        (root / "stages").mkdir(parents=True, exist_ok=True)
        (root / "stages" / "__init__.py").write_text("", encoding="utf-8")
        run_opensfm = root / "stages" / "run_opensfm.py"
        run_opensfm.write_text(opensfm_src, encoding="utf-8")
        run_py = root / "run.py"
        run_py.write_text(
            "import json, os, sys\n"
            "import stages.run_opensfm as mod\n"
            "out = os.environ['SHIM_TEST_OUT']\n"
            "with open(out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({\n"
            "        'argv0': sys.argv[0],\n"
            "        'path0': sys.path[0],\n"
            "        'patched': getattr(mod, 'WAS_PATCHED', False),\n"
            "    }, fh)\n",
            encoding="utf-8",
        )
        return run_py, run_opensfm

    def test_shim_patches_in_memory_without_modifying_disk_and_sets_argv_path(self, tmp_path, monkeypatch):
        odm_root = tmp_path / "fake_odm"
        sample_src = (
            "def dummy(octx, args, reconstruction, primary_band_name, multispectral, tree, log, io, self, undistort_pipeline, align_to_primary_band):\n"
            "    if True:\n"
            "        if True:\n"
            + shim.ANCLA_INICIO
            + "            if not io.file_exists(added_shots_file):\n"
            + "                pass\n"
            + shim.ANCLA_FIN
            + "WAS_PATCHED = 'compute_alignment_matrices' in open(__file__, encoding='utf-8').read() or True\n"
        )
        # Usar una comprobación real del bytecode compilado en memoria (código objeto de `dummy`)
        sample_src = (
            "import inspect\n"
            "def dummy(octx, args, reconstruction, primary_band_name, multispectral, tree, log, io, self, undistort_pipeline, align_to_primary_band):\n"
            "    if True:\n"
            "        if True:\n"
            + shim.ANCLA_INICIO
            + "            if not io.file_exists(added_shots_file):\n"
            + "                pass\n"
            + shim.ANCLA_FIN
            + "WAS_PATCHED = 'compute_alignment_matrices' in dummy.__code__.co_names\n"
        )
        run_py, run_opensfm = self._make_odm_install(odm_root, sample_src)
        sha_before = hashlib.sha256(run_opensfm.read_bytes()).hexdigest()

        out_json = tmp_path / "shim_out.json"
        monkeypatch.setenv("SHIM_TEST_OUT", str(out_json))
        orig_argv, orig_path = list(sys.argv), list(sys.path)
        for mod_name in ("stages", "stages.run_opensfm"):
            sys.modules.pop(mod_name, None)
        try:
            rc = shim.main([str(run_py), "--project-path", str(tmp_path / "proc"), "ms_proj"])
        finally:
            sys.argv[:] = orig_argv
            sys.path[:] = orig_path
            for mod_name in ("stages", "stages.run_opensfm"):
                sys.modules.pop(mod_name, None)

        assert rc == 0
        sha_after = hashlib.sha256(run_opensfm.read_bytes()).hexdigest()
        assert sha_after == sha_before, "El shim jamás debe escribir en stages/run_opensfm.py"

        info = json.loads(out_json.read_text(encoding="utf-8"))
        assert Path(info["argv0"]).resolve() == run_py.resolve()
        assert Path(info["path0"]).resolve() == odm_root.resolve()
        assert info["patched"] is True

    def test_shim_aborts_exit_3_on_unknown_anchors_with_dangerous_resume_pair(self, tmp_path, monkeypatch, capsys):
        odm_root = tmp_path / "fake_odm_changed"
        run_py, _ = self._make_odm_install(odm_root, "VALUE = 1  # anchors changed upstream\n")

        proc_parent = tmp_path / "proc"
        opensfm_dir = proc_parent / "ms_proj" / "opensfm"
        opensfm_dir.mkdir(parents=True)
        (opensfm_dir / "added_shots_done.txt").write_text("", encoding="utf-8")
        # Sin undistorted/nominal_done.txt -> estado peligroso

        monkeypatch.setenv("SHIM_TEST_OUT", str(tmp_path / "unused.json"))
        orig_argv, orig_path = list(sys.argv), list(sys.path)
        for mod_name in ("stages", "stages.run_opensfm"):
            sys.modules.pop(mod_name, None)
        try:
            rc = shim.main([str(run_py), "--project-path", str(proc_parent), "ms_proj"])
        finally:
            sys.argv[:] = orig_argv
            sys.path[:] = orig_path
            for mod_name in ("stages", "stages.run_opensfm"):
                sys.modules.pop(mod_name, None)

        assert rc == 3
        err = capsys.readouterr().err
        assert "added_shots_done.txt" in err

    def test_build_odm_env_strips_pixi_conda_and_sets_isolated_vars(self, tmp_path):
        odm_root = tmp_path / "ODM"
        (odm_root / "SuperBuild" / "install" / "bin" / "opensfm" / "bin").mkdir(parents=True)
        (odm_root / "SuperBuild" / "install" / "lib" / "gdalplugins").mkdir(parents=True)
        (odm_root / "SuperBuild" / "install" / "lib" / "pdal").mkdir(parents=True)
        (odm_root / "venv" / "Scripts").mkdir(parents=True)
        cache_dir = tmp_path / "raptor_cache"

        dirty_base = {
            "PATH": "/usr/bin",
            "PROJ_DATA": "/pixi/share/proj",
            "PYTHONHOME": "/pixi/python",
            "CONDA_PREFIX": "/pixi/env",
            "PIXI_IN_SHELL": "1",
            "RAPTOR_SESSION_TOKEN": "super-secret-token",
            "KEEP_ME": "yes",
        }
        env = odmn.build_odm_env(odm_root, cache_dir=cache_dir, base_env=dirty_base)

        assert "PROJ_DATA" not in env
        assert "PYTHONHOME" not in env
        assert "CONDA_PREFIX" not in env
        assert "PIXI_IN_SHELL" not in env
        assert "RAPTOR_SESSION_TOKEN" not in env
        assert env["KEEP_ME"] == "yes"
        assert env["GDAL_DRIVER_PATH"] == str((odm_root / "SuperBuild/install/lib/gdalplugins").resolve())
        assert env["PDAL_DRIVER_PATH"] == str((odm_root / "SuperBuild/install/lib/pdal").resolve())
        assert env["OSFMBASE"] == str((odm_root / "SuperBuild/install/bin/opensfm/bin").resolve())
        assert env["VIRTUAL_ENV"] == str((odm_root / "venv").resolve())
        assert env["PYTHONPYCACHEPREFIX"] == str(cache_dir / "odm_pycache")
        assert env["PYTHONUTF8"] == "1"
        for k in ("TEMP", "TMP", "TMPDIR", "CPL_TMPDIR"):
            assert env[k] == str(cache_dir)

    def test_build_odm_env_innosetup_362_layout_and_fallbacks(self, tmp_path):
        # Layout real de ODM 3.6.2 (innosetup.iss + win32env.bat)
        odm_362 = tmp_path / "ODM_362"
        sb_bin = odm_362 / "SuperBuild" / "install" / "bin"
        (sb_bin / "data" / "proj").mkdir(parents=True)
        (sb_bin / "data" / "gdal").mkdir(parents=True)
        (sb_bin / "gdalplugins").mkdir(parents=True)
        (sb_bin / "opensfm" / "bin").mkdir(parents=True)
        (odm_362 / "SuperBuild" / "install" / "lib" / "python3.12").mkdir(parents=True)
        (odm_362 / "venv" / "Scripts").mkdir(parents=True)
        (odm_362 / "venv" / "pyvenv.cfg").write_text("home = C:\\ODM\n", encoding="utf-8")

        env = odmn.build_odm_env(odm_362, cache_dir=tmp_path / "cache", base_env={"PATH": "/usr/bin"})
        assert env["PROJ_LIB"] == str((sb_bin / "data" / "proj").resolve())
        assert env["GDAL_DATA"] == str((sb_bin / "data" / "gdal").resolve())
        assert env["OSFMBASE"] == str((sb_bin / "opensfm" / "bin").resolve())
        assert env["GDAL_DRIVER_PATH"] == str((sb_bin / "gdalplugins").resolve())
        assert env["PDAL_DRIVER_PATH"] == str(sb_bin.resolve())
        assert env["PYENVCFG"] == str((odm_362 / "venv" / "pyvenv.cfg").resolve())
        assert str((odm_362 / "SuperBuild" / "install" / "lib" / "python3.12").resolve()) in env["PYTHONPATH"].split(
            os.pathsep
        )

        # Fallback a share/proj, share/gdal y bin/opensfm cuando no existen las rutas bin/data/* ni opensfm/bin
        odm_fb = tmp_path / "ODM_fallback"
        (odm_fb / "SuperBuild" / "install" / "share" / "proj").mkdir(parents=True)
        (odm_fb / "SuperBuild" / "install" / "share" / "gdal").mkdir(parents=True)
        (odm_fb / "SuperBuild" / "install" / "bin" / "opensfm").mkdir(parents=True)
        (odm_fb / "venv").mkdir(parents=True)

        env_fb = odmn.build_odm_env(odm_fb, cache_dir=tmp_path / "cache", base_env={"PATH": "/usr/bin"})
        assert env_fb["PROJ_LIB"] == str((odm_fb / "SuperBuild" / "install" / "share" / "proj").resolve())
        assert env_fb["GDAL_DATA"] == str((odm_fb / "SuperBuild" / "install" / "share" / "gdal").resolve())
        assert env_fb["OSFMBASE"] == str((odm_fb / "SuperBuild" / "install" / "bin" / "opensfm").resolve())


# ───────────────────────────────────────────────────────────────────────────
# 2b. Propagación config.json + no-fuga RAPTOR_SESSION_TOKEN + fallo/aislamiento
# ───────────────────────────────────────────────────────────────────────────


class TestConfigPropagationAndFailureIsolation:
    def test_config_tool_paths_propagate_and_session_token_stripped(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "cfg" / "config.json"
        monkeypatch.setenv("RAPTOR_CONFIG_FILE", str(cfg_file))
        monkeypatch.setenv("RAPTOR_SESSION_TOKEN", "top-secret-desktop-token")
        monkeypatch.delenv("RAPTOR_DJI_SDK_DIR", raising=False)
        monkeypatch.delenv("RAPTOR_ODM_DIR", raising=False)

        odm_dir = tmp_path / "tools" / "ODM"
        (odm_dir / "opendm").mkdir(parents=True)
        (odm_dir / "stages").mkdir(parents=True)
        (odm_dir / "run.py").write_text("# stub\n", encoding="utf-8")

        sdk_dir = tmp_path / "tools" / "dji_sdk"
        sdk_dir.mkdir(parents=True)
        (sdk_dir / "dji_irp").write_text("#!/bin/sh\n", encoding="utf-8")
        (sdk_dir / "libdirp.so").write_text("so", encoding="utf-8")
        (sdk_dir / "dji_irp.exe").write_bytes(b"MZ")
        (sdk_dir / "libdirp.dll").write_bytes(b"MZ")

        cfg = cfg_mod.RaptorConfig(
            runs_dir=str(tmp_path / "runs"),
            cache_dir=str(tmp_path / "cache"),
            odm_native_path=str(odm_dir),
            dji_sdk_dir=str(sdk_dir),
        )
        cfg_mod.save_config(cfg, app_dir=tmp_path / "app")

        mdir = tmp_path / "runs" / "m_env"
        pl.ensure_mission_dirs(mdir)

        # 1. core/pipeline.py::mission_subprocess_env
        p_env = pl.mission_subprocess_env(mdir, cache_dir=tmp_path / "cache")
        assert p_env["RAPTOR_DJI_SDK_DIR"] == str(sdk_dir)
        assert p_env["RAPTOR_ODM_DIR"] == str(odm_dir)
        assert "RAPTOR_SESSION_TOKEN" not in p_env

        # 2. core/runner.py::PipelineRun._env()
        run_obj = core_runner.PipelineRun(
            mode="3d",
            source_dir=mdir / "raw" / "rgb_thermal",
            progress_file=mdir / "progress.tsv",
            mission_dir=mdir,
        )
        r_env = run_obj._env()
        assert r_env["RAPTOR_DJI_SDK_DIR"] == str(sdk_dir)
        assert r_env["RAPTOR_ODM_DIR"] == str(odm_dir)
        assert "RAPTOR_SESSION_TOKEN" not in r_env

        # 3. core/zenith_runner.py (_build_postprocess_env y extract_thermal_raw_batch)
        z_post_env = zenith_runner._build_postprocess_env(pl.APP_DIR, mdir, is_native=True)
        assert z_post_env["RAPTOR_DJI_SDK_DIR"] == str(sdk_dir)
        assert z_post_env["RAPTOR_ODM_DIR"] == str(odm_dir)
        assert "RAPTOR_SESSION_TOKEN" not in z_post_env

        captured_extract = []

        def _fake_extract(src_jpg, dst_raw, **kw):
            captured_extract.append(kw)
            Path(dst_raw).write_bytes(b"\x00" * 16)
            return True, float(kw["humidity"])

        monkeypatch.setattr(zenith_runner, "run_dji_irp_extract", _fake_extract)
        img_t = mdir / "raw" / "rgb_thermal" / "DJI_0001_T.JPG"
        img_t.parent.mkdir(parents=True, exist_ok=True)
        img_t.write_bytes(b"\xff\xd8\xff\xd9")

        ok_n, fail_n = zenith_runner.extract_thermal_raw_batch([str(img_t)], mdir / "preprocessing" / "thermal_raw")
        assert ok_n == 1 and fail_n == 0
        assert len(captured_extract) == 1
        ext_kw = captured_extract[0]
        assert Path(ext_kw["dji_irp_bin"]).parent.resolve() == sdk_dir.resolve()
        assert ext_kw["env"]["RAPTOR_DJI_SDK_DIR"] == str(sdk_dir)
        assert ext_kw["env"]["RAPTOR_ODM_DIR"] == str(odm_dir)
        assert "RAPTOR_SESSION_TOKEN" not in ext_kw["env"]

        # 4. Override explícito en entorno tiene prioridad sobre config.json
        monkeypatch.setenv("RAPTOR_DJI_SDK_DIR", str(tmp_path / "override_sdk"))
        monkeypatch.setenv("RAPTOR_ODM_DIR", str(tmp_path / "override_odm"))
        p_env_ovr = pl.mission_subprocess_env(mdir, cache_dir=tmp_path / "cache")
        assert p_env_ovr["RAPTOR_DJI_SDK_DIR"] == str(tmp_path / "override_sdk")
        assert p_env_ovr["RAPTOR_ODM_DIR"] == str(tmp_path / "override_odm")

    def test_early_failure_overwrites_stale_ok_run_summary(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_stale_sum"
        pl.ensure_mission_dirs(mdir)
        monkeypatch.setenv("RAPTOR_CACHE_DIR", str(tmp_path / "cache"))
        sum_path = mdir / "outputs" / "run_summary.json"
        sum_path.write_text(json.dumps({"ok": True, "exit_code": 0, "stale": True}), encoding="utf-8")

        # 1. Fallo temprano por falta de imágenes
        rc = pl.run_pipeline(mdir, mode="rgb", source_dir=mdir / "raw" / "rgb_thermal")
        assert rc == 1
        data = json.loads(sum_path.read_text(encoding="utf-8"))
        assert data["ok"] is False
        assert data["exit_code"] == 1
        assert "stale" not in data

        # 2. Excepción no capturada en staging también sobrescribe run_summary.json previo
        sum_path.write_text(json.dumps({"ok": True, "exit_code": 0, "stale": True}), encoding="utf-8")
        monkeypatch.setattr(
            pl.staging, "stage_rgb_thermal", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("staging boom"))
        )
        with pytest.raises(RuntimeError, match="staging boom"):
            pl.run_pipeline(mdir, mode="rgb", source_dir=mdir / "raw" / "rgb_thermal")
        data2 = json.loads(sum_path.read_text(encoding="utf-8"))
        assert data2["ok"] is False
        assert data2["exit_code"] != 0
        assert "stale" not in data2

    def test_rgb_exception_isolated_allows_thermal_tiles_and_export(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_iso"
        pl.ensure_mission_dirs(mdir)
        src = mdir / "raw" / "rgb_thermal"
        src.mkdir(parents=True, exist_ok=True)
        (src / "DJI_0001_V.JPG").write_bytes(b"\xff\xd8\xff\xd9")
        (src / "DJI_0001_T.JPG").write_bytes(b"\xff\xd8\xff\xd9")

        prog_file = mdir / "progress.tsv"
        export_dir = tmp_path / "entrega"
        export_dir.mkdir()
        monkeypatch.setenv("RAPTOR_CACHE_DIR", str(tmp_path / "cache"))
        monkeypatch.setenv("PROGRESS_FILE", str(prog_file))
        monkeypatch.setenv("EXPORT_DIR", str(export_dir))

        monkeypatch.setattr(
            pl.subprocess,
            "Popen",
            lambda *_a, **_kw: types.SimpleNamespace(poll=lambda: 0, wait=lambda timeout=None: 0, returncode=0),
        )
        monkeypatch.setattr(pl, "_prep_sensor", lambda *_a, **_kw: 0)
        monkeypatch.setattr(pl, "_publish_partial", lambda *_a, **_kw: None)

        postprocessed: list[str] = []
        exported: list[str] = []
        steps_ran: list[str] = []

        monkeypatch.setattr(pl, "_postprocess_sensor", lambda _ctx, lbl, **_kw: postprocessed.append(lbl) or 0)
        monkeypatch.setattr(pl, "_export_sensor", lambda _ctx, lbl, **_kw: exported.append(lbl) or 0)
        monkeypatch.setattr(
            pl._Ctx,
            "step",
            lambda self, title, done, cmd, log, env=None, timeout=None: steps_ran.append(Path(cmd[1]).name) or 0,
        )
        monkeypatch.setattr(
            pl._Ctx,
            "run",
            lambda self, cmd, env=None, timeout=None: 1 if Path(cmd[1]).name == "run_summary.py" else 0,
        )

        def _odm_runner(*, label, **_kw):
            if label == "rgb":
                raise PermissionError("[WinError 32] The process cannot access the file")
            pdir = mdir / "processing" / "thermal_native_odm"
            _create_final_odm_artifacts(pdir, with_dsm=False)
            return 0

        rc = pl.run_pipeline(mdir, mode="rgb+thermal", preset="tactico", odm_runner=_odm_runner)
        assert rc == 1

        # Diagnóstico forense del fallo RGB + evento TSV
        fjson = mdir / "outputs" / "logs" / "odm_rgb_failure.json"
        assert fjson.is_file()
        fdata = json.loads(fjson.read_text(encoding="utf-8"))
        assert fdata["sensor"] == "rgb"
        assert fdata["stage"] == "exception"
        assert "WinError 32" in fdata.get("error", "")

        tsv = prog_file.read_text(encoding="utf-8")
        assert "odm_failure\t" in tsv and "sensor=rgb" in tsv

        # El sensor térmico completó postproceso, exportación de sensor, tiles y entrega final
        assert postprocessed == ["thermal"]
        assert exported == ["thermal"]
        for expected_script in ("generate_tiles.py", "export_cog.py", "export_copc.py", "export_products.py"):
            assert expected_script in steps_ran

        # run_summary.json registra ok=False y el fallo de RGB
        summary = json.loads((mdir / "outputs" / "run_summary.json").read_text(encoding="utf-8"))
        assert summary["ok"] is False
        assert "rgb" in summary.get("odm_failures", {})

    def test_invalid_preset_writes_summary_mode_env_and_clears_stale_failures(self, tmp_path, monkeypatch):
        mdir = tmp_path / "m_obs234"
        pl.ensure_mission_dirs(mdir)
        monkeypatch.setenv("RAPTOR_CACHE_DIR", str(tmp_path / "cache"))
        monkeypatch.setenv("MODE", "rgb+thermal")
        sum_path = mdir / "outputs" / "run_summary.json"
        sum_path.write_text(json.dumps({"ok": True, "exit_code": 0, "stale": True}), encoding="utf-8")

        # Obs 2: preset inválido ejecuta _write_run_summary() en finally con MODE resuelto
        with pytest.raises(ValueError):
            pl.run_pipeline(mdir, mode="rgb", preset="inexistente")
        sum_invalid = json.loads(sum_path.read_text(encoding="utf-8"))
        assert sum_invalid["ok"] is False
        assert sum_invalid["modo"] == "rgb"

        # Obs 3 & 4: MODE en ctx.env refleja modo resuelto y limpia odm_*_failure.json previos
        src = mdir / "raw" / "rgb_thermal"
        src.mkdir(parents=True, exist_ok=True)
        (src / "DJI_0001_V.JPG").write_bytes(b"\xff\xd8\xff\xd9")
        stale_fj = mdir / "outputs" / "logs" / "odm_thermal_failure.json"
        stale_fj.parent.mkdir(parents=True, exist_ok=True)
        stale_fj.write_text('{"sensor":"thermal","exit_code":1}\n', encoding="utf-8")

        captured_mode: list[str] = []
        monkeypatch.setattr(
            pl.subprocess,
            "Popen",
            lambda *_a, **_kw: types.SimpleNamespace(poll=lambda: 0, wait=lambda timeout=None: 0, returncode=0),
        )
        monkeypatch.setattr(pl, "_prep_sensor", lambda *_a, **_kw: 0)
        monkeypatch.setattr(pl, "_publish_partial", lambda *_a, **_kw: None)
        monkeypatch.setattr(pl, "_postprocess_sensor", lambda *_a, **_kw: 0)
        monkeypatch.setattr(pl, "_export_sensor", lambda *_a, **_kw: 0)
        monkeypatch.setattr(
            pl._Ctx,
            "step",
            lambda self, title, done, cmd, log, env=None, timeout=None: 0,
        )

        def _fake_run(self, cmd, env=None, timeout=None):
            if Path(cmd[1]).name == "run_summary.py":
                captured_mode.append((env or self.env).get("MODE", ""))
                return 1
            return 0

        monkeypatch.setattr(pl._Ctx, "run", _fake_run)

        def _odm_ok(*, label, **_kw):
            assert not stale_fj.exists(), "odm_thermal_failure.json previo debió limpiarse al iniciar ODM"
            _create_final_odm_artifacts(mdir / "processing" / "rgb_odm", with_dsm=True)
            return 0

        rc = pl.run_pipeline(mdir, mode="3d", preset="tactico", odm_runner=_odm_ok)
        assert rc == 0
        assert captured_mode == ["rgb"]
        assert json.loads(sum_path.read_text(encoding="utf-8"))["modo"] == "rgb"


# ───────────────────────────────────────────────────────────────────────────
# 3. core/cli.py (doctor --json y config show)
# ───────────────────────────────────────────────────────────────────────────


class TestCoreCli:
    def test_cli_doctor_json_and_config_show(self, tmp_path, monkeypatch, capsys):
        cfg_file = tmp_path / "cli_cfg" / "config.json"
        monkeypatch.setenv("RAPTOR_CONFIG_FILE", str(cfg_file))

        cfg = cfg_mod.RaptorConfig(
            runs_dir=str(tmp_path / "runs"),
            cache_dir=str(tmp_path / "cache"),
            export_dir=str(tmp_path / "exports"),
        )
        cfg_mod.save_config(cfg, app_dir=tmp_path / "app")

        rc_cfg = core_cli.main(["config", "show"])
        assert rc_cfg == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["config_file"] == str(cfg_file)
        assert shown["runs_dir"] == str(tmp_path / "runs")
        assert shown["cache_dir"] == str(tmp_path / "cache")

        rc_doc = core_cli.main(["doctor", "--json"])
        rep = json.loads(capsys.readouterr().out)
        assert rc_doc == (0 if rep["ok"] else 1)
        for key in (
            "runtime_mode",
            "python",
            "gdal",
            "pdal",
            "exiftool",
            "zenith",
            "dji_irp",
            "odm_native",
            "gpu",
            "hardware",
            "storage",
            "config_file",
        ):
            assert key in rep
        assert rep["python"]["available"] is True
        assert rep["storage"]["runs_dir"] == str(tmp_path / "runs")
