"""Pruebas unitarias y de integración para Ola 2A:
- `docker/setup-data.sh`: datasets thermal-only (FLIR / TIFF radiométrico),
  resolución determinista de colisiones de basename entre subcarpetas,
  rollback `RAPTOR_THERMAL_NON_DIRP=0` y aborto seguro si falla `source_filter.py`.
- `docker/entrypoint.sh`: compuerta `MODE=thermal` sin RGB, autodetección
  `MODE=3d` acotada a `run` y `quality-estimate`, despacho `_odm_prep thermal`
  por backend, autotune `_odm_args thermal` desde `.raptor_thermal_meta.json`,
  orden estricto `_odm_prep` → `_odm_args` y soporte `focal`/`focal_x` en
  `_verificar_semilla_camara`.
- `raptor` CLI: `--mode thermal`, `--thermal-backend`, `--thermal-res-cm`,
  propagación de `RAPTOR_THERMAL_NON_DIRP` / `RAPTOR_THERMAL_NO_AUTOTUNE` y `--help`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess

import pytest

REPO = Path(__file__).resolve().parent.parent
SETUP_DATA = REPO / "docker" / "setup-data.sh"
ENTRYPOINT = REPO / "docker" / "entrypoint.sh"
RAPTOR_CLI = REPO / "raptor"


# ── Constructores sintéticos ligeros (sin requerir datasets externos) ────


def _build_fff_app1_segment(
    w: int = 16,
    h: int = 16,
    *,
    include_camera_info: bool = True,
) -> bytes:
    """Construye un segmento JPEG APP1 `FLIR\\0` FFF compatible con ExifTool y `thermal_sensors.py`."""
    raw_hdr = struct.pack(
        "<16H",
        2,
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
    raw_pixels = struct.pack(f"<{w * h}H", *([2900] * (w * h)))
    records: list[tuple[int, int, bytes]] = [(0x01, 2, raw_hdr + raw_pixels)]

    if include_camera_info:
        cam = bytearray(0x470)
        struct.pack_into("<HHH", cam, 0x00, 2, w, h)
        struct.pack_into("<II", cam, 0x0C, w - 1, h - 1)
        struct.pack_into("<f", cam, 0x20, 1.0)  # Emissivity
        struct.pack_into("<f", cam, 0x24, 20.0)  # ObjectDistance
        struct.pack_into("<f", cam, 0x28, 295.15)  # ReflectedApparentTemperature
        struct.pack_into("<f", cam, 0x2C, 293.15)  # AtmosphericTemperature
        struct.pack_into("<f", cam, 0x30, 295.15)  # IRWindowTemperature
        struct.pack_into("<f", cam, 0x34, 1.0)  # IRWindowTransmission
        struct.pack_into("<f", cam, 0x3C, 0.5)  # RelativeHumidity
        struct.pack_into("<fff", cam, 0x58, 17096.453125, 1428.0, 1.0)  # Planck R1, B, F
        struct.pack_into("<fffff", cam, 0x70, 0.006569, 0.01262, -0.002276, -0.00667, 1.9)
        struct.pack_into("<i", cam, 0x308, -215)  # PlanckO
        struct.pack_into("<f", cam, 0x30C, 0.044205438)  # PlanckR2
        struct.pack_into("<HH", cam, 0x310, 2800, 3000)
        struct.pack_into("<H", cam, 0x338, 2900)
        records.append((0x20, 1, bytes(cam)))

    num_recs = len(records)
    dir_offset = 0x40
    cur_off = dir_offset + num_recs * 0x20
    dir_buf = bytearray()
    payload_buf = bytearray()
    for rec_type, subtype, data in records:
        dir_buf += struct.pack("<HHIIIIIII", rec_type, subtype, 0x64, 1, cur_off, len(data), 0, 0, 0)
        payload_buf += data
        cur_off += len(data)

    fff_hdr = (
        b"FFF\x00"
        + b"ATAU_RBFO\x00\x00\x00\x00\x00\x00\x00"
        + struct.pack("<IIII", 100, dir_offset, num_recs, 2)
        + b"\x00" * 28
    )
    fff_bytes = bytes(fff_hdr + dir_buf + payload_buf)
    seg_payload = b"FLIR\x00\x01\x00\x00" + fff_bytes
    return b"\xff\xe1" + struct.pack(">H", len(seg_payload) + 2) + seg_payload


def _write_minimal_jpeg(path: Path, *, w: int = 4000, h: int = 3000, extra_app_seg: bytes = b"") -> Path:
    """Escribe un JPEG válido con cabecera SOF0 y segmentos APP1 opcionales."""
    sof_payload = struct.pack(">BHHB", 8, h, w, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof_seg = b"\xff\xc0" + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    # DQT + DHT + SOS mínimos para que ExifTool lo acepte como JPEG válido
    dqt_payload = b"\x00" + (b"\x10" * 64)
    dqt_seg = b"\xff\xdb" + struct.pack(">H", len(dqt_payload) + 2) + dqt_payload
    sos_payload = b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    sos_seg = b"\xff\xda" + struct.pack(">H", len(sos_payload) + 2) + sos_payload + b"\x00"
    path.write_bytes(b"\xff\xd8" + extra_app_seg + dqt_seg + sof_seg + sos_seg + b"\xff\xd9")
    return path


def _write_flir_rjpeg(path: Path, *, w: int = 336, h: int = 256, include_planck: bool = True) -> Path:
    """Escribe un R-JPEG FLIR sintético (con o sin bloque CameraInfo/Planck)."""
    app1 = _build_fff_app1_segment(16, 16, include_camera_info=include_planck)
    return _write_minimal_jpeg(path, w=w, h=h, extra_app_seg=app1)


def _write_radiometric_float32_tiff(path: Path, *, w: int = 640, h: int = 512) -> Path:
    """Escribe un TIFF clásico little-endian de 1 banda Float32 (SampleFormat=3)."""
    # 7 entradas IFD0: Width(256), Height(257), BitsPerSample(258), Compression(259),
    # Photometric(262), SamplesPerPixel(277), SampleFormat(339)
    entries = [
        struct.pack("<HHII", 256, 4, 1, w),
        struct.pack("<HHII", 257, 4, 1, h),
        struct.pack("<HHII", 258, 3, 1, 32),
        struct.pack("<HHII", 259, 3, 1, 1),
        struct.pack("<HHII", 262, 3, 1, 1),
        struct.pack("<HHII", 277, 3, 1, 1),
        struct.pack("<HHII", 339, 3, 1, 3),  # IEEE floating point
    ]
    hdr = b"II" + struct.pack("<HI", 42, 8)
    ifd = struct.pack("<H", len(entries)) + b"".join(entries) + struct.pack("<I", 0)
    path.write_bytes(hdr + ifd)
    return path


def _extraer_funcion(texto: str, nombre: str) -> str:
    """Extrae una función bash de nivel superior contando llaves `{`/`}`."""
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
    raise AssertionError(f"Función {nombre}() sin llave de cierre")


def _armar_repo_aislado(tmp_path: Path, *, incluir_source_filter: bool = True) -> Path:
    """Crea un layout `repo/{docker,scripts,core,data}` aislado bajo `tmp_path`."""
    repo = tmp_path / "repo"
    (repo / "docker").mkdir(parents=True, exist_ok=True)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "data").mkdir(parents=True, exist_ok=True)

    copia_setup = repo / "docker" / "setup-data.sh"
    shutil.copy(SETUP_DATA, copia_setup)
    copia_setup.chmod(0o755)

    if incluir_source_filter:
        shutil.copy(REPO / "scripts" / "source_filter.py", repo / "scripts" / "source_filter.py")
        if not (repo / "core").exists():
            (repo / "core").symlink_to(REPO / "core")
    return repo


# ── 1. Sintaxis Bash ────────────────────────────────────────────────────


class TestBashSyntax:
    def test_bash_n_scripts(self):
        r = subprocess.run(
            ["bash", "-n", str(ENTRYPOINT), str(SETUP_DATA), str(RAPTOR_CLI)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stderr


# ── 2. docker/setup-data.sh ─────────────────────────────────────────────


class TestSetupDataThermalAndCollisions:
    def test_thermal_only_flir_sin_sufijo_t_no_contamina_rgb(self, tmp_path: Path):
        src = tmp_path / "flir_flight"
        src.mkdir()
        for i in range(1, 4):
            _write_flir_rjpeg(src / f"DJI_{i:04d}.jpg")

        repo = _armar_repo_aislado(tmp_path)
        r = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert os.listdir(repo / "data" / "rgb_mosaico") == []
        assert sorted(os.listdir(repo / "data" / "termica_mosaico")) == [
            "DJI_0001.jpg",
            "DJI_0002.jpg",
            "DJI_0003.jpg",
        ]

    def test_thermal_only_radiometric_tiff_sin_rgb(self, tmp_path: Path):
        src = tmp_path / "wiris_flight"
        src.mkdir()
        _write_radiometric_float32_tiff(src / "IR_0001.tif")
        _write_radiometric_float32_tiff(src / "IR_0002.tiff")

        repo = _armar_repo_aislado(tmp_path)
        r = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert os.listdir(repo / "data" / "rgb_mosaico") == []
        assert sorted(os.listdir(repo / "data" / "termica_mosaico")) == ["IR_0001.tif", "IR_0002.tiff"]

    def test_colision_basenames_entre_subcarpetas_prefijo_determinista_y_unicos_intactos(self, tmp_path: Path):
        src = tmp_path / "dcim"
        d100 = src / "100MEDIA"
        d101 = src / "101MEDIA"
        d100.mkdir(parents=True)
        d101.mkdir(parents=True)

        # Colisión RGB entre 100MEDIA y 101MEDIA + archivo RGB único
        (d100 / "DJI_0001.jpg").write_bytes(_write_minimal_jpeg(tmp_path / "_a.jpg").read_bytes() + b"A")
        (d101 / "DJI_0001.jpg").write_bytes(_write_minimal_jpeg(tmp_path / "_b.jpg").read_bytes() + b"B")
        _write_minimal_jpeg(d100 / "DJI_0002.jpg")

        # Archivo térmico único sin colisión + colisión FLIR entre subcarpetas
        _write_flir_rjpeg(d100 / "FLIR_0011.jpg")
        f1 = _write_flir_rjpeg(d100 / "FLIR_0010.jpg").read_bytes() + b"F1"
        f2 = _write_flir_rjpeg(d101 / "FLIR_0010.jpg").read_bytes() + b"F2"
        (d100 / "FLIR_0010.jpg").write_bytes(f1)
        (d101 / "FLIR_0010.jpg").write_bytes(f2)

        repo = _armar_repo_aislado(tmp_path)
        r1 = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr

        rgb_names = sorted(os.listdir(repo / "data" / "rgb_mosaico"))
        assert rgb_names == [
            "100MEDIA__DJI_0001.jpg",
            "101MEDIA__DJI_0001.jpg",
            "DJI_0002.jpg",
        ]
        # Verifica que ningún archivo sobrescribió al otro
        assert (repo / "data" / "rgb_mosaico" / "100MEDIA__DJI_0001.jpg").read_bytes().endswith(b"A")
        assert (repo / "data" / "rgb_mosaico" / "101MEDIA__DJI_0001.jpg").read_bytes().endswith(b"B")

        th_names = sorted(os.listdir(repo / "data" / "termica_mosaico"))
        assert th_names == [
            "100MEDIA__FLIR_0010.jpg",
            "101MEDIA__FLIR_0010.jpg",
            "FLIR_0011.jpg",
        ]
        assert (repo / "data" / "termica_mosaico" / "100MEDIA__FLIR_0010.jpg").read_bytes().endswith(b"F1")
        assert (repo / "data" / "termica_mosaico" / "101MEDIA__FLIR_0010.jpg").read_bytes().endswith(b"F2")

        # Pares únicos _V.JPG / _T.JPG sin colisión conservan sus nombres exactos
        src_pairs = tmp_path / "m3t_pairs"
        (src_pairs / "100MEDIA").mkdir(parents=True)
        (src_pairs / "100MEDIA" / "DJI_0001_V.JPG").write_bytes(b"v1")
        (src_pairs / "100MEDIA" / "DJI_0001_T.JPG").write_bytes(b"t1")
        repo_pairs = _armar_repo_aislado(tmp_path / "pairs_env")
        rp = subprocess.run(
            [str(repo_pairs / "docker" / "setup-data.sh"), str(src_pairs)],
            cwd=str(repo_pairs),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert rp.returncode == 0, rp.stdout + rp.stderr
        assert os.listdir(repo_pairs / "data" / "rgb_mosaico") == ["DJI_0001_V.JPG"]
        assert os.listdir(repo_pairs / "data" / "termica_mosaico") == ["DJI_0001_T.JPG"]

        # Reanudación idempotente sobre el caso con colisiones: 0 recopiadas
        r2 = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert "✅ 0 copiadas a data/rgb_mosaico/" in r2.stdout
        assert "✅ 0 copiadas a data/termica_mosaico/" in r2.stdout

    def test_rollback_raptor_thermal_non_dirp_0(self, tmp_path: Path):
        src = tmp_path / "legacy_src"
        src.mkdir()
        _write_flir_rjpeg(src / "FLIR_0001.jpg")
        (src / "DJI_0001_T.JPG").write_bytes(b"t_dji")

        repo = _armar_repo_aislado(tmp_path)
        env = {**os.environ, "RAPTOR_THERMAL_NON_DIRP": "0"}
        r = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        # En modo legacy solo *_T.JPG entra a termica_mosaico
        assert os.listdir(repo / "data" / "termica_mosaico") == ["DJI_0001_T.JPG"]
        assert os.listdir(repo / "data" / "rgb_mosaico") == ["FLIR_0001.jpg"]

    def test_fallo_de_source_filter_aborta_sin_volcar_termicas_a_rgb(self, tmp_path: Path):
        src = tmp_path / "flir_src"
        src.mkdir()
        _write_flir_rjpeg(src / "FLIR_0001.jpg")
        _write_flir_rjpeg(src / "FLIR_0002.jpg")

        repo = _armar_repo_aislado(tmp_path)
        (repo / "scripts" / "source_filter.py").write_text(
            "import sys\nsys.stderr.write('boom simulado\\n')\nsys.exit(1)\n",
            encoding="utf-8",
        )
        r = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode != 0
        assert os.listdir(repo / "data" / "rgb_mosaico") == [], (
            "Un fallo en source_filter.py NO debe activar el find ciego ni volcar R-JPEG FLIR a rgb_mosaico"
        )

    def test_sin_source_filter_conserva_fallback_find_aislado(self, tmp_path: Path):
        src = tmp_path / "isolated_src"
        src.mkdir()
        (src / "DJI_0001_V.JPG").write_bytes(b"v")
        (src / "DJI_0001_T.JPG").write_bytes(b"t")

        repo = _armar_repo_aislado(tmp_path, incluir_source_filter=False)
        r = subprocess.run(
            [str(repo / "docker" / "setup-data.sh"), str(src)],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert os.listdir(repo / "data" / "rgb_mosaico") == ["DJI_0001_V.JPG"]
        assert os.listdir(repo / "data" / "termica_mosaico") == ["DJI_0001_T.JPG"]


# ── 3. docker/entrypoint.sh ─────────────────────────────────────────────


class TestEntrypointValidationGateAndAutodetect:
    def _bloque_validacion(self) -> str:
        src = ENTRYPOINT.read_text(encoding="utf-8")
        ini = src.index("_count_termica_mosaico() {")
        fin = src.index('if [[ "$RUN_MULTISPECTRAL" -eq 1 ]]; then', ini)
        return src[ini:fin]

    def _bloque_autodetect(self) -> str:
        src = ENTRYPOINT.read_text(encoding="utf-8")
        ini = src.index('_ENTRYPOINT_CMD="${1:-run}"')
        fin = src.index('case "${1:-run}" in', ini)
        return src[ini:fin]

    def test_compuerta_mode_thermal_pasa_con_0_rgb_y_excluye_mask(self, tmp_path: Path):
        bloque = self._bloque_validacion()
        (tmp_path / "data" / "rgb_mosaico").mkdir(parents=True)
        (tmp_path / "data" / "termica_mosaico").mkdir(parents=True)
        (tmp_path / "data" / "termica_mosaico" / "FLIR_0001.jpg").write_bytes(b"th1")
        (tmp_path / "data" / "termica_mosaico" / "IR_0002.tif").write_bytes(b"th2")
        (tmp_path / "data" / "termica_mosaico" / "IR_0002_mask.png").write_bytes(b"mask")
        (tmp_path / "data" / "termica_mosaico" / "IR_0002_mask.tif").write_bytes(b"mask2")

        guion = f"""
set -euo pipefail
cd "{tmp_path}"
SOURCE_DIR="/input"
MODE="thermal"
RUN_RGB=0
RUN_THERMAL=1
{bloque}
echo "TH_COUNT=$TH_COUNT RGB_COUNT=$RGB_COUNT"
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Modo solo térmico (thermal-only): 2 imágenes térmicas, 0 RGB" in r.stdout
        assert "TH_COUNT=2 RGB_COUNT=0" in r.stdout

    def test_compuerta_mode_rgb_con_0_rgb_sigue_fallando(self, tmp_path: Path):
        bloque = self._bloque_validacion()
        (tmp_path / "data" / "rgb_mosaico").mkdir(parents=True)
        (tmp_path / "data" / "termica_mosaico").mkdir(parents=True)
        (tmp_path / "data" / "termica_mosaico" / "FLIR_0001.jpg").write_bytes(b"th1")

        guion = f"""
set -euo pipefail
cd "{tmp_path}"
SOURCE_DIR="/input"
MODE="rgb"
RUN_RGB=1
RUN_THERMAL=0
{bloque}
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
        assert r.returncode != 0
        assert "No hay imágenes RGB" in r.stdout

    def test_compuerta_thermal_convert_cuenta_jpg_y_tif_sin_sufijo_t(self, tmp_path: Path):
        bloque = self._bloque_validacion()
        (tmp_path / "data" / "termica_mosaico").mkdir(parents=True)
        (tmp_path / "data" / "termica_mosaico" / "FLIR_0001.jpeg").write_bytes(b"th1")
        (tmp_path / "data" / "termica_mosaico" / "WIRIS_0002.tiff").write_bytes(b"th2")
        (tmp_path / "data" / "termica_mosaico" / "WIRIS_0002_mask.tiff").write_bytes(b"mask")

        guion = f"""
set -euo pipefail
cd "{tmp_path}"
SOURCE_DIR="/input"
MODE="thermal-convert"
RUN_RGB=0
RUN_THERMAL=0
{bloque}
echo "TH_COUNT=$TH_COUNT"
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "TH_COUNT=2" in r.stdout

    def test_autodetect_mode_3d_flir_rgb_mixto_y_no_corre_en_serve(self, tmp_path: Path):
        bloque = self._bloque_autodetect()
        app_dir = tmp_path / "app"
        (app_dir / "scripts").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "source_filter.py", app_dir / "scripts" / "source_filter.py")
        (app_dir / "core").symlink_to(REPO / "core")

        # (a) Solo FLIR -> MODE=thermal
        flir_dir = tmp_path / "only_flir"
        flir_dir.mkdir()
        _write_flir_rjpeg(flir_dir / "FLIR01.jpg")

        # (b) Solo RGB -> MODE=rgb
        rgb_dir = tmp_path / "only_rgb"
        rgb_dir.mkdir()
        _write_minimal_jpeg(rgb_dir / "RGB01.jpg")

        # (c) DJI mixto -> MODE=rgb+thermal
        mix_dir = tmp_path / "dji_mix"
        mix_dir.mkdir()
        (mix_dir / "DJI_0001_V.JPG").write_bytes(b"v")
        (mix_dir / "DJI_0001_T.JPG").write_bytes(b"t")

        for src_dir, expected_mode, exp_rgb, exp_th in (
            (flir_dir, "thermal", "0", "1"),
            (rgb_dir, "rgb", "1", "0"),
            (mix_dir, "rgb+thermal", "1", "1"),
        ):
            guion = f"""
set -euo pipefail
cd "{app_dir}"
MODE="3d"
SOURCE_DIR="{src_dir}"
MS_SOURCE_DIR="{tmp_path / "no_ms"}"
set -- run
{bloque}
echo "RES:$MODE:$RUN_RGB:$RUN_THERMAL"
"""
            r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
            assert r.returncode == 0, r.stdout + r.stderr
            assert f"RES:{expected_mode}:{exp_rgb}:{exp_th}" in r.stdout

        # (d) En `serve` (y `webapp`/`shell`) NO debe ejecutar autodetección ni fallar aunque
        # source_filter.py reviente y SOURCE_DIR/MS_SOURCE_DIR no existan.
        (app_dir / "scripts" / "source_filter.py").write_text("import sys; sys.exit(99)\n", encoding="utf-8")
        for subcmd in ("serve", "webapp", "shell"):
            guion_serve = f"""
set -euo pipefail
cd "{app_dir}"
MODE="3d"
SOURCE_DIR="{tmp_path / "inexistente"}"
MS_SOURCE_DIR="{tmp_path / "no_ms"}"
set -- {subcmd}
{bloque}
echo "CMD_OK:$MODE"
"""
            r_srv = subprocess.run(["bash", "-c", guion_serve], capture_output=True, text=True, timeout=15)
            assert r_srv.returncode == 0, f"{subcmd} falló: {r_srv.stdout + r_srv.stderr}"
            assert "CMD_OK:3d" in r_srv.stdout

    def test_quality_estimate_mode_thermal_fija_rgb_en_cero(self, tmp_path: Path):
        app_dir = tmp_path / "app"
        (app_dir / "scripts").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "source_filter.py", app_dir / "scripts" / "source_filter.py")
        (app_dir / "core").symlink_to(REPO / "core")
        (app_dir / "scripts" / "hardware.py").write_text(
            "import json, os, sys\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'preset':\n"
            "    print('\\n'.join(['cartografico', 'Cartográfico', 'medium', 'high', '4', '8000', '8', 'incremental', '1', '0']))\n"
            "def estimate_message(preset, n_imgs, terreno='plano', por_sensor=None):\n"
            "    expected = json.loads(os.environ['EXPECTED_POR_SENSOR'])\n"
            "    assert por_sensor == expected, f'{por_sensor} != {expected}'\n"
            "    assert n_imgs == sum(expected.values()), f'{n_imgs} != {expected}'\n"
            "    return {\n"
            "        'hardware': {'cores': 4, 'mem_available_mb': 8192, 'gpu': False, 'gpu_name': None},\n"
            "        'modelo_texto': 'modelo ok',\n"
            "        'resolucion_texto': 'resolucion ok',\n"
            "        'tiempo_texto': 'tiempo ok',\n"
            "    }\n",
            encoding="utf-8",
        )

        # Carpeta mixta con RGB + térmicas, pero corriendo con MODE=thermal -> rgb=0
        mix_src = tmp_path / "mix"
        mix_src.mkdir()
        (mix_src / "DJI_0001_V.JPG").write_bytes(b"v")
        (mix_src / "DJI_0002_V.JPG").write_bytes(b"v")
        (mix_src / "DJI_0001_T.JPG").write_bytes(b"t")

        env = {
            **os.environ,
            "RAPTOR_APP_DIR": str(app_dir),
            "SOURCE_DIR": str(mix_src),
            "MS_SOURCE_DIR": str(tmp_path / "no_ms"),
            "MODE": "thermal",
            "PRESET": "cartografico",
            "EXPECTED_POR_SENSOR": json.dumps({"rgb": 0, "thermal": 1, "multispectral": 0}),
        }
        r = subprocess.run(
            ["bash", str(ENTRYPOINT), "quality-estimate"],
            cwd=str(app_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stdout + r.stderr


class TestEntrypointOdmPrepArgsAndOrder:
    def test_odm_prep_thermal_despacha_por_backend_y_falla_en_mezcla_o_sin_planck(self, tmp_path: Path):
        src_txt = ENTRYPOINT.read_text(encoding="utf-8")
        fn_prep = _extraer_funcion(src_txt, "_odm_prep")

        work = tmp_path / "work"
        (work / "scripts").mkdir(parents=True)
        (work / "data" / "termica_mosaico").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "source_filter.py", work / "scripts" / "source_filter.py")
        (work / "core").symlink_to(REPO / "core")

        def _run_prep(extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
            guion = f"""
set -euo pipefail
cd "{work}"
PREP_SPLIT=2
make() {{ echo "MAKE:$1:TB=${{THERMAL_BACKEND:-unset}}"; }}
{fn_prep}
_odm_prep thermal
"""
            env = {k: v for k, v in os.environ.items() if k not in ("THERMAL_BACKEND", "RAPTOR_THERMAL_NON_DIRP")}
            if extra_env:
                env.update(extra_env)
            return subprocess.run(["bash", "-c", guion], env=env, capture_output=True, text=True, timeout=15)

        th_dir = work / "data" / "termica_mosaico"

        # 1. dji_dirp (*_T.JPG)
        (th_dir / "DJI_0001_T.JPG").write_bytes(b"dji")
        r_dji = _run_prep()
        assert r_dji.returncode == 0, r_dji.stderr
        assert re.findall(r"MAKE:([^:]+):", r_dji.stdout) == [
            "sdk-convert",
            "triage-thermal-level0",
            "denoise-thermal",
            "prepare-thermal-native",
        ]

        # 2. flir_rjpeg_native (con constantes Planck válidas)
        (th_dir / "DJI_0001_T.JPG").unlink()
        _write_flir_rjpeg(th_dir / "FLIR_0001.jpg", include_planck=True)
        r_flir = _run_prep()
        assert r_flir.returncode == 0, r_flir.stdout + r_flir.stderr
        assert r_flir.stdout.strip().splitlines() == ["MAKE:prepare-thermal-native:TB=flir_rjpeg_native"]

        # 3. radiometric_tiff
        (th_dir / "FLIR_0001.jpg").unlink()
        _write_radiometric_float32_tiff(th_dir / "WIRIS_0001.tif")
        r_tif = _run_prep()
        assert r_tif.returncode == 0, r_tif.stdout + r_tif.stderr
        assert r_tif.stdout.strip().splitlines() == ["MAKE:prepare-thermal-native:TB=radiometric_tiff"]

        # 4. Mezcla de backends (TIFF radiométrico + FLIR R-JPEG) -> aborta con error claro
        _write_flir_rjpeg(th_dir / "FLIR_0002.jpg", include_planck=True)
        r_mix = _run_prep()
        assert r_mix.returncode != 0
        assert "MAKE:" not in r_mix.stdout

        # 5. FLIR sin constantes Planck (cuando exiftool está disponible en el entorno) -> aborta
        for f in th_dir.iterdir():
            f.unlink()
        _write_flir_rjpeg(th_dir / "FLIR_BAD.jpg", include_planck=False)
        if shutil.which("exiftool"):
            r_bad_flir = _run_prep()
            assert r_bad_flir.returncode != 0
            assert "MAKE:" not in r_bad_flir.stdout

        # 6. Rollback RAPTOR_THERMAL_NON_DIRP=0 -> fuerza dji_dirp
        r_rb = _run_prep({"RAPTOR_THERMAL_NON_DIRP": "0"})
        assert r_rb.returncode == 0, r_rb.stderr
        assert "MAKE:sdk-convert:" in r_rb.stdout

    def test_odm_args_thermal_autotune_dji_freeze_y_overrides_usuario(self, tmp_path: Path):
        src_txt = ENTRYPOINT.read_text(encoding="utf-8")
        fn_args = _extraer_funcion(src_txt, "_odm_args")
        meta_dir = tmp_path / "processing" / "thermal_native_odm"
        meta_dir.mkdir(parents=True)
        meta_file = meta_dir / ".raptor_thermal_meta.json"

        def _eval_args(extra_env: dict[str, str] | None = None) -> str:
            guion = f"""
set -euo pipefail
cd "{tmp_path}"
FEAT_QUALITY=high; PC_QUALITY=medium; ODM_RES_CM=4
MIN_FEATURES=8000; MATCHER_NEIGHBORS=8; SFM_ALGORITHM=incremental
FAST_ORTHOPHOTO_THERMAL=0
{fn_args}
_odm_args thermal
"""
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("THERMAL_ORTHO_RES_CM", "RAPTOR_THERMAL_NO_AUTOTUNE", "RAPTOR_THERMAL_NON_DIRP")
            }
            if extra_env:
                env.update(extra_env)
            r = subprocess.run(["bash", "-c", guion], env=env, capture_output=True, text=True, timeout=15)
            assert r.returncode == 0, r.stderr
            return " ".join(r.stdout.split())

        # 1. flir_rjpeg_native baja res (336x256): aplica ultra, matcher-neighbors 16 y GSD 19.6
        meta_file.write_text(
            json.dumps(
                {
                    "backend": "flir_rjpeg_native",
                    "width": 336,
                    "height": 256,
                    "low_res_sensor": True,
                    "recommended_odm_overrides": {
                        "feature_quality": "ultra",
                        "matcher_neighbors": 16,
                        "orthophoto_resolution_cm": 19.6,
                    },
                }
            ),
            encoding="utf-8",
        )
        args_flir = _eval_args()
        assert "--feature-quality ultra" in args_flir
        assert "--matcher-neighbors 16" in args_flir
        assert "--orthophoto-resolution 19.6" in args_flir
        assert "--radiometric-calibration camera" in args_flir

        # 2. THERMAL_ORTHO_RES_CM explícito gana sobre el GSD autotune
        args_user_res = _eval_args({"THERMAL_ORTHO_RES_CM": "11.5"})
        assert "--orthophoto-resolution 11.5" in args_user_res
        assert "--feature-quality ultra" in args_user_res

        # 3. RAPTOR_THERMAL_NO_AUTOTUNE=1 desactiva overrides automáticos del JSON
        #    (conservando el piso base LWIR de B1 para presets no-tácticos: sift, ultra, 18000, 16)
        args_no_auto = _eval_args({"RAPTOR_THERMAL_NO_AUTOTUNE": "1"})
        assert "--feature-quality high" in args_no_auto
        assert "--feature-type sift" in args_no_auto
        assert "--pc-quality ultra" in args_no_auto
        assert "--min-num-features 18000" in args_no_auto
        assert "--matcher-neighbors 16" in args_no_auto
        assert "--orthophoto-resolution 4" in args_no_auto

        # 4. backend == dji_dirp NUNCA adopta overrides del JSON (ej. matcher_neighbors 32,
        #    feature_quality ultra, res 25.0), salvo THERMAL_ORTHO_RES_CM explícito del usuario
        meta_file.write_text(
            json.dumps(
                {
                    "backend": "dji_dirp",
                    "recommended_odm_overrides": {
                        "feature_quality": "ultra",
                        "matcher_neighbors": 32,
                        "orthophoto_resolution_cm": 25.0,
                    },
                }
            ),
            encoding="utf-8",
        )
        args_dji = _eval_args()
        assert "--feature-quality high" in args_dji
        assert "--matcher-neighbors 16" in args_dji
        assert "--matcher-neighbors 32" not in args_dji
        assert "--orthophoto-resolution 4" in args_dji

        args_dji_res = _eval_args({"THERMAL_ORTHO_RES_CM": "9.2"})
        assert "--feature-quality high" in args_dji_res
        assert "--matcher-neighbors 16" in args_dji_res
        assert "--orthophoto-resolution 9.2" in args_dji_res

    def test_verificar_semilla_camara_soporta_brown_focal_x_y_perspective_focal(self, tmp_path: Path):
        src_txt = ENTRYPOINT.read_text(encoding="utf-8")
        fn_semilla = _extraer_funcion(src_txt, "_verificar_semilla_camara")

        proj = tmp_path / "processing" / "thermal_native_odm"
        (proj / "opensfm").mkdir(parents=True)
        seed = proj / ".raptor_camera_seed.json"
        models = proj / "opensfm" / "camera_models.json"
        recon = proj / "opensfm" / "reconstruction.json"
        logfile = tmp_path / "odm_thermal.log"
        logfile.write_text("", encoding="utf-8")

        seed.write_text(
            json.dumps(
                {
                    "dji flir 336 256 brown 1.5723": {"projection_type": "brown", "focal_x": 1.572327},
                    "flir tau2 336 256 perspective 1.5723": {"projection_type": "perspective", "focal": 1.572327},
                }
            ),
            encoding="utf-8",
        )
        models.write_text(
            json.dumps(
                {
                    "v2 dji flir 336 256 brown 1.5723": {"focal_x": 1.572327},
                    "v2 flir tau2 336 256 perspective 1.5723": {"focal": 1.572327},
                }
            ),
            encoding="utf-8",
        )
        recon.write_text(
            json.dumps(
                [
                    {
                        "cameras": {
                            "v2 dji flir 336 256 brown 1.5723": {"focal_x": 1.5720},
                            "v2 flir tau2 336 256 perspective 1.5723": {"focal": 1.5725},
                        }
                    }
                ]
            ),
            encoding="utf-8",
        )

        guion = f"""
set -euo pipefail
{fn_semilla}
_verificar_semilla_camara "{proj}" "{seed}" "{logfile}"
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stderr
        assert r.stdout.count("✅ Semilla intrínseca aplicada en OpenSfM") == 2, r.stdout

    def test_orden_estructural_y_dinamico_odm_prep_antes_de_odm_args(self, tmp_path: Path):
        src = ENTRYPOINT.read_text(encoding="utf-8")
        # 1. Verificación estructural: en el bucle de despacho de sensores,
        # `_odm_prep "$_label"` aparece estrictamente antes de `$(_odm_args "$_label")`
        # y no hay ninguna evaluación temprana de `_odm_args` antes de `_odm_prep`.
        def_args_end = src.index("_odm_post() {")
        cuerpo_ejecucion = src[def_args_end:]
        pos_prep = cuerpo_ejecucion.index('_odm_prep "$_label"')
        pos_args = cuerpo_ejecucion.index('$(_odm_args "$_label")')
        assert pos_prep < pos_args, "_odm_prep debe ejecutarse antes de evaluar _odm_args"
        assert cuerpo_ejecucion.count("_odm_args") == 1, "_odm_args solo debe evaluarse tras _odm_prep"

        # 2. Verificación dinámica sobre el bloque real de despacho:
        # `.raptor_thermal_meta.json` creado DENTRO de `_odm_prep` ya es visto por `run_odm` en la corrida 1.
        ini = src.index("_odm_mp() {")
        fin = src.index('[[ "$DO_TRIM" -eq 1 ]] && pipeline_progress_done "Reconstrucción y recortes listos"', ini)
        bloque_despacho = src[ini:fin]

        guion = f"""
set -uo pipefail
cd "{tmp_path}"
mkdir -p outputs/logs processing/thermal_native_odm
SKIP_ODM=0
RUN_RGB=0; RUN_THERMAL=1; RUN_MULTISPECTRAL=0; DO_DBAND=0
PRESET=cartografico; PRESET_NOMBRE=cartografico; PRESET_TITULO=Cartográfico
PC_QUALITY=medium; FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000
SFM_ALGORITHM=incremental; MATCHER_NEIGHBORS=8
HYBRID_BA=1; HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
FAST_ORTHOPHOTO_RGB=0; FAST_ORTHOPHOTO_THERMAL=0; PREP_SPLIT=2
THERMAL_BACKEND=flir_rjpeg_native
nproc() {{ echo 8; }}
publish_partial() {{ :; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '1\\n4\\n8\\n'
    return 0
  fi
  if [[ "$1" == scripts/export_* || "$1" == scripts/notify_* ]]; then
    return 0
  fi
  command python3 "$@"
}}
make() {{
  if [[ "$1" == "prepare-thermal-native" ]]; then
    cat > processing/thermal_native_odm/.raptor_thermal_meta.json <<'JSON'
{{"backend": "flir_rjpeg_native", "recommended_odm_overrides": {{"feature_quality": "ultra", "matcher_neighbors": 16, "orthophoto_resolution_cm": 18.4}}}}
JSON
  fi
  return 0
}}
run_odm() {{
  echo "RUN_ODM_ARGS:$*" > "{tmp_path}/captured_odm_args.txt"
  return 0
}}
{bloque_despacho}
for _l in "${{ODM_ORDEN[@]}}"; do
  while [[ ! -f "outputs/logs/.sensor_estado_${{_l}}" ]]; do sleep 0.05; done
done
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=20)
        assert r.returncode == 0, r.stdout + r.stderr
        captured = (tmp_path / "captured_odm_args.txt").read_text(encoding="utf-8")
        assert "--feature-quality ultra" in captured, captured
        assert "--matcher-neighbors 16" in captured, captured
        assert "--orthophoto-resolution 18.4" in captured, captured


# ── 4. raptor CLI ───────────────────────────────────────────────────────


class TestRaptorCliThermalFlags:
    _THERMAL_RADIOMETRIC_VARS = (
        "THERMAL_EMISSIVITY",
        "THERMAL_HUMIDITY",
        "THERMAL_DISTANCE",
        "THERMAL_REFLECTION",
    )

    @staticmethod
    def _extract_env_pairs(argv: list[str]) -> list[tuple[str, str]]:
        """Extrae pares ordenados (KEY, VAL) de tokens exactos `['-e', 'KEY=VAL']`."""
        pairs: list[tuple[str, str]] = []
        i = 0
        while i < len(argv):
            if argv[i] == "-e" and i + 1 < len(argv) and "=" in argv[i + 1]:
                k, v = argv[i + 1].split("=", 1)
                pairs.append((k, v))
                i += 2
            else:
                i += 1
        return pairs

    def _run_raptor_with_fake_docker(
        self,
        tmp_path: Path,
        cli_args: list[str],
        extra_env: dict[str, str] | None = None,
    ) -> list[list[str]]:
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir(exist_ok=True)
        log_docker = tmp_path / "docker_calls.jsonl"
        if log_docker.exists():
            log_docker.unlink()
        fake_docker = fake_bin / "docker"
        fake_docker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            'if len(sys.argv) > 1 and sys.argv[1] == "info":\n'
            "    sys.exit(0)\n"
            f'with open({str(log_docker)!r}, "a", encoding="utf-8") as fh:\n'
            '    fh.write(json.dumps(sys.argv[1:]) + "\\n")\n',
            encoding="utf-8",
        )
        fake_docker.chmod(0o755)

        env = {k: v for k, v in os.environ.items() if k not in self._THERMAL_RADIOMETRIC_VARS}
        env.update(
            {
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "RAPTOR_SG_REEXEC": "1",
                "NO_GPU": "1",
            }
        )
        if extra_env:
            env.update(extra_env)

        r = subprocess.run(
            ["bash", str(RAPTOR_CLI), *cli_args],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        return [json.loads(line) for line in log_docker.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_help_documenta_mode_thermal_backend_y_res_cm(self):
        r = subprocess.run(
            ["bash", str(RAPTOR_CLI), "run", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stderr
        assert "thermal" in r.stdout
        assert "--thermal-backend" in r.stdout
        assert "flir_rjpeg_native" in r.stdout
        assert "radiometric_tiff" in r.stdout
        assert "--thermal-res-cm" in r.stdout
        for var in self._THERMAL_RADIOMETRIC_VARS:
            assert var in r.stdout
        for default_txt in ("0.96", "15.0", "25.0", "19.0"):
            assert default_txt in r.stdout

    @pytest.mark.parametrize(
        "extra_args,err_substr",
        [
            (["--thermal-backend", "invalido"], "--thermal-backend inválido"),
            (["--thermal-res-cm", "0"], "--thermal-res-cm"),
            (["--thermal-res-cm", "-4.5"], "--thermal-res-cm"),
            (["--thermal-res-cm", "abc"], "--thermal-res-cm"),
        ],
    )
    def test_rechaza_argumentos_termicos_invalidos(self, tmp_path: Path, extra_args: list[str], err_substr: str):
        r = subprocess.run(
            ["bash", str(RAPTOR_CLI), "run", "--input", str(tmp_path), *extra_args],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 2
        assert err_substr in r.stderr

    def test_pasa_flags_y_propaga_env_vars_a_docker_run(self, tmp_path: Path):
        in_dir = tmp_path / "vuelo_flir"
        in_dir.mkdir()
        runs_dir = tmp_path / "runs"

        calls = self._run_raptor_with_fake_docker(
            tmp_path,
            [
                "run",
                "--input",
                str(in_dir),
                "--runs",
                str(runs_dir),
                "--mode",
                "thermal",
                "--thermal-backend",
                "flir_rjpeg_native",
                "--thermal-res-cm",
                "14.5",
                "--no-gpu",
            ],
            extra_env={
                "RAPTOR_THERMAL_NON_DIRP": "0",
                "RAPTOR_THERMAL_NO_AUTOTUNE": "1",
            },
        )
        run_calls = [c for c in calls if c and c[-1] == "run"]
        assert len(run_calls) == 1, calls
        pairs = self._extract_env_pairs(run_calls[0])
        assert ("MODE", "thermal") in pairs
        assert ("THERMAL_BACKEND", "flir_rjpeg_native") in pairs
        assert ("THERMAL_ORTHO_RES_CM", "14.5") in pairs
        assert ("RAPTOR_THERMAL_NON_DIRP", "0") in pairs
        assert ("RAPTOR_THERMAL_NO_AUTOTUNE", "1") in pairs

    @pytest.mark.parametrize(
        "thermal_env",
        [
            {
                "THERMAL_EMISSIVITY": "0.95",
                "THERMAL_HUMIDITY": "65",
                "THERMAL_DISTANCE": "20",
                "THERMAL_REFLECTION": "24",
            },
            # Valores borde: verifica reenvío literal del wrapper (la validación de rangos es SSOT en core/thermal_params.py).
            {
                "THERMAL_EMISSIVITY": "0",
                "THERMAL_HUMIDITY": "0",
                "THERMAL_DISTANCE": "0",
                "THERMAL_REFLECTION": "-10",
            },
        ],
    )
    def test_propaga_thermal_radiometric_vars_cuando_definidas(self, tmp_path: Path, thermal_env: dict[str, str]):
        in_dir = tmp_path / "vuelo"
        in_dir.mkdir()
        runs_dir = tmp_path / "runs"

        calls = self._run_raptor_with_fake_docker(
            tmp_path,
            ["run", "--input", str(in_dir), "--runs", str(runs_dir), "--no-gpu"],
            extra_env=thermal_env,
        )
        run_calls = [c for c in calls if c and c[-1] == "run"]
        assert len(run_calls) == 1, calls
        pairs = self._extract_env_pairs(run_calls[0])
        for k, v in thermal_env.items():
            assert (k, v) in pairs, pairs

    def test_omite_thermal_radiometric_vars_cuando_no_definidas(self, tmp_path: Path):
        in_dir = tmp_path / "vuelo"
        in_dir.mkdir()
        runs_dir = tmp_path / "runs"

        calls = self._run_raptor_with_fake_docker(
            tmp_path,
            ["run", "--input", str(in_dir), "--runs", str(runs_dir), "--no-gpu"],
        )
        run_calls = [c for c in calls if c and c[-1] == "run"]
        assert len(run_calls) == 1, calls
        keys = {k for k, _ in self._extract_env_pairs(run_calls[0])}
        assert keys.isdisjoint(self._THERMAL_RADIOMETRIC_VARS), keys

    def test_omite_thermal_radiometric_vars_vacias_o_solo_espacios(self, tmp_path: Path):
        in_dir = tmp_path / "vuelo"
        in_dir.mkdir()
        runs_dir = tmp_path / "runs"

        calls = self._run_raptor_with_fake_docker(
            tmp_path,
            ["run", "--input", str(in_dir), "--runs", str(runs_dir), "--no-gpu"],
            extra_env={
                "THERMAL_EMISSIVITY": "",
                "THERMAL_HUMIDITY": "   ",
                "THERMAL_DISTANCE": "\t  ",
                "THERMAL_REFLECTION": " \n ",
            },
        )
        run_calls = [c for c in calls if c and c[-1] == "run"]
        assert len(run_calls) == 1, calls
        keys = {k for k, _ in self._extract_env_pairs(run_calls[0])}
        assert keys.isdisjoint(self._THERMAL_RADIOMETRIC_VARS), keys

    def test_propaga_subconjunto_parcial_thermal_radiometric_vars(self, tmp_path: Path):
        in_dir = tmp_path / "vuelo"
        in_dir.mkdir()
        runs_dir = tmp_path / "runs"

        calls = self._run_raptor_with_fake_docker(
            tmp_path,
            ["run", "--input", str(in_dir), "--runs", str(runs_dir), "--no-gpu"],
            extra_env={
                "THERMAL_EMISSIVITY": "0.95",
                "THERMAL_HUMIDITY": "",
                "THERMAL_REFLECTION": "-10",
            },
        )
        run_calls = [c for c in calls if c and c[-1] == "run"]
        assert len(run_calls) == 1, calls
        thermal_pairs = [
            (k, v) for k, v in self._extract_env_pairs(run_calls[0]) if k in self._THERMAL_RADIOMETRIC_VARS
        ]
        assert thermal_pairs == [
            ("THERMAL_EMISSIVITY", "0.95"),
            ("THERMAL_REFLECTION", "-10"),
        ]

    def test_webapp_fg_propaga_thermal_vars_y_respeta_precedencia_flag_env(self, tmp_path: Path):
        runs_dir = tmp_path / "runs"

        # 1. Definidas -> propagadas a docker run ... webapp
        urban_env = {
            "THERMAL_EMISSIVITY": "0.95",
            "THERMAL_HUMIDITY": "65",
            "THERMAL_DISTANCE": "20",
            "THERMAL_REFLECTION": "24",
        }
        calls_set = self._run_raptor_with_fake_docker(
            tmp_path,
            ["webapp", "--fg", "--runs", str(runs_dir), "--no-gpu"],
            extra_env=urban_env,
        )
        web_calls = [c for c in calls_set if c and c[-1] == "webapp"]
        assert len(web_calls) == 1, calls_set
        pairs_set = self._extract_env_pairs(web_calls[0])
        for k, v in urban_env.items():
            assert (k, v) in pairs_set, pairs_set

        # 2. No definidas o vacías/solo espacios -> omitidas
        for env_case in (
            None,
            {"THERMAL_EMISSIVITY": "", "THERMAL_HUMIDITY": "   ", "THERMAL_DISTANCE": "\t", "THERMAL_REFLECTION": ""},
        ):
            calls_empty = self._run_raptor_with_fake_docker(
                tmp_path,
                ["webapp", "--fg", "--runs", str(runs_dir), "--no-gpu"],
                extra_env=env_case,
            )
            web_empty = [c for c in calls_empty if c and c[-1] == "webapp"]
            assert len(web_empty) == 1, calls_empty
            keys_empty = {k for k, _ in self._extract_env_pairs(web_empty[0])}
            assert keys_empty.isdisjoint(self._THERMAL_RADIOMETRIC_VARS), keys_empty

        # 3. --env explícito va DESPUÉS del passthrough para que gane en docker run
        calls_override = self._run_raptor_with_fake_docker(
            tmp_path,
            [
                "webapp",
                "--fg",
                "--runs",
                str(runs_dir),
                "--no-gpu",
                "--env",
                "THERMAL_EMISSIVITY=0.90",
            ],
            extra_env={"THERMAL_EMISSIVITY": "0.95"},
        )
        web_ovr = [c for c in calls_override if c and c[-1] == "webapp"]
        assert len(web_ovr) == 1, calls_override
        em_values = [v for k, v in self._extract_env_pairs(web_ovr[0]) if k == "THERMAL_EMISSIVITY"]
        assert em_values == ["0.95", "0.90"]

    def test_puente_raptor_run_a_convert_thermal_tiff_y_resolve_thermal_params(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from core.thermal_params import (
            SIATA_DISTANCE,
            SIATA_EMISSIVITY,
            SIATA_HUMIDITY,
            SIATA_REFLECTION,
            resolve_thermal_params,
        )

        in_dir = tmp_path / "vuelo_dji"
        in_dir.mkdir()
        _write_minimal_jpeg(in_dir / "DJI_0001_T.JPG", w=640, h=512)
        runs_dir = tmp_path / "runs"

        def _capture_thermal_env(extra_env: dict[str, str] | None) -> dict[str, str]:
            calls = self._run_raptor_with_fake_docker(
                tmp_path,
                ["run", "--input", str(in_dir), "--runs", str(runs_dir), "--no-gpu"],
                extra_env=extra_env,
            )
            run_calls = [c for c in calls if c and c[-1] == "run"]
            assert len(run_calls) == 1, calls
            return {k: v for k, v in self._extract_env_pairs(run_calls[0]) if k in self._THERMAL_RADIOMETRIC_VARS}

        def _apply_isolated_thermal_env(captured: dict[str, str]) -> None:
            for k in self._THERMAL_RADIOMETRIC_VARS:
                monkeypatch.delenv(k, raising=False)
            for k, v in captured.items():
                monkeypatch.setenv(k, v)

        # (1) Variables urbanas capturadas desde `raptor run` → resolve_thermal_params + overrides explícitos
        urban_captured = _capture_thermal_env(
            {
                "THERMAL_EMISSIVITY": "0.95",
                "THERMAL_HUMIDITY": "65",
                "THERMAL_DISTANCE": "20",
                "THERMAL_REFLECTION": "24",
            }
        )
        assert urban_captured == {
            "THERMAL_EMISSIVITY": "0.95",
            "THERMAL_HUMIDITY": "65",
            "THERMAL_DISTANCE": "20",
            "THERMAL_REFLECTION": "24",
        }
        _apply_isolated_thermal_env(urban_captured)

        resolved_urban = resolve_thermal_params()
        assert resolved_urban == {
            "emissivity": 0.95,
            "humidity": 65.0,
            "distance": 20.0,
            "reflection": 24.0,
            "source": "custom",
        }

        # Overrides explícitos siguen ganando sobre las variables propagadas
        resolved_override = resolve_thermal_params(emissivity=0.92, reflection=-10.0)
        assert resolved_override == {
            "emissivity": 0.92,
            "humidity": 65.0,
            "distance": 20.0,
            "reflection": -10.0,
            "source": "custom",
        }

        # (2) Puente real hacia scripts/convert_thermal_tiff.py:main()
        pytest.importorskip("osgeo")
        import convert_thermal_tiff as ctt

        fake_irp = tmp_path / "fake_dji_irp"
        fake_irp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_irp.chmod(0o755)
        monkeypatch.setattr(ctt, "DJI_IRP", str(fake_irp))
        monkeypatch.setattr(ctt, "_jpeg_size", lambda _path: (640, 512))
        monkeypatch.delenv("THERMAL_BACKEND", raising=False)

        captured_calls: list[tuple[float, float, float, float]] = []

        def _spy_convert_one(src_jpg, dst_tif, emissivity=None, humidity=None, distance=None, reflection=None):
            captured_calls.append((emissivity, humidity, distance, reflection))
            return True

        monkeypatch.setattr(ctt, "convert_one", _spy_convert_one)
        monkeypatch.setattr(ctt, "_copy_exif_batch", lambda *_a, **_kw: None)

        # (2a) Flujo urbano propagado desde `raptor run` → convert_one recibe exactos (0.95, 65.0, 20.0, 24.0)
        dst_urban = tmp_path / "out_urban"
        monkeypatch.setattr("sys.argv", ["convert_thermal_tiff.py", str(in_dir), str(dst_urban)])
        ctt.main()
        assert captured_calls == [(0.95, 65.0, 20.0, 24.0)]
        sidecar_urban = json.loads((dst_urban / "thermal_params.json").read_text(encoding="utf-8"))
        assert sidecar_urban["emissivity"] == 0.95
        assert sidecar_urban["humidity_requested_pct"] == 65.0
        assert sidecar_urban["distance_m"] == 20.0
        assert sidecar_urban["reflection_c"] == 24.0
        assert sidecar_urban["parameter_source"] == "custom"

        # (2b) Flujo sin definir y con solo espacios en `raptor run` → convert_one recibe defaults SIATA
        for idx, env_case in enumerate(
            (
                None,
                {
                    "THERMAL_EMISSIVITY": "",
                    "THERMAL_HUMIDITY": "   ",
                    "THERMAL_DISTANCE": "\t",
                    "THERMAL_REFLECTION": " ",
                },
            )
        ):
            empty_captured = _capture_thermal_env(env_case)
            assert empty_captured == {}
            _apply_isolated_thermal_env(empty_captured)
            captured_calls.clear()
            dst_default = tmp_path / f"out_default_{idx}"
            monkeypatch.setattr("sys.argv", ["convert_thermal_tiff.py", str(in_dir), str(dst_default)])
            ctt.main()
            assert captured_calls == [(SIATA_EMISSIVITY, SIATA_HUMIDITY, SIATA_DISTANCE, SIATA_REFLECTION)]
            sidecar_def = json.loads((dst_default / "thermal_params.json").read_text(encoding="utf-8"))
            assert sidecar_def["emissivity"] == SIATA_EMISSIVITY
            assert sidecar_def["humidity_requested_pct"] == SIATA_HUMIDITY
            assert sidecar_def["distance_m"] == SIATA_DISTANCE
            assert sidecar_def["reflection_c"] == SIATA_REFLECTION
            assert sidecar_def["parameter_source"] == "default_siata"


# ── 5. Regresiones E2E entrypoint.sh (conteo de tiles y barrera flight-quality) ──


class TestEntrypointTileCountAndFlightQualityBarrier:
    def _bloque_tiles(self) -> str:
        src = ENTRYPOINT.read_text(encoding="utf-8")
        ini = src.index('echo "Tiles (geovisor/tiles/):"')
        fin = src.index('echo "Logs de esta corrida:', ini)
        return src[ini:fin]

    def _bloque_despacho_hasta_post_barrera(self) -> str:
        src = ENTRYPOINT.read_text(encoding="utf-8")
        ini = src.index("_odm_mp() {")
        fin = src.index("python3 scripts/compute_coverage.py || true", ini)
        return src[ini:fin]

    def test_conteo_tiles_thermal_only_sin_hillshade_bajo_pipefail_no_dispara_rc1(self, tmp_path: Path):
        src_txt = ENTRYPOINT.read_text(encoding="utf-8")
        fn_resumen = _extraer_funcion(src_txt, "resumen_al_salir")
        bloque_tiles = self._bloque_tiles()

        th_tiles = tmp_path / "geovisor" / "tiles" / "thermal" / "15" / "9632"
        th_tiles.mkdir(parents=True)
        for y in (15410, 15411, 15412):
            (th_tiles / f"{y}.png").write_bytes(b"png")

        (tmp_path / "outputs").mkdir(parents=True)
        summary_file = tmp_path / "outputs" / "run_summary.json"
        summary_file.write_text(json.dumps({"ok": True, "exit_code": 0}), encoding="utf-8")

        # Si el bloque abortara con rc=1 bajo pipefail, trap EXIT llamaría a scripts/run_summary.py
        # sobrescribiendo run_summary.json con ok=False.
        (tmp_path / "scripts").mkdir(parents=True)
        (tmp_path / "scripts" / "run_summary.py").write_text(
            "import json, sys\n"
            "code = int(sys.argv[1])\n"
            "open('outputs/run_summary.json', 'w').write(json.dumps({'ok': code == 0, 'exit_code': code}))\n",
            encoding="utf-8",
        )

        assert not (tmp_path / "outputs" / "dsm.tif").exists()
        assert not (tmp_path / "geovisor" / "tiles" / "hillshade").exists()

        guion = f"""
set -euo pipefail
cd "{tmp_path}"
RAPTOR_EN_RUN=1
{fn_resumen}
trap resumen_al_salir EXIT
RUN_RGB=0
RUN_THERMAL=1
RUN_MULTISPECTRAL=0
DO_DBAND=0
{bloque_tiles}
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "  thermal: 3 tiles" in r.stdout
        assert "hillshade" not in r.stdout
        assert r.stderr == ""
        saved = json.loads(summary_file.read_text(encoding="utf-8"))
        assert saved == {"ok": True, "exit_code": 0}

    def test_conteo_tiles_con_dsm_pero_sin_carpeta_hillshade_tampoco_falla(self, tmp_path: Path):
        bloque_tiles = self._bloque_tiles()
        (tmp_path / "outputs").mkdir(parents=True)
        (tmp_path / "outputs" / "dsm.tif").write_bytes(b"dsm")
        (tmp_path / "geovisor" / "tiles" / "rgb" / "14" / "1").mkdir(parents=True)
        (tmp_path / "geovisor" / "tiles" / "rgb" / "14" / "1" / "1.png").write_bytes(b"png")

        guion = f"""
set -euo pipefail
cd "{tmp_path}"
RUN_RGB=1
RUN_THERMAL=1
RUN_MULTISPECTRAL=0
DO_DBAND=0
{bloque_tiles}
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "  rgb: 1 tiles" in r.stdout
        assert "hillshade" not in r.stdout

    def test_flight_quality_en_rgb_mas_thermal_corre_despues_de_terminar_rgb(self, tmp_path: Path):
        bloque = self._bloque_despacho_hasta_post_barrera()

        guion = f"""
set -uo pipefail
cd "{tmp_path}"
mkdir -p outputs/logs processing/rgb_odm/opensfm processing/thermal_native_odm/opensfm scripts
SKIP_ODM=0
RUN_RGB=1; RUN_THERMAL=1; RUN_MULTISPECTRAL=0; DO_DBAND=0
DO_THERMAL=1; DO_MS=0; DO_CONFIANZA=0; DO_TRIM=1
PRESET=estandar; PRESET_NOMBRE=estandar; PRESET_TITULO=Estándar
PC_QUALITY=medium; FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000
SFM_ALGORITHM=incremental; MATCHER_NEIGHBORS=8
HYBRID_BA=1; HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
FAST_ORTHOPHOTO_RGB=0; FAST_ORTHOPHOTO_THERMAL=0; PREP_SPLIT=2
STAGE=0
stage_begin() {{ STAGE=$((STAGE + 1)); }}
pipeline_progress_done() {{ :; }}
publish_partial() {{ :; }}
nproc() {{ echo 16; }}
T0=$(date +%s%N)
marca() {{ echo "EVT $1 $(( ($(date +%s%N) - T0) / 1000000 ))" >> "{tmp_path}/eventos.log"; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '2\\n4 4\\n4 4\\n'
    return 0
  fi
  return 0
}}
run_odm() {{
  local lbl="$1"
  if [[ "$lbl" == "thermal" ]]; then
    : > processing/thermal_native_odm/opensfm/reconstruction.json
    marca "thermal_odm_done"
  elif [[ "$lbl" == "rgb" ]]; then
    : > processing/rgb_odm/img_list.txt
    sleep 0.35
    : > processing/rgb_odm/opensfm/reconstruction.json
    marca "rgb_odm_done"
  fi
  return 0
}}
make() {{
  case "$1" in
    clean-dsm) : > outputs/dsm.tif ;;
    trim-edges-rgb) : > outputs/rgb_orthomosaic.tif; marca "rgb_post_done" ;;
    trim-edges-thermal) : > outputs/thermal_orthomosaic.tif; marca "thermal_post_done" ;;
    flight-quality)
      local has_rgb_recon=0 has_dsm=0 has_rgb_ortho=0 has_th_ortho=0
      [[ -f processing/rgb_odm/opensfm/reconstruction.json ]] && has_rgb_recon=1
      [[ -f outputs/dsm.tif ]] && has_dsm=1
      [[ -f outputs/rgb_orthomosaic.tif ]] && has_rgb_ortho=1
      [[ -f outputs/thermal_orthomosaic.tif ]] && has_th_ortho=1
      echo "FQ recon=${{has_rgb_recon}} dsm=${{has_dsm}} rgb=${{has_rgb_ortho}} th=${{has_th_ortho}}" >> "{tmp_path}/fq_calls.log"
      marca "flight_quality"
      ;;
    *) : ;;
  esac
  return 0
}}
{bloque}
echo "PIPELINE_HAD_FAILURE=$PIPELINE_HAD_FAILURE"
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "PIPELINE_HAD_FAILURE=0" in r.stdout

        fq_calls = (tmp_path / "fq_calls.log").read_text(encoding="utf-8").splitlines()
        assert len(fq_calls) >= 1
        # La última ejecución de flight-quality DEBE ver RGB + DSM + térmico ya terminados
        assert fq_calls[-1] == "FQ recon=1 dsm=1 rgb=1 th=1", fq_calls

        eventos = [ln.split() for ln in (tmp_path / "eventos.log").read_text(encoding="utf-8").splitlines()]
        t_rgb_post = max(int(t) for _, ev, t in eventos if ev == "rgb_post_done")
        t_last_fq = [int(t) for _, ev, t in eventos if ev == "flight_quality"][-1]
        idx_rgb_post = max(i for i, (_, ev, _) in enumerate(eventos) if ev == "rgb_post_done")
        idx_last_fq = max(i for i, (_, ev, _) in enumerate(eventos) if ev == "flight_quality")
        assert idx_last_fq > idx_rgb_post, eventos
        assert t_last_fq >= t_rgb_post, eventos

    def test_flight_quality_en_thermal_only_no_se_duplica_tras_barrera(self, tmp_path: Path):
        bloque = self._bloque_despacho_hasta_post_barrera()

        guion = f"""
set -uo pipefail
cd "{tmp_path}"
mkdir -p outputs/logs processing/thermal_native_odm/opensfm scripts
SKIP_ODM=0
RUN_RGB=0; RUN_THERMAL=1; RUN_MULTISPECTRAL=0; DO_DBAND=0
DO_THERMAL=1; DO_MS=0; DO_CONFIANZA=0; DO_TRIM=1
PRESET=estandar; PRESET_NOMBRE=estandar; PRESET_TITULO=Estándar
PC_QUALITY=medium; FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000
SFM_ALGORITHM=incremental; MATCHER_NEIGHBORS=8
HYBRID_BA=1; HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
FAST_ORTHOPHOTO_RGB=0; FAST_ORTHOPHOTO_THERMAL=0; PREP_SPLIT=2
THERMAL_BACKEND=flir_rjpeg_native
STAGE=0
stage_begin() {{ STAGE=$((STAGE + 1)); }}
pipeline_progress_done() {{ :; }}
publish_partial() {{ :; }}
nproc() {{ echo 8; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '1\\n4\\n4\\n'
    return 0
  fi
  return 0
}}
run_odm() {{ : > processing/thermal_native_odm/opensfm/reconstruction.json; return 0; }}
make() {{
  if [[ "$1" == "flight-quality" ]]; then
    echo "FQ_CALL" >> "{tmp_path}/fq_thermal_only.log"
  fi
  return 0
}}
{bloque}
echo "PIPELINE_HAD_FAILURE=$PIPELINE_HAD_FAILURE"
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=20)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "PIPELINE_HAD_FAILURE=0" in r.stdout
        calls = (tmp_path / "fq_thermal_only.log").read_text(encoding="utf-8").splitlines()
        assert calls == ["FQ_CALL"]

    def test_flight_quality_en_rgb_only_no_invoca_flight_quality(self, tmp_path: Path):
        bloque = self._bloque_despacho_hasta_post_barrera()

        guion = f"""
set -uo pipefail
cd "{tmp_path}"
mkdir -p outputs/logs processing/rgb_odm/opensfm scripts
SKIP_ODM=0
RUN_RGB=1; RUN_THERMAL=0; RUN_MULTISPECTRAL=0; DO_DBAND=0
DO_THERMAL=0; DO_MS=0; DO_CONFIANZA=0; DO_TRIM=1
PRESET=estandar; PRESET_NOMBRE=estandar; PRESET_TITULO=Estándar
PC_QUALITY=medium; FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000
SFM_ALGORITHM=incremental; MATCHER_NEIGHBORS=8
HYBRID_BA=1; HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
FAST_ORTHOPHOTO_RGB=0; FAST_ORTHOPHOTO_THERMAL=0; PREP_SPLIT=2
STAGE=0
stage_begin() {{ STAGE=$((STAGE + 1)); }}
pipeline_progress_done() {{ :; }}
publish_partial() {{ :; }}
nproc() {{ echo 8; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '1\\n4\\n4\\n'
    return 0
  fi
  return 0
}}
run_odm() {{ : > processing/rgb_odm/opensfm/reconstruction.json; return 0; }}
make() {{
  if [[ "$1" == "flight-quality" ]]; then
    echo "FQ_CALL" >> "{tmp_path}/fq_rgb_only.log"
  fi
  return 0
}}
{bloque}
echo "PIPELINE_HAD_FAILURE=$PIPELINE_HAD_FAILURE"
"""
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=20)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "PIPELINE_HAD_FAILURE=0" in r.stdout
        assert not (tmp_path / "fq_rgb_only.log").exists()
