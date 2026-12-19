"""Pruebas unitarias y de integración para Ola 2B:
- Clasificación térmica basada en encabezado con caché acotada en ``webapp/main.py``.
- Resolución dinámica de ``pixel_pitch_um`` en ``scripts/thermal_triage_level0.py``.
"""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import struct

import numpy as np
import pytest

from core import thermal_sensors


def _make_flir_app1_jpeg(width: int = 336, height: int = 256, extra_pad: int = 0) -> bytes:
    """Construye un JPEG mínimo con marcador APP1 ``FLIR\\0`` y SOF0."""
    flir_payload = b"FLIR\x00\x01\x00\x00" + b"FFF\x00" + (b"\x00" * (16 + extra_pad))
    app1 = b"\xff\xe1" + struct.pack(">H", len(flir_payload) + 2) + flir_payload
    # SOF0: precision=8, height, width, components=3 + 3 component specs (3 bytes each)
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xff\xd8" + app1 + sof0 + b"\xff\xda\x00\x02\xff\xd9"


def _make_plain_rgb_jpeg(width: int = 4000, height: int = 3000) -> bytes:
    """Construye un JPEG RGB estándar mínimo (sin APP1 FLIR ni metadata térmica)."""
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xff\xd8" + sof0 + b"\xff\xda\x00\x02\xff\xd9"


def _make_radiometric_float32_tiff(path: Path, width: int = 336, height: int = 256) -> None:
    """Escribe un TIFF clásico 1-banda Float32 (SampleFormat=3, BitsPerSample=32)."""
    # Header little-endian TIFF (8 bytes) + IFD0 en offset 8
    entries = [
        (256, 4, 1, width),  # ImageWidth (LONG)
        (257, 4, 1, height),  # ImageLength (LONG)
        (258, 3, 1, 32),  # BitsPerSample (SHORT)
        (277, 3, 1, 1),  # SamplesPerPixel (SHORT)
        (339, 3, 1, 3),  # SampleFormat=3 (IEEE floating point)
    ]
    buf = bytearray(b"II" + struct.pack("<HI", 42, 8))
    buf += struct.pack("<H", len(entries))
    for tag, typ, count, val in entries:
        buf += struct.pack("<HHII", tag, typ, count, val)
    buf += struct.pack("<I", 0)  # next IFD offset = 0
    path.write_bytes(bytes(buf))


@pytest.fixture
def webapp_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RAPTOR_RUNS_ROOT", str(tmp_path / "runs"))
    monkeypatch.delenv("EXPORT_HOST_DIR", raising=False)
    import_root = tmp_path / "import_root"
    import_root.mkdir()
    monkeypatch.setenv("IMPORT_HOST_DIR", str(import_root))
    monkeypatch.setenv("IMPORT_MOUNT", str(import_root))
    monkeypatch.delenv("RAPTOR_THERMAL_NON_DIRP", raising=False)

    from fastapi.testclient import TestClient
    from core import scan

    importlib.reload(scan)
    from webapp import main as M

    importlib.reload(M)
    M._state = None
    M._THERMAL_HEADER_CACHE.clear()
    return TestClient(M.app), M, tmp_path / "runs", import_root


class TestWebappThermalClassification:
    def test_classify_files_detects_flir_rjpeg_and_radiometric_tiff_and_excludes_masks(self, webapp_env, tmp_path):
        _c, M, _runs, _import_root = webapp_env
        d = tmp_path / "mix"
        d.mkdir()

        (d / "DJI_0001.jpg").write_bytes(_make_flir_app1_jpeg())
        _make_radiometric_float32_tiff(d / "IMG_0001.tif")
        (d / "DJI_0002.JPG").write_bytes(_make_plain_rgb_jpeg())
        (d / "DJI_0003_V.JPG").write_bytes(_make_plain_rgb_jpeg())
        (d / "DJI_0003_T.JPG").write_bytes(b"legacy_dirp_placeholder")
        (d / "DJI_0003_mask.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        names = [
            "DJI_0001.jpg",
            "IMG_0001.tif",
            "DJI_0002.JPG",
            "DJI_0003_V.JPG",
            "DJI_0003_T.JPG",
            "DJI_0003_mask.png",
        ]
        counts = M.classify_files(names, base_dir=d)

        assert counts["thermal"] == 3, counts
        assert counts["rgb"] == 2, counts
        assert counts["otros"] == 1, counts
        assert counts["ms"] == 0
        assert counts["dband"] == 0
        assert counts["total"] == 6

    def test_thermal_header_cache_hits_and_invalidates_on_mtime_or_size(self, webapp_env, tmp_path, monkeypatch):
        _c, M, _runs, _import_root = webapp_env
        d = tmp_path / "cache_test"
        d.mkdir()

        flir_file = d / "DJI_0001.jpg"
        rgb_file = d / "DJI_0002.JPG"
        fast_rgb = d / "DJI_0003_V.JPG"
        fast_th = d / "DJI_0003_T.JPG"
        mask_file = d / "DJI_0003_mask.png"

        flir_file.write_bytes(_make_flir_app1_jpeg())
        rgb_file.write_bytes(_make_plain_rgb_jpeg())
        fast_rgb.write_bytes(b"v")
        fast_th.write_bytes(b"t")
        mask_file.write_bytes(b"m")

        calls: list[str] = []
        orig_is_thermal = thermal_sensors.is_thermal_image

        def spy_is_thermal(p):
            calls.append(os.path.basename(str(p)))
            return orig_is_thermal(p)

        monkeypatch.setattr(thermal_sensors, "is_thermal_image", spy_is_thermal)

        names = ["DJI_0001.jpg", "DJI_0002.JPG", "DJI_0003_V.JPG", "DJI_0003_T.JPG", "DJI_0003_mask.png"]

        # 1ª llamada: solo los archivos ambiguos consultan is_thermal_image (los sufijos rápidos no).
        c1 = M.classify_files(names, base_dir=d)
        assert c1["thermal"] == 2 and c1["rgb"] == 2 and c1["otros"] == 1
        assert sorted(calls) == ["DJI_0001.jpg", "DJI_0002.JPG"]

        # 2ª llamada sin cambios: 100% cache hit, cero llamadas nuevas.
        c2 = M.classify_files(names, base_dir=d)
        assert c2["thermal"] == 2 and c2["rgb"] == 2
        assert len(calls) == 2

        # Cambio de mtime en flir_file → invalida solo esa entrada.
        st = flir_file.stat()
        os.utime(flir_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        M.classify_files(names, base_dir=d)
        assert len(calls) == 3
        assert calls[-1] == "DJI_0001.jpg"

        # Cambio de tamaño (reemplaza contenido FLIR por RGB plano) → invalida y reclasifica.
        flir_file.write_bytes(_make_plain_rgb_jpeg())
        c4 = M.classify_files(names, base_dir=d)
        assert len(calls) == 4
        assert calls[-1] == "DJI_0001.jpg"
        assert c4["thermal"] == 1 and c4["rgb"] == 3

    def test_validate_accepts_flir_without_t_suffix_and_rejects_generic_rgb(self, webapp_env, tmp_path):
        c, M, runs, import_root = webapp_env

        # Carpeta FLIR XT-R sin sufijo _T
        flir_dir = tmp_path / "flir_xtr"
        flir_dir.mkdir()
        (flir_dir / "DJI_0001.jpg").write_bytes(_make_flir_app1_jpeg())
        (flir_dir / "DJI_0002.jpg").write_bytes(_make_flir_app1_jpeg())

        rt_flir = M.classify_files(["DJI_0001.jpg", "DJI_0002.jpg"], base_dir=flir_dir)
        assert rt_flir["thermal"] == 2 and rt_flir["rgb"] == 0
        uploads_flir = {"rgb_thermal": rt_flir, "multispectral": M.classify_files([])}
        assert M._validate("thermal-convert", False, uploads_flir) == []
        assert M._validate("3d", False, uploads_flir) == []

        # Carpeta RGB genérica sin sufijo _T
        rgb_dir = tmp_path / "generic_rgb"
        rgb_dir.mkdir()
        (rgb_dir / "DJI_0001.JPG").write_bytes(_make_plain_rgb_jpeg())
        (rgb_dir / "DJI_0002.JPG").write_bytes(_make_plain_rgb_jpeg())

        rt_rgb = M.classify_files(["DJI_0001.JPG", "DJI_0002.JPG"], base_dir=rgb_dir)
        assert rt_rgb["thermal"] == 0 and rt_rgb["rgb"] == 2
        uploads_rgb = {"rgb_thermal": rt_rgb, "multispectral": M.classify_files([])}
        errs = M._validate("thermal-convert", False, uploads_rgb)
        assert len(errs) == 1
        assert "no hay fotos térmicas" in errs[0].lower()

        # Integración HTTP: import-local (con subcarpeta) + /validate + /status + /import/browse
        sub_flir = import_root / "vuelo_flir" / "100MEDIA"
        sub_flir.mkdir(parents=True)
        (sub_flir / "DJI_0001.jpg").write_bytes(_make_flir_app1_jpeg())

        browse = c.get("/api/import/browse").json()
        entry = next(e for e in browse["entries"] if e["name"] == "vuelo_flir")
        assert entry["hint"]["thermal"] == 1 and entry["hint"]["rgb"] == 0

        imp = c.post(
            "/api/missions/m_flir/import-local",
            data={"kind": "rgb_thermal", "host_path": str(import_root / "vuelo_flir")},
        )
        assert imp.status_code == 200
        assert imp.json()["uploads"]["thermal"] == 1
        assert imp.json()["uploads"]["rgb"] == 0

        st = c.get("/api/missions/m_flir/status").json()
        assert st["uploads"]["rgb_thermal"]["thermal"] == 1
        assert st["uploads"]["rgb_thermal"]["rgb"] == 0

        val = c.post(
            "/api/missions/m_flir/validate",
            data={"mode": "thermal-convert", "has_multispectral": "false"},
        ).json()
        assert val["ok"] is True and val["errors"] == []

        # Misión con RGB genéricos en disco rechazada en /validate
        raw_rgb = runs / "m_rgb" / "raw" / "rgb_thermal"
        raw_rgb.mkdir(parents=True)
        (raw_rgb / "DJI_0001.JPG").write_bytes(_make_plain_rgb_jpeg())
        val_rgb = c.post(
            "/api/missions/m_rgb/validate",
            data={"mode": "thermal-convert", "has_multispectral": "false"},
        ).json()
        assert val_rgb["ok"] is False and len(val_rgb["errors"]) == 1

    def test_rollback_env_var_disables_non_dirp_inspection(self, webapp_env, tmp_path, monkeypatch):
        _c, M, _runs, _import_root = webapp_env
        d = tmp_path / "rollback"
        d.mkdir()
        (d / "DJI_0001.jpg").write_bytes(_make_flir_app1_jpeg())
        _make_radiometric_float32_tiff(d / "IMG_0001.tif")
        (d / "DJI_0002_T.JPG").write_bytes(b"dirp")

        monkeypatch.setenv("RAPTOR_THERMAL_NON_DIRP", "0")
        counts = M.classify_files(["DJI_0001.jpg", "IMG_0001.tif", "DJI_0002_T.JPG"], base_dir=d)
        assert counts["thermal"] == 1
        assert counts["rgb"] == 2


class TestThermalTriagePixelPitch:
    def _write_geotiff(self, path: Path, width: int, height: int, metadata: dict[str, str]) -> None:
        gdal = pytest.importorskip("osgeo.gdal")
        gdal.UseExceptions()
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(str(path), width, height, 1, gdal.GDT_Float32)
        ds.GetRasterBand(1).WriteArray(np.full((height, width), 30.0, dtype=np.float32))
        ds.SetMetadata(metadata)
        ds = None

    def test_dji_flir_xt_336x256_resolves_17um_pixel_pitch(self, tmp_path):
        pytest.importorskip("osgeo")
        from scripts.thermal_triage_level0 import extract_metadata_from_geotiff

        tif_path = tmp_path / "DJI_0001.tif"
        self._write_geotiff(
            tif_path,
            width=336,
            height=256,
            metadata={
                "Make": "DJI",
                "Model": "FLIR",
                "FocalLength": "9.0",
                "GPSLatitude": "6.2442",
                "GPSLongitude": "-75.5812",
                "GPSAltitude": "1800.0",
            },
        )
        meta = extract_metadata_from_geotiff(str(tif_path))
        assert meta["pixel_pitch_um"] == pytest.approx(17.0, abs=1e-6)
        assert meta["focal_px"] == pytest.approx(9000.0 / 17.0, abs=0.05)  # ~529.41 px

    def test_dji_m3t_640x512_preserves_12um_pixel_pitch(self, tmp_path):
        pytest.importorskip("osgeo")
        from scripts.thermal_triage_level0 import extract_metadata_from_geotiff

        tif_m3t = tmp_path / "DJI_0001_T.tif"
        self._write_geotiff(
            tif_m3t,
            width=640,
            height=512,
            metadata={
                "Make": "DJI",
                "Model": "M3T",
                "FocalLength": "9.1",
                "GPSLatitude": "6.2442",
                "GPSLongitude": "-75.5812",
                "GPSAltitude": "1800.0",
            },
        )
        meta_m3t = extract_metadata_from_geotiff(str(tif_m3t))
        assert meta_m3t["pixel_pitch_um"] == pytest.approx(12.0, abs=1e-6)
        assert meta_m3t["focal_px"] == pytest.approx(9100.0 / 12.0, abs=0.05)  # ~758.33 px

        # Sin Make/Model también cae al default 12.0 µm
        tif_default = tmp_path / "DJI_0002_T.tif"
        self._write_geotiff(
            tif_default,
            width=640,
            height=512,
            metadata={
                "FocalLength": "9.1",
                "GPSLatitude": "6.2442",
                "GPSLongitude": "-75.5812",
                "GPSAltitude": "1800.0",
            },
        )
        meta_default = extract_metadata_from_geotiff(str(tif_default))
        assert meta_default["pixel_pitch_um"] == pytest.approx(12.0, abs=1e-6)
        assert meta_default["focal_px"] == pytest.approx(9100.0 / 12.0, abs=0.05)

    def test_calibrated_focal_length_takes_precedence_over_pitch(self, tmp_path):
        pytest.importorskip("osgeo")
        from scripts.thermal_triage_level0 import extract_metadata_from_geotiff

        tif_path = tmp_path / "DJI_0003.tif"
        self._write_geotiff(
            tif_path,
            width=336,
            height=256,
            metadata={
                "Make": "DJI",
                "Model": "FLIR",
                "FocalLength": "9.0",
                "CalibratedFocalLength": "540.25",
                "GPSLatitude": "6.2442",
                "GPSLongitude": "-75.5812",
            },
        )
        meta = extract_metadata_from_geotiff(str(tif_path))
        assert meta["focal_px"] == pytest.approx(540.25, abs=1e-6)
