"""Suite de pruebas para soporte térmico no-DIRP (`flir_rjpeg_native` y `radiometric_tiff`),
invariantes congeladas de `dji_dirp`, paridad exacta de `camera_id` con `ODM_Photo`,
decodificación Planck APP1 FLIR, máscaras nodata y purga completa al cambiar backend.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys

import numpy as np
import pytest

pytest.importorskip("osgeo")
from osgeo import gdal

gdal.UseExceptions()

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO, "scripts")
for _p in (REPO, SCRIPTS_DIR, "/code"):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import convert_thermal_tiff  # noqa: E402
from core.thermal_sensors import (  # noqa: E402
    BACKEND_DJI_DIRP,
    BACKEND_FLIR_RJPEG,
    BACKEND_RADIOMETRIC_TIFF,
    THERMAL_SENSORS_VERSION,
    _decode_raw_thermal_bytes,
    compute_thermal_focal_ratio,
    detect_thermal_backend,
    estimate_thermal_odm_overrides,
    extract_flir_temperature_c,
    inspect_image_thermal,
    is_thermal_image,
    lookup_thermal_sensor_profile,
    predict_odm_camera_id,
    sensor_vals_to_temp,
)
from odm_staging import EXIF_CACHE_SCHEMA, escribir_geo_txt, recolectar_exif  # noqa: E402
import prepare_thermal_native_odm  # noqa: E402
from source_filter import find_sensor_files  # noqa: E402

try:
    from opendm import camera as odm_camera
    from opendm import photo as odm_photo
    from opendm import thermal as odm_thermal

    HAS_OPENDM = True
except ImportError:  # pragma: no cover - fuera del contenedor raptor:latest
    HAS_OPENDM = False

OP69_SAMPLE_DIR = "/home/federicogmz/.cache/agent-scratch/migracion_sov/op69_raptor_thermal"


def _build_fff_app1_segments(
    raw_u16: np.ndarray,
    *,
    include_camera_info: bool = True,
    planck_r1: float = 17096.453125,
    planck_b: float = 1428.0,
    planck_f: float = 1.0,
    planck_o: int = -215,
    planck_r2: float = 0.044205438,
    emissivity: float = 1.0,
    obj_dist_m: float = 20.0,
    refl_temp_c: float = 22.0,
    atm_temp_c: float = 20.0,
    win_temp_c: float = 22.0,
    win_trans: float = 1.0,
    rel_humidity_pct: float = 50.0,
) -> bytes:
    """Construye segmentos JPEG APP1 `FLIR\\0` FFF reales compatibles con ExifTool y ODM."""
    h, w = raw_u16.shape
    raw_hdr = struct.pack(
        "<16H",
        2,  # byte order II
        w,
        h,
        0,
        0,
        0,
        w - 1,
        0,
        h - 1,
        16,
        2,
        2,
        0,
        3,
        0,
        0,
    )
    raw_rec = raw_hdr + np.asarray(raw_u16, dtype="<u2").tobytes()

    records: list[tuple[int, int, bytes]] = [(0x01, 2, raw_rec)]
    if include_camera_info:
        cam = bytearray(0x470)
        struct.pack_into("<HHH", cam, 0x00, 2, w, h)
        struct.pack_into("<II", cam, 0x0C, w - 1, h - 1)
        struct.pack_into("<f", cam, 0x20, emissivity)
        struct.pack_into("<f", cam, 0x24, obj_dist_m)
        struct.pack_into("<f", cam, 0x28, refl_temp_c + 273.15)
        struct.pack_into("<f", cam, 0x2C, atm_temp_c + 273.15)
        struct.pack_into("<f", cam, 0x30, win_temp_c + 273.15)
        struct.pack_into("<f", cam, 0x34, win_trans)
        struct.pack_into("<f", cam, 0x3C, rel_humidity_pct / 100.0)
        struct.pack_into("<fff", cam, 0x58, planck_r1, planck_b, planck_f)
        struct.pack_into("<fffff", cam, 0x70, 0.006569, 0.01262, -0.002276, -0.00667, 1.9)
        struct.pack_into("<i", cam, 0x308, int(planck_o))
        struct.pack_into("<f", cam, 0x30C, planck_r2)
        struct.pack_into("<HH", cam, 0x310, int(raw_u16.min()), int(raw_u16.max()))
        struct.pack_into("<H", cam, 0x338, int(np.median(raw_u16)))
        records.append((0x20, 1, bytes(cam)))

    num_recs = len(records)
    dir_offset = 0x40
    cur_off = dir_offset + num_recs * 0x20
    dir_buf = bytearray()
    payload_buf = bytearray()
    for rec_type, subtype, data in records:
        dir_buf += struct.pack(
            "<HHIIIIIII",
            rec_type,
            subtype,
            0x64,
            1,
            cur_off,
            len(data),
            0,
            0,
            0,
        )
        payload_buf += data
        cur_off += len(data)

    fff_hdr = (
        b"FFF\x00"
        + b"ATAU_RBFO\x00\x00\x00\x00\x00\x00\x00"
        + struct.pack("<IIII", 100, dir_offset, num_recs, 2)
        + b"\x00" * 28
    )
    fff_bytes = bytes(fff_hdr + dir_buf + payload_buf)

    chunk_max = 60000
    chunks = [fff_bytes[i : i + chunk_max] for i in range(0, len(fff_bytes), chunk_max)]
    out = bytearray()
    tot = len(chunks)
    for idx, ch in enumerate(chunks):
        seg_payload = b"FLIR\x00\x01" + bytes([idx, tot - 1]) + ch
        out += b"\xff\xe1" + struct.pack(">H", len(seg_payload) + 2) + seg_payload
    return bytes(out)


def _inject_jpeg_app_segments(jpeg_path: str | Path, app_segments: bytes) -> None:
    """Inserta segmentos APP1 FLIR después de APP0/APP1 Exif/XMP existentes (orden real FLIR)."""
    data = Path(jpeg_path).read_bytes()
    assert data[:2] == b"\xff\xd8"
    pos = 2
    n = len(data)
    while pos + 4 <= n and data[pos] == 0xFF and (0xE0 <= data[pos + 1] <= 0xEF):
        seg_len = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        pos += 2 + seg_len
    Path(jpeg_path).write_bytes(data[:pos] + app_segments + data[pos:])


def _make_flir_rjpeg(
    path: str | Path,
    *,
    w: int = 336,
    h: int = 256,
    make: str = "DJI",
    model: str = "FLIR",
    focal_mm: float = 9.0,
    with_lwir_xmp: bool = True,
    include_camera_info: bool = True,
    lat: float = 6.259781,
    lon: float = -75.589986,
    alt: float = 1751.3,
    rel_alt: float = 249.7,
) -> tuple[str, np.ndarray]:
    """Crea un R-JPEG FLIR sintético completo con RawThermalImage uint16 + Planck."""
    p = str(path)
    mem = gdal.GetDriverByName("MEM").Create("", w, h, 3, gdal.GDT_Byte)
    for b in range(1, 4):
        mem.GetRasterBand(b).WriteArray(np.full((h, w), 120, dtype=np.uint8))
    gdal.GetDriverByName("JPEG").CreateCopy(p, mem)
    mem = None
    aux = f"{p}.aux.xml"
    if os.path.exists(aux):
        os.remove(aux)

    # Gradiente suave de cuentas crudas [2500..3400] (~11°C..29°C con constantes XT-R)
    yy, xx = np.meshgrid(
        np.linspace(0.0, 1.0, h, dtype=np.float64),
        np.linspace(0.0, 1.0, w, dtype=np.float64),
        indexing="ij",
    )
    raw_u16 = np.round(2500.0 + 600.0 * xx + 300.0 * yy).astype(np.uint16)

    cmd = [
        "exiftool",
        "-config",
        os.path.join(SCRIPTS_DIR, "camera_ns.exiftool.config"),
        "-overwrite_original",
        f"-Make={make}",
        f"-Model={model}",
        f"-FocalLength={focal_mm}",
        "-FocalPlaneResolutionUnit=4",
        f"-GPSLatitude={abs(lat)}",
        f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
        f"-GPSLongitude={abs(lon)}",
        f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
        f"-GPSAltitude={alt}",
        "-GPSAltitudeRef=0",
        f"-XMP-drone-dji:AbsoluteAltitude={alt}",
        f"-XMP-drone-dji:RelativeAltitude={rel_alt}",
        "-XMP-drone-dji:GimbalYawDegree=118.3",
        "-XMP-drone-dji:GimbalPitchDegree=-89.9",
        "-XMP-drone-dji:GimbalRollDegree=0.0",
    ]
    if with_lwir_xmp:
        cmd.append("-XMP-Camera:BandName=LWIR")
    cmd.append(p)
    subprocess.run(cmd, check=True, capture_output=True, text=True)

    fff_segs = _build_fff_app1_segments(raw_u16, include_camera_info=include_camera_info)
    _inject_jpeg_app_segments(p, fff_segs)
    return p, raw_u16


def _make_dji_sdk_float32_tif(
    path: str | Path,
    *,
    w: int = 640,
    h: int = 512,
    temp_c: float = 21.55,
    with_focal: bool = True,
) -> str:
    p = str(path)
    arr = np.full((h, w), temp_c, dtype=np.float32)
    arr[0, 0] = 18.25
    arr[-1, -1] = 31.40
    ds = gdal.GetDriverByName("GTiff").Create(p, w, h, 1, gdal.GDT_Float32)
    ds.GetRasterBand(1).WriteArray(arr)
    ds = None

    cmd = [
        "exiftool",
        "-api",
        "Compact=Shorthand",
        "-overwrite_original",
        "-Make=DJI",
        "-Model=M3T",
        "-GPSLatitude=6.2601",
        "-GPSLatitudeRef=N",
        "-GPSLongitude=75.5902",
        "-GPSLongitudeRef=W",
        "-GPSAltitude=1650.0",
        "-XMP-drone-dji:AbsoluteAltitude=1650.0",
        "-XMP-drone-dji:RelativeAltitude=80.0",
        "-XMP-drone-dji:RtkFlag=50",
        "-XMP-drone-dji:RtkStdLon=0.012",
        "-XMP-drone-dji:RtkStdLat=0.011",
        "-XMP-drone-dji:RtkStdHgt=0.025",
        "-XMP-drone-dji:GimbalYawDegree=90.0",
        "-XMP-drone-dji:GimbalPitchDegree=-90.0",
        "-XMP-drone-dji:GimbalRollDegree=0.0",
    ]
    if with_focal:
        cmd.extend(["-FocalLength=9.1", "-FocalLengthIn35mmFormat=40"])
    cmd.append(p)
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return p


def _make_radiometric_float_tif(
    path: str | Path,
    arr: np.ndarray,
    *,
    nodata: float | None = -10000.0,
    with_focal: bool = True,
    with_gps: bool = True,
    make: str = "Workswell",
    model: str = "WIRIS",
    focal_mm: float = 13.0,
) -> str:
    p = str(path)
    h, w = arr.shape
    ds = gdal.GetDriverByName("GTiff").Create(p, w, h, 1, gdal.GDT_Float32)
    band = ds.GetRasterBand(1)
    band.WriteArray(arr.astype(np.float32))
    if nodata is not None:
        band.SetNoDataValue(nodata)
    ds = None

    cmd = [
        "exiftool",
        "-config",
        os.path.join(SCRIPTS_DIR, "camera_ns.exiftool.config"),
        "-overwrite_original",
        "-XMP-Camera:BandName=LWIR",
        "-XMP-drone-dji:RelativeAltitude=120.0",
    ]
    if with_focal:
        cmd.extend([f"-Make={make}", f"-Model={model}", f"-FocalLength={focal_mm}"])
    if with_gps:
        cmd.extend(
            [
                "-GPSLatitude=6.255",
                "-GPSLatitudeRef=N",
                "-GPSLongitude=75.588",
                "-GPSLongitudeRef=W",
                "-GPSAltitude=1700.0",
            ]
        )
    cmd.append(p)
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    return p


def _patch_prepare_dirs(monkeypatch, tmp_path: Path):
    data_th = tmp_path / "data" / "termica_mosaico"
    sdk_raw = tmp_path / "preprocessing" / "thermal_dji_sdk"
    sdk_den = tmp_path / "preprocessing" / "thermal_dji_sdk_denoised"
    out_dir = tmp_path / "processing" / "thermal_native_odm"
    imgs_dir = out_dir / "images"
    geo_txt = out_dir / "geo.txt"

    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(data_th))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(sdk_raw))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_DENOISED", str(sdk_den))
    monkeypatch.setattr(prepare_thermal_native_odm, "OUTPUT_DIR", str(out_dir))
    monkeypatch.setattr(prepare_thermal_native_odm, "IMAGES_DIR", str(imgs_dir))
    monkeypatch.setattr(prepare_thermal_native_odm, "GEO_TXT", str(geo_txt))
    monkeypatch.setattr(prepare_thermal_native_odm, "NPROCS", 1)
    monkeypatch.delenv("THERMAL_BACKEND", raising=False)
    monkeypatch.delenv("RAPTOR_THERMAL_NON_DIRP", raising=False)
    monkeypatch.delenv("RAPTOR_CAMERA_SEED", raising=False)
    monkeypatch.delenv("RAPTOR_THERMAL_SEED_DIRP", raising=False)
    return data_th, sdk_raw, out_dir, imgs_dir, geo_txt


@pytest.mark.skipif(not HAS_OPENDM, reason="Requiere opendm dentro de raptor:latest")
@pytest.mark.parametrize(
    "case_name",
    [
        "dji_dirp",
        "flir_rjpeg_native",
        "flir_rjpeg_inject_lwir",
        "radiometric_tiff_with_focal",
        "radiometric_tiff_no_focal",
    ],
)
def test_camera_id_matches_odm_photo(tmp_path, monkeypatch, case_name):
    data_th, sdk_raw, out_dir, imgs_dir, geo_txt = _patch_prepare_dirs(monkeypatch, tmp_path)
    data_th.mkdir(parents=True, exist_ok=True)

    if case_name == "dji_dirp":
        sdk_raw.mkdir(parents=True, exist_ok=True)
        # Archivo *_T.JPG en data/termica_mosaico + TIFF SDK en preprocessing/
        mem = gdal.GetDriverByName("MEM").Create("", 640, 512, 3, gdal.GDT_Byte)
        gdal.GetDriverByName("JPEG").CreateCopy(str(data_th / "DJI_0001_T.JPG"), mem)
        mem = None
        _make_dji_sdk_float32_tif(sdk_raw / "DJI_0001_T.tif")
        expect_seed = False
    elif case_name == "flir_rjpeg_native":
        src_p, _ = _make_flir_rjpeg(data_th / "DJI_0001.jpg", with_lwir_xmp=True)
        expect_seed = True
    elif case_name == "flir_rjpeg_inject_lwir":
        src_p, _ = _make_flir_rjpeg(data_th / "FLIR_0001.jpg", make="FLIR", model="Vue Pro", with_lwir_xmp=False)
        src_mtime_before = os.stat(src_p).st_mtime_ns
        expect_seed = True
    elif case_name == "radiometric_tiff_with_focal":
        arr = np.full((256, 336), 23.4, dtype=np.float32)
        _make_radiometric_float_tif(data_th / "WIRIS_0001.tif", arr, with_focal=True)
        expect_seed = True
    else:
        arr = np.full((256, 336), 23.4, dtype=np.float32)
        _make_radiometric_float_tif(data_th / " PIX4D_0001.tif".strip(), arr, with_focal=False)
        expect_seed = False

    prepare_thermal_native_odm.main()

    staged_imgs = sorted(os.path.join(imgs_dir, f) for f in os.listdir(imgs_dir) if not f.lower().endswith("_mask.png"))
    assert len(staged_imgs) == 1
    staged_path = staged_imgs[0]

    if case_name == "flir_rjpeg_native":
        assert os.path.samefile(src_p, staged_path), "Con BandName=LWIR previo debe enlazar sin duplicar"
    elif case_name == "flir_rjpeg_inject_lwir":
        assert not os.path.samefile(src_p, staged_path), "Sin BandName=LWIR debe copiar sin mutar la fuente"
        assert os.stat(src_p).st_mtime_ns == src_mtime_before

    photo = odm_photo.ODM_Photo(staged_path)
    assert photo.is_thermal() is True

    registros_st, _ = recolectar_exif([staged_path], str(geo_txt), 1)
    predicted_no_v2 = predict_odm_camera_id(registros_st[0][1], photo.width, photo.height)
    assert predicted_no_v2 is not None
    assert f"v2 {predicted_no_v2}" == photo.camera_id()

    seed_file = out_dir / ".raptor_camera_seed.json"
    if expect_seed:
        assert seed_file.is_file()
        seed_dict = json.loads(seed_file.read_text(encoding="utf-8"))
        osfm_models = odm_camera.get_opensfm_camera_models(json.loads(json.dumps(seed_dict)))
        assert photo.camera_id() in osfm_models
    else:
        assert not seed_file.exists()


def test_dji_dirp_staging_unchanged(tmp_path, monkeypatch):
    assert THERMAL_SENSORS_VERSION == "1.0.0"
    _data_th, sdk_raw, out_dir, imgs_dir, _geo_txt = _patch_prepare_dirs(monkeypatch, tmp_path)
    sdk_raw.mkdir(parents=True, exist_ok=True)
    src_tif = _make_dji_sdk_float32_tif(sdk_raw / "DJI_20260803120000_0001_T.tif", temp_c=21.55, with_focal=True)

    # Semilla huérfana previa que dji_dirp debe eliminar
    out_dir.mkdir(parents=True, exist_ok=True)
    orphan_seed = out_dir / ".raptor_camera_seed.json"
    orphan_seed.write_text('{"orphan": {}}', encoding="utf-8")

    prepare_thermal_native_odm.main()

    staged = imgs_dir / "DJI_20260803120000_0001_T.tif"
    assert staged.is_file()
    assert not orphan_seed.exists()

    ds_src = gdal.Open(src_tif)
    src_arr = ds_src.GetRasterBand(1).ReadAsArray()
    ds_src = None
    expected_u16 = np.round(np.clip((src_arr + 273.15) * 100.0, 0, 65535)).astype(np.uint16)

    ds_st = gdal.Open(str(staged))
    st_arr = ds_st.GetRasterBand(1).ReadAsArray()
    ds_st = None
    assert st_arr.dtype == np.uint16
    assert np.array_equal(st_arr, expected_u16)

    exif = json.loads(subprocess.check_output(["exiftool", "-j", "-n", str(staged)], text=True))[0]
    assert exif.get("Make") == "DJI"
    assert exif.get("Model") == "ZH20T"
    assert exif.get("BandName") == "LWIR"
    assert "FocalLength" not in exif
    assert "FocalLengthIn35mmFormat" not in exif

    meta = json.loads((out_dir / ".raptor_thermal_meta.json").read_text(encoding="utf-8"))
    assert meta["backend"] == BACKEND_DJI_DIRP
    assert meta["recommended_odm_overrides"] == {}


def test_dji_geo_txt_identical_schema4(tmp_path, monkeypatch):
    assert EXIF_CACHE_SCHEMA == 4
    fake_records = {
        "DJI_20260803120000_0001_T.tif": {
            "GPSLatitude": 6.400123,
            "GPSLongitude": -75.300456,
            "GPSAltitude": 1490.0,
            "AbsoluteAltitude": 1512.345,
            "GimbalYawDegree": 89.5,
            "GimbalPitchDegree": -90.0,
            "GimbalRollDegree": 0.1,
            "RtkFlag": 50,
            "RtkStdLon": 0.012,
            "RtkStdLat": 0.010,
            "RtkStdHgt": 0.024,
        },
        "DJI_20260803120005_0002_T.tif": {
            "GPSLatitude": 6.400223,
            "GPSLongitude": -75.300556,
            "GPSAltitude": 1491.0,
            "AbsoluteAltitude": 1513.0,
            "GimbalYawDegree": 90.0,
            "GimbalPitchDegree": -89.8,
            "GimbalRollDegree": 0.0,
            "RtkFlag": 16,
        },
    }
    imgs = []
    for name in sorted(fake_records):
        p = tmp_path / name
        p.write_bytes(b"tiff")
        imgs.append(str(p))

    def _fake_exiftool(cmd, **kwargs):
        paths = kwargs["input"].strip().splitlines()
        out = [dict(fake_records[os.path.basename(p)], SourceFile=p) for p in paths]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    monkeypatch.setattr(subprocess, "run", _fake_exiftool)
    geo = tmp_path / "geo.txt"
    con_gps, sin_gps = escribir_geo_txt(imgs, str(geo), 1)
    assert (con_gps, sin_gps) == (2, 0)

    expected_bytes = (
        "EPSG:4326\n"
        "DJI_20260803120000_0001_T.tif\t-75.300456\t6.400123\t1512.345\t89.5\t-90.0\t0.1\t0.02400\t0.04800\n"
        "DJI_20260803120005_0002_T.tif\t-75.300556\t6.400223\t1513.0\t90.0\t-89.8\t0.0\t10.00000\t20.00000\n"
    ).encode("utf-8")
    assert geo.read_bytes() == expected_bytes
    cache_json = json.loads((tmp_path / "geo.txt.exif_cache.json").read_text(encoding="utf-8"))
    assert cache_json["schema"] == 4


def test_backend_switch_purges_odm_state(tmp_path, monkeypatch):
    data_th, sdk_raw, out_dir, imgs_dir, _geo_txt = _patch_prepare_dirs(monkeypatch, tmp_path)
    data_th.mkdir(parents=True, exist_ok=True)
    sdk_raw.mkdir(parents=True, exist_ok=True)

    # 1) Corrida inicial radiometric_tiff SIN focal (camseed=none) + con máscara
    arr = np.full((64, 80), 22.0, dtype=np.float32)
    arr[0:5, 0:5] = -10000.0
    _make_radiometric_float_tif(data_th / "RAD_0001.tif", arr, nodata=-10000.0, with_focal=False)
    prepare_thermal_native_odm.main()
    assert (imgs_dir / "RAD_0001.tif").is_file()
    assert (imgs_dir / "RAD_0001_mask.png").is_file()
    assert not (out_dir / ".raptor_camera_seed.json").exists()

    # Simula artefactos ODM producidos tras la corrida 1
    for dname in ("opensfm", "odm_orthophoto", "odm_meshing", "odm_texturing", "entwine_pointcloud"):
        d = out_dir / dname
        d.mkdir(parents=True, exist_ok=True)
        (d / "dummy.bin").write_bytes(b"old")
    for fname in ("images.json", "cameras.json", ".raptor_odm_ok", ".raptor_camera_seed.used", ".raptor_camseed_used"):
        (out_dir / fname).write_text("old", encoding="utf-8")

    # 2) Cambio radiometric_tiff -> dji_dirp (ambos camseed=none y extensión .tif)
    os.remove(data_th / "RAD_0001.tif")
    mem = gdal.GetDriverByName("MEM").Create("", 640, 512, 3, gdal.GDT_Byte)
    gdal.GetDriverByName("JPEG").CreateCopy(str(data_th / "DJI_0001_T.JPG"), mem)
    mem = None
    _make_dji_sdk_float32_tif(sdk_raw / "DJI_0001_T.tif")

    prepare_thermal_native_odm.main()
    assert (out_dir / ".raptor_purgado").is_file()
    for dname in ("opensfm", "odm_orthophoto", "odm_meshing", "odm_texturing", "entwine_pointcloud"):
        assert not (out_dir / dname).exists()
    for fname in ("images.json", "cameras.json", ".raptor_odm_ok", ".raptor_camera_seed.used", ".raptor_camseed_used"):
        assert not (out_dir / fname).exists()
    assert sorted(os.listdir(imgs_dir)) == ["DJI_0001_T.tif"]
    assert not (out_dir / ".raptor_camera_seed.json").exists()

    # 3) Cambio dji_dirp -> flir_rjpeg_native
    (out_dir / "opensfm").mkdir()
    (out_dir / "images.json").write_text("[]", encoding="utf-8")
    (out_dir / ".raptor_purgado").unlink()
    os.remove(data_th / "DJI_0001_T.JPG")
    _make_flir_rjpeg(data_th / "XT_0001.jpg", w=336, h=256)

    prepare_thermal_native_odm.main()
    assert (out_dir / ".raptor_purgado").is_file()
    assert not (out_dir / "opensfm").exists()
    assert not (out_dir / "images.json").exists()
    assert sorted(os.listdir(imgs_dir)) == ["XT_0001.jpg"]
    assert (out_dir / ".raptor_camera_seed.json").is_file()


def test_radiometric_tiff_nodata_median_and_mask(tmp_path, monkeypatch):
    data_th, _sdk_raw, out_dir, imgs_dir, _geo_txt = _patch_prepare_dirs(monkeypatch, tmp_path)
    data_th.mkdir(parents=True, exist_ok=True)

    arr = np.full((256, 336), 24.0, dtype=np.float32)
    arr[10:20, 10:20] = 30.0
    arr[0:6, :] = -10000.0
    arr[:, 0:4] = np.nan
    nodata_expected = (~np.isfinite(arr)) | (arr == -10000.0)
    valid_med_c = float(np.median(arr[~nodata_expected]))
    expected_fill_u16 = int(round((valid_med_c + 273.15) * 100.0))

    _make_radiometric_float_tif(
        data_th / "FRAME_0001.tif",
        arr,
        nodata=-10000.0,
        with_focal=True,
        with_gps=False,  # Verifica también que 0 registros GPS no crashea
    )

    prepare_thermal_native_odm.main()

    staged_tif = imgs_dir / "FRAME_0001.tif"
    mask_png = imgs_dir / "FRAME_0001_mask.png"
    assert staged_tif.is_file()
    assert mask_png.is_file()
    assert not (imgs_dir / "FRAME_0001_mask.png.aux.xml").exists()

    ds_u16 = gdal.Open(str(staged_tif))
    u16 = ds_u16.GetRasterBand(1).ReadAsArray()
    ds_u16 = None
    assert u16.dtype == np.uint16
    assert int(u16.min()) >= 23315
    # Los píxeles nodata deben rellenarse con la mediana válida, NO con 23315 (-40 °C)
    assert np.all(u16[nodata_expected] == expected_fill_u16)
    assert expected_fill_u16 > 29000

    ds_m = gdal.Open(str(mask_png))
    mask_arr = ds_m.GetRasterBand(1).ReadAsArray()
    ds_m = None
    assert mask_arr.dtype == np.uint8
    assert np.all(mask_arr[nodata_expected] == 0)
    assert np.all(mask_arr[~nodata_expected] == 255)

    # Verifica FocalLength crudo ausente y FocalLengthIn35mmFormat presente
    exif_st = json.loads(subprocess.check_output(["exiftool", "-j", "-n", str(staged_tif)], text=True))[0]
    assert "FocalLength" not in exif_st
    assert exif_st.get("FocalLengthIn35mmFormat") is not None
    assert (out_dir / ".raptor_camera_seed.json").is_file()

    if HAS_OPENDM:
        photo = odm_photo.ODM_Photo(str(staged_tif))
        assert photo.is_thermal() is True
        temp_back = odm_thermal.dn_to_temperature(photo, u16, str(imgs_dir))
        assert np.allclose(temp_back[~nodata_expected], arr[~nodata_expected], atol=0.01)


def test_mixed_backends_rejected_and_dji_t_not_flir_and_missing_planck(tmp_path):
    # 1) Cabecera realista DJI M3T _T.JPG con XMP DJI ImageSource=InfraredCamera sin FLIR\0 -> dji_dirp
    dji_t = tmp_path / "DJI_20260803120000_0001_T.JPG"
    mem = gdal.GetDriverByName("MEM").Create("", 640, 512, 3, gdal.GDT_Byte)
    gdal.GetDriverByName("JPEG").CreateCopy(str(dji_t), mem)
    mem = None
    subprocess.run(
        [
            "exiftool",
            "-overwrite_original",
            "-Make=DJI",
            "-Model=M3T",
            "-XMP-drone-dji:ImageSource=InfraredCamera",
            "-XMP-drone-dji:RelativeAltitude=90.0",
            str(dji_t),
        ],
        check=True,
        capture_output=True,
    )
    insp_dji = inspect_image_thermal(dji_t)
    assert insp_dji.is_thermal is True
    assert insp_dji.has_flir_app1 is False
    assert insp_dji.backend_guess == BACKEND_DJI_DIRP
    assert detect_thermal_backend([dji_t]) == BACKEND_DJI_DIRP

    # 2) Backends mezclados -> ValueError y rc != 0 en source_filter.py thermal-backend
    flir_dir = tmp_path / "mixed"
    flir_dir.mkdir()
    flir_ok, _ = _make_flir_rjpeg(flir_dir / "XT_0001.jpg", w=64, h=48)
    rad_tif = _make_radiometric_float_tif(flir_dir / "RAD_0001.tif", np.full((48, 64), 20.0, dtype=np.float32))
    with pytest.raises(ValueError, match="backends térmicos mezclados"):
        detect_thermal_backend([flir_ok, rad_tif])
    with pytest.raises(ValueError, match="backends térmicos mezclados"):
        detect_thermal_backend([flir_ok, dji_t])

    r_cli = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS_DIR, "source_filter.py"), str(flir_dir), "thermal-backend"],
        capture_output=True,
        text=True,
    )
    assert r_cli.returncode != 0
    assert "mezclados" in r_cli.stderr

    # 3) FLIR JPEG sin constantes Planck (CameraInfo ausente y JPEG no-R solo con BandName=LWIR)
    bad_dir = tmp_path / "bad_flir"
    bad_dir.mkdir()
    flir_no_planck, _ = _make_flir_rjpeg(bad_dir / "BAD_0001.jpg", w=64, h=48, include_camera_info=False)
    with pytest.raises(ValueError, match="sin radiometría completa"):
        detect_thermal_backend([flir_no_planck])

    non_r = bad_dir / "VUE_NON_R.jpg"
    mem2 = gdal.GetDriverByName("MEM").Create("", 336, 256, 3, gdal.GDT_Byte)
    gdal.GetDriverByName("JPEG").CreateCopy(str(non_r), mem2)
    mem2 = None
    subprocess.run(
        ["exiftool", "-overwrite_original", "-Make=FLIR", "-Model=Vue Pro", str(non_r)],
        check=True,
        capture_output=True,
    )
    assert is_thermal_image(non_r) is True
    with pytest.raises(ValueError, match="sin radiometría completa"):
        detect_thermal_backend([non_r])


def test_rollback_env_non_dirp_disabled(tmp_path, monkeypatch):
    # Carpeta no-DIRP pura (sin *_T.JPG): detecta FLIR + TIFF radiométrico por defecto
    src_nondirp = tmp_path / "mision_nondirp"
    src_nondirp.mkdir()
    flir_jpg, _ = _make_flir_rjpeg(src_nondirp / "DJI_0001.jpg", w=64, h=48)
    rad_tif = _make_radiometric_float_tif(src_nondirp / "WIRIS_0001.tif", np.full((48, 64), 21.0, dtype=np.float32))

    monkeypatch.delenv("RAPTOR_THERMAL_NON_DIRP", raising=False)
    assert sorted(os.path.basename(p) for p in find_sensor_files(src_nondirp, "thermal")) == [
        "DJI_0001.jpg",
        "WIRIS_0001.tif",
    ]
    assert find_sensor_files(src_nondirp, "rgb") == []

    # Si además existe *_T.JPG en la carpeta, thermal prioriza exclusivamente *_T.JPG
    src = tmp_path / "mision"
    src.mkdir()
    _make_flir_rjpeg(src / "DJI_0001.jpg", w=64, h=48)
    _make_radiometric_float_tif(src / "WIRIS_0001.tif", np.full((48, 64), 21.0, dtype=np.float32))
    dji_t = src / "DJI_0002_T.JPG"
    dji_t.write_bytes(b"stub_t")
    assert [os.path.basename(p) for p in find_sensor_files(src, "thermal")] == ["DJI_0002_T.JPG"]
    assert find_sensor_files(src, "rgb") == []

    # Con RAPTOR_THERMAL_NON_DIRP=0: vuelve estrictamente a *_T.JPG y desactiva exclusión en RGB
    monkeypatch.setenv("RAPTOR_THERMAL_NON_DIRP", "0")
    assert find_sensor_files(src_nondirp, "thermal") == []
    assert [os.path.basename(p) for p in find_sensor_files(src, "thermal")] == ["DJI_0002_T.JPG"]
    assert sorted(os.path.basename(p) for p in find_sensor_files(src, "rgb")) == [
        "DJI_0001.jpg",
        "WIRIS_0001.tif",
    ]
    assert detect_thermal_backend([flir_jpg, rad_tif]) == BACKEND_DJI_DIRP


def test_dji_dirp_ignores_foreign_float32_dem_tiff(tmp_path):
    src = tmp_path / "dji_with_aux_dem"
    (src / "aux").mkdir(parents=True)
    for i in (1, 2, 3):
        ext = "jpeg" if i == 3 else "JPG"
        p_t = src / f"DJI_{i:04d}_T.{ext}"
        mem = gdal.GetDriverByName("MEM").Create("", 640, 512, 3, gdal.GDT_Byte)
        gdal.GetDriverByName("JPEG").CreateCopy(str(p_t), mem)
        mem = None

    # DEM externo Float32 1000x1000 (<= 2048 px, 1 banda) que por sí solo cumpliría heurística Float32
    dem_path = src / "aux" / "dem_externo.tif"
    ds_dem = gdal.GetDriverByName("GTiff").Create(str(dem_path), 1000, 1000, 1, gdal.GDT_Float32)
    ds_dem.GetRasterBand(1).WriteArray(np.full((1000, 1000), 1520.0, dtype=np.float32))
    ds_dem = None

    found = [os.path.basename(p) for p in find_sensor_files(src, "thermal")]
    assert found == ["DJI_0001_T.JPG", "DJI_0002_T.JPG", "DJI_0003_T.jpeg"]

    r_cli = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS_DIR, "source_filter.py"), str(src), "thermal-backend"],
        capture_output=True,
        text=True,
    )
    assert r_cli.returncode == 0, r_cli.stderr
    assert r_cli.stdout.strip() == BACKEND_DJI_DIRP


def test_xtr_classification_optics_and_planck_parity(tmp_path):
    xtr_dir = tmp_path / "xtr_mission"
    xtr_dir.mkdir()
    flir_path, raw_u16 = _make_flir_rjpeg(
        xtr_dir / "DJI_0001.jpg",
        w=336,
        h=256,
        make="DJI",
        model="FLIR",
        focal_mm=9.0,
        rel_alt=249.7,
    )
    # Un TIFF óptico multiespectral en otra carpeta NO debe clasificarse como térmico
    ms_opt = tmp_path / "opt_green.tif"
    ds_opt = gdal.GetDriverByName("GTiff").Create(str(ms_opt), 336, 256, 1, gdal.GDT_UInt16)
    ds_opt.GetRasterBand(1).WriteArray(np.full((256, 336), 1000, dtype=np.uint16))
    ds_opt = None
    subprocess.run(
        [
            "exiftool",
            "-config",
            os.path.join(SCRIPTS_DIR, "camera_ns.exiftool.config"),
            "-overwrite_original",
            "-Make=MicaSense",
            "-Model=Altum",
            "-XMP-Camera:BandName=Green",
            str(ms_opt),
        ],
        check=True,
        capture_output=True,
    )
    assert is_thermal_image(ms_opt) is False

    # Clasificación thermal-only de misión XT-R
    assert find_sensor_files(xtr_dir, "rgb") == []
    assert find_sensor_files(xtr_dir, "thermal") == [flir_path]
    r_cli = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS_DIR, "source_filter.py"), str(xtr_dir), "thermal-backend"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert r_cli.stdout.strip() == BACKEND_FLIR_RJPEG

    # Perfil óptico + autotune baja resolución
    prof = lookup_thermal_sensor_profile("DJI", "FLIR", 336, 256)
    assert prof is not None and prof.name == "dji_zenmuse_xt_336"
    fr, fsrc, _ = compute_thermal_focal_ratio({"Make": "DJI", "Model": "FLIR", "FocalLength": 9.0}, 336, 256)
    assert fr == pytest.approx(9.0 / (336 * 0.017), rel=1e-6)
    assert "dji_zenmuse_xt_336" in fsrc
    overrides = estimate_thermal_odm_overrides(336, 256, fr, 249.7, backend=BACKEND_FLIR_RJPEG)
    assert overrides == {
        "feature_quality": "ultra",
        "matcher_neighbors": 16,
        "orthophoto_resolution_cm": 47.2,
    }
    assert estimate_thermal_odm_overrides(336, 256, fr, 249.7, backend=BACKEND_DJI_DIRP) == {}

    # Paridad numérica Planck r >= 0.999999 contra sensor_vals_to_temp y ODM dn_to_temperature
    temp_extracted = extract_flir_temperature_c(flir_path)
    temp_ref = sensor_vals_to_temp(
        raw_u16,
        Emissivity=1.0,
        ObjectDistance=20.0,
        AtmosphericTemperature=20.0,
        ReflectedApparentTemperature=22.0,
        IRWindowTemperature=22.0,
        IRWindowTransmission=1.0,
        RelativeHumidity=50.0,
        PlanckR1=17096.453125,
        PlanckB=1428.0,
        PlanckF=1.0,
        PlanckO=-215.0,
        PlanckR2=0.044205438,
    )
    corr_ref = float(np.corrcoef(temp_extracted.ravel(), temp_ref.ravel())[0, 1])
    assert corr_ref >= 0.999999
    assert float(np.max(np.abs(temp_extracted - temp_ref))) < 1e-4

    if HAS_OPENDM:
        photo = odm_photo.ODM_Photo(flir_path)
        odm_temp = odm_thermal.dn_to_temperature(photo, np.zeros((256, 336, 1), dtype=np.uint8), str(xtr_dir))[:, :, 0]
        corr_odm = float(np.corrcoef(temp_extracted.ravel(), odm_temp.ravel())[0, 1])
        assert corr_odm >= 0.999999
        assert float(np.max(np.abs(temp_extracted - odm_temp))) < 1e-4


@pytest.mark.skipif(
    not os.path.isdir(os.path.join(OP69_SAMPLE_DIR, "input_raw")),
    reason="Muestra local XT-R de solo lectura no montada en este entorno",
)
def test_xtr_readonly_dataset_classification_and_planck():
    raw_dir = os.path.join(OP69_SAMPLE_DIR, "input_raw")
    sample_jpg = os.path.join(raw_dir, "DJI_0001.jpg")
    sample_tif = os.path.join(OP69_SAMPLE_DIR, "sample_uas_tif", "DJI_0001.tif")

    assert is_thermal_image(sample_jpg) is True
    assert detect_thermal_backend([sample_jpg]) == BACKEND_FLIR_RJPEG
    temp_c = extract_flir_temperature_c(sample_jpg)
    assert temp_c.shape == (256, 336)
    assert temp_c.dtype == np.float32
    if os.path.isfile(sample_tif):
        ds = gdal.Open(sample_tif)
        pix4d = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        valid = pix4d > -100.0
        corr = float(np.corrcoef(temp_c[valid].ravel(), pix4d[valid].ravel())[0, 1])
        assert round(corr, 6) >= 0.999999


def test_convert_thermal_tiff_flir_and_radiometric(tmp_path, monkeypatch):
    # Sin binario dji_irp disponible: flir_rjpeg_native y radiometric_tiff deben funcionar igual
    monkeypatch.setattr(convert_thermal_tiff, "DJI_IRP", str(tmp_path / "missing_dji_irp"))
    monkeypatch.setattr(convert_thermal_tiff, "NPROCS", 1)

    # 1) FLIR R-JPEG con extensión minúscula arbitraria (.jpeg)
    src_flir = tmp_path / "src_flir"
    dst_flir = tmp_path / "dst_flir"
    src_flir.mkdir()
    flir_file, _ = _make_flir_rjpeg(src_flir / "vuelo_xtr_001.jpeg", w=64, h=48)
    expected_flir_c = extract_flir_temperature_c(flir_file)

    monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_flir), str(dst_flir)])
    convert_thermal_tiff.main()

    out_flir_tif = dst_flir / "vuelo_xtr_001.tif"
    assert out_flir_tif.is_file()
    ds = gdal.Open(str(out_flir_tif))
    got_flir = ds.GetRasterBand(1).ReadAsArray()
    ds = None
    assert got_flir.dtype == np.float32
    assert np.allclose(got_flir, expected_flir_c, atol=1e-4)
    params_flir = json.loads((dst_flir / "thermal_params.json").read_text(encoding="utf-8"))
    assert params_flir["backend"] == BACKEND_FLIR_RJPEG

    # 2) Radiometric TIFF uint16 centi-Kelvin con nodata 0
    src_rad = tmp_path / "src_rad"
    dst_rad = tmp_path / "dst_rad"
    src_rad.mkdir()
    u16_src = src_rad / "altum_lwir_01.TIF"
    k100 = np.full((32, 40), 29815, dtype=np.uint16)  # 25.00 °C
    k100[0, 0] = 0  # nodata
    ds_u = gdal.GetDriverByName("GTiff").Create(str(u16_src), 40, 32, 1, gdal.GDT_UInt16)
    ds_u.GetRasterBand(1).WriteArray(k100)
    ds_u = None
    subprocess.run(
        [
            "exiftool",
            "-config",
            os.path.join(SCRIPTS_DIR, "camera_ns.exiftool.config"),
            "-overwrite_original",
            "-Make=MicaSense",
            "-Model=Altum",
            "-XMP-Camera:BandName=LWIR",
            "-GPSLatitude=6.25",
            "-GPSLatitudeRef=N",
            "-GPSLongitude=75.58",
            "-GPSLongitudeRef=W",
            str(u16_src),
        ],
        check=True,
        capture_output=True,
    )

    monkeypatch.setattr(sys, "argv", ["convert_thermal_tiff.py", str(src_rad), str(dst_rad)])
    convert_thermal_tiff.main()

    out_rad_tif = dst_rad / "altum_lwir_01.tif"
    assert out_rad_tif.is_file()
    ds_r = gdal.Open(str(out_rad_tif))
    got_rad = ds_r.GetRasterBand(1).ReadAsArray()
    ds_r = None
    assert got_rad.dtype == np.float32
    assert math.isnan(float(got_rad[0, 0]))
    assert np.allclose(got_rad[1:, :], 25.0, atol=1e-3)
    exif_out = json.loads(subprocess.check_output(["exiftool", "-j", "-n", str(out_rad_tif)], text=True))[0]
    assert exif_out.get("GPSLatitude") == pytest.approx(6.25, abs=1e-4)
    params_rad = json.loads((dst_rad / "thermal_params.json").read_text(encoding="utf-8"))
    assert params_rad["backend"] == BACKEND_RADIOMETRIC_TIFF


def test_radiometric_tiff_raw_uint16_counts_rejected_with_value_error(tmp_path):
    raw_u16_tif = tmp_path / "raw_counts_8000.tif"
    raw_counts = np.linspace(7500, 8500, 64 * 80, dtype=np.uint16).reshape((64, 80))
    ds = gdal.GetDriverByName("GTiff").Create(str(raw_u16_tif), 80, 64, 1, gdal.GDT_UInt16)
    ds.GetRasterBand(1).WriteArray(raw_counts)
    ds = None

    with pytest.raises(ValueError, match="temperaturas radiométricas válidas"):
        prepare_thermal_native_odm._encode_radiometric_tiff_to_k100(str(raw_u16_tif))

    with pytest.raises(ValueError, match="temperaturas radiométricas válidas"):
        convert_thermal_tiff._read_radiometric_tiff_celsius(str(raw_u16_tif))

    dst_tif = tmp_path / "should_not_exist.tif"
    assert convert_thermal_tiff.convert_one_radiometric_tiff(str(raw_u16_tif), str(dst_tif)) is False
    assert not dst_tif.exists()


def test_radiometric_tiff_float32_kelvin_auto_converted_to_celsius(tmp_path, capsys):
    kelvin_tif = tmp_path / "scene_kelvin.tif"
    kelvin_arr = np.full((64, 80), 295.0, dtype=np.float32)
    kelvin_arr[0:10, 0:10] = 293.15  # 20.00 °C
    kelvin_arr[50:60, 60:75] = 298.15  # 25.00 °C
    _make_radiometric_float_tif(kelvin_tif, kelvin_arr, nodata=-9999.0, with_focal=False, with_gps=False)

    k100, nodata_mask = prepare_thermal_native_odm._encode_radiometric_tiff_to_k100(str(kelvin_tif))
    out_prep = capsys.readouterr().out
    assert "Kelvin" in out_prep
    assert not nodata_mask.any()
    assert int(np.median(k100)) == 29500  # 21.85 °C -> 295.00 K -> 29500 cK

    dst_c = tmp_path / "scene_celsius.tif"
    assert convert_thermal_tiff.convert_one_radiometric_tiff(str(kelvin_tif), str(dst_c)) is True
    out_conv = capsys.readouterr().out
    assert "Kelvin" in out_conv
    ds = gdal.Open(str(dst_c))
    arr_c = ds.GetRasterBand(1).ReadAsArray()
    ds = None
    assert float(np.median(arr_c)) == pytest.approx(21.85, abs=0.02)
    assert float(arr_c[0, 0]) == pytest.approx(20.0, abs=0.02)
    assert float(arr_c[55, 65]) == pytest.approx(25.0, abs=0.02)

    # Control negativo: escena de incendio en °C (fondo a 25 °C -> p5 < 200) NUNCA se resta 273.15
    fire_tif = tmp_path / "fire_celsius.tif"
    fire_arr = np.full((64, 80), 260.0, dtype=np.float32)
    fire_arr[:16, :] = 25.0  # 25% fondo a 25 °C -> p5 = 25.0 < 200.0
    _make_radiometric_float_tif(fire_tif, fire_arr, nodata=-9999.0, with_focal=False, with_gps=False)
    temp_fire, _, _ = convert_thermal_tiff._read_radiometric_tiff_celsius(str(fire_tif))
    out_fire = capsys.readouterr().out
    assert "Kelvin" not in out_fire
    assert float(temp_fire[0, 0]) == pytest.approx(25.0, abs=0.02)
    assert float(temp_fire[40, 40]) == pytest.approx(260.0, abs=0.02)


def test_flir_sensor_vals_to_temp_dead_pixel_and_png_byteswap():
    raw = np.full((12, 16), 2900, dtype=np.uint16)
    raw[4, 7] = 0  # píxel muerto -> argumento de log <= 0
    planck_kwargs = dict(
        Emissivity=1.0,
        ObjectDistance=20.0,
        AtmosphericTemperature=20.0,
        ReflectedApparentTemperature=22.0,
        IRWindowTemperature=22.0,
        IRWindowTransmission=1.0,
        RelativeHumidity=50.0,
        PlanckR1=17096.453125,
        PlanckB=1428.0,
        PlanckF=1.0,
        PlanckO=-215.0,
        PlanckR2=0.044205438,
    )
    temps = sensor_vals_to_temp(raw, **planck_kwargs)
    assert temps.shape == (12, 16)
    assert temps.dtype == np.float32
    assert np.isnan(temps[4, 7])
    valid_mask = np.ones_like(raw, dtype=bool)
    valid_mask[4, 7] = False
    ref_scalar = float(sensor_vals_to_temp(np.array([[2900]], dtype=np.uint16), **planck_kwargs)[0, 0])
    assert np.allclose(temps[valid_mask], ref_scalar, atol=1e-4)

    # Si el 100 % de los píxeles son inválidos, conserva el ValueError
    with pytest.raises(ValueError, match="argumento logarítmico <= 0"):
        sensor_vals_to_temp(np.zeros((4, 4), dtype=np.uint16), **planck_kwargs)

    # PNG RawThermalImage con bytes invertidos estilo FLIR y sin RawValueMedian -> byteswap automático
    expected_u16 = np.array([[2800, 2950], [3010, 3125]], dtype=np.uint16)
    swapped_in_png = expected_u16.byteswap()
    mem = gdal.GetDriverByName("MEM").Create("", 2, 2, 1, gdal.GDT_UInt16)
    mem.GetRasterBand(1).WriteArray(swapped_in_png)
    vsi_png = "/vsimem/test_flir_raw_u16.png"
    gdal.GetDriverByName("PNG").CreateCopy(vsi_png, mem)
    mem = None
    f_vsi = gdal.VSIFOpenL(vsi_png, "rb")
    gdal.VSIFSeekL(f_vsi, 0, 2)
    n_bytes = gdal.VSIFTellL(f_vsi)
    gdal.VSIFSeekL(f_vsi, 0, 0)
    png_bytes = bytes(gdal.VSIFReadL(1, n_bytes, f_vsi))
    gdal.VSIFCloseL(f_vsi)
    gdal.Unlink(vsi_png)

    decoded_no_med = _decode_raw_thermal_bytes(png_bytes, "PNG", 2, 2, None, None)
    assert np.array_equal(decoded_no_med, expected_u16)

    decoded_with_med = _decode_raw_thermal_bytes(png_bytes, "PNG", 2, 2, None, float(np.median(expected_u16)))
    assert np.array_equal(decoded_with_med, expected_u16)


def test_sanitize_staged_name_disambiguates_collisions(tmp_path, monkeypatch):
    # Verifica desambiguación determinista en ambos órdenes posibles
    used1: set[str] = set()
    n1 = prepare_thermal_native_odm._sanitize_staged_name("a b.tif", used1)
    n2 = prepare_thermal_native_odm._sanitize_staged_name("a_b.tif", used1)
    assert (n1, n2) == ("a_b.tif", "a_b__2.tif")

    used2: set[str] = set()
    m1 = prepare_thermal_native_odm._sanitize_staged_name("a_b.tif", used2)
    m2 = prepare_thermal_native_odm._sanitize_staged_name("a b.tif", used2)
    assert (m1, m2) == ("a_b.tif", "a_b__2.tif")

    # End-to-end en _prepare_radiometric_tiff: ningún archivo sobrescribe al otro
    data_th, _sdk_raw, _out_dir, imgs_dir, _geo_txt = _patch_prepare_dirs(monkeypatch, tmp_path)
    data_th.mkdir(parents=True, exist_ok=True)
    _make_radiometric_float_tif(
        data_th / "a b.tif",
        np.full((32, 40), 21.0, dtype=np.float32),
        with_focal=False,
    )
    _make_radiometric_float_tif(
        data_th / "a_b.tif",
        np.full((32, 40), 31.0, dtype=np.float32),
        with_focal=False,
    )
    prepare_thermal_native_odm.main()

    staged = sorted(os.listdir(imgs_dir))
    assert staged == ["a_b.tif", "a_b__2.tif"]
    ds_orig = gdal.Open(str(imgs_dir / "a_b.tif"))
    v_orig = int(np.median(ds_orig.GetRasterBand(1).ReadAsArray()))
    ds_orig = None
    ds_san = gdal.Open(str(imgs_dir / "a_b__2.tif"))
    v_san = int(np.median(ds_san.GetRasterBand(1).ReadAsArray()))
    ds_san = None
    assert v_orig == int(round((31.0 + 273.15) * 100))
    assert v_san == int(round((21.0 + 273.15) * 100))


def test_prepare_dji_dirp_clamps_below_minus_40c_to_odm_floor_and_preserves_range(tmp_path, monkeypatch, capsys):
    """Regresión Bug 2: en _prepare_dji_dirp(), píxeles < -40 °C (reflejo de
    cielo despejado en techos metálicos, p.ej. -42.45 °C) deben clampearse al
    piso ODM 23315 (-40.00 °C) para no violar `image.min() >= 23315` en
    /code/opendm/thermal.py, preservando con precisión de 0.01 °C las
    temperaturas válidas frías (-15.0 °C) y focos calientes (+114.03 °C)."""
    src_dir = tmp_path / "src_dirp"
    out_dir = tmp_path / "odm_out"
    imgs_dir = out_dir / "images"
    src_dir.mkdir(parents=True)
    out_dir.mkdir(parents=True)

    frame = np.full((32, 40), 25.0, dtype=np.float32)
    frame[0, 0] = -42.45  # reflejo de cielo < -40 °C -> debe clampearse a 23315
    frame[0, 1] = -45.00  # otro píxel < -40 °C -> también 23315
    frame[0, 2] = np.nan  # no-finito -> mediana válida del frame (25.0 °C = 29815), nunca 23315
    frame[0, 3] = np.inf  # no-finito -> mediana válida del frame (25.0 °C = 29815)
    frame[1, 1] = -15.00  # frío LWIR válido -> 25815 exacto
    frame[2, 2] = 114.03  # foco caliente real -> 38718 exacto

    src_tif = src_dir / "DJI_0060_T.tif"
    _make_radiometric_float_tif(src_tif, frame, with_focal=False, with_gps=True)

    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(tmp_path / "no_data"))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src_dir))

    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src_dir),
        src_files=[str(src_tif)],
        prev_meta={},
        output_dir=str(out_dir),
        images_dir=str(imgs_dir),
        geo_txt=str(out_dir / "geo.txt"),
        seed_path=str(out_dir / ".raptor_camera_seed.json"),
        meta_path=str(out_dir / ".raptor_thermal_meta.json"),
    )
    out_log = capsys.readouterr().out
    assert "clampeados al piso ODM 23315" in out_log

    ds = gdal.Open(str(imgs_dir / "DJI_0060_T.tif"))
    u16 = ds.GetRasterBand(1).ReadAsArray()
    ds = None

    assert u16.dtype == np.uint16
    assert int(u16.min()) == prepare_thermal_native_odm.THERMAL_K100_MIN == 23315
    assert int(u16[0, 0]) == 23315
    assert int(u16[0, 1]) == 23315
    assert int(u16[0, 2]) == 29815  # NaN rellenado con mediana 25.0 °C
    assert int(u16[0, 3]) == 29815  # +inf rellenado con mediana 25.0 °C
    # Conversión inversa exacta de ODM: (u16 - 27315) * 0.01
    assert (int(u16[1, 1]) - 27315) * 0.01 == pytest.approx(-15.00, abs=1e-6)
    assert (int(u16[2, 2]) - 27315) * 0.01 == pytest.approx(114.03, abs=1e-6)
    assert (int(u16[10, 10]) - 27315) * 0.01 == pytest.approx(25.00, abs=1e-6)


def test_prepare_dji_dirp_invalidates_legacy_cache_and_odm_ok(tmp_path, monkeypatch):
    """Regresión Must fix: si images/ ya contiene un TIFF preexistente con
    min=23070 (< 23315) y .raptor_thermal_meta.json legacy sin k100_floor (o
    con source_signatures idénticas), _prepare_dji_dirp() debe re-codificarlo a
    min >= 23315, guardar k100_floor=23315 e invalidar .raptor_odm_ok."""
    src_dir = tmp_path / "src_dirp_legacy"
    out_dir = tmp_path / "odm_out_legacy"
    imgs_dir = out_dir / "images"
    src_dir.mkdir(parents=True)
    imgs_dir.mkdir(parents=True)

    frame = np.full((32, 40), 25.0, dtype=np.float32)
    frame[0, 0] = -42.45  # 23070 antes del fix -> debe clampearse a 23315
    src_tif = src_dir / "DJI_0060_T.tif"
    _make_radiometric_float_tif(src_tif, frame, with_focal=False, with_gps=True)

    # Frame all-NaN adicional para validar fallback 20.0 °C (29315)
    all_nan_tif = src_dir / "DJI_0061_T.tif"
    _make_radiometric_float_tif(
        all_nan_tif, np.full((32, 40), np.nan, dtype=np.float32), with_focal=False, with_gps=True
    )

    # Pre-pobla images/ con caché legacy contaminado (min=23070) + meta legacy sin k100_floor + .raptor_odm_ok
    legacy_dst = imgs_dir / "DJI_0060_T.tif"
    legacy_u16 = np.full((32, 40), 29815, dtype=np.uint16)
    legacy_u16[0, 0] = 23070
    ds_leg = gdal.GetDriverByName("GTiff").Create(str(legacy_dst), 40, 32, 1, gdal.GDT_UInt16)
    ds_leg.GetRasterBand(1).WriteArray(legacy_u16)
    ds_leg = None

    meta_path = out_dir / ".raptor_thermal_meta.json"
    sig_60 = prepare_thermal_native_odm._file_sig(str(src_tif))
    meta_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "backend": BACKEND_DJI_DIRP,
                "source_signatures": {"DJI_0060_T.tif": sig_60},
            }
        ),
        encoding="utf-8",
    )
    odm_ok = out_dir / ".raptor_odm_ok"
    odm_ok.write_text("firma_previa\n", encoding="utf-8")

    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(tmp_path / "no_data"))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src_dir))

    prev_meta = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src_dir),
        src_files=[str(src_tif), str(all_nan_tif)],
        prev_meta=prev_meta,
        output_dir=str(out_dir),
        images_dir=str(imgs_dir),
        geo_txt=str(out_dir / "geo.txt"),
        seed_path=str(out_dir / ".raptor_camera_seed.json"),
        meta_path=str(meta_path),
    )

    ds_new = gdal.Open(str(legacy_dst))
    u16_new = ds_new.GetRasterBand(1).ReadAsArray()
    ds_new = None
    assert int(u16_new.min()) >= 23315
    assert int(u16_new[0, 0]) == 23315

    ds_nan = gdal.Open(str(imgs_dir / "DJI_0061_T.tif"))
    u16_nan = ds_nan.GetRasterBand(1).ReadAsArray()
    ds_nan = None
    assert np.all(u16_nan == 29315)  # fallback 20.0 °C = 29315 cK

    meta_after = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta_after["k100_floor"] == 23315
    assert not odm_ok.exists(), ".raptor_odm_ok debe invalidarse tras re-codificar frames"
    assert (out_dir / ".raptor_purgado").is_file(), ".raptor_purgado debe marcarse tras re-codificar con estado previo"

    # Segunda corrida con firma y k100_floor vigentes: reutiliza dst sin invalidar .raptor_odm_ok ni crear .raptor_purgado
    (out_dir / ".raptor_purgado").unlink()
    odm_ok.write_text("firma_actual\n", encoding="utf-8")
    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src_dir),
        src_files=[str(src_tif), str(all_nan_tif)],
        prev_meta=meta_after,
        output_dir=str(out_dir),
        images_dir=str(imgs_dir),
        geo_txt=str(out_dir / "geo.txt"),
        seed_path=str(out_dir / ".raptor_camera_seed.json"),
        meta_path=str(meta_path),
    )
    assert odm_ok.is_file(), ".raptor_odm_ok debe conservarse cuando nuevas == 0"
    assert not (out_dir / ".raptor_purgado").exists(), ".raptor_purgado no debe crearse cuando nuevas == 0"


def test_prepare_dji_dirp_nonfinite_pixels_logged_and_filled(tmp_path, monkeypatch, capsys):
    """Píxeles no-finitos (NaN/+inf/-inf) en _prepare_dji_dirp() se rellenan con la
    mediana válida (o 20.0 °C si todo el frame es no-finito) y se reportan en stdout."""
    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(tmp_path / "no_data"))

    # 1) Frame parcial con NaN, +inf y -inf
    src1 = tmp_path / "src_partial"
    out1 = tmp_path / "out_partial"
    src1.mkdir()
    frame = np.full((32, 40), 26.0, dtype=np.float32)
    frame[0, 0] = np.nan
    frame[0, 1] = np.inf
    frame[0, 2] = -np.inf
    tif1 = src1 / "DJI_0010_T.tif"
    _make_radiometric_float_tif(tif1, frame, with_focal=False, with_gps=True)
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src1))

    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src1),
        src_files=[str(tif1)],
        prev_meta={},
        output_dir=str(out1),
        images_dir=str(out1 / "images"),
        geo_txt=str(out1 / "geo.txt"),
        seed_path=str(out1 / ".raptor_camera_seed.json"),
        meta_path=str(out1 / ".raptor_thermal_meta.json"),
    )
    log1 = capsys.readouterr().out
    assert "3 px no-finitos (NaN/±inf) en 1 frame(s)" in log1
    assert "fallback 20.0" not in log1
    ds1 = gdal.Open(str(out1 / "images" / "DJI_0010_T.tif"))
    u16_1 = ds1.GetRasterBand(1).ReadAsArray()
    ds1 = None
    expected_26c = int(round((26.0 + 273.15) * 100))
    assert int(u16_1[0, 0]) == expected_26c
    assert int(u16_1[0, 1]) == expected_26c
    assert int(u16_1[0, 2]) == expected_26c

    # 2) Frame 100% no-finito -> fallback 20.0 °C reportado explícitamente
    src2 = tmp_path / "src_all_nonfinite"
    out2 = tmp_path / "out_all_nonfinite"
    src2.mkdir()
    all_bad = np.full((32, 40), np.nan, dtype=np.float32)
    all_bad[0, :] = np.inf
    all_bad[1, :] = -np.inf
    tif2 = src2 / "DJI_0011_T.tif"
    _make_radiometric_float_tif(tif2, all_bad, with_focal=False, with_gps=True)
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src2))

    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src2),
        src_files=[str(tif2)],
        prev_meta={},
        output_dir=str(out2),
        images_dir=str(out2 / "images"),
        geo_txt=str(out2 / "geo.txt"),
        seed_path=str(out2 / ".raptor_camera_seed.json"),
        meta_path=str(out2 / ".raptor_thermal_meta.json"),
    )
    log2 = capsys.readouterr().out
    assert "1,280 px no-finitos (NaN/±inf) en 1 frame(s)" in log2
    assert "1 frame(s) 100% no-finitos con fallback 20.0 °C" in log2
    ds2 = gdal.Open(str(out2 / "images" / "DJI_0011_T.tif"))
    u16_2 = ds2.GetRasterBand(1).ReadAsArray()
    ds2 = None
    assert np.all(u16_2 == 29315)

    # 3) Frame limpio sin no-finitos -> sin aviso ruidoso
    src3 = tmp_path / "src_clean"
    out3 = tmp_path / "out_clean"
    src3.mkdir()
    tif3 = src3 / "DJI_0012_T.tif"
    _make_radiometric_float_tif(tif3, np.full((32, 40), 24.0, dtype=np.float32), with_focal=False, with_gps=True)
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src3))

    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src3),
        src_files=[str(tif3)],
        prev_meta={},
        output_dir=str(out3),
        images_dir=str(out3 / "images"),
        geo_txt=str(out3 / "geo.txt"),
        seed_path=str(out3 / ".raptor_camera_seed.json"),
        meta_path=str(out3 / ".raptor_thermal_meta.json"),
    )
    log3 = capsys.readouterr().out
    assert "no-finitos" not in log3


def test_prepare_dji_dirp_raptor_purgado_lifecycle(tmp_path, monkeypatch, capsys):
    """Verifica creación/omisión de .raptor_purgado en todos los estados de _prepare_dji_dirp():
    corrida limpia, reutilización completa, re-codificación tras corrida completa y
    re-codificación tras corrida interrumpida (sin .raptor_odm_ok)."""
    src_dir = tmp_path / "src_lifecycle"
    out_dir = tmp_path / "out_lifecycle"
    imgs_dir = out_dir / "images"
    meta_path = out_dir / ".raptor_thermal_meta.json"
    src_dir.mkdir(parents=True)

    tif = src_dir / "DJI_0020_T.tif"
    _make_radiometric_float_tif(tif, np.full((32, 40), 25.0, dtype=np.float32), with_focal=False, with_gps=True)
    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(tmp_path / "no_data"))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src_dir))

    def _run(prev_meta: dict) -> str:
        prepare_thermal_native_odm._prepare_dji_dirp(
            src_dir=str(src_dir),
            src_files=[str(tif)],
            prev_meta=prev_meta,
            output_dir=str(out_dir),
            images_dir=str(imgs_dir),
            geo_txt=str(out_dir / "geo.txt"),
            seed_path=str(out_dir / ".raptor_camera_seed.json"),
            meta_path=str(meta_path),
        )
        return capsys.readouterr().out

    # 1) Corrida limpia desde cero -> NO crea .raptor_purgado
    _run({})
    assert not (out_dir / ".raptor_purgado").exists()

    # 2) Reutilización completa (nuevas == 0) con .raptor_odm_ok + opensfm/ -> no borra ok ni crea .raptor_purgado
    (out_dir / "opensfm").mkdir(parents=True)
    (out_dir / ".raptor_odm_ok").write_text("firma_ok\n", encoding="utf-8")
    meta1 = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    _run(meta1)
    assert (out_dir / ".raptor_odm_ok").is_file()
    assert not (out_dir / ".raptor_purgado").exists()

    # 3) Re-codificación (nuevas > 0) con .raptor_odm_ok + opensfm/ -> borra ok y crea .raptor_purgado
    _make_radiometric_float_tif(tif, np.full((32, 40), 28.0, dtype=np.float32), with_focal=False, with_gps=True)
    st = tif.stat()
    os.utime(tif, (st.st_atime + 5, st.st_mtime + 5))
    log_completed = _run(meta1)
    assert not (out_dir / ".raptor_odm_ok").exists()
    assert (out_dir / ".raptor_purgado").is_file()
    assert (out_dir / ".raptor_purgado").read_bytes() == b""
    assert ".raptor_purgado" in log_completed

    # 4) Re-codificación (nuevas > 0) en corrida interrumpida (sin .raptor_odm_ok, con opensfm/ previo)
    (out_dir / ".raptor_purgado").unlink()
    meta2 = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    _make_radiometric_float_tif(tif, np.full((32, 40), 30.0, dtype=np.float32), with_focal=False, with_gps=True)
    st2 = tif.stat()
    os.utime(tif, (st2.st_atime + 10, st2.st_mtime + 10))
    log_interrupted = _run(meta2)
    assert not (out_dir / ".raptor_odm_ok").exists()
    assert (out_dir / ".raptor_purgado").is_file()
    assert ".raptor_purgado" in log_interrupted


def test_prepare_radiometric_tiff_reencode_marks_raptor_purgado(tmp_path, monkeypatch):
    """El flujo hermano _prepare_radiometric_tiff() también debe marcar .raptor_purgado
    cuando re-codifica frames in-place sobre artefactos ODM previos, y omitirlo en
    corrida limpia o reutilización completa."""
    data_th, _sdk_raw, out_dir, imgs_dir, _geo_txt = _patch_prepare_dirs(monkeypatch, tmp_path)
    data_th.mkdir(parents=True, exist_ok=True)
    src_tif = data_th / "RAD_0001.tif"
    _make_radiometric_float_tif(src_tif, np.full((64, 80), 22.0, dtype=np.float32), with_focal=True, with_gps=True)

    # 1) Corrida limpia -> no crea .raptor_purgado (aunque cree .raptor_src_exif.exif_cache.json y semilla)
    prepare_thermal_native_odm.main()
    assert not (out_dir / ".raptor_purgado").exists()

    # 2) Reutilización completa con artefactos ODM previos -> conserva .raptor_odm_ok y no crea .raptor_purgado
    (out_dir / "opensfm").mkdir(parents=True)
    (out_dir / ".raptor_odm_ok").write_text("firma_ok\n", encoding="utf-8")
    prepare_thermal_native_odm.main()
    assert (out_dir / ".raptor_odm_ok").is_file()
    assert not (out_dir / ".raptor_purgado").exists()

    # 3) Re-codificación in-place -> borra .raptor_odm_ok y crea .raptor_purgado
    _make_radiometric_float_tif(src_tif, np.full((64, 80), 27.5, dtype=np.float32), with_focal=True, with_gps=True)
    st = src_tif.stat()
    os.utime(src_tif, (st.st_atime + 5, st.st_mtime + 5))
    prepare_thermal_native_odm.main()
    assert not (out_dir / ".raptor_odm_ok").exists()
    assert (out_dir / ".raptor_purgado").is_file()


def test_prepare_dji_dirp_removing_photo_marks_raptor_purgado(tmp_path, monkeypatch, capsys):
    """Eliminar una foto del set (2 -> 1, nuevas == 0, eliminadas == 1) con opensfm/
    previo (corrida interrumpida sin .raptor_odm_ok) también debe crear .raptor_purgado."""
    src_dir = tmp_path / "src_remove"
    out_dir = tmp_path / "out_remove"
    imgs_dir = out_dir / "images"
    meta_path = out_dir / ".raptor_thermal_meta.json"
    src_dir.mkdir(parents=True)

    tif1 = src_dir / "DJI_0030_T.tif"
    tif2 = src_dir / "DJI_0031_T.tif"
    _make_radiometric_float_tif(tif1, np.full((32, 40), 25.0, dtype=np.float32), with_focal=False, with_gps=True)
    _make_radiometric_float_tif(tif2, np.full((32, 40), 26.0, dtype=np.float32), with_focal=False, with_gps=True)
    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(tmp_path / "no_data"))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src_dir))

    # 1) Corrida inicial con 2 fotos -> sin artefactos ODM previos no crea .raptor_purgado
    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src_dir),
        src_files=[str(tif1), str(tif2)],
        prev_meta={},
        output_dir=str(out_dir),
        images_dir=str(imgs_dir),
        geo_txt=str(out_dir / "geo.txt"),
        seed_path=str(out_dir / ".raptor_camera_seed.json"),
        meta_path=str(meta_path),
    )
    capsys.readouterr()
    assert sorted(os.listdir(imgs_dir)) == ["DJI_0030_T.tif", "DJI_0031_T.tif"]
    assert not (out_dir / ".raptor_purgado").exists()

    # 2) Corrida ODM interrumpida (opensfm/ presente, sin .raptor_odm_ok) + retiro de 1 foto (2 -> 1)
    (out_dir / "opensfm").mkdir(parents=True)
    prev_meta = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    prepare_thermal_native_odm._prepare_dji_dirp(
        src_dir=str(src_dir),
        src_files=[str(tif1)],
        prev_meta=prev_meta,
        output_dir=str(out_dir),
        images_dir=str(imgs_dir),
        geo_txt=str(out_dir / "geo.txt"),
        seed_path=str(out_dir / ".raptor_camera_seed.json"),
        meta_path=str(meta_path),
    )
    out_log = capsys.readouterr().out
    assert sorted(os.listdir(imgs_dir)) == ["DJI_0030_T.tif"]
    assert "0 TIFF re-encodeados nuevos, 1 ya existentes" in out_log
    assert "1 frame(s) eliminados" in out_log
    assert not (out_dir / ".raptor_odm_ok").exists()
    assert (out_dir / ".raptor_purgado").is_file()


def test_prepare_flir_rjpeg_reencode_marks_raptor_purgado(tmp_path, monkeypatch):
    """_prepare_flir_rjpeg() debe invalidar .raptor_odm_ok y crear .raptor_purgado al
    re-codificar/actualizar un R-JPEG modificado con artefactos ODM previos."""
    src_dir = tmp_path / "src_flir"
    out_dir = tmp_path / "out_flir"
    imgs_dir = out_dir / "images"
    meta_path = out_dir / ".raptor_thermal_meta.json"
    src_dir.mkdir(parents=True)
    monkeypatch.setattr(prepare_thermal_native_odm, "NPROCS", 1)

    flir_src = src_dir / "XT_0001.jpg"
    _make_flir_rjpeg(flir_src, w=64, h=48, with_lwir_xmp=False)

    def _run(prev_meta: dict) -> None:
        prepare_thermal_native_odm._prepare_flir_rjpeg(
            src_files=[str(flir_src)],
            prev_meta=prev_meta,
            output_dir=str(out_dir),
            images_dir=str(imgs_dir),
            geo_txt=str(out_dir / "geo.txt"),
            seed_path=str(out_dir / ".raptor_camera_seed.json"),
            meta_path=str(meta_path),
        )

    # 1) Corrida limpia -> no crea .raptor_purgado
    _run({})
    assert not (out_dir / ".raptor_purgado").exists()

    # 2) Reutilización completa con .raptor_odm_ok + opensfm/ -> conserva ok y no crea .raptor_purgado
    (out_dir / "opensfm").mkdir(parents=True)
    (out_dir / ".raptor_odm_ok").write_text("firma_ok\n", encoding="utf-8")
    meta1 = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    _run(meta1)
    assert (out_dir / ".raptor_odm_ok").is_file()
    assert not (out_dir / ".raptor_purgado").exists()

    # 3) R-JPEG modificado -> borra .raptor_odm_ok y crea .raptor_purgado
    _make_flir_rjpeg(flir_src, w=64, h=48, with_lwir_xmp=False, rel_alt=180.0)
    st = flir_src.stat()
    os.utime(flir_src, (st.st_atime + 5, st.st_mtime + 5))
    _run(meta1)
    assert not (out_dir / ".raptor_odm_ok").exists()
    assert (out_dir / ".raptor_purgado").is_file()


def test_integration_prepare_dji_dirp_to_run_odm_purges_without_force(tmp_path, monkeypatch):
    """Integración real _prepare_dji_dirp() -> run_odm (docker/entrypoint.sh):
    tras re-codificar frames in-place (mismo tamaño de archivo), una re-corrida
    de run_odm SIN RAPTOR_FORCE_ODM=1 debe purgar opensfm/, odm_texturing/ y
    odm_orthophoto/ antiguos, remover .raptor_purgado y conservar images/ y geo.txt,
    tanto tras corrida completa (.raptor_odm_ok) como tras corrida interrumpida."""
    from tests.test_run_odm_optimize_disk import STUB_INVOCAR_COMPLETO, _correr_bash

    odm_env = {"RAPTOR_FORCE_ODM": "0", "RAPTOR_OPTIMIZE_DISK": "1"}

    src_dir = tmp_path / "preprocessing" / "thermal_dji_sdk"
    proj = tmp_path / "processing" / "thermal_native_odm"
    imgs_dir = proj / "images"
    meta_path = proj / ".raptor_thermal_meta.json"
    src_dir.mkdir(parents=True)
    (tmp_path / "outputs" / "logs").mkdir(parents=True, exist_ok=True)

    frame_v1 = np.full((32, 40), 25.0, dtype=np.float32)
    frame_v1[0, 0] = -42.45
    src_tif = src_dir / "DJI_0060_T.tif"
    _make_radiometric_float_tif(src_tif, frame_v1, with_focal=False, with_gps=True)

    monkeypatch.setattr(prepare_thermal_native_odm, "DATA_THERMAL", str(tmp_path / "no_data"))
    monkeypatch.setattr(prepare_thermal_native_odm, "SRC_RAW", str(src_dir))

    def _run_prepare(prev_meta: dict) -> None:
        prepare_thermal_native_odm._prepare_dji_dirp(
            src_dir=str(src_dir),
            src_files=[str(src_tif)],
            prev_meta=prev_meta,
            output_dir=str(proj),
            images_dir=str(imgs_dir),
            geo_txt=str(proj / "geo.txt"),
            seed_path=str(proj / ".raptor_camera_seed.json"),
            meta_path=str(meta_path),
        )

    # 1) Corrida inicial limpia: prepare + run_odm
    _run_prepare({})
    assert not (proj / ".raptor_purgado").exists()

    r1 = _correr_bash(
        tmp_path,
        STUB_INVOCAR_COMPLETO + "\nrun_odm thermal thermal_native_odm 4 2\n",
        env_extra=odm_env,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (proj / ".raptor_odm_ok").is_file()
    assert not (proj / ".raptor_purgado").exists()

    # Planta marcadores viejos en opensfm/undistorted, odm_texturing y odm_orthophoto
    (proj / "opensfm" / "undistorted" / "stale_undist.tif").write_text("old", encoding="utf-8")
    (proj / "odm_texturing" / "stale_tex.obj").write_text("old", encoding="utf-8")
    (proj / "odm_orthophoto" / "stale_ortho.flag").write_text("old", encoding="utf-8")

    # 2) Simula re-codificación in-place con meta legacy (sin k100_floor) -> mismo tamaño en bytes
    meta_legacy = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    meta_legacy.pop("k100_floor", None)
    _run_prepare(meta_legacy)
    assert not (proj / ".raptor_odm_ok").exists()
    assert (proj / ".raptor_purgado").is_file()

    # 3) Re-corrida de run_odm SIN RAPTOR_FORCE_ODM=1: debe purgar artefactos viejos antes de Fase 1
    (tmp_path / "calls.log").unlink()
    stub_assert_purged = (
        STUB_INVOCAR_COMPLETO
        + r"""
_orig_odm_invocar="$(declare -f _odm_invocar)"
eval "${_orig_odm_invocar/_odm_invocar/_odm_base}"
_odm_invocar() {
  local p="processing/$1"
  local resume="$5"
  if [[ "$resume" == "" ]]; then
    [[ ! -e "$p/opensfm/undistorted/stale_undist.tif" ]] || { echo "STALE_OPENSFM" >&2; return 71; }
    [[ ! -e "$p/odm_texturing/stale_tex.obj" ]] || { echo "STALE_TEXTURING" >&2; return 72; }
    [[ ! -e "$p/odm_orthophoto/stale_ortho.flag" ]] || { echo "STALE_ORTHO" >&2; return 73; }
    [[ -f "$p/images/DJI_0060_T.tif" ]] || { echo "MISSING_IMAGE" >&2; return 74; }
    [[ -f "$p/geo.txt" ]] || { echo "MISSING_GEO" >&2; return 75; }
  fi
  _odm_base "$@"
}
"""
    )
    r2 = _correr_bash(
        tmp_path,
        stub_assert_purged + "\nrun_odm thermal thermal_native_odm 4 2\n",
        env_extra=odm_env,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
    assert not (proj / ".raptor_purgado").exists()
    assert (proj / ".raptor_odm_ok").is_file()
    assert not (tmp_path / "outputs" / "logs" / ".reusado_thermal").exists()

    # 4) Escenario de corrida interrumpida (sin .raptor_odm_ok, con opensfm/undistorted/ antiguo)
    (proj / ".raptor_odm_ok").unlink()
    (proj / "opensfm" / "undistorted" / "stale_undist.tif").write_text("interrupted", encoding="utf-8")
    (proj / "odm_texturing" / "stale_tex.obj").write_text("interrupted", encoding="utf-8")
    (proj / "odm_orthophoto" / "stale_ortho.flag").write_text("interrupted", encoding="utf-8")

    meta_curr = prepare_thermal_native_odm._read_prev_meta(str(meta_path))
    _make_radiometric_float_tif(src_tif, np.full((32, 40), 29.0, dtype=np.float32), with_focal=False, with_gps=True)
    st = src_tif.stat()
    os.utime(src_tif, (st.st_atime + 10, st.st_mtime + 10))
    _run_prepare(meta_curr)
    assert (proj / ".raptor_purgado").is_file()

    (tmp_path / "calls.log").unlink()
    r3 = _correr_bash(
        tmp_path,
        stub_assert_purged + "\nrun_odm thermal thermal_native_odm 4 2\n",
        env_extra=odm_env,
    )
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert len((tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()) == 2
    assert not (proj / ".raptor_purgado").exists()
    assert (proj / ".raptor_odm_ok").is_file()
