"""Pruebas de integridad EXIF/GPS/XMP para el pipeline térmico de RAPTOR.

Cubre:
  1. `odm_staging.run_exiftool_batch` y `read_exif_tags_batch` (lotes, reintentos,
     limpieza de `*_exiftool_tmp`, fail-fast en FileNotFoundError y fallos persistentes).
  2. `convert_thermal_tiff.py` (copia en lote verificada, fail-fast en error/timeout,
     invalidez de sello legacy `"v2"` y backfill de cachés incompletos).
  3. `denoise_thermal_frames.py` (copia en lote verificada, fail-fast, sello `"v2-verified"`,
     backfill de cachés incompletos y regeneración de TIFF corruptos).
  4. `prepare_thermal_native_odm.py` (recuperación automática de GPS desde `DATA_THERMAL`,
     invalidación `.raptor_purgado` con `nuevas == 0`, y fail-fast ante pérdida de GPS
     o fallo de etiquetado en los 3 backends).
  5. `odm_staging.escribir_geo_txt` (advertencia explícita O(N²) en GPS parcial).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

pytest.importorskip("osgeo")
from osgeo import gdal

gdal.UseExceptions()

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO, "scripts")
for _p in (REPO, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import convert_thermal_tiff as ctt  # noqa: E402
import denoise_thermal_frames as dtf  # noqa: E402
from odm_staging import (  # noqa: E402
    escribir_geo_txt,
    has_gps_coords,
    read_exif_tags_batch,
    run_exiftool_batch,
)
import prepare_thermal_native_odm as ptno  # noqa: E402


def _make_dji_thermal_jpeg(
    path: Path,
    *,
    w: int = 32,
    h: int = 24,
    with_gps: bool = True,
    lat: float = 6.2601,
    lon: float = -75.5902,
    alt: float = 1650.0,
) -> Path:
    p = str(path)
    mem = gdal.GetDriverByName("MEM").Create("", w, h, 1, gdal.GDT_Byte)
    mem.GetRasterBand(1).WriteArray(np.full((h, w), 120, dtype=np.uint8))
    gdal.GetDriverByName("JPEG").CreateCopy(p, mem)
    mem = None
    aux = f"{p}.aux.xml"
    if os.path.exists(aux):
        os.remove(aux)

    cmd = [
        "exiftool",
        "-api",
        "Compact=Shorthand",
        "-overwrite_original",
        "-Make=DJI",
        "-Model=M3T",
        "-DateTimeOriginal=2026:08:03 12:00:00",
        "-XMP-drone-dji:RelativeAltitude=80.0",
        "-XMP-drone-dji:GimbalYawDegree=90.0",
        "-XMP-drone-dji:GimbalPitchDegree=-90.0",
        "-XMP-drone-dji:GimbalRollDegree=0.0",
    ]
    if with_gps:
        cmd.extend(
            [
                f"-GPSLatitude={abs(lat)}",
                f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                f"-GPSLongitude={abs(lon)}",
                f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
                f"-GPSAltitude={alt}",
                "-GPSAltitudeRef=0",
                f"-XMP-drone-dji:AbsoluteAltitude={alt}",
                "-XMP-drone-dji:RtkFlag=50",
                "-XMP-drone-dji:RtkStdLon=0.012",
                "-XMP-drone-dji:RtkStdLat=0.011",
                "-XMP-drone-dji:RtkStdHgt=0.025",
            ]
        )
    cmd.append(p)
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return path


def _make_float32_tif(
    path: Path,
    *,
    w: int = 32,
    h: int = 24,
    temp_c: float = 24.5,
    with_gps: bool = True,
    with_core_exif: bool = True,
    lat: float = 6.2601,
    lon: float = -75.5902,
) -> Path:
    p = str(path)
    arr = np.full((h, w), temp_c, dtype=np.float32)
    ds = gdal.GetDriverByName("GTiff").Create(p, w, h, 1, gdal.GDT_Float32)
    ds.GetRasterBand(1).WriteArray(arr)
    ds = None

    if with_gps or with_core_exif:
        cmd = [
            "exiftool",
            "-api",
            "Compact=Shorthand",
            "-overwrite_original",
        ]
        if with_core_exif:
            cmd.extend(
                [
                    "-Make=DJI",
                    "-Model=M3T",
                    "-DateTimeOriginal=2026:08:03 12:00:00",
                    "-XMP-drone-dji:RelativeAltitude=80.0",
                    "-XMP-drone-dji:GimbalYawDegree=90.0",
                    "-XMP-drone-dji:GimbalPitchDegree=-90.0",
                    "-XMP-drone-dji:GimbalRollDegree=0.0",
                ]
            )
        if with_gps:
            cmd.extend(
                [
                    f"-GPSLatitude={abs(lat)}",
                    f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                    f"-GPSLongitude={abs(lon)}",
                    f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
                    "-GPSAltitude=1650.0",
                    "-GPSAltitudeRef=0",
                    "-XMP-drone-dji:AbsoluteAltitude=1650.0",
                    "-XMP-drone-dji:RtkFlag=50",
                    "-XMP-drone-dji:RtkStdLon=0.012",
                    "-XMP-drone-dji:RtkStdLat=0.011",
                    "-XMP-drone-dji:RtkStdHgt=0.025",
                ]
            )
        cmd.append(p)
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    return path


def _install_fake_dji_irp(tmp_path: Path, monkeypatch, w: int = 32, h: int = 24) -> None:
    fake_irp = tmp_path / "fake_dji_irp"
    fake_irp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_irp.chmod(0o755)
    monkeypatch.setattr(ctt, "DJI_IRP", str(fake_irp))

    def _fake_extract(src_jpg, raw_path, **_kwargs):
        arr = np.full((h, w), 25.25, dtype=np.float32)
        arr.tofile(raw_path)
        return True, 50.0

    monkeypatch.setattr(ctt, "run_dji_irp_extract", _fake_extract)


# ── 1. run_exiftool_batch ───────────────────────────────────────────────────


class TestRunExiftoolBatch:
    def test_splits_into_chunks_and_appends_stdin_flag(self):
        seen_chunks: list[list[str]] = []
        seen_timeouts: list[int] = []
        seen_cmds: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            seen_chunks.append(kwargs["input"].splitlines())
            seen_timeouts.append(kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        targets = [f"/tmp/f{i}.tif" for i in range(5)]
        run_exiftool_batch(
            ["exiftool", "-overwrite_original"],
            targets,
            chunk_size=2,
            per_file_timeout=10,
            min_timeout=15,
            retries=1,
            label="test-chunks",
            run_fn=_fake_run,
        )

        assert seen_chunks == [
            ["/tmp/f0.tif", "/tmp/f1.tif"],
            ["/tmp/f2.tif", "/tmp/f3.tif"],
            ["/tmp/f4.tif"],
        ]
        assert seen_timeouts == [20, 20, 15]
        assert all(c[-2:] == ["-@", "-"] for c in seen_cmds)

    def test_retry_after_timeout_cleans_exiftool_tmp(self, tmp_path, capsys):
        f1 = tmp_path / "a.tif"
        f2 = tmp_path / "b.tif"
        f1.write_bytes(b"a")
        f2.write_bytes(b"b")
        tmp_stray = Path(f"{f1}_exiftool_tmp")

        attempts = {"n": 0}
        saw_clean_on_retry = {"ok": False}

        def _fake_run(cmd, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                tmp_stray.write_bytes(b"partial")
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])
            saw_clean_on_retry["ok"] = not tmp_stray.exists()
            return subprocess.CompletedProcess(cmd, 0, "", "")

        run_exiftool_batch(
            ["exiftool", "-overwrite_original"],
            [str(f1), str(f2)],
            retries=1,
            label="test-timeout",
            run_fn=_fake_run,
        )

        assert attempts["n"] == 2
        assert saw_clean_on_retry["ok"] is True
        assert not tmp_stray.exists()
        assert "reintentando" in capsys.readouterr().out

    def test_retry_after_nonzero_returncode_cleans_tmp_and_recovers(self, tmp_path, capsys):
        f1 = tmp_path / "c.tif"
        f1.write_bytes(b"c")
        tmp_stray = Path(f"{f1}_exiftool_tmp")

        attempts = {"n": 0}

        def _fake_run(cmd, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                tmp_stray.write_bytes(b"partial")
                return subprocess.CompletedProcess(cmd, 1, "", "Error: temporary failure")
            assert not tmp_stray.exists()
            return subprocess.CompletedProcess(cmd, 0, "", "")

        run_exiftool_batch(
            ["exiftool", "-overwrite_original"],
            [str(f1)],
            retries=1,
            label="test-rc",
            run_fn=_fake_run,
        )

        assert attempts["n"] == 2
        assert "reintentando" in capsys.readouterr().out

    def test_raises_runtime_error_after_exhausting_retries_and_cleans_tmp(self, tmp_path):
        f1 = tmp_path / "d.tif"
        f1.write_bytes(b"d")
        tmp_stray = Path(f"{f1}_exiftool_tmp")
        attempts = {"n": 0}

        def _always_fail(cmd, **kwargs):
            attempts["n"] += 1
            tmp_stray.write_bytes(b"leftover")
            return subprocess.CompletedProcess(cmd, 2, "", "Disk full on write")

        with pytest.raises(RuntimeError, match=r"lote 1/1 \(1 archivo\(s\)\).*Disk full on write"):
            run_exiftool_batch(
                ["exiftool", "-overwrite_original"],
                [str(f1)],
                retries=2,
                label="test-exhaust",
                run_fn=_always_fail,
            )

        assert attempts["n"] == 3
        assert not tmp_stray.exists()

    def test_fails_immediately_on_file_not_found_without_retry(self):
        attempts = {"n": 0}

        def _missing(cmd, **kwargs):
            attempts["n"] += 1
            raise FileNotFoundError("exiftool")

        with pytest.raises(RuntimeError, match="exiftool no encontrado"):
            run_exiftool_batch(
                ["exiftool", "-overwrite_original"],
                ["/tmp/a.tif"],
                retries=3,
                label="test-fnf",
                run_fn=_missing,
            )

        assert attempts["n"] == 1


# ── 2. convert_thermal_tiff.py ──────────────────────────────────────────────


class TestConvertThermalTiffBatchExif:
    def test_batch_conversion_copies_gps_rtk_xmp_and_writes_verified_stamp(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "raw"
        dst_dir = tmp_path / "out"
        src_dir.mkdir()
        for idx in (1, 2, 3):
            _make_dji_thermal_jpeg(
                src_dir / f"DJI_20260803120000_000{idx}_T.JPG",
                lat=6.26 + idx * 0.001,
                lon=-75.59 - idx * 0.001,
            )

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 2)
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_dir), str(dst_dir)])

        ctt.main()

        stamp = dst_dir / ".rtk_xmp_v2"
        assert stamp.read_text(encoding="utf-8").strip() == ctt.STAMP_VERIFIED_TOKEN

        tifs = sorted(str(p) for p in dst_dir.glob("*.tif"))
        assert len(tifs) == 3
        tags = read_exif_tags_batch(tifs, ["GPSLatitude", "GPSLongitude", "RtkFlag", "Make", "Model"])
        for p in tifs:
            ex = tags[os.path.normpath(p)]
            assert has_gps_coords(ex)
            assert int(ex["RtkFlag"]) == 50
            assert ex["Make"] == "DJI"
            assert ex["Model"] == "M3T"

    def test_exiftool_failure_exits_1_and_removes_stale_stamp(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "raw"
        dst_dir = tmp_path / "out"
        src_dir.mkdir()
        dst_dir.mkdir()
        _make_dji_thermal_jpeg(src_dir / "DJI_20260803120000_0001_T.JPG")
        # Sello previo que debe eliminarse al fallar la copia EXIF
        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2-verified\n", encoding="utf-8")

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 1)
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_dir), str(dst_dir)])

        real_run = subprocess.run

        def _fail_exiftool_write(cmd, *args, **kwargs):
            if cmd and cmd[0] == "exiftool" and "-tagsfromfile" in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 180))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(ctt.subprocess, "run", _fail_exiftool_write)

        with pytest.raises(SystemExit) as exc_info:
            ctt.main()

        assert exc_info.value.code == 1
        assert not stamp.exists()

    def test_reused_legacy_v2_stamp_backfills_missing_gps_and_upgrades_stamp(self, tmp_path, monkeypatch):
        """Reproduce el incidente de horus (0001_T..0056_T sin GPS con sello legacy 'v2')."""
        src_dir = tmp_path / "raw"
        dst_dir = tmp_path / "out"
        src_dir.mkdir()
        dst_dir.mkdir()

        for idx in (1, 2, 3):
            stem = f"DJI_20260803120000_000{idx}_T"
            _make_dji_thermal_jpeg(src_dir / f"{stem}.JPG", lat=6.26 + idx * 0.001)
            # 0001 y 0002 sin GPS/EXIF (simulan timeout previo de _copy_exif_best_effort)
            _make_float32_tif(
                dst_dir / f"{stem}.tif",
                with_gps=(idx == 3),
                with_core_exif=(idx == 3),
            )

        healthy_tif = dst_dir / "DJI_20260803120000_0003_T.tif"
        healthy_mtime_before = healthy_tif.stat().st_mtime_ns
        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2\n", encoding="utf-8")

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 1)
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_dir), str(dst_dir)])

        written_files: list[str] = []
        real_copy = ctt._copy_exif_batch

        def _spy_copy(sdir, targets_by_ext):
            for paths in targets_by_ext.values():
                written_files.extend(os.path.basename(p) for p in paths)
            return real_copy(sdir, targets_by_ext)

        monkeypatch.setattr(ctt, "_copy_exif_batch", _spy_copy)

        ctt.main()

        assert sorted(written_files) == [
            "DJI_20260803120000_0001_T.tif",
            "DJI_20260803120000_0002_T.tif",
        ]
        assert healthy_tif.stat().st_mtime_ns == healthy_mtime_before
        assert stamp.read_text(encoding="utf-8").strip() == "v2-verified"
        tifs = sorted(str(p) for p in dst_dir.glob("*.tif"))
        tags = read_exif_tags_batch(tifs, ["GPSLatitude", "GPSLongitude", "RtkFlag"])
        for p in tifs:
            ex = tags[os.path.normpath(p)]
            assert has_gps_coords(ex), f"Falta GPS tras backfill en {p}"
            assert int(ex["RtkFlag"]) == 50

    def test_legacy_v2_stamp_on_healthy_cache_does_zero_writes_and_upgrades_stamp(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "raw"
        dst_dir = tmp_path / "out"
        src_dir.mkdir()
        dst_dir.mkdir()

        mtimes_before: dict[str, int] = {}
        for idx in (1, 2, 3):
            stem = f"DJI_20260803120000_000{idx}_T"
            _make_dji_thermal_jpeg(src_dir / f"{stem}.JPG", lat=6.26 + idx * 0.001)
            tif = _make_float32_tif(dst_dir / f"{stem}.tif", with_gps=True, with_core_exif=True)
            mtimes_before[tif.name] = tif.stat().st_mtime_ns

        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2\n", encoding="utf-8")

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 1)
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_dir), str(dst_dir)])

        write_cmds: list[list[str]] = []
        real_run = subprocess.run

        def _spy_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "exiftool" and ("-tagsfromfile" in cmd or "-overwrite_original" in cmd):
                write_cmds.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(ctt.subprocess, "run", _spy_run)

        ctt.main()

        assert write_cmds == []
        for name, mt in mtimes_before.items():
            assert (dst_dir / name).stat().st_mtime_ns == mt
        assert stamp.read_text(encoding="utf-8") == "v2-verified\n"

    def test_post_copy_verification_catches_silent_rc0_gps_loss(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "raw"
        dst_dir = tmp_path / "out"
        src_dir.mkdir()
        _make_dji_thermal_jpeg(src_dir / "DJI_20260803120000_0001_T.JPG", with_gps=True)

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 1)
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_dir), str(dst_dir)])

        real_run = subprocess.run

        def _silent_noop_write(cmd, *args, **kwargs):
            if cmd and cmd[0] == "exiftool" and "-tagsfromfile" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(ctt.subprocess, "run", _silent_noop_write)

        with pytest.raises(SystemExit) as exc_info:
            ctt.main()

        assert exc_info.value.code == 1
        assert not (dst_dir / ".rtk_xmp_v2").exists()

    def test_find_incomplete_exif_tiffs_total_loss_and_tagless_dataset(self):
        # 1. Pérdida total en dst (0/3) donde SOLO el frame del medio tiene GPS en src:
        #    verifica que NO depende de heurística frágil primero/último.
        pairs = [
            ("/raw/f1.JPG", "/out/f1.tif"),
            ("/raw/f2.JPG", "/out/f2.tif"),
            ("/raw/f3.JPG", "/out/f3.tif"),
        ]
        exif_db = {
            "/out/f1.tif": {"Make": "DJI"},
            "/out/f2.tif": {"Make": "DJI"},
            "/out/f3.tif": {"Make": "DJI"},
            "/raw/f1.JPG": {"Make": "DJI"},
            "/raw/f2.JPG": {"Make": "DJI", "GPSLatitude": 6.26, "GPSLongitude": -75.59},
            "/raw/f3.JPG": {"Make": "DJI"},
        }

        def _fake_run(cmd, **kwargs):
            paths = kwargs["input"].splitlines()
            out = [dict(exif_db.get(p, {}), SourceFile=p) for p in paths]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

        res = ctt.find_incomplete_exif_tiffs(pairs, run_fn=_fake_run)
        assert res == [("/raw/f2.JPG", "/out/f2.tif")]

        # 2. Dataset genuinamente sin GPS ni tags base en dst ni en src -> 0 pendientes
        empty_db = {p: {} for pair in pairs for p in pair}

        def _fake_run_empty(cmd, **kwargs):
            paths = kwargs["input"].splitlines()
            out = [dict(empty_db.get(p, {}), SourceFile=p) for p in paths]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

        assert ctt.find_incomplete_exif_tiffs(pairs, run_fn=_fake_run_empty) == []

        # 3. Todos los dst completos (GPS + core) -> 0 lecturas sobre src
        seen_paths: list[str] = []
        full_db = {
            "/out/f1.tif": {"Make": "DJI", "GPSLatitude": 6.26, "GPSLongitude": -75.59},
            "/out/f2.tif": {"Make": "DJI", "GPSLatitude": 6.27, "GPSLongitude": -75.58},
        }

        def _fake_run_full(cmd, **kwargs):
            paths = kwargs["input"].splitlines()
            seen_paths.extend(paths)
            out = [dict(full_db.get(p, {}), SourceFile=p) for p in paths]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

        assert ctt.find_incomplete_exif_tiffs(pairs[:2], run_fn=_fake_run_full) == []
        assert seen_paths == ["/out/f1.tif", "/out/f2.tif"]

    def test_remove_stamp_ignores_missing_but_propagates_other_oserror(self, tmp_path):
        missing = tmp_path / "nonexistent_stamp"
        ctt.remove_stamp(str(missing))  # No-op en FileNotFoundError

        as_dir = tmp_path / "stamp_dir"
        as_dir.mkdir()
        with pytest.raises(OSError):
            ctt.remove_stamp(str(as_dir))

    def test_reused_verified_cache_partial_gap_backfills_only_missing_and_complete_does_zero_writes(
        self, tmp_path, monkeypatch
    ):
        src_dir = tmp_path / "raw"
        dst_dir = tmp_path / "out"
        src_dir.mkdir()
        dst_dir.mkdir()

        for idx in (1, 2, 3):
            stem = f"DJI_20260803120000_000{idx}_T"
            _make_dji_thermal_jpeg(src_dir / f"{stem}.JPG", lat=6.26 + idx * 0.001)
            _make_float32_tif(dst_dir / f"{stem}.tif", with_gps=(idx != 2), with_core_exif=True)

        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2-verified\n", encoding="utf-8")

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 1)
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_dir), str(dst_dir)])

        write_targets: list[list[str]] = []
        real_copy = ctt._copy_exif_batch

        def _spy_copy(sdir, targets_by_ext):
            for paths in targets_by_ext.values():
                write_targets.append(list(paths))
            return real_copy(sdir, targets_by_ext)

        monkeypatch.setattr(ctt, "_copy_exif_batch", _spy_copy)

        # Primera pasada: solo el archivo 0002 carece de GPS -> solo ese se backfillea
        ctt.main()
        assert len(write_targets) == 1
        assert [os.path.basename(p) for p in write_targets[0]] == ["DJI_20260803120000_0002_T.tif"]
        tags = read_exif_tags_batch([str(dst_dir / "DJI_20260803120000_0002_T.tif")], ["GPSLatitude", "GPSLongitude"])
        assert has_gps_coords(tags[os.path.normpath(str(dst_dir / "DJI_20260803120000_0002_T.tif"))])

        # Segunda pasada con caché ya completo y v2-verified: 0 escrituras exiftool
        write_targets.clear()
        ctt.main()
        assert write_targets == []


# ── 3. denoise_thermal_frames.py ────────────────────────────────────────────


class TestDenoiseThermalFramesExif:
    def test_copies_gps_xmp_and_writes_verified_stamp(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "thermal_sdk"
        dst_dir = tmp_path / "thermal_denoised"
        src_dir.mkdir()
        for idx in (1, 2):
            _make_float32_tif(src_dir / f"DJI_000{idx}_T.tif", lat=6.27 + idx * 0.001)

        monkeypatch.setattr(dtf, "THERMAL_DIR", str(src_dir))
        monkeypatch.setattr(dtf, "THERMAL_DENOISE_DIR", str(dst_dir))

        dtf.main()

        stamp = dst_dir / ".rtk_xmp_v2"
        assert stamp.read_text(encoding="utf-8").strip() == "v2-verified"
        out_tifs = sorted(str(p) for p in dst_dir.glob("*.tif"))
        assert len(out_tifs) == 2
        tags = read_exif_tags_batch(out_tifs, ["GPSLatitude", "GPSLongitude", "RtkFlag", "Make", "Model"])
        for p in out_tifs:
            ex = tags[os.path.normpath(p)]
            assert has_gps_coords(ex)
            assert int(ex["RtkFlag"]) == 50
            assert ex["Make"] == "DJI"

    def test_exiftool_failure_exits_1_and_removes_stale_stamp(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "thermal_sdk"
        dst_dir = tmp_path / "thermal_denoised"
        src_dir.mkdir()
        dst_dir.mkdir()
        _make_float32_tif(src_dir / "DJI_0001_T.tif")
        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2-verified\n", encoding="utf-8")

        monkeypatch.setattr(dtf, "THERMAL_DIR", str(src_dir))
        monkeypatch.setattr(dtf, "THERMAL_DENOISE_DIR", str(dst_dir))

        def _fail_run(cmd, *args, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "exiftool write error")

        monkeypatch.setattr(dtf.subprocess, "run", _fail_run)

        with pytest.raises(SystemExit) as exc_info:
            dtf.main()

        assert exc_info.value.code == 1
        assert not stamp.exists()

    def test_reused_incomplete_cache_and_corrupt_tiff_recovered(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "thermal_sdk"
        dst_dir = tmp_path / "thermal_denoised"
        src_dir.mkdir()
        dst_dir.mkdir()

        for idx in (1, 2, 3):
            _make_float32_tif(src_dir / f"DJI_000{idx}_T.tif", lat=6.28 + idx * 0.001)

        # 0001 con GPS, 0002 sin GPS, 0003 corrupto/truncado
        _make_float32_tif(dst_dir / "DJI_0001_T.tif", with_gps=True)
        _make_float32_tif(dst_dir / "DJI_0002_T.tif", with_gps=False, with_core_exif=False)
        (dst_dir / "DJI_0003_T.tif").write_bytes(b"corrupt-truncated-tiff")
        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2-verified\n", encoding="utf-8")

        monkeypatch.setattr(dtf, "THERMAL_DIR", str(src_dir))
        monkeypatch.setattr(dtf, "THERMAL_DENOISE_DIR", str(dst_dir))

        dtf.main()

        assert stamp.read_text(encoding="utf-8").strip() == "v2-verified"
        out_tifs = sorted(str(p) for p in dst_dir.glob("*.tif"))
        assert len(out_tifs) == 3
        tags = read_exif_tags_batch(out_tifs, ["GPSLatitude", "GPSLongitude", "RtkFlag"])
        for p in out_tifs:
            ex = tags[os.path.normpath(p)]
            assert has_gps_coords(ex), f"Falta GPS en {p}"
            assert int(ex["RtkFlag"]) == 50

        # También verifica backfill con sello legacy 'v2'
        _make_float32_tif(dst_dir / "DJI_0001_T.tif", with_gps=False, with_core_exif=False)
        stamp.write_text("v2\n", encoding="utf-8")
        dtf.main()
        assert stamp.read_text(encoding="utf-8").strip() == "v2-verified"
        tags2 = read_exif_tags_batch([str(dst_dir / "DJI_0001_T.tif")], ["GPSLatitude", "GPSLongitude"])
        assert has_gps_coords(tags2[os.path.normpath(str(dst_dir / "DJI_0001_T.tif"))])

    def test_legacy_v2_stamp_on_healthy_cache_does_zero_writes_and_upgrades_stamp(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "thermal_sdk"
        dst_dir = tmp_path / "thermal_denoised"
        src_dir.mkdir()
        dst_dir.mkdir()

        mtimes_before: dict[str, int] = {}
        for idx in (1, 2, 3):
            _make_float32_tif(src_dir / f"DJI_000{idx}_T.tif", lat=6.28 + idx * 0.001)
            tif = _make_float32_tif(dst_dir / f"DJI_000{idx}_T.tif", lat=6.28 + idx * 0.001)
            mtimes_before[tif.name] = tif.stat().st_mtime_ns

        stamp = dst_dir / ".rtk_xmp_v2"
        stamp.write_text("v2\n", encoding="utf-8")

        monkeypatch.setattr(dtf, "THERMAL_DIR", str(src_dir))
        monkeypatch.setattr(dtf, "THERMAL_DENOISE_DIR", str(dst_dir))

        write_cmds: list[list[str]] = []
        real_run = subprocess.run

        def _spy_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "exiftool" and ("-tagsfromfile" in cmd or "-overwrite_original" in cmd):
                write_cmds.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(dtf.subprocess, "run", _spy_run)

        dtf.main()

        assert write_cmds == []
        for name, mt in mtimes_before.items():
            assert (dst_dir / name).stat().st_mtime_ns == mt
        assert stamp.read_text(encoding="utf-8") == "v2-verified\n"

    def test_post_copy_verification_catches_silent_rc0_gps_loss(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "thermal_sdk"
        dst_dir = tmp_path / "thermal_denoised"
        src_dir.mkdir()
        _make_float32_tif(src_dir / "DJI_0001_T.tif", with_gps=True)

        monkeypatch.setattr(dtf, "THERMAL_DIR", str(src_dir))
        monkeypatch.setattr(dtf, "THERMAL_DENOISE_DIR", str(dst_dir))

        real_run = subprocess.run

        def _silent_noop_write(cmd, *args, **kwargs):
            if cmd and cmd[0] == "exiftool" and "-tagsfromfile" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(dtf.subprocess, "run", _silent_noop_write)

        with pytest.raises(SystemExit) as exc_info:
            dtf.main()

        assert exc_info.value.code == 1
        assert not (dst_dir / ".rtk_xmp_v2").exists()


# ── 4. prepare_thermal_native_odm.py ────────────────────────────────────────


class TestPrepareThermalNativeOdmGpsDefense:
    def test_dji_dirp_recovers_missing_gps_from_data_thermal_and_marks_purgado_on_zero_new(
        self, tmp_path, monkeypatch, capsys
    ):
        data_thermal = tmp_path / "data" / "termica_mosaico"
        src_dir = tmp_path / "preprocessing" / "thermal_dji_sdk"
        out_dir = tmp_path / "processing" / "thermal_native_odm"
        images_dir = out_dir / "images"
        geo_txt = out_dir / "geo.txt"
        seed_path = out_dir / ".raptor_camera_seed.json"
        meta_path = out_dir / ".raptor_thermal_meta.json"
        data_thermal.mkdir(parents=True)
        src_dir.mkdir(parents=True)
        images_dir.mkdir(parents=True)

        src_files: list[str] = []
        prev_sigs: dict[str, list[int] | None] = {}
        for idx in (1, 2, 3):
            stem = f"DJI_20260803120000_000{idx}_T"
            # Crudos en DATA_THERMAL todos con GPS válido
            _make_dji_thermal_jpeg(data_thermal / f"{stem}.JPG", lat=6.26 + idx * 0.001)
            # Intermedios: 0001 y 0002 llegaron sin GPS (simulando pérdida previa)
            src_tif = _make_float32_tif(
                src_dir / f"{stem}.tif",
                with_gps=(idx == 3),
                with_core_exif=(idx == 3),
            )
            src_files.append(str(src_tif))
            prev_sigs[src_tif.name] = ptno._file_sig(str(src_tif))
            # Pre-poblar images/ para forzar nuevas == 0
            k100 = np.full((24, 32), 29500, dtype=np.uint16)
            ds = gdal.GetDriverByName("GTiff").Create(str(images_dir / src_tif.name), 32, 24, 1, gdal.GDT_UInt16)
            ds.GetRasterBand(1).WriteArray(k100)
            ds = None

        # Simular artefactos previos de ODM para comprobar que .raptor_purgado se crea aun con nuevas == 0
        (out_dir / "opensfm").mkdir()
        (out_dir / ".raptor_odm_ok").write_text("ok\n", encoding="utf-8")

        prev_meta = {
            "schema": 1,
            "backend": "dji_dirp",
            "k100_floor": ptno.THERMAL_K100_MIN,
            "source_signatures": prev_sigs,
        }

        monkeypatch.setattr(ptno, "DATA_THERMAL", str(data_thermal))
        monkeypatch.setattr(ptno, "SRC_RAW", str(src_dir))
        monkeypatch.setattr(ptno, "NPROCS", 1)

        ptno._prepare_dji_dirp(
            str(src_dir),
            src_files,
            prev_meta,
            str(out_dir),
            str(images_dir),
            str(geo_txt),
            str(seed_path),
            str(meta_path),
        )

        # Todas las 3 imágenes recuperadas en geo.txt y meta sin falsa alarma O(N²)
        out = capsys.readouterr().out
        assert "O(N²)" not in out
        geo_lines = geo_txt.read_text(encoding="utf-8").strip().splitlines()
        assert len(geo_lines) == 4  # EPSG:4326 + 3 fotos
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["gps_count"] == 3
        assert (out_dir / ".raptor_purgado").is_file()
        assert not (out_dir / ".raptor_odm_ok").exists()

    def test_dji_dirp_invalidates_odm_before_recovery_writes_on_crash(self, tmp_path, monkeypatch):
        """Should fix #2: si la recuperación falla a mitad, .raptor_odm_ok ya se borró y .raptor_purgado ya existe."""
        data_thermal = tmp_path / "data" / "termica_mosaico"
        src_dir = tmp_path / "preprocessing" / "thermal_dji_sdk"
        out_dir = tmp_path / "processing" / "thermal_native_odm"
        images_dir = out_dir / "images"
        data_thermal.mkdir(parents=True)
        src_dir.mkdir(parents=True)
        images_dir.mkdir(parents=True)

        src_files: list[str] = []
        prev_sigs: dict[str, list[int] | None] = {}
        for idx in (1, 2):
            stem = f"DJI_20260803120000_000{idx}_T"
            _make_dji_thermal_jpeg(data_thermal / f"{stem}.JPG", lat=6.26 + idx * 0.001)
            src_tif = _make_float32_tif(
                src_dir / f"{stem}.tif",
                with_gps=(idx == 2),
                with_core_exif=(idx == 2),
            )
            src_files.append(str(src_tif))
            prev_sigs[src_tif.name] = ptno._file_sig(str(src_tif))
            k100 = np.full((24, 32), 29500, dtype=np.uint16)
            ds = gdal.GetDriverByName("GTiff").Create(str(images_dir / src_tif.name), 32, 24, 1, gdal.GDT_UInt16)
            ds.GetRasterBand(1).WriteArray(k100)
            ds = None

        (out_dir / "opensfm").mkdir()
        (out_dir / ".raptor_odm_ok").write_text("ok\n", encoding="utf-8")
        prev_meta = {
            "schema": 1,
            "backend": "dji_dirp",
            "k100_floor": ptno.THERMAL_K100_MIN,
            "source_signatures": prev_sigs,
        }

        monkeypatch.setattr(ptno, "DATA_THERMAL", str(data_thermal))
        monkeypatch.setattr(ptno, "SRC_RAW", str(src_dir))
        monkeypatch.setattr(ptno, "NPROCS", 1)

        real_batch = ptno.run_exiftool_batch

        def _crash_on_recovery(cmd_prefix, targets, **kwargs):
            if "recuperación" in kwargs.get("label", ""):
                raise RuntimeError("simulated crash during recovery")
            return real_batch(cmd_prefix, targets, **kwargs)

        monkeypatch.setattr(ptno, "run_exiftool_batch", _crash_on_recovery)

        with pytest.raises(SystemExit) as exc_info:
            ptno._prepare_dji_dirp(
                str(src_dir),
                src_files,
                prev_meta,
                str(out_dir),
                str(images_dir),
                str(out_dir / "geo.txt"),
                str(out_dir / ".raptor_camera_seed.json"),
                str(out_dir / ".raptor_thermal_meta.json"),
            )

        assert exc_info.value.code == 1
        assert not (out_dir / ".raptor_odm_ok").exists()
        assert (out_dir / ".raptor_purgado").is_file()

    def test_legitimate_partial_gps_pipeline_rerun_does_zero_writes_and_preserves_odm_ok(
        self, tmp_path, monkeypatch, capsys
    ):
        """Must fix #1: GPS parcial legítimo en crudos no reescribe TIFFs ni invalida .raptor_odm_ok en corrida 2."""
        data_thermal = tmp_path / "data" / "termica_mosaico"
        sdk_dir = tmp_path / "preprocessing" / "thermal_dji_sdk"
        denoise_dir = tmp_path / "preprocessing" / "thermal_dji_sdk_denoised"
        out_dir = tmp_path / "processing" / "thermal_native_odm"
        images_dir = out_dir / "images"
        geo_txt = out_dir / "geo.txt"
        seed_path = out_dir / ".raptor_camera_seed.json"
        meta_path = out_dir / ".raptor_thermal_meta.json"
        data_thermal.mkdir(parents=True)

        # 2 crudos con GPS + 1 crudo legítimamente sin GPS (con Make/Model)
        _make_dji_thermal_jpeg(data_thermal / "DJI_20260803120000_0001_T.JPG", with_gps=True, lat=6.261, lon=-75.591)
        _make_dji_thermal_jpeg(data_thermal / "DJI_20260803120000_0002_T.JPG", with_gps=True, lat=6.262, lon=-75.592)
        _make_dji_thermal_jpeg(data_thermal / "DJI_20260803120000_0003_T.JPG", with_gps=False)

        _install_fake_dji_irp(tmp_path, monkeypatch)
        monkeypatch.setenv("THERMAL_BACKEND", "dji_dirp")
        monkeypatch.setattr(ctt, "NPROCS", 1)
        monkeypatch.setattr(dtf, "THERMAL_DIR", str(sdk_dir))
        monkeypatch.setattr(dtf, "THERMAL_DENOISE_DIR", str(denoise_dir))
        monkeypatch.setattr(ptno, "DATA_THERMAL", str(data_thermal))
        monkeypatch.setattr(ptno, "SRC_DENOISED", str(denoise_dir))
        monkeypatch.setattr(ptno, "SRC_RAW", str(sdk_dir))
        monkeypatch.setattr(ptno, "NPROCS", 1)

        # ── Corrida 1: convert -> denoise -> prepare ──
        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(data_thermal), str(sdk_dir)])
        ctt.main()
        dtf.main()
        denoise_files = sorted(str(p) for p in denoise_dir.glob("*.tif"))
        ptno._prepare_dji_dirp(
            str(denoise_dir),
            denoise_files,
            {},
            str(out_dir),
            str(images_dir),
            str(geo_txt),
            str(seed_path),
            str(meta_path),
        )
        run1_out = capsys.readouterr().out
        assert "1/3 imágenes térmicas sin GPS" in run1_out
        assert "O(N²)" in run1_out

        # Simular ODM completado exitosamente tras Corrida 1
        (out_dir / "opensfm").mkdir()
        (out_dir / ".raptor_odm_ok").write_text("ok\n", encoding="utf-8")
        prev_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert prev_meta["gps_count"] == 2

        sdk_mtimes_before = {p.name: p.stat().st_mtime_ns for p in sdk_dir.glob("*.tif")}
        denoise_mtimes_before = {p.name: p.stat().st_mtime_ns for p in denoise_dir.glob("*.tif")}

        # ── Corrida 2: convert -> denoise -> prepare ──
        convert_writes: list[list[str]] = []
        denoise_writes: list[list[str]] = []
        real_run = subprocess.run

        def _make_spy(bucket: list[list[str]]):
            def _spy(cmd, *args, **kwargs):
                if cmd and cmd[0] == "exiftool" and ("-tagsfromfile" in cmd or "-overwrite_original" in cmd):
                    bucket.append(list(cmd))
                return real_run(cmd, *args, **kwargs)

            return _spy

        monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(data_thermal), str(sdk_dir)])
        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "run", _make_spy(convert_writes))
            ctt.main()

        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "run", _make_spy(denoise_writes))
            dtf.main()

        ptno._prepare_dji_dirp(
            str(denoise_dir),
            denoise_files,
            prev_meta,
            str(out_dir),
            str(images_dir),
            str(geo_txt),
            str(seed_path),
            str(meta_path),
        )
        run2_out = capsys.readouterr().out

        assert convert_writes == []
        assert denoise_writes == []
        assert {p.name: p.stat().st_mtime_ns for p in sdk_dir.glob("*.tif")} == sdk_mtimes_before
        assert {p.name: p.stat().st_mtime_ns for p in denoise_dir.glob("*.tif")} == denoise_mtimes_before
        assert "0 TIFF re-encodeados nuevos, 3 ya existentes reutilizados" in run2_out
        assert (out_dir / ".raptor_odm_ok").is_file()
        assert not (out_dir / ".raptor_purgado").exists()

    def test_dji_dirp_exits_1_when_gps_still_missing_after_recovery(self, tmp_path, monkeypatch):
        data_thermal = tmp_path / "data" / "termica_mosaico"
        src_dir = tmp_path / "preprocessing" / "thermal_dji_sdk"
        out_dir = tmp_path / "processing" / "thermal_native_odm"
        images_dir = out_dir / "images"
        data_thermal.mkdir(parents=True)
        src_dir.mkdir(parents=True)

        _make_dji_thermal_jpeg(data_thermal / "DJI_0001_T.JPG", with_gps=True)
        src_tif = _make_float32_tif(src_dir / "DJI_0001_T.tif", with_gps=False, with_core_exif=False)

        monkeypatch.setattr(ptno, "DATA_THERMAL", str(data_thermal))
        monkeypatch.setattr(ptno, "SRC_RAW", str(src_dir))
        monkeypatch.setattr(ptno, "NPROCS", 1)

        real_batch = ptno.run_exiftool_batch

        def _noop_on_recovery(cmd_prefix, targets, **kwargs):
            if "recuperación" in kwargs.get("label", ""):
                return  # Simula que exiftool no escribió GPS
            return real_batch(cmd_prefix, targets, **kwargs)

        monkeypatch.setattr(ptno, "run_exiftool_batch", _noop_on_recovery)

        with pytest.raises(SystemExit) as exc_info:
            ptno._prepare_dji_dirp(
                str(src_dir),
                [str(src_tif)],
                {},
                str(out_dir),
                str(images_dir),
                str(out_dir / "geo.txt"),
                str(out_dir / ".raptor_camera_seed.json"),
                str(out_dir / ".raptor_thermal_meta.json"),
            )

        assert exc_info.value.code == 1

    def test_dji_dirp_exits_1_when_exiftool_tagging_fails(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "preprocessing" / "thermal_dji_sdk"
        out_dir = tmp_path / "processing" / "thermal_native_odm"
        images_dir = out_dir / "images"
        src_dir.mkdir(parents=True)

        src_tif = _make_float32_tif(src_dir / "DJI_0001_T.tif", with_gps=True)
        monkeypatch.setattr(ptno, "DATA_THERMAL", str(tmp_path / "nonexistent_raw"))
        monkeypatch.setattr(ptno, "SRC_RAW", str(src_dir))
        monkeypatch.setattr(ptno, "NPROCS", 1)

        def _fail_batch(*_args, **_kwargs):
            raise RuntimeError("simulated persistent exiftool failure")

        monkeypatch.setattr(ptno, "run_exiftool_batch", _fail_batch)

        with pytest.raises(SystemExit) as exc_info:
            ptno._prepare_dji_dirp(
                str(src_dir),
                [str(src_tif)],
                {},
                str(out_dir),
                str(images_dir),
                str(out_dir / "geo.txt"),
                str(out_dir / ".raptor_camera_seed.json"),
                str(out_dir / ".raptor_thermal_meta.json"),
            )

        assert exc_info.value.code == 1

    def test_radiometric_tiff_exits_1_on_unexpected_gps_loss(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "data" / "termica_mosaico"
        out_dir = tmp_path / "processing" / "thermal_native_odm"
        images_dir = out_dir / "images"
        src_dir.mkdir(parents=True)

        src_tif = _make_float32_tif(src_dir / "frame_001.tif", with_gps=True, temp_c=23.0)
        monkeypatch.setattr(ptno, "NPROCS", 1)
        # No-op en etiquetado exiftool => el dst uint16 recién creado por GDAL pierde GPS respecto al src
        monkeypatch.setattr(ptno, "run_exiftool_batch", lambda *_a, **_kw: None)

        with pytest.raises(SystemExit) as exc_info:
            ptno._prepare_radiometric_tiff(
                str(src_dir),
                [str(src_tif)],
                {},
                str(out_dir),
                str(images_dir),
                str(out_dir / "geo.txt"),
                str(out_dir / ".raptor_camera_seed.json"),
                str(out_dir / ".raptor_thermal_meta.json"),
            )

        assert exc_info.value.code == 1


# ── 5. odm_staging.escribir_geo_txt partial GPS O(N²) warning ───────────────


class TestEscribirGeoTxtPartialGpsWarning:
    def test_partial_gps_prints_explicit_on2_all_pairs_warning(self, tmp_path, monkeypatch, capsys):
        registros = {
            "a.tif": {"GPSLatitude": 6.4, "GPSLongitude": -75.3},
            "b.tif": {"GPSLatitude": 6.401, "GPSLongitude": -75.301},
            "c.tif": {"GPSLatitude": 6.402, "GPSLongitude": -75.302},
            "d.tif": {},
            "e.tif": {},
        }

        def _fake_run(cmd, **kwargs):
            rutas = kwargs["input"].strip().splitlines()
            salida = [dict(registros.get(os.path.basename(p), {}), SourceFile=p) for p in rutas]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(salida), "")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        geo = tmp_path / "geo.txt"
        con_gps, sin_gps = escribir_geo_txt([f"/x/{k}" for k in registros], str(geo), 1, etiqueta="imágenes térmicas")

        assert (con_gps, sin_gps) == (3, 2)
        out = capsys.readouterr().out
        # N=5 -> 5*4//2 = 10 pares
        assert "2/5" in out
        assert "O(N²)" in out
        assert "all-pairs" in out
        assert "10 pares" in out

    def test_zero_gps_keeps_concise_warning_without_on2(self, tmp_path, monkeypatch, capsys):
        def _fake_run(cmd, **kwargs):
            rutas = kwargs["input"].strip().splitlines()
            salida = [{"SourceFile": p} for p in rutas]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(salida), "")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        geo = tmp_path / "geo.txt"
        con_gps, sin_gps = escribir_geo_txt(["/x/a.tif", "/x/b.tif"], str(geo), 1, etiqueta="imágenes térmicas")

        assert (con_gps, sin_gps) == (0, 2)
        out = capsys.readouterr().out
        assert "2 imágenes térmicas sin GPS (omitidos de geo.txt)" in out
        assert "O(N²)" not in out
