"""Tests integrales para puntos de control terrestre (GCP) en RAPTOR (invariantes M1–M11).

Cubre:
  - Parser sintáctico y validación de CRS con paridad ODM 3.6.2.
  - Emparejamiento multi-sensor (RGB, térmico, multiespectral banda primaria, D-band),
    límites de píxel, colisiones M8 y geometría mínima M1.
  - CLI `gcp_utils.py` (`validate-staged`, `stage`, `collect-summary`).
  - `subsample_photos.py --gcp` (pinning de capturas con GCP).
  - `trim_low_overlap_edges.py` (guarda M3 de DSM externo ante amarre GCP mixto).
  - Lanzador `raptor` CLI y `docker/entrypoint.sh` (M4, M5, M6, M7, M9).
  - Consolidación post-ODM, informe HTML (`export_report.py`), resumen JSON
    (`run_summary.py`) y exportación con guardas geoidales M2 y Shapefile OGR.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
ENTRYPOINT = REPO / "docker" / "entrypoint.sh"
RAPTOR_CLI = REPO / "raptor"
GCP_UTILS_SCRIPT = SCRIPTS / "gcp_utils.py"
SUBSAMPLE_SCRIPT = SCRIPTS / "subsample_photos.py"
EXPORT_REPORT_SCRIPT = SCRIPTS / "export_report.py"

import gcp_utils  # noqa: E402


# ── Helpers ────────────────────────────────────────────────────────────────


def _make_gcp_text(header: str, rows: list[str]) -> str:
    return "\n".join([header, *rows]) + "\n"


def _good_5gcp_rows(images: list[str], prefix: str = "GCP") -> list[str]:
    """5 puntos no colineales en EPSG:32618 con 3 observaciones cada uno."""
    pts = [
        (466000.0, 708900.0, 1500.0),
        (466100.0, 708900.0, 1502.0),
        (466100.0, 709000.0, 1505.0),
        (466000.0, 709000.0, 1501.0),
        (466050.0, 708950.0, 1503.0),
    ]
    rows: list[str] = []
    for i, (x, y, z) in enumerate(pts, start=1):
        for j in range(3):
            img = images[(i + j) % len(images)]
            rows.append(f"{x} {y} {z} {10 + i * 5} {20 + j * 5} {img} {prefix}_{i}")
    return rows


def _extraer_funcion(texto: str, nombre: str) -> str:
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


def _cargar_funciones_odm() -> str:
    txt = ENTRYPOINT.read_text(encoding="utf-8")
    return "\n\n".join(
        [
            _extraer_funcion(txt, "_firma_proyecto_odm"),
            _extraer_funcion(txt, "_verificar_semilla_camara"),
            _extraer_funcion(txt, "_odm_stage_finished"),
            _extraer_funcion(txt, "_odm_tex_dir_ok"),
            _extraer_funcion(txt, "_odm_detect_resume_stage"),
            _extraer_funcion(txt, "_odm_cleanup_intermediates"),
            _extraer_funcion(txt, "run_odm"),
            _extraer_funcion(txt, "_purgar_intermedios_odm"),
        ]
    )


def _preparar_proyecto(tmp_path: Path, name: str = "rgb_odm") -> Path:
    proj = tmp_path / "processing" / name
    (proj / "images").mkdir(parents=True, exist_ok=True)
    (proj / "images" / "DJI_0001.JPG").write_bytes(b"img1")
    (proj / "images" / "DJI_0002.JPG").write_bytes(b"img2")
    (proj / "geo.txt").write_text("EPSG:4326\nDJI_0001.JPG -75.5 6.2 1800\n", encoding="utf-8")
    (tmp_path / "outputs" / "logs").mkdir(parents=True, exist_ok=True)
    return proj


STUB_ODM_INVOCAR = r"""
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  echo "$name|$conc|$label|$resume|$*" >> calls.log
  local p="processing/$name"
  mkdir -p "$p/opensfm/stats" "$p/opensfm/undistorted/images" "$p/odm_orthophoto" "$p/odm_georeferencing" "$p/odm_dem"
  echo '{}' > "$p/opensfm/reconstruction.json"
  echo "tracks_line_ok_12345" > "$p/opensfm/tracks.csv"
  echo '{}' > "$p/images.json"
  echo 'tif' > "$p/odm_orthophoto/odm_orthophoto.tif"
  echo 'laz' > "$p/odm_georeferencing/odm_georeferenced_model.laz"
  echo 'dsm' > "$p/odm_dem/dsm.tif"
  return 0
}
"""


def _correr_bash_odm(tmp_path: Path, body: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    funcs = _cargar_funciones_odm()
    script = tmp_path / "run_odm_case.sh"
    script.write_text(
        f'#!/usr/bin/env bash\nset -euo pipefail\ncd "{tmp_path}"\n{funcs}\n{body}\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=30)


# ── 1. Parser y validación de CRS ──────────────────────────────────────────


class TestGcpParserYCrs:
    @pytest.mark.parametrize(
        "header,expected_kind,expected_epsg,x,y",
        [
            ("EPSG:4326", "epsg", 4326, -75.56, 6.24),
            ("epsg:9377", "epsg", 9377, 4744868.0, 2267229.0),
            ("EPSG:32618", "epsg", 32618, 466000.0, 708900.0),
            ("WGS84 UTM 18N", "utm", 32618, 466000.0, 708900.0),
            ("WGS84 UTM 18S", "utm", 32718, 466000.0, 9300000.0),
            ("+proj=utm +zone=18 +datum=WGS84 +units=m +no_defs", "proj4", None, 466000.0, 708900.0),
        ],
    )
    def test_crs_validos(self, header, expected_kind, expected_epsg, x, y):
        txt = _make_gcp_text(header, [f"{x} {y} 1500.5 100 200 DJI_0001.JPG GCP1 extra_note"])
        res = gcp_utils.parse_gcp_text(txt)
        assert res["ok"] is True
        assert res["crs"]["kind"] == expected_kind
        if expected_epsg is not None:
            assert res["crs"]["epsg"] == expected_epsg
        assert res["unique_points"] == 1
        assert res["observations"] == 1
        assert res["entries"][0]["label"] == "GCP1"
        assert res["entries"][0]["extras"] == "extra_note"

    def test_bom_comentarios_y_sin_label(self):
        txt = "\ufeff# comentario inicial\n\nEPSG:9377\n# otra nota\n4744868 2267229 1500 50 60 DJI_0001.JPG\n"
        res = gcp_utils.parse_gcp_text(txt)
        assert res["ok"] is True
        assert res["entries"][0]["label"] == ""
        assert res["entries"][0]["extras"] == ""

    @pytest.mark.parametrize(
        "bad_header",
        [
            "WGS84",
            "wgs84",
            "WGS84 UTM 0N",
            "WGS84 UTM 61N",
            "WGS84 UTM 18X",
            "EPSG:abc",
            "EPSG:0",
            "EPSG:9999999",
            "NAD83",
            "+proj=",
        ],
    )
    def test_crs_invalidos_rechazados(self, bad_header):
        txt = _make_gcp_text(bad_header, ["466000 708900 1500 10 20 DJI_0001.JPG GCP1"])
        res = gcp_utils.validate_gcp_text(txt)
        assert res["ok"] is False
        assert res["errors"]

    @pytest.mark.parametrize(
        "bad_line,header,expected_substr",
        [
            ("466000 708900 1500 10 20", "EPSG:32618", "al menos 6"),
            ("nan 708900 1500 10 20 DJI_0001.JPG", "EPSG:32618", "no finitas"),
            ("466000 inf 1500 10 20 DJI_0001.JPG", "EPSG:32618", "no finitas"),
            ("466000 708900 1500 -1 20 DJI_0001.JPG", "EPSG:32618", "negativas"),
            ("466000 708900 1500 10 -0.5 DJI_0001.JPG", "EPSG:32618", "negativas"),
            ("466000 708900 1500 10 20 ../DJI_0001.JPG", "EPSG:32618", "nombre de imagen inválido"),
            ("466000 708900 1500 10 20 sub/DJI_0001.JPG", "EPSG:32618", "nombre de imagen inválido"),
            ("466000 708900 1500 10 20 sub\\DJI_0001.JPG", "EPSG:32618", "nombre de imagen inválido"),
            ("4744868 2267229 1500 10 20 DJI_0001.JPG", "EPSG:4326", "fuera de rango"),
            ("-75.5 95.0 1500 10 20 DJI_0001.JPG", "EPSG:4326", "fuera de rango"),
        ],
    )
    def test_lineas_invalidas_rechazadas(self, bad_line, header, expected_substr):
        txt = _make_gcp_text(header, [bad_line])
        res = gcp_utils.validate_gcp_text(txt)
        assert res["ok"] is False
        assert expected_substr in " ".join(res["errors"])

    def test_rechaza_label_duplicado_con_coordenadas_distintas(self):
        txt = _make_gcp_text(
            "EPSG:32618",
            [
                "466000 708900 1500 10 20 DJI_0001.JPG GCP_A",
                "466005 708900 1500 30 40 DJI_0002.JPG GCP_A",
            ],
        )
        res = gcp_utils.validate_gcp_text(txt)
        assert res["ok"] is False
        assert "GCP_A" in " ".join(res["errors"])

    def test_rechaza_bytes_nulos_y_tamano_excedido(self, tmp_path):
        res_nul = gcp_utils.validate_gcp_text("EPSG:32618\n466000 708900 1500 10 20 DJI_0001.JPG\x00\n")
        assert res_nul["ok"] is False
        assert "nulos" in " ".join(res_nul["errors"])

        big = tmp_path / "huge.txt"
        big.write_bytes(b"a" * (gcp_utils.MAX_GCP_BYTES + 1))
        res_big = gcp_utils.validate_gcp_file(big)
        assert res_big["ok"] is False
        assert "tamaño máximo" in " ".join(res_big["errors"])


# ── 2. Emparejamiento multi-sensor, límites de píxel, M8 y geometría M1 ───


class TestEmparejamientoYGeometria:
    def test_rgb_case_sensitive_y_limites_de_pixel(self, tmp_path):
        from PIL import Image

        Image.new("RGB", (100, 80)).save(tmp_path / "DJI_0001_V.JPG")
        Image.new("RGB", (100, 80)).save(tmp_path / "DJI_0002_V.JPG")
        Image.new("RGB", (100, 80)).save(tmp_path / "DJI_0003_V.JPG")

        # Case mismatch: dji_0001_v.jpg NO debe emparejar DJI_0001_V.JPG
        p_case = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", ["466000 708900 1500 10 10 dji_0001_v.jpg P1"]))
        ev_case = gcp_utils.evaluate_sensor_gcp(p_case, ["DJI_0001_V.JPG"], "rgb", image_dir=tmp_path)
        assert ev_case["status"] == "none"

        # Píxel justo en el límite superior (w=100, h=80 -> 99,79 ok; 100,79 error)
        p_ok = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", ["466000 708900 1500 99 79 DJI_0001_V.JPG P1"]))
        ev_ok = gcp_utils.evaluate_sensor_gcp(p_ok, ["DJI_0001_V.JPG"], "rgb", image_dir=tmp_path)
        assert ev_ok["errors"] == []
        assert ev_ok["matched_observations"] == 1

        p_oob = gcp_utils.parse_gcp_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 100 10 DJI_0001_V.JPG P1",
                    "466010 708900 1500 10 80 DJI_0002_V.JPG P2",
                ],
            )
        )
        ev_oob = gcp_utils.evaluate_sensor_gcp(p_oob, ["DJI_0001_V.JPG", "DJI_0002_V.JPG"], "rgb", image_dir=tmp_path)
        assert ev_oob["status"] == "error"
        assert len(ev_oob["errors"]) == 2
        assert "100x80" in ev_oob["errors"][0]

    def test_termico_remapeo_jpg_a_tif_y_saneamiento_espacios(self):
        imgs = ["DJI_0001_T.tif", "DJI_0002_T.tif", "DJI_0003_T.tif", "DJI_0004_T.tif", "DJI_0005_T.tif"]
        rows = _good_5gcp_rows(
            ["DJI_0001_T.JPG", "DJI_0002_T.jpg", "DJI_0003_T.JPG", "DJI_0004_T.jpg", "DJI_0005_T.tif"]
        )
        parsed = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", rows))
        ev = gcp_utils.evaluate_sensor_gcp(parsed, imgs, "thermal")
        assert ev["status"] == "ok"
        assert ev["triangulable_points"] == 5
        assert ("DJI_0001_T.JPG", "DJI_0001_T.tif") in ev["remapped"]
        assert ("DJI_0002_T.jpg", "DJI_0002_T.tif") in ev["remapped"]

        # Saneamiento de espacios internos en nombres radiométricos
        staged, remapped = gcp_utils._match_entry_filename("DJI  0001_T.JPG", "thermal", {"DJI_0001_T.tif"})
        assert staged == "DJI_0001_T.tif" and remapped is True
        staged2, remapped2 = gcp_utils._match_entry_filename("DJI 0001_T.tif", "thermal", {"DJI_0001_T.tif"})
        assert staged2 == "DJI_0001_T.tif" and remapped2 is True

    def test_multiespectral_banda_primaria_g_excluye_secundarias_de_m1(self):
        ms_imgs = [f"DJI_{i:04d}_MS_{b}.TIF" for i in range(1, 6) for b in ("G", "R", "RE", "NIR")]
        # Solo 2 puntos en banda primaria G + 3 puntos en NIR/R (secundarias):
        # NO debe cumplir M1 (>=3 en banda primaria).
        rows = [
            "466000 708900 1500 10 20 DJI_0001_MS_G.TIF P1",
            "466000 708900 1500 12 22 DJI_0002_MS_G.TIF P1",
            "466100 708900 1500 10 20 DJI_0001_MS_G.TIF P2",
            "466100 708900 1500 12 22 DJI_0002_MS_G.TIF P2",
            "466100 709000 1500 10 20 DJI_0001_MS_NIR.TIF P3",
            "466100 709000 1500 12 22 DJI_0002_MS_NIR.TIF P3",
            "466000 709000 1500 10 20 DJI_0003_MS_R.TIF P4",
            "466000 709000 1500 12 22 DJI_0004_MS_R.TIF P4",
        ]
        parsed = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", rows))
        ev = gcp_utils.evaluate_sensor_gcp(parsed, ms_imgs, "multispectral")
        assert ev["primary_band"] == "_MS_G.TIF"
        assert ev["status"] == "insufficient"
        assert ev["triangulable_points"] == 2
        assert len(ev["non_primary_entries"]) == 4
        assert any("bandas secundarias" in w for w in ev["warnings"])

    def test_dband_matching(self):
        imgs = [f"DJI_{i:04d}_D.JPG" for i in range(1, 6)]
        parsed = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", _good_5gcp_rows(imgs)))
        ev = gcp_utils.evaluate_sensor_gcp(parsed, imgs, "dband")
        assert ev["status"] == "ok"
        assert ev["triangulable_points"] == 5

    def test_colision_m8_error_bloqueante_listando_candidatos(self):
        imgs = ["100MEDIA__DJI_0001.JPG", "101MEDIA__DJI_0001.JPG", "DJI_0002.JPG"]
        parsed = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", ["466000 708900 1500 10 20 DJI_0001.JPG P1"]))
        ev = gcp_utils.evaluate_sensor_gcp(parsed, imgs, "rgb")
        assert ev["status"] == "error"
        assert ev["can_include"] is False
        assert ev["collisions"]["DJI_0001.JPG"] == ["100MEDIA__DJI_0001.JPG", "101MEDIA__DJI_0001.JPG"]
        err_txt = " ".join(ev["errors"])
        assert "100MEDIA__DJI_0001.JPG" in err_txt and "101MEDIA__DJI_0001.JPG" in err_txt

    def test_geometria_m1_todos_los_regimenes(self):
        imgs = [f"DJI_{i:04d}.JPG" for i in range(1, 7)]

        # 0 coincidencias -> none
        p0 = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", ["466000 708900 1500 10 20 OTRA.JPG P1"]))
        ev0 = gcp_utils.evaluate_sensor_gcp(p0, imgs, "rgb")
        assert ev0["status"] == "none" and ev0["can_include"] is False

        # 2 GCP triangulables -> insufficient
        p2 = gcp_utils.parse_gcp_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466000 708900 1500 11 21 DJI_0002.JPG P1",
                    "466100 708900 1500 10 20 DJI_0001.JPG P2",
                    "466100 708900 1500 11 21 DJI_0002.JPG P2",
                ],
            )
        )
        ev2 = gcp_utils.evaluate_sensor_gcp(p2, imgs, "rgb")
        assert ev2["status"] == "insufficient" and ev2["triangulable_points"] == 2 and ev2["can_include"] is True

        # 3 GCP con 1 obs cada uno -> insufficient
        p3_1 = gcp_utils.parse_gcp_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466100 708900 1500 10 20 DJI_0002.JPG P2",
                    "466050 709000 1500 10 20 DJI_0003.JPG P3",
                ],
            )
        )
        ev3_1 = gcp_utils.evaluate_sensor_gcp(p3_1, imgs, "rgb")
        assert (
            ev3_1["status"] == "insufficient" and ev3_1["triangulable_points"] == 0 and ev3_1["single_obs_points"] == 3
        )

        # 3 GCP colineales con 2 obs c/u -> insufficient
        p_col = gcp_utils.parse_gcp_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466000 708900 1500 11 21 DJI_0002.JPG P1",
                    "466100 708900 1500 10 20 DJI_0001.JPG P2",
                    "466100 708900 1500 11 21 DJI_0002.JPG P2",
                    "466200 708900 1500 10 20 DJI_0001.JPG P3",
                    "466200 708900 1500 11 21 DJI_0002.JPG P3",
                ],
            )
        )
        ev_col = gcp_utils.evaluate_sensor_gcp(p_col, imgs, "rgb")
        assert ev_col["status"] == "insufficient" and ev_col["collinear"] is True

        # 3 GCP no colineales con 2 obs c/u -> ok + advertencias (<5 pts y <3 obs)
        p3_ok = gcp_utils.parse_gcp_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466000 708900 1500 11 21 DJI_0002.JPG P1",
                    "466100 708900 1500 10 20 DJI_0001.JPG P2",
                    "466100 708900 1500 11 21 DJI_0002.JPG P2",
                    "466050 709000 1500 10 20 DJI_0001.JPG P3",
                    "466050 709000 1500 11 21 DJI_0002.JPG P3",
                ],
            )
        )
        ev3_ok = gcp_utils.evaluate_sensor_gcp(p3_ok, imgs, "rgb")
        assert ev3_ok["status"] == "ok" and ev3_ok["triangulable_points"] == 3
        assert len(ev3_ok["warnings"]) == 2

        # 5 GCP no colineales con 3 obs c/u -> ok, 0 advertencias
        p5_ok = gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", _good_5gcp_rows(imgs)))
        ev5_ok = gcp_utils.evaluate_sensor_gcp(p5_ok, imgs, "rgb")
        assert ev5_ok["status"] == "ok" and ev5_ok["triangulable_points"] == 5 and ev5_ok["warnings"] == []

    def test_observaciones_duplicadas_misma_foto_y_colision_remapeo_termico_m1(self):
        """Fix #4 (M1): 4 líneas duplicadas en 1 foto o X_T.JPG + X_T.tif remapeando
        al mismo X_T.tif cuentan como 1 única imagen preparada (status='insufficient')."""
        rgb_imgs = ["DJI_0001.JPG", "DJI_0002.JPG", "DJI_0003.JPG", "DJI_0004.JPG"]
        dup_rgb_rows = [
            # P1: 4 líneas todas en DJI_0001.JPG
            "466000 708900 1500 10 20 DJI_0001.JPG P1",
            "466000 708900 1500 10 20 DJI_0001.JPG P1",
            "466000 708900 1500 11 21 DJI_0001.JPG P1",
            "466000 708900 1500 12 22 DJI_0001.JPG P1",
            # P2: 4 líneas todas en DJI_0002.JPG
            "466100 708900 1502 10 20 DJI_0002.JPG P2",
            "466100 708900 1502 10 20 DJI_0002.JPG P2",
            "466100 708900 1502 11 21 DJI_0002.JPG P2",
            "466100 708900 1502 12 22 DJI_0002.JPG P2",
            # P3: 4 líneas todas en DJI_0003.JPG
            "466050 709000 1505 10 20 DJI_0003.JPG P3",
            "466050 709000 1505 10 20 DJI_0003.JPG P3",
            "466050 709000 1505 11 21 DJI_0003.JPG P3",
            "466050 709000 1505 12 22 DJI_0003.JPG P3",
        ]
        ev_dup = gcp_utils.evaluate_sensor_gcp(
            gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", dup_rgb_rows)),
            rgb_imgs,
            "rgb",
        )
        assert ev_dup["status"] == "insufficient"
        assert ev_dup["triangulable_points"] == 0
        assert ev_dup["single_obs_points"] == 3
        assert any("observaciones duplicadas sobre la misma imagen preparada" in w for w in ev_dup["warnings"])

        # Térmico: DJI_000X_T.JPG + DJI_000X_T.tif remapean ambos a DJI_000X_T.tif (1 foto única)
        th_imgs = ["DJI_0001_T.tif", "DJI_0002_T.tif", "DJI_0003_T.tif"]
        remap_collision_rows = [
            "466000 708900 1500 10 20 DJI_0001_T.JPG P1",
            "466000 708900 1500 11 21 DJI_0001_T.tif P1",
            "466100 708900 1502 10 20 DJI_0002_T.JPG P2",
            "466100 708900 1502 11 21 DJI_0002_T.tif P2",
            "466050 709000 1505 10 20 DJI_0003_T.JPG P3",
            "466050 709000 1505 11 21 DJI_0003_T.tif P3",
        ]
        ev_th = gcp_utils.evaluate_sensor_gcp(
            gcp_utils.parse_gcp_text(_make_gcp_text("EPSG:32618", remap_collision_rows)),
            th_imgs,
            "thermal",
        )
        assert ev_th["status"] == "insufficient"
        assert ev_th["triangulable_points"] == 0
        assert ev_th["single_obs_points"] == 3
        assert any("DJI_0001_T.JPG" in w and "DJI_0001_T.tif" in w for w in ev_th["warnings"])


# ── 3. CLI interactiva / no interactiva (`validate-staged`, `stage`) ───────


class TestGcpCliStaged:
    def _write_images(self, directory: Path, names: list[str]) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        for n in names:
            (directory / n).write_bytes(b"img")

    def test_validate_staged_ask_no_tty_exit_2(self, tmp_path):
        rgb_dir = tmp_path / "rgb"
        self._write_images(rgb_dir, ["DJI_0001.JPG", "DJI_0002.JPG"])
        gcp = tmp_path / "gcp.txt"
        gcp.write_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466000 708900 1500 11 21 DJI_0002.JPG P1",
                ],
            ),
            encoding="utf-8",
        )
        r = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "validate-staged",
                "--gcp",
                str(gcp),
                "--rgb-dir",
                str(rgb_dir),
                "--on-insufficient",
                "ask",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 2
        assert "no interactiva" in r.stderr

    def test_stage_skip_limpia_gcp_y_escribe_meta_applied_false(self, tmp_path):
        proj = tmp_path / "rgb_odm"
        self._write_images(proj / "images", ["DJI_0001.JPG", "DJI_0002.JPG"])
        # gcp_list.txt obsoleto que debe desaparecer al omitir
        (proj / "gcp_list.txt").write_text("stale\n", encoding="utf-8")
        gcp = tmp_path / "gcp.txt"
        gcp.write_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466000 708900 1500 11 21 DJI_0002.JPG P1",
                ],
            ),
            encoding="utf-8",
        )
        r = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "stage",
                "--gcp",
                str(gcp),
                "--project-dir",
                str(proj),
                "--sensor",
                "rgb",
                "--on-insufficient",
                "skip",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert not (proj / "gcp_list.txt").exists()
        meta = json.loads((proj / ".raptor_gcp_meta.json").read_text(encoding="utf-8"))
        assert meta["applied"] is False
        assert meta["reason"] == "skipped_insufficient_geometry"

    def test_stage_include_escribe_override_y_validate_staged_falla_con_0_matches(self, tmp_path):
        proj = tmp_path / "rgb_odm"
        self._write_images(proj / "images", ["DJI_0001.JPG", "DJI_0002.JPG"])
        gcp = tmp_path / "gcp.txt"
        gcp.write_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_0001.JPG P1",
                    "466000 708900 1500 11 21 DJI_0002.JPG P1",
                ],
            ),
            encoding="utf-8",
        )
        r = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "stage",
                "--gcp",
                str(gcp),
                "--project-dir",
                str(proj),
                "--sensor",
                "rgb",
                "--on-insufficient",
                "include",
                "--vertical-datum",
                "orthometric",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert (proj / "gcp_list.txt").is_file()
        meta = json.loads((proj / ".raptor_gcp_meta.json").read_text(encoding="utf-8"))
        assert meta["applied"] is True
        assert meta["low_count_override"] is True
        assert meta["vertical_datum"] == "orthometric"

        # 0 matches en todos los sensores + --on-insufficient include -> exit 2
        gcp_nomatch = tmp_path / "nomatch.txt"
        gcp_nomatch.write_text(
            _make_gcp_text("EPSG:32618", ["466000 708900 1500 10 20 NO_EXISTE.JPG P1"]),
            encoding="utf-8",
        )
        r2 = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "validate-staged",
                "--gcp",
                str(gcp_nomatch),
                "--rgb-dir",
                str(proj / "images"),
                "--on-insufficient",
                "include",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r2.returncode == 2
        assert "No existen observaciones GCP utilizables" in r2.stderr

    def test_consistencia_can_include_por_sensor_validate_staged_y_stage_m1(self, tmp_path):
        """Fix #3 (M1): consistencia entre validate_gcp_for_mission/validate-staged y stage
        cuando MS solo tiene observaciones en bandas secundarias (_MS_NIR, can_include=False)."""
        rgb_imgs = [f"DJI_{i:04d}_V.JPG" for i in range(1, 6)]
        ms_imgs = [f"DJI_{i:04d}_MS_{b}.TIF" for i in range(1, 5) for b in ("G", "R", "RE", "NIR")]

        rgb_dir = tmp_path / "data_rgb"
        ms_dir = tmp_path / "data_ms"
        self._write_images(rgb_dir, rgb_imgs)
        self._write_images(ms_dir, ms_imgs)

        # Caso A: RGB ok (5 GCP) + MS etiquetado SOLO en _MS_NIR (0 obs en banda primaria _MS_G)
        nir_only_rows = [
            "466000 708900 1500 10 20 DJI_0001_MS_NIR.TIF MS1",
            "466000 708900 1500 12 22 DJI_0002_MS_NIR.TIF MS1",
            "466100 708900 1502 10 20 DJI_0001_MS_NIR.TIF MS2",
            "466100 708900 1502 12 22 DJI_0002_MS_NIR.TIF MS2",
        ]
        gcp_a = tmp_path / "gcp_rgb_ok_ms_nir.txt"
        gcp_a.write_text(_make_gcp_text("EPSG:32618", _good_5gcp_rows(rgb_imgs) + nir_only_rows), encoding="utf-8")

        rep_a = gcp_utils.validate_gcp_for_mission(gcp_a, {"rgb": rgb_imgs, "multispectral": ms_imgs})
        assert rep_a["ok"] is True
        assert rep_a["ok_sensors"] == ["rgb"]
        assert rep_a["insufficient_sensors"] == ["multispectral"]
        assert rep_a["includible_insufficient_sensors"] == []
        assert rep_a["non_includible_insufficient_sensors"] == ["multispectral"]
        assert rep_a["needs_decision"] is True
        assert rep_a["can_force_include"] is False

        # --on-insufficient include debe rechazarse porque ningún sensor insuficiente es incluible
        r_inc_a = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "validate-staged",
                "--gcp",
                str(gcp_a),
                "--rgb-dir",
                str(rgb_dir),
                "--ms-dir",
                str(ms_dir),
                "--on-insufficient",
                "include",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r_inc_a.returncode == 2
        assert "multispectral" in r_inc_a.stderr

        # Caso B: RGB insufficient (2 GCP triangulables, can_include=True) + MS solo _MS_NIR (can_include=False)
        rgb_2gcp_rows = [
            "466000 708900 1500 10 20 DJI_0001_V.JPG P1",
            "466000 708900 1500 12 22 DJI_0002_V.JPG P1",
            "466100 708900 1502 10 20 DJI_0001_V.JPG P2",
            "466100 708900 1502 12 22 DJI_0002_V.JPG P2",
        ]
        gcp_b = tmp_path / "gcp_rgb_2pts_ms_nir.txt"
        gcp_b.write_text(_make_gcp_text("EPSG:32618", rgb_2gcp_rows + nir_only_rows), encoding="utf-8")

        rep_b = gcp_utils.validate_gcp_for_mission(gcp_b, {"rgb": rgb_imgs, "multispectral": ms_imgs})
        assert rep_b["can_force_include"] is True
        assert rep_b["includible_insufficient_sensors"] == ["rgb"]
        assert rep_b["non_includible_insufficient_sensors"] == ["multispectral"]

        dec_out = tmp_path / "decision.txt"
        r_val_b = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "validate-staged",
                "--gcp",
                str(gcp_b),
                "--rgb-dir",
                str(rgb_dir),
                "--ms-dir",
                str(ms_dir),
                "--on-insufficient",
                "include",
                "--decision-out",
                str(dec_out),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r_val_b.returncode == 0, r_val_b.stdout + r_val_b.stderr
        assert dec_out.read_text(encoding="utf-8").strip() == "include"
        assert "multispectral" in r_val_b.stderr

        # stage en RGB aplica override; stage en MS NO aborta (exit 0, applied=False, reason=no_usable_observations)
        rgb_proj = tmp_path / "processing" / "rgb_odm"
        ms_proj = tmp_path / "processing" / "multispectral_odm"
        self._write_images(rgb_proj / "images", rgb_imgs)
        self._write_images(ms_proj / "images", ms_imgs)
        (ms_proj / "gcp_list.txt").write_text("stale\n", encoding="utf-8")

        r_st_rgb = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "stage",
                "--gcp",
                str(gcp_b),
                "--project-dir",
                str(rgb_proj),
                "--sensor",
                "rgb",
                "--on-insufficient",
                "include",
                "--vertical-datum",
                "orthometric",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r_st_rgb.returncode == 0, r_st_rgb.stdout + r_st_rgb.stderr
        rgb_meta = json.loads((rgb_proj / ".raptor_gcp_meta.json").read_text(encoding="utf-8"))
        assert rgb_meta["applied"] is True and rgb_meta["low_count_override"] is True

        r_st_ms = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "stage",
                "--gcp",
                str(gcp_b),
                "--project-dir",
                str(ms_proj),
                "--sensor",
                "multispectral",
                "--on-insufficient",
                "include",
                "--vertical-datum",
                "orthometric",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r_st_ms.returncode == 0, r_st_ms.stdout + r_st_ms.stderr
        assert not (ms_proj / "gcp_list.txt").exists()
        ms_meta = json.loads((ms_proj / ".raptor_gcp_meta.json").read_text(encoding="utf-8"))
        assert ms_meta["applied"] is False
        assert ms_meta["reason"] == "no_usable_observations"
        assert ms_meta["warnings"]


# ── 4. subsample_photos.py --gcp ───────────────────────────────────────────


class TestSubsampleConGcp:
    def test_fija_capturas_gcp_en_images_y_geo_txt(self, tmp_path):
        proj = tmp_path / "rgb_odm"
        images = proj / "images"
        images.mkdir(parents=True)
        for i in range(10):
            (images / f"DJI_20260615_{i:04d}_V.JPG").write_bytes(b"foto")
        with open(proj / "geo.txt", "w", encoding="utf-8") as fh:
            fh.write("EPSG:4326\n")
            for i in range(10):
                fh.write(f"DJI_20260615_{i:04d}_V.JPG -75.5 6.2 1800.0\n")

        # n=3 mantendría 0, 3, 6, 9; el GCP referencia 1 y 5 -> deben fijarse
        gcp = tmp_path / "gcp.txt"
        gcp.write_text(
            _make_gcp_text(
                "EPSG:32618",
                [
                    "466000 708900 1500 10 20 DJI_20260615_0001_V.JPG P1",
                    "466100 708900 1500 10 20 DJI_20260615_0005_V.JPG P2",
                ],
            ),
            encoding="utf-8",
        )
        r = subprocess.run(
            [sys.executable, str(SUBSAMPLE_SCRIPT), str(proj), "3", "--gcp", str(gcp)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        quedan = sorted(p.name for p in images.iterdir())
        assert quedan == [f"DJI_20260615_{i:04d}_V.JPG" for i in (0, 1, 3, 5, 6, 9)]
        movidas = sorted(p.name for p in (proj / "images_full").iterdir() if p.suffix == ".JPG")
        assert movidas == [f"DJI_20260615_{i:04d}_V.JPG" for i in (2, 4, 7, 8)]

        geo_lines = (proj / "geo.txt").read_text(encoding="utf-8").splitlines()
        assert geo_lines[0] == "EPSG:4326"
        geo_imgs = sorted(ln.split()[0] for ln in geo_lines[1:])
        assert geo_imgs == quedan


# ── 5. trim_low_overlap_edges.py (M3) ─────────────────────────────────────


class TestTrimGcpDatumMismatchM3:
    def test_resolve_dsm_omite_rgb_dsm_cuando_amarre_gcp_difiere(self, tmp_path):
        pytest.importorskip("osgeo")
        import trim_low_overlap_edges as T

        proc = tmp_path / "processing"
        rgb_proj = proc / "rgb_odm"
        th_proj = proc / "thermal_native_odm"
        (rgb_proj / "opensfm").mkdir(parents=True)
        (th_proj / "opensfm").mkdir(parents=True)
        (rgb_proj / "odm_dem").mkdir(parents=True)
        rgb_dsm = rgb_proj / "odm_dem" / "dsm.tif"
        rgb_dsm.write_bytes(b"dsm")
        th_recon = str(th_proj / "opensfm" / "reconstruction.json")

        # Ninguno con GCP -> permite DSM externo RGB
        eff, mismatch = T._resolve_dsm_for_sensor(th_recon, str(rgb_dsm))
        assert eff == str(rgb_dsm) and mismatch is False

        # Solo RGB tiene .raptor_gcp_used.json (estado ODM comprometido) -> omite DSM externo RGB
        (rgb_proj / ".raptor_gcp_used.json").write_text(
            json.dumps({"schema": 1, "sensor": "rgb", "applied": True, "vertical_datum": "unspecified"}),
            encoding="utf-8",
        )
        eff2, mismatch2 = T._resolve_dsm_for_sensor(th_recon, str(rgb_dsm))
        assert eff2 == "" and mismatch2 is True

        # Si el sensor secundario tiene su propio DSM, cae a su DSM propio
        (th_proj / "odm_dem").mkdir(parents=True)
        th_dsm = th_proj / "odm_dem" / "dsm.tif"
        th_dsm.write_bytes(b"th_dsm")
        eff3, mismatch3 = T._resolve_dsm_for_sensor(th_recon, str(rgb_dsm))
        assert eff3 == str(th_dsm) and mismatch3 is True

        # Ambos tienen .raptor_gcp_used.json con el mismo datum -> vuelve a permitir DSM externo RGB
        (th_proj / ".raptor_gcp_used.json").write_text(
            json.dumps({"schema": 1, "sensor": "thermal", "applied": True, "vertical_datum": "unspecified"}),
            encoding="utf-8",
        )
        eff4, mismatch4 = T._resolve_dsm_for_sensor(th_recon, str(rgb_dsm))
        assert eff4 == str(rgb_dsm) and mismatch4 is False


# ── 6. raptor CLI y docker/entrypoint.sh (M4, M5, M6, M7, M9) ─────────────


class TestRaptorCliGcpM4:
    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(RAPTOR_CLI), *args], capture_output=True, text=True, timeout=30)

    def test_rechaza_modos_no_3d_y_reuse_odm(self, tmp_path):
        gcp = tmp_path / "gcp.txt"
        gcp.write_text("EPSG:32618\n466000 708900 1500 10 20 a.JPG P1\n", encoding="utf-8")

        # Default es 2.5d
        r_def = self._run("run", "--input", str(tmp_path), "--gcp", str(gcp))
        assert r_def.returncode == 2 and "3D" in r_def.stderr

        for mode in ("2.5d", "zenith", "thermal-convert"):
            r_m = self._run("run", "--input", str(tmp_path), "--mode", mode, "--gcp", str(gcp))
            assert r_m.returncode == 2, f"mode={mode}: {r_m.stderr}"

        r_reuse = self._run("run", "--input", str(tmp_path), "--mode", "3d", "--reuse-odm", "--gcp", str(gcp))
        assert r_reuse.returncode == 2 and "--reuse-odm" in r_reuse.stderr

    def test_rechaza_archivo_faltante_vacio_enums_y_flags_huerfanos(self, tmp_path):
        r_miss = self._run("run", "--input", str(tmp_path), "--mode", "3d", "--gcp", str(tmp_path / "no.txt"))
        assert r_miss.returncode == 2

        empty = tmp_path / "empty.txt"
        empty.write_text("", encoding="utf-8")
        r_empty = self._run("run", "--input", str(tmp_path), "--mode", "3d", "--gcp", str(empty))
        assert r_empty.returncode == 2

        gcp = tmp_path / "gcp.txt"
        gcp.write_text("EPSG:32618\n466000 708900 1500 10 20 a.JPG P1\n", encoding="utf-8")
        r_bad_vd = self._run(
            "run", "--input", str(tmp_path), "--mode", "3d", "--gcp", str(gcp), "--gcp-vertical-datum", "geoid"
        )
        assert r_bad_vd.returncode == 2

        r_bad_pol = self._run(
            "run", "--input", str(tmp_path), "--mode", "3d", "--gcp", str(gcp), "--gcp-on-insufficient", "ignore"
        )
        assert r_bad_pol.returncode == 2

        r_orphan_vd = self._run("run", "--input", str(tmp_path), "--mode", "3d", "--gcp-vertical-datum", "orthometric")
        assert r_orphan_vd.returncode == 2 and "requiere --gcp" in r_orphan_vd.stderr

        r_orphan_pol = self._run("run", "--input", str(tmp_path), "--mode", "3d", "--gcp-on-insufficient", "skip")
        assert r_orphan_pol.returncode == 2 and "requiere --gcp" in r_orphan_pol.stderr


class TestEntrypointGcpInvariantes:
    def test_firma_sin_gcp_identica_a_baseline_y_cambia_al_agregar_o_editar(self, tmp_path):
        proj = _preparar_proyecto(tmp_path)
        r0 = _correr_bash_odm(tmp_path, "_firma_proyecto_odm processing/rgb_odm --dsm --skip-report")
        assert r0.returncode == 0, r0.stderr
        h_sin_gcp = r0.stdout.strip()

        # Reproducir la fórmula exacta de baseline SIN línea gcp=none
        # (flags + images + geo; sin camseed)
        geo_sha = hashlib.sha1((proj / "geo.txt").read_bytes()).hexdigest()
        img1 = proj / "images" / "DJI_0001.JPG"
        img2 = proj / "images" / "DJI_0002.JPG"
        baseline_payload = (
            "flags=--dsm --skip-report\n"
            f"DJI_0001.JPG {img1.stat().st_size}\n"
            f"DJI_0002.JPG {img2.stat().st_size}\n"
            f"geo={geo_sha}\n"
        )
        expected_baseline = hashlib.sha1(baseline_payload.encode("utf-8")).hexdigest()
        assert h_sin_gcp == expected_baseline, "Sin gcp_list.txt no debe emitir línea gcp=none"

        # Agregar gcp_list.txt cambia la firma
        (proj / "gcp_list.txt").write_text("EPSG:32618\n466000 708900 1500 10 20 DJI_0001.JPG P1\n", encoding="utf-8")
        r1 = _correr_bash_odm(tmp_path, "_firma_proyecto_odm processing/rgb_odm --dsm --skip-report")
        h_con_gcp1 = r1.stdout.strip()
        assert h_con_gcp1 != h_sin_gcp

        # Editar gcp_list.txt vuelve a cambiar la firma
        (proj / "gcp_list.txt").write_text("EPSG:32618\n466000 708900 1501 10 20 DJI_0001.JPG P1\n", encoding="utf-8")
        r2 = _correr_bash_odm(tmp_path, "_firma_proyecto_odm processing/rgb_odm --dsm --skip-report")
        h_con_gcp2 = r2.stdout.strip()
        assert h_con_gcp2 != h_con_gcp1

    @pytest.mark.parametrize("opt_disk", ["1", "0"])
    def test_raptor_gcp_used_dispara_purga_al_editar_y_al_quitar_m5(self, tmp_path, opt_disk):
        proj = _preparar_proyecto(tmp_path)
        (proj / "gcp_list.txt").write_text("EPSG:32618\n466000 708900 1500 10 20 DJI_0001.JPG P1\n", encoding="utf-8")
        r1 = _correr_bash_odm(
            tmp_path,
            STUB_ODM_INVOCAR + "\nrun_odm rgb rgb_odm 4 2 --dsm --skip-report\n",
            env_extra={"RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        assert (proj / ".raptor_gcp_used").is_file()
        assert (proj / ".raptor_gcp_used.json").is_file()
        (proj / "opensfm" / "stale_after_run1.txt").write_text("old", encoding="utf-8")

        # 1) Editar gcp_list.txt -> purga proyecto completo (borra stale_after_run1.txt)
        (proj / "gcp_list.txt").write_text("EPSG:32618\n466000 708900 1505 10 20 DJI_0001.JPG P1\n", encoding="utf-8")
        stub_check_clean = (
            STUB_ODM_INVOCAR
            + r"""
_orig_inv="$(declare -f _odm_invocar)"
eval "${_orig_inv/_odm_invocar/_odm_base}"
_odm_invocar() {
  if [[ "$5" == "" ]]; then
    [[ ! -e "processing/$1/opensfm/stale_after_run1.txt" ]] || { echo "NO_PURGO_GCP"; return 77; }
  fi
  _odm_base "$@"
}
"""
        )
        r2 = _correr_bash_odm(
            tmp_path,
            stub_check_clean + "\nrun_odm rgb rgb_odm 4 2 --dsm --skip-report\n",
            env_extra={"RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert not (proj / "opensfm" / "stale_after_run1.txt").exists()
        assert (proj / ".raptor_gcp_used.json").is_file()

        # 2) Quitar gcp_list.txt -> vuelve a purgar y elimina .raptor_gcp_used + .raptor_gcp_used.json
        (proj / "opensfm" / "stale_after_run1.txt").write_text("old2", encoding="utf-8")
        (proj / "gcp_list.txt").unlink()
        r3 = _correr_bash_odm(
            tmp_path,
            stub_check_clean + "\nrun_odm rgb rgb_odm 4 2 --dsm --skip-report\n",
            env_extra={"RAPTOR_OPTIMIZE_DISK": opt_disk},
        )
        assert r3.returncode == 0, r3.stdout + r3.stderr
        assert not (proj / "opensfm" / "stale_after_run1.txt").exists()
        assert not (proj / ".raptor_gcp_used").exists()
        assert not (proj / ".raptor_gcp_used.json").exists()

    def test_run_odm_flags_de_fase_dense_fast_ortho_y_sin_gcp_m6(self, tmp_path):
        # A) Denso con GCP: Fase 1 SIN --skip-report + --end-with opensfm + --gcp + --force-gps;
        #    Fase 2 CON --skip-report + --rerun-from openmvs + --gcp + --force-gps.
        proj = _preparar_proyecto(tmp_path, "rgb_odm")
        (proj / "gcp_list.txt").write_text("EPSG:32618\n466000 708900 1500 10 20 DJI_0001.JPG P1\n", encoding="utf-8")
        r = _correr_bash_odm(tmp_path, STUB_ODM_INVOCAR + "\nrun_odm rgb rgb_odm 8 4 --dsm --skip-report\n")
        assert r.returncode == 0, r.stdout + r.stderr
        calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        p1, p2 = calls
        assert "--end-with opensfm" in p1
        assert f"--gcp {proj}/gcp_list.txt" in p1 and "--force-gps" in p1
        assert "--skip-report" not in p1
        assert "--optimize-disk-space" not in p1
        assert "--rerun-from openmvs" in p2
        assert f"--gcp {proj}/gcp_list.txt" in p2 and "--force-gps" in p2
        assert "--skip-report" in p2
        assert "--optimize-disk-space" not in p2

        # B) --fast-orthophoto con GCP: 2 pasos (Paso 1 --end-with opensfm sin --skip-report;
        #    Paso 2 --rerun-from odm_georeferencing con --skip-report)
        (tmp_path / "calls.log").unlink()
        proj_f = _preparar_proyecto(tmp_path, "dband_odm")
        (proj_f / "gcp_list.txt").write_text("EPSG:32618\n466000 708900 1500 10 20 DJI_0001.JPG P1\n", encoding="utf-8")
        rf = _correr_bash_odm(
            tmp_path, STUB_ODM_INVOCAR + "\nrun_odm dband dband_odm 6 3 --fast-orthophoto --skip-report\n"
        )
        assert rf.returncode == 0, rf.stdout + rf.stderr
        fcalls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(fcalls) == 2
        assert "--end-with opensfm" in fcalls[0] and "--skip-report" not in fcalls[0] and "--force-gps" in fcalls[0]
        assert (
            "--rerun-from odm_georeferencing" in fcalls[1]
            and "--skip-report" in fcalls[1]
            and "--force-gps" in fcalls[1]
        )
        assert all("--optimize-disk-space" not in c for c in fcalls)

        # C) Sin GCP: --fast-orthophoto queda en 1 sola llamada sin --gcp/--force-gps
        (tmp_path / "calls.log").unlink()
        _preparar_proyecto(tmp_path, "thermal_native_odm")
        rn = _correr_bash_odm(
            tmp_path, STUB_ODM_INVOCAR + "\nrun_odm thermal thermal_native_odm 6 3 --fast-orthophoto --skip-report\n"
        )
        assert rn.returncode == 0, rn.stdout + rn.stderr
        ncalls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
        assert len(ncalls) == 1
        assert "--skip-report" in ncalls[0] and "--gcp" not in ncalls[0] and "--force-gps" not in ncalls[0]
        assert "--optimize-disk-space" not in ncalls[0]

    def test_limpieza_stale_gcp_m7_y_m9_y_guarda_solo_en_run(self, tmp_path):
        # M7: el bloque de staging de entrypoint.sh borra gcp_list.txt y .raptor_gcp_meta.json si GCP_FILE=""
        src = ENTRYPOINT.read_text(encoding="utf-8")
        assert 'rm -f "${_gcp_proj_dir}/gcp_list.txt" "${_gcp_proj_dir}/.raptor_gcp_meta.json"' in src

        # M9 + guardas en run vs quality-estimate no afectado:
        # Ejecuta entrypoint.sh con `quality-estimate` pasando MODE=2.5d y GCP_FILE (no debe bloquear ni borrar outputs/)
        work = tmp_path / "work"
        (work / "outputs").mkdir(parents=True)
        stale_sum = work / "outputs" / "gcp_summary.json"
        stale_geo = work / "outputs" / "ground_control_points.geojson"
        stale_sum.write_text('{"enabled": true}', encoding="utf-8")
        stale_geo.write_text('{"type": "FeatureCollection", "features": []}', encoding="utf-8")
        (work / "scripts").symlink_to(SCRIPTS)
        src_dir = tmp_path / "in_fotos"
        src_dir.mkdir()
        gcp_f = tmp_path / "gcp.txt"
        gcp_f.write_text("EPSG:32618\n466000 708900 1500 10 20 a.JPG P1\n", encoding="utf-8")

        env_qe = os.environ.copy()
        env_qe.update(
            {
                "RAPTOR_APP_DIR": str(work),
                "MODE": "2.5d",
                "SKIP_ODM": "1",
                "GCP_FILE": str(gcp_f),
                "SOURCE_DIR": str(src_dir),
                "MS_SOURCE_DIR": str(tmp_path / "no_ms"),
            }
        )
        r_qe = subprocess.run(
            ["bash", str(ENTRYPOINT), "quality-estimate"],
            cwd=str(work),
            env=env_qe,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r_qe.returncode == 0, r_qe.stdout + r_qe.stderr
        assert stale_sum.is_file() and stale_geo.is_file(), "quality-estimate no debe borrar outputs ni fallar"

        # En rama `run` con MODE=2.5d + GCP_FILE: falla fail-fast con exit 2 SIN borrar outputs previos (Fix #1)
        r_25 = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            cwd=str(work),
            env=env_qe,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r_25.returncode == 2
        assert "MODE='2.5d'" in r_25.stderr
        assert stale_sum.is_file() and stale_geo.is_file(), (
            "Un fallo fail-fast antes de reconstruir NO debe borrar gcp_summary.json de una corrida 3D previa"
        )

        # En rama `run` con MODE=3d + SKIP_ODM=1 + GCP_FILE: falla fail-fast con exit 2 SIN borrar outputs previos
        env_skip = dict(env_qe, MODE="rgb", SKIP_ODM="1")
        r_skip = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            cwd=str(work),
            env=env_skip,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r_skip.returncode == 2
        assert "SKIP_ODM=1" in r_skip.stderr
        assert stale_sum.is_file() and stale_geo.is_file()

    def test_ciclo_vida_gcp_summary_fallo_25d_reuse_odm_y_3d_fresco_m2_m9(self, tmp_path):
        """Fix #1 (M2/M9): tras una corrida 3D GCP ortométrica:
        (a) un fallo de sintaxis --gcp preserva outputs/gcp_summary.json,
        (b) una corrida 2.5d preserva outputs/gcp_summary.json,
        (c) --reuse-odm (SKIP_ODM=1, sin --gcp) regenera/preserva vertical_datum='orthometric',
        (d) una corrida 3D fresca sin --gcp (SKIP_ODM=0) limpia .raptor_gcp_meta.json y borra gcp_summary.json + geojson."""
        work = tmp_path / "app"
        (work / "scripts").mkdir(parents=True)
        (work / "docker").mkdir(parents=True)
        (work / "outputs" / "logs").mkdir(parents=True)
        (work / "geovisor" / "tiles").mkdir(parents=True)
        in_dir = tmp_path / "in_rgb"
        in_dir.mkdir()
        (in_dir / "DJI_0001_V.JPG").write_bytes(b"jpg1")

        # Symlink utilidades reales y estubear etapas pesadas de pipeline
        for real_name in ("gcp_utils.py", "hardware.py", "source_filter.py", "progress.sh", "progress.py"):
            (work / "scripts" / real_name).symlink_to(SCRIPTS / real_name)
        noop_py = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"
        for stub_name in (
            "run_zenith_pipeline.py",
            "compute_coverage.py",
            "notify_alert.py",
            "export_report.py",
            "print_timings.py",
            "run_summary.py",
            "export_cog.py",
            "export_copc.py",
            "generate_tiles.py",
        ):
            (work / "scripts" / stub_name).write_text(noop_py, encoding="utf-8")

        setup_sh = work / "docker" / "setup-data.sh"
        setup_sh.write_text(
            '#!/usr/bin/env bash\nmkdir -p data/rgb_mosaico\ncp -f "$1"/*.JPG data/rgb_mosaico/\n',
            encoding="utf-8",
        )
        setup_sh.chmod(0o755)

        # Stub de `make` en PATH que simula targets post-ODM y permite que run_odm
        # en (d) tome el atajo de firma válida sin invocar /code/run.py.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_make = bin_dir / "make"
        fake_make.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "flight-path" ]]; then\n'
            '  mkdir -p outputs && echo \'{"type":"FeatureCollection","features":[]}\' > outputs/flight_path.geojson\n'
            'elif [[ "$1" == "prepare-rgb" ]]; then\n'
            "  mkdir -p processing/rgb_odm/images processing/rgb_odm/opensfm "
            "processing/rgb_odm/odm_orthophoto processing/rgb_odm/odm_georeferencing processing/rgb_odm/odm_dem\n"
            "  cp -f data/rgb_mosaico/*.JPG processing/rgb_odm/images/\n"
            '  printf "EPSG:4326\\nDJI_0001_V.JPG -75.5 6.2 1800\\n" > processing/rgb_odm/geo.txt\n'
            "  echo '{}' > processing/rgb_odm/opensfm/reconstruction.json\n"
            "  echo 'tif' > processing/rgb_odm/odm_orthophoto/odm_orthophoto.tif\n"
            "  echo 'laz' > processing/rgb_odm/odm_georeferencing/odm_georeferenced_model.laz\n"
            "  echo 'dsm' > processing/rgb_odm/odm_dem/dsm.tif\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_make.chmod(0o755)

        # Estado inicial: corrida 3D GCP ortométrica completada
        rgb_proj = work / "processing" / "rgb_odm"
        (rgb_proj / "opensfm" / "stats").mkdir(parents=True)
        (rgb_proj / "odm_georeferencing").mkdir(parents=True)
        (rgb_proj / "odm_dem").mkdir(parents=True)
        (rgb_proj / "odm_orthophoto").mkdir(parents=True)
        (rgb_proj / "images").mkdir(parents=True)
        (rgb_proj / "images" / "DJI_0001_V.JPG").write_bytes(b"jpg1")
        (rgb_proj / "geo.txt").write_text("EPSG:4326\nDJI_0001_V.JPG -75.5 6.2 1800\n", encoding="utf-8")
        (rgb_proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (rgb_proj / "odm_orthophoto" / "odm_orthophoto.tif").write_text("tif", encoding="utf-8")
        (rgb_proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_text("laz", encoding="utf-8")
        (rgb_proj / "odm_dem" / "dsm.tif").write_text("dsm", encoding="utf-8")
        (work / "outputs" / "dsm.tif").write_text("dsm_orthometric", encoding="utf-8")
        (work / "outputs" / "dsm.tif.vertical.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "rgb",
                    "gcp_applied": True,
                    "vertical_datum": "orthometric",
                    "gcp_sha256": "abc123",
                }
            ),
            encoding="utf-8",
        )
        (rgb_proj / "gcp_list.txt").write_text(
            "EPSG:9377\n4744868 2267229 1500 10 20 DJI_0001_V.JPG P1\n", encoding="utf-8"
        )
        _committed_rgb_meta = json.dumps(
            {
                "schema": 1,
                "sensor": "rgb",
                "status": "ok",
                "applied": True,
                "reason": "ok",
                "low_count_override": False,
                "vertical_datum": "orthometric",
                "crs": {"raw": "EPSG:9377", "kind": "epsg", "epsg": 9377},
                "submitted_unique_points": 4,
                "submitted_observations": 12,
                "matched_unique_points": 4,
                "matched_observations": 12,
                "triangulable_points": 4,
            }
        )
        (rgb_proj / ".raptor_gcp_meta.json").write_text(_committed_rgb_meta, encoding="utf-8")
        (rgb_proj / ".raptor_gcp_used.json").write_text(_committed_rgb_meta, encoding="utf-8")
        (rgb_proj / "odm_georeferencing" / "ground_control_points.geojson").write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [-75.56, 6.24, 1500.0]},
                            "properties": {"id": "GCP_1", "error": [0.01, 0.01, 0.02]},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        init_sum = gcp_utils.collect_gcp_summary(work / "processing", work / "outputs")
        assert init_sum is not None and init_sum["vertical_datum"] == "orthometric"
        assert "dsm_sensor" not in init_sum
        sum_path = work / "outputs" / "gcp_summary.json"
        geo_path = work / "outputs" / "ground_control_points.geojson"
        assert sum_path.is_file() and geo_path.is_file()

        base_env = os.environ.copy()
        base_env.update(
            {
                "PATH": f"{bin_dir}:{base_env.get('PATH', '')}",
                "RAPTOR_APP_DIR": str(work),
                "SOURCE_DIR": str(in_dir),
                "MS_SOURCE_DIR": str(tmp_path / "no_ms"),
                "SERVE": "0",
                "PRESET": "vistazo",
                "RAPTOR_CAMERA_SEED": "0",
            }
        )

        # (a) Fallo de sintaxis en --gcp -> exit 2, gcp_summary.json intacto con orthometric
        bad_gcp = tmp_path / "bad_gcp.txt"
        bad_gcp.write_text("WGS84\n1 2 3 4 5 DJI_0001_V.JPG\n", encoding="utf-8")
        ra = subprocess.run(
            ["bash", str(ENTRYPOINT), "run"],
            cwd=str(work),
            env={**base_env, "MODE": "rgb", "SKIP_ODM": "0", "GCP_FILE": str(bad_gcp)},
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert ra.returncode == 2
        assert json.loads(sum_path.read_text(encoding="utf-8"))["vertical_datum"] == "orthometric"
        assert geo_path.is_file()

        # (b) Corrida 2.5d -> exit 0, gcp_summary.json intacto con orthometric
        rb = subprocess.run(
            ["bash", str(ENTRYPOINT), "run"],
            cwd=str(work),
            env={**base_env, "MODE": "2.5d", "SKIP_ODM": "0", "GCP_FILE": ""},
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert rb.returncode == 0, rb.stdout + rb.stderr
        assert json.loads(sum_path.read_text(encoding="utf-8"))["vertical_datum"] == "orthometric"
        assert geo_path.is_file()

        # (c) --reuse-odm (SKIP_ODM=1, sin --gcp): aunque gcp_summary.json hubiera faltado o se regenere,
        # collect-summary deriva vertical_datum='orthometric' desde .raptor_gcp_used.json y el sidecar bloquea egm96!
        sum_path.unlink()
        rc = subprocess.run(
            ["bash", str(ENTRYPOINT), "run"],
            cwd=str(work),
            env={**base_env, "MODE": "rgb", "SKIP_ODM": "1", "GCP_FILE": ""},
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert rc.returncode == 0, rc.stdout + rc.stderr
        assert sum_path.is_file() and geo_path.is_file()
        reused_sum = json.loads(sum_path.read_text(encoding="utf-8"))
        assert reused_sum["vertical_datum"] == "orthometric"
        assert "dsm_sensor" not in reused_sum
        assert gcp_utils.inspect_vertical_products(work / "outputs", products=["dsm"])["blocks_geoid"] is True

        # (d) Corrida 3D fresca sin --gcp (SKIP_ODM=0): precalculamos .raptor_odm_ok sin gcp_list.txt
        # para que run_odm complete sin invocar /code/run.py tras el rm -f de gcp_list.txt + .raptor_gcp_meta.json
        args_probe = subprocess.run(
            [
                "bash",
                "-c",
                f'set -euo pipefail; cd "{work}"; '
                f"{_extraer_funcion(ENTRYPOINT.read_text(encoding='utf-8'), '_firma_proyecto_odm')}\n"
                'eval "$(python3 scripts/hardware.py preset vistazo --terreno plano --shell | '
                'awk \'NR==1{print "PRESET_NOMBRE="$0} NR==3{print "PC_QUALITY="$0} NR==4{print "FEAT_QUALITY="$0} '
                'NR==5{print "ODM_RES_CM="$0} NR==6{print "MIN_FEATURES="$0} NR==7{print "MATCHER_NEIGHBORS="$0} '
                'NR==8{print "SFM_ALGORITHM="$0} NR==9{print "HYBRID_BA="$0} NR==10{print "FAST_ORTHOPHOTO_RGB="$0}\')"\n'
                f"{_extraer_funcion(ENTRYPOINT.read_text(encoding='utf-8'), '_odm_args')}\n"
                "rm -f processing/rgb_odm/gcp_list.txt\n"
                'HYB=(); [[ "$HYBRID_BA" == "1" ]] && HYB=(--use-hybrid-bundle-adjustment)\n'
                '_firma_proyecto_odm processing/rgb_odm $(_odm_args rgb) "${HYB[@]}"\n',
            ],
            capture_output=True,
            text=True,
            env={**base_env, "RAPTOR_CAMERA_SEED": "0"},
            timeout=15,
        )
        assert args_probe.returncode == 0, args_probe.stderr
        (rgb_proj / "gcp_list.txt").write_text(
            "EPSG:9377\n4744868 2267229 1500 10 20 DJI_0001_V.JPG P1\n", encoding="utf-8"
        )
        (rgb_proj / ".raptor_odm_ok").write_text(args_probe.stdout.strip() + "\n", encoding="utf-8")

        rd = subprocess.run(
            ["bash", str(ENTRYPOINT), "run"],
            cwd=str(work),
            env={**base_env, "MODE": "rgb", "SKIP_ODM": "0", "GCP_FILE": ""},
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert rd.returncode == 0, rd.stdout + rd.stderr
        assert not (rgb_proj / ".raptor_gcp_meta.json").exists()
        assert not (rgb_proj / ".raptor_gcp_used.json").exists()
        assert not sum_path.exists()
        assert not geo_path.exists()


# ── 7. Resumen, reporte HTML y exportación (M2, M10, Shapefile OGR) ───────


class TestResumenReporteYExportacionGcp:
    def _build_post_odm_tree(
        self,
        root: Path,
        vertical_datum: str = "unspecified",
        low_count_override: bool = False,
        include_skipped_thermal: bool = True,
        evil_label: str = "GCP_1",
    ) -> tuple[Path, Path]:
        proc = root / "processing"
        out = root / "outputs"
        rgb = proc / "rgb_odm"
        (rgb / "opensfm" / "stats").mkdir(parents=True, exist_ok=True)
        (rgb / "odm_georeferencing").mkdir(parents=True, exist_ok=True)
        _rgb_payload = json.dumps(
            {
                "schema": 1,
                "sensor": "rgb",
                "status": "insufficient" if low_count_override else "ok",
                "applied": True,
                "reason": "included_insufficient_override" if low_count_override else "ok",
                "low_count_override": low_count_override,
                "vertical_datum": vertical_datum,
                "crs": {"raw": "EPSG:9377", "kind": "epsg", "epsg": 9377},
                "sha256": "abc123",
                "submitted_unique_points": 5,
                "submitted_observations": 15,
                "matched_unique_points": 4,
                "matched_observations": 12,
                "triangulable_points": 4,
            }
        )
        (rgb / ".raptor_gcp_meta.json").write_text(_rgb_payload, encoding="utf-8")
        (rgb / ".raptor_gcp_used.json").write_text(_rgb_payload, encoding="utf-8")
        (rgb / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        # stats.json incluye ce90/le90 artificiales que collect_gcp_summary DEBE excluir (M10)
        (rgb / "opensfm" / "stats" / "stats.json").write_text(
            json.dumps(
                {
                    "gcp_errors": {
                        "error": {"x": 0.02, "y": 0.03, "z": 0.04},
                        "average_error": 0.05,
                        "ce90": 0.07,
                        "le90": 0.08,
                    }
                }
            ),
            encoding="utf-8",
        )
        (rgb / "opensfm" / "stats" / "ground_control_points.json").write_text(
            json.dumps(
                [
                    {
                        "id": evil_label,
                        "coordinates": [0.0, 0.0, 1500.0],
                        "error": [0.01, -0.02, 0.03],
                        "observations": [
                            {"shot_id": "DJI_0001.JPG"},
                            {"shot_id": "DJI_0002.JPG"},
                            {"shot_id": "DJI_0003.JPG"},
                        ],
                    },
                    {
                        "id": "GCP_2",
                        "coordinates": [50.0, 50.0, 1502.0],
                        "error": [-0.02, 0.01, -0.03],
                        "observations": [{"shot_id": "DJI_0001.JPG"}, {"shot_id": "DJI_0004.JPG"}],
                    },
                ]
            ),
            encoding="utf-8",
        )
        (rgb / "odm_georeferencing" / "ground_control_points.geojson").write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [-75.5601, 6.2401, 1500.0]},
                            "properties": {"id": evil_label},
                        },
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [-75.5595, 6.2405, 1502.0]},
                            "properties": {"id": "GCP_2"},
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        if include_skipped_thermal:
            th = proc / "thermal_native_odm"
            (th / "opensfm").mkdir(parents=True, exist_ok=True)
            (th / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
            (th / ".raptor_gcp_meta.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "sensor": "thermal",
                        "status": "none",
                        "applied": False,
                        "reason": "no_matching_images",
                        "vertical_datum": vertical_datum,
                        "crs": {"raw": "EPSG:9377", "kind": "epsg", "epsg": 9377},
                        "submitted_unique_points": 5,
                        "matched_unique_points": 0,
                        "triangulable_points": 0,
                    }
                ),
                encoding="utf-8",
            )
        return proc, out

    def test_collect_gcp_summary_sin_ce90_y_geojson_plano_m10(self, tmp_path):
        proc, out = self._build_post_odm_tree(tmp_path, vertical_datum="orthometric")
        summary = gcp_utils.collect_gcp_summary(proc, out)
        assert summary is not None
        assert summary["residual_kind"] == "fit_residual_non_independent"
        assert summary["vertical_datum"] == "orthometric"
        assert "dsm_sensor" not in summary
        assert summary["applied_sensors"] == ["rgb"]
        assert summary["skipped_sensors"] == ["thermal"]

        raw_json = (out / "gcp_summary.json").read_text(encoding="utf-8")
        assert "ce90" not in raw_json.lower() and "le90" not in raw_json.lower()

        rgb_s = summary["sensors"]["rgb"]
        assert rgb_s["submitted_unique_points"] == 5
        assert rgb_s["used_points"] == 2
        assert rgb_s["rmse"]["x"] == pytest.approx(0.02)

        gj = json.loads((out / "ground_control_points.geojson").read_text(encoding="utf-8"))
        assert len(gj["features"]) == 2
        props = gj["features"][0]["properties"]
        assert set(props.keys()) == {"id", "sensor", "n_obs", "error_x", "error_y", "error_z", "error_xyz", "obs_list"}
        assert all(not isinstance(v, (dict, list)) for v in props.values())

    def test_export_report_renderiza_gcp_escapa_html_y_muestra_advertencias(self, tmp_path):
        proc, out = self._build_post_odm_tree(
            tmp_path,
            vertical_datum="orthometric",
            low_count_override=True,
            include_skipped_thermal=True,
            evil_label="<script>alert(1)</script>",
        )
        gcp_utils.collect_gcp_summary(proc, out)
        r = subprocess.run(
            [sys.executable, str(EXPORT_REPORT_SCRIPT)], cwd=str(tmp_path), capture_output=True, text=True
        )
        assert r.returncode == 0, r.stdout + r.stderr
        html = (out / "reporte_emergencia.html").read_text(encoding="utf-8")
        assert "Amarre con puntos de control (GCP)" in html
        assert "Residual de ajuste interno (no independiente)" in html
        assert "Datum vertical" in html
        assert "Ortométrico (orthometric)" in html
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "Geometría GCP insuficiente incluida por decisión explícita" in html
        assert "Marco mixto entre sensores" in html

    def test_export_products_bloquea_geoide_m2_etiquetas_manifiesto_y_shapefile_ogr(self, tmp_path, monkeypatch):
        pytest.importorskip("osgeo")
        from osgeo import gdal, ogr, osr
        import export_products

        monkeypatch.chdir(tmp_path)
        proc, out = self._build_post_odm_tree(tmp_path, vertical_datum="unspecified")
        gcp_utils.collect_gcp_summary(proc, out)

        def _set_rgb_vdatum(vd: str) -> None:
            used_p = proc / "rgb_odm" / ".raptor_gcp_used.json"
            d = json.loads(used_p.read_text(encoding="utf-8"))
            d["vertical_datum"] = vd
            used_p.write_text(json.dumps(d), encoding="utf-8")
            gcp_utils.collect_gcp_summary(proc, out)
            gcp_utils._write_json_atomic(
                gcp_utils.vertical_sidecar_path(out / "dsm.tif"),
                gcp_utils.project_vertical_provenance(proc / "rgb_odm", "rgb"),
                mode=0o666,
            )

        # Crear un DSM mínimo + sidecar para probar export con M2
        s = osr.SpatialReference()
        s.ImportFromEPSG(32618)
        ds = gdal.GetDriverByName("GTiff").Create(str(out / "dsm.tif"), 32, 32, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((466000.0, 1.0, 0.0, 708900.0, 0.0, -1.0))
        ds.SetProjection(s.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((32, 32), 1500.0, dtype=np.float32))
        ds = None
        _set_rgb_vdatum("unspecified")

        for k in list(os.environ):
            if k.startswith("EXPORT_") or k == "RAPTOR_EXPORT_SOURCE_DIR":
                monkeypatch.delenv(k, raising=False)

        # 1) unspecified bloquea egm96 y geoid:
        for bad_vd in ("egm96", f"geoid:{tmp_path}/fake.gtx"):
            dest = tmp_path / f"exp_block_{bad_vd[:4]}"
            monkeypatch.setenv("EXPORT_DIR", str(dest))
            monkeypatch.setenv("EXPORT_PRODUCTS", "dsm,gcps")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", bad_vd)
            assert export_products.main() == 1

        # 2) orthometric también bloquea egm96
        _set_rgb_vdatum("orthometric")
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_block_ortho"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm,gcps")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1

        # 3) Etiquetas en export_manifest.json: gcp_source, gcp_orthometric, gcp_ellipsoidal
        for vdatum, expected_label in (
            ("unspecified", "gcp_source"),
            ("orthometric", "gcp_orthometric"),
            ("ellipsoidal", "gcp_ellipsoidal"),
        ):
            _set_rgb_vdatum(vdatum)
            dest = tmp_path / f"exp_lbl_{vdatum}"
            monkeypatch.setenv("EXPORT_DIR", str(dest))
            monkeypatch.setenv("EXPORT_PRODUCTS", "dsm,gcps")
            monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
            monkeypatch.setenv("EXPORT_VECTOR_FORMAT", "shp")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
            assert export_products.main() == 0
            manifest = json.loads((dest / "export_manifest.json").read_text(encoding="utf-8"))
            assert manifest["vertical_datum"] == expected_label

            # Verifica exportación Shapefile (.shp) de gcps con campos intactos vía OGR
            shp_path = dest / "ground_control_points.shp"
            assert shp_path.is_file()
            vds = ogr.Open(str(shp_path))
            assert vds is not None
            lyr = vds.GetLayer(0)
            defn = lyr.GetLayerDefn()
            field_names = {defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())}
            for req in ("id", "sensor", "n_obs", "error_x", "error_y", "error_z", "error_xyz"):
                assert req in field_names, f"Campo {req!r} perdido en Shapefile: {field_names}"
            assert lyr.GetFeatureCount() == 2
            feat = lyr.GetNextFeature()
            assert feat.GetField("id") == "GCP_1"
            assert feat.GetField("sensor") == "rgb"
            assert feat.GetField("n_obs") == 3
            assert feat.GetField("error_z") == pytest.approx(0.03)
            vds = None

        # 4) ellipsoidal SÍ permite egm96 (si la grilla EGM96 existe en la imagen)
        _set_rgb_vdatum("ellipsoidal")
        if export_products._find_egm96_grid() is not None:
            dest_egm = tmp_path / "exp_egm_ok"
            monkeypatch.setenv("EXPORT_DIR", str(dest_egm))
            monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
            monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
            assert export_products.main() == 0
            manifest_egm = json.loads((dest_egm / "export_manifest.json").read_text(encoding="utf-8"))
            assert manifest_egm["vertical_datum"] == "egm96"

    def _write_minimal_copc(self, dst_path: Path) -> bool:
        """Crea una nube COPC mínima en EPSG:32618 con PDAL real si está instalado, o stub binario."""
        import export_products

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        pdal = export_products._find_pdal()
        if pdal is not None:
            csv_in = dst_path.parent / f".{dst_path.name}.csv"
            csv_in.write_text(
                "X,Y,Z\n466000.0,708900.0,1500.0\n466010.0,708900.0,1501.0\n"
                "466010.0,708910.0,1502.0\n466000.0,708910.0,1500.5\n",
                encoding="utf-8",
            )
            pipeline = {
                "pipeline": [
                    {"type": "readers.text", "filename": str(csv_in), "override_srs": "EPSG:32618"},
                    {"type": "writers.copc", "filename": str(dst_path), "a_srs": "EPSG:32618"},
                ]
            }
            r = subprocess.run(
                [pdal, "pipeline", "--stdin"], input=json.dumps(pipeline), capture_output=True, text=True
            )
            csv_in.unlink(missing_ok=True)
            if r.returncode == 0 and dst_path.is_file():
                return True
        dst_path.write_bytes(b"copc-stub")
        return False

    @pytest.mark.parametrize("sensor,proj_name", [("thermal", "thermal_native_odm"), ("dband", "dband_odm")])
    def test_termico_y_dband_gcp_bloquean_geoide_y_etiquetan_manifiesto_m2(
        self, tmp_path, monkeypatch, sensor, proj_name
    ):
        """Fix #2 (M2): misiones solo-térmico o solo-dband con GCP ortométrico bloquean
        egm96/geoid: al exportar pointclouds, etiquetan gcp_orthometric y permiten egm96 si son ellipsoidal."""
        pytest.importorskip("osgeo")
        import export_products

        monkeypatch.chdir(tmp_path)
        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        proj = proc / proj_name
        (proj / "opensfm" / "stats").mkdir(parents=True)
        (proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (proj / ".raptor_gcp_used.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": sensor,
                    "status": "ok",
                    "applied": True,
                    "reason": "ok",
                    "low_count_override": False,
                    "vertical_datum": "orthometric",
                    "crs": {"raw": "EPSG:32618", "kind": "epsg", "epsg": 32618},
                    "submitted_unique_points": 4,
                    "submitted_observations": 12,
                    "matched_unique_points": 4,
                    "matched_observations": 12,
                    "triangulable_points": 4,
                }
            ),
            encoding="utf-8",
        )
        summary = gcp_utils.collect_gcp_summary(proc, out)
        assert summary is not None
        assert summary["vertical_datum"] == "orthometric"
        assert summary["applied_sensors"] == [sensor]

        pc_file = out / f"point_cloud_{sensor}.copc.laz"
        real_copc = self._write_minimal_copc(pc_file)
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(pc_file),
            gcp_utils.project_vertical_provenance(proj, sensor),
            mode=0o666,
        )

        for k in list(os.environ):
            if k.startswith("EXPORT_") or k == "RAPTOR_EXPORT_SOURCE_DIR":
                monkeypatch.delenv(k, raising=False)

        # 1) Bloquea egm96 y geoid: sobre pointclouds
        for bad_vd in ("egm96", f"geoid:{tmp_path}/fake.gtx"):
            monkeypatch.setenv("EXPORT_DIR", str(tmp_path / f"blk_{sensor}_{bad_vd[:4]}"))
            monkeypatch.setenv("EXPORT_PRODUCTS", "pointclouds")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", bad_vd)
            assert export_products.main() == 1

        # 2) Sin conversión geoidal etiqueta la nube y el manifiesto como gcp_orthometric
        dest_ok = tmp_path / f"ok_{sensor}"
        monkeypatch.setenv("EXPORT_DIR", str(dest_ok))
        monkeypatch.setenv("EXPORT_PRODUCTS", "pointclouds")
        monkeypatch.setenv("EXPORT_EPSG", "source")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
        assert export_products.main() == 0
        man = json.loads((dest_ok / "export_manifest.json").read_text(encoding="utf-8"))
        assert man["vertical_datum"] == "gcp_orthometric"
        assert man["archivos"][0]["producto"] == "pointclouds"
        assert man["archivos"][0]["vertical_datum"] == "gcp_orthometric"

        # 3) Declarado ellipsoidal permite egm96
        used_d = json.loads((proj / ".raptor_gcp_used.json").read_text(encoding="utf-8"))
        used_d["vertical_datum"] = "ellipsoidal"
        (proj / ".raptor_gcp_used.json").write_text(json.dumps(used_d), encoding="utf-8")
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(pc_file),
            gcp_utils.project_vertical_provenance(proj, sensor),
            mode=0o666,
        )
        summary_ell = gcp_utils.collect_gcp_summary(proc, out)
        assert summary_ell is not None
        assert gcp_utils.inspect_vertical_products(out, products=["pointclouds"])["blocks_geoid"] is False
        if real_copc and export_products._find_egm96_grid() is not None:
            dest_egm = tmp_path / f"egm_{sensor}"
            monkeypatch.setenv("EXPORT_DIR", str(dest_egm))
            monkeypatch.setenv("EXPORT_PRODUCTS", "pointclouds")
            monkeypatch.setenv("EXPORT_EPSG", "source")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
            assert export_products.main() == 0
            man_egm = json.loads((dest_egm / "export_manifest.json").read_text(encoding="utf-8"))
            assert man_egm["vertical_datum"] == "egm96"

    def test_marco_mixto_ms_gcp_ortometrico_y_rgb_solo_rtk_m2(self, tmp_path, monkeypatch):
        """Fix #5 (M2): misión de marco mixto (multispectral con GCP ortométrico + rgb solo RTK):
        - dsm (generado desde RGB) y point_cloud_rgb se etiquetan 'ellipsoidal',
        - point_cloud_multispectral se etiqueta 'gcp_orthometric',
        - manifiesto raíz se etiqueta 'mixed',
        - egm96 se bloquea si incluye pointclouds, pero NO se bloquea si solo se exporta el DSM RGB."""
        pytest.importorskip("osgeo")
        from osgeo import gdal, osr
        import export_products

        monkeypatch.chdir(tmp_path)
        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        rgb_proj = proc / "rgb_odm"
        ms_proj = proc / "multispectral_odm"
        (rgb_proj / "opensfm").mkdir(parents=True)
        (rgb_proj / "odm_dem").mkdir(parents=True)
        (rgb_proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (rgb_proj / "odm_dem" / "dsm.tif").write_bytes(b"rgb_dsm_src")

        (ms_proj / "opensfm" / "stats").mkdir(parents=True)
        (ms_proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (ms_proj / "odm_dem").mkdir(parents=True)
        (ms_proj / "odm_dem" / "dsm.tif").write_bytes(b"ms_dsm_src")
        (ms_proj / ".raptor_gcp_used.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "multispectral",
                    "status": "ok",
                    "applied": True,
                    "reason": "ok",
                    "low_count_override": False,
                    "vertical_datum": "orthometric",
                    "crs": {"raw": "EPSG:32618", "kind": "epsg", "epsg": 32618},
                    "submitted_unique_points": 5,
                    "submitted_observations": 15,
                    "matched_unique_points": 5,
                    "matched_observations": 15,
                    "triangulable_points": 5,
                }
            ),
            encoding="utf-8",
        )
        summary = gcp_utils.collect_gcp_summary(proc, out)
        assert summary is not None
        assert "dsm_sensor" not in summary
        assert summary["applied_sensors"] == ["multispectral"]
        assert "rgb" in summary["skipped_sensors"]

        out.mkdir(parents=True, exist_ok=True)
        s = osr.SpatialReference()
        s.ImportFromEPSG(32618)
        ds = gdal.GetDriverByName("GTiff").Create(str(out / "dsm.tif"), 32, 32, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((466000.0, 1.0, 0.0, 708900.0, 0.0, -1.0))
        ds.SetProjection(s.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((32, 32), 1800.0, dtype=np.float32))
        ds = None
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(out / "dsm.tif"),
            gcp_utils.project_vertical_provenance(rgb_proj, "rgb"),
            mode=0o666,
        )

        self._write_minimal_copc(out / "point_cloud_rgb.copc.laz")
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(out / "point_cloud_rgb.copc.laz"),
            gcp_utils.project_vertical_provenance(rgb_proj, "rgb"),
            mode=0o666,
        )
        self._write_minimal_copc(out / "point_cloud_multispectral.copc.laz")
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(out / "point_cloud_multispectral.copc.laz"),
            gcp_utils.project_vertical_provenance(ms_proj, "multispectral"),
            mode=0o666,
        )

        for k in list(os.environ):
            if k.startswith("EXPORT_") or k == "RAPTOR_EXPORT_SOURCE_DIR":
                monkeypatch.delenv(k, raising=False)

        # 1) Exportar dsm + pointclouds sin conversión geoidal -> etiquetas por producto + raíz 'mixed'
        dest_mix = tmp_path / "exp_mixed"
        monkeypatch.setenv("EXPORT_DIR", str(dest_mix))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm,pointclouds")
        monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
        monkeypatch.setenv("EXPORT_EPSG", "source")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
        assert export_products.main() == 0
        man = json.loads((dest_mix / "export_manifest.json").read_text(encoding="utf-8"))
        assert man["vertical_datum"] == "mixed"
        by_file = {a["archivo"]: a["vertical_datum"] for a in man["archivos"]}
        assert by_file["dsm.tif"] == "ellipsoidal"
        assert by_file["point_cloud_rgb.copc.laz"] == "ellipsoidal"
        assert by_file["point_cloud_multispectral.copc.laz"] == "gcp_orthometric"

        # 2) Exportar con egm96 cuando incluye pointclouds -> BLOQUEADO (MS ya es ortométrico)
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_mix_blk"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm,pointclouds")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1

        # 3) Exportar SOLO dsm con egm96 -> PERMITIDO (el DSM RGB está en marco elipsoidal RTK)
        assert gcp_utils.inspect_vertical_products(out, products=["dsm"])["blocks_geoid"] is False
        if export_products._find_egm96_grid() is not None:
            dest_dsm_egm = tmp_path / "exp_mix_dsm_egm"
            monkeypatch.setenv("EXPORT_DIR", str(dest_dsm_egm))
            monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
            monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
            assert export_products.main() == 0
            man_dsm = json.loads((dest_dsm_egm / "export_manifest.json").read_text(encoding="utf-8"))
            assert man_dsm["vertical_datum"] == "egm96"


# ── 8. Arquitectura Council: 5 rutas de procedencia + crash recovery ───────


class TestCouncilVerticalProvenance5PathsAndCrashRecovery:
    """Regresión dedicada para las 5 rutas del Council (Opus 5.6 + GPT-6.1 Terra + Gemini Carbon High)
    y recuperación fail-closed ante SIGKILL / sidecars corruptos / misiones pre-sidecar / legacy."""

    def _create_noisy_dsm(self, path: Path, w: int = 32, h: int = 32, base_z: float = 1500.0) -> None:
        from osgeo import gdal, osr

        path.parent.mkdir(parents=True, exist_ok=True)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32618)
        rng = np.random.default_rng(7)
        arr = (base_z + rng.normal(0.0, 0.25, size=(h, w))).astype(np.float32)
        ds = gdal.GetDriverByName("GTiff").Create(str(path), w, h, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((466000.0, 0.2, 0.0, 708900.0, 0.0, -0.2))
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(arr)
        ds = None

    def _clear_export_env(self, monkeypatch) -> None:
        for k in list(os.environ):
            if k.startswith("EXPORT_") or k == "RAPTOR_EXPORT_SOURCE_DIR":
                monkeypatch.delenv(k, raising=False)

    def test_path1_datum_no_sobreescrito_entre_sensores_y_reporte_mixto(self, tmp_path, monkeypatch):
        """Path 1: RGB previo ortométrico + nueva corrida MS elipsoidal -> RGB conserva 'orthometric',
        MS registra 'ellipsoidal', gcp_summary.json queda 'mixed', reporte HTML desglosa por sensor y
        pointclouds bloquea egm96 nombrando point_cloud_rgb.copc.laz."""
        pytest.importorskip("osgeo")
        import export_products

        monkeypatch.chdir(tmp_path)
        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        rgb_proj = proc / "rgb_odm"
        ms_proj = proc / "multispectral_odm"
        for p in (rgb_proj, ms_proj):
            (p / "opensfm").mkdir(parents=True)
            (p / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")

        (rgb_proj / ".raptor_gcp_used.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "rgb",
                    "applied": True,
                    "vertical_datum": "orthometric",
                    "sha256": "sha_rgb_ortho",
                    "crs": {"raw": "EPSG:32618", "kind": "epsg", "epsg": 32618},
                    "submitted_unique_points": 5,
                    "triangulable_points": 5,
                }
            ),
            encoding="utf-8",
        )
        (ms_proj / ".raptor_gcp_used.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "multispectral",
                    "applied": True,
                    "vertical_datum": "ellipsoidal",
                    "sha256": "sha_ms_ellip",
                    "crs": {"raw": "EPSG:32618", "kind": "epsg", "epsg": 32618},
                    "submitted_unique_points": 5,
                    "triangulable_points": 5,
                }
            ),
            encoding="utf-8",
        )

        # CLI collect-summary rechaza --vertical-datum (eliminado para impedir sobrescritura global)
        r_bad_flag = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "collect-summary",
                "--processing-dir",
                str(proc),
                "--outputs-dir",
                str(out),
                "--vertical-datum",
                "ellipsoidal",
            ],
            capture_output=True,
            text=True,
        )
        assert r_bad_flag.returncode != 0

        r_col = subprocess.run(
            [
                sys.executable,
                str(GCP_UTILS_SCRIPT),
                "collect-summary",
                "--processing-dir",
                str(proc),
                "--outputs-dir",
                str(out),
            ],
            capture_output=True,
            text=True,
        )
        assert r_col.returncode == 0, r_col.stdout + r_col.stderr
        summary = json.loads((out / "gcp_summary.json").read_text(encoding="utf-8"))
        assert summary["vertical_datum"] == "mixed"
        assert "dsm_sensor" not in summary
        assert summary["sensors"]["rgb"]["vertical_datum"] == "orthometric"
        assert summary["sensors"]["multispectral"]["vertical_datum"] == "ellipsoidal"

        # Reporte HTML muestra datum por sensor y advertencia mixta
        r_rep = subprocess.run(
            [sys.executable, str(EXPORT_REPORT_SCRIPT)], cwd=str(tmp_path), capture_output=True, text=True
        )
        assert r_rep.returncode == 0, r_rep.stdout + r_rep.stderr
        html = (out / "reporte_emergencia.html").read_text(encoding="utf-8")
        assert "Mixto por sensor (mixed)" in html
        assert "Ortométrico (orthometric)" in html
        assert "Elipsoidal (ellipsoidal)" in html

        # Publica nubes con sidecars independientes
        out.mkdir(parents=True, exist_ok=True)
        for s_name, s_proj in (("rgb", rgb_proj), ("multispectral", ms_proj)):
            tmp_pc = out / f".tmp_{s_name}.copc.laz"
            tmp_pc.write_bytes(b"copc-bytes")
            gcp_utils.publish_with_vertical(
                tmp_pc,
                out / f"point_cloud_{s_name}.copc.laz",
                gcp_utils.project_vertical_provenance(s_proj, s_name),
            )

        self._clear_export_env(monkeypatch)
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_p1_blk"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "pointclouds")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1

        vcheck = gcp_utils.inspect_vertical_products(out, products=["pointclouds"])
        assert vcheck["blocks_geoid"] is True
        assert list(vcheck["blocked_files"].keys()) == ["point_cloud_rgb.copc.laz"]
        assert "point_cloud_rgb.copc.laz" in vcheck["reason"]

        dest_src = tmp_path / "exp_p1_src"
        monkeypatch.setenv("EXPORT_DIR", str(dest_src))
        monkeypatch.setenv("EXPORT_PRODUCTS", "pointclouds")
        monkeypatch.setenv("EXPORT_EPSG", "source")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
        assert export_products.main() == 0
        man = json.loads((dest_src / "export_manifest.json").read_text(encoding="utf-8"))
        assert man["vertical_datum"] == "mixed"
        by_f = {a["archivo"]: a["vertical_datum"] for a in man["archivos"]}
        assert by_f["point_cloud_rgb.copc.laz"] == "gcp_orthometric"
        assert by_f["point_cloud_multispectral.copc.laz"] == "gcp_ellipsoidal"

    def test_path2_dsm_multiespectral_ortometrico_con_rgb_odm_rtk_viejo(self, tmp_path, monkeypatch):
        """Path 2: existe processing/rgb_odm/odm_dem/dsm.tif viejo de corrida RTK, pero dsm_clean.py
        publica outputs/dsm.tif desde multispectral_odm (con .raptor_gcp_used.json ortométrico) ->
        sidecar registra sensor='multispectral', vertical_datum='orthometric', trim_dsm lo preserva
        atómico y export_products bloquea egm96 y etiqueta gcp_orthometric."""
        pytest.importorskip("osgeo")
        import export_products
        import trim_low_overlap_edges as T

        monkeypatch.chdir(tmp_path)
        rgb_dsm = tmp_path / "processing" / "rgb_odm" / "odm_dem" / "dsm.tif"
        ms_proj = tmp_path / "processing" / "multispectral_odm"
        ms_dsm = ms_proj / "odm_dem" / "dsm.tif"
        self._create_noisy_dsm(rgb_dsm, base_z=1800.0)
        self._create_noisy_dsm(ms_dsm, base_z=1500.0)
        (ms_proj / ".raptor_gcp_used.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "multispectral",
                    "applied": True,
                    "vertical_datum": "orthometric",
                    "sha256": "ms_ortho_sha",
                }
            ),
            encoding="utf-8",
        )

        env = os.environ.copy()
        env["DSM_SRC"] = "processing/multispectral_odm/odm_dem/dsm.tif"
        r_clean = subprocess.run(
            [sys.executable, str(SCRIPTS / "dsm_clean.py")],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r_clean.returncode == 0, r_clean.stdout + r_clean.stderr

        out_dsm = tmp_path / "outputs" / "dsm.tif"
        side = gcp_utils.vertical_sidecar_path(out_dsm)
        assert out_dsm.is_file() and side.is_file()
        prov = gcp_utils.read_product_vertical_provenance(out_dsm)
        assert prov["state"] == "ready"
        assert prov["sensor"] == "multispectral"
        assert prov["gcp_applied"] is True
        assert prov["vertical_datum"] == "orthometric"
        assert prov["gcp_sha256"] == "ms_ortho_sha"

        # trim_dsm reemplaza dsm.tif atómicamente sin alterar ni borrar su sidecar
        monkeypatch.setattr(T, "DSM_PATH", str(out_dsm))
        monkeypatch.setattr(T, "RGB_RECON", str(ms_proj / "opensfm" / "no_recon.json"))
        T.trim_dsm()
        prov_after_trim = gcp_utils.read_product_vertical_provenance(out_dsm)
        assert prov_after_trim == prov

        self._clear_export_env(monkeypatch)
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_p2_blk"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1

        dest_ok = tmp_path / "exp_p2_ok"
        monkeypatch.setenv("EXPORT_DIR", str(dest_ok))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
        monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
        monkeypatch.setenv("EXPORT_EPSG", "source")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
        assert export_products.main() == 0
        man = json.loads((dest_ok / "export_manifest.json").read_text(encoding="utf-8"))
        assert man["vertical_datum"] == "gcp_orthometric"
        assert man["archivos"][0]["vertical_datum"] == "gcp_orthometric"

    def test_path3_cancelacion_tras_publicar_rgb_sin_gcp_summary(self, tmp_path, monkeypatch):
        """Path 3: corrida cancelada después de que RGB publicó outputs/dsm.tif + sidecar y
        outputs/point_cloud_rgb.copc.laz + sidecar, ANTES de generar outputs/gcp_summary.json ->
        export_products bloquea egm96 y etiqueta gcp_orthometric."""
        pytest.importorskip("osgeo")
        import export_products

        monkeypatch.chdir(tmp_path)
        out = tmp_path / "outputs"
        tmp_dsm = tmp_path / "tmp_dsm.tif"
        self._create_noisy_dsm(tmp_dsm)
        out.mkdir(parents=True, exist_ok=True)
        prov_rgb = {
            "schema": 1,
            "sensor": "rgb",
            "gcp_applied": True,
            "vertical_datum": "orthometric",
            "gcp_sha256": "rgb_cancel_sha",
        }
        gcp_utils.publish_with_vertical(tmp_dsm, out / "dsm.tif", prov_rgb)
        tmp_pc = out / ".tmp_rgb.copc.laz"
        tmp_pc.write_bytes(b"copc")
        gcp_utils.publish_with_vertical(tmp_pc, out / "point_cloud_rgb.copc.laz", prov_rgb)
        assert not (out / "gcp_summary.json").exists()

        self._clear_export_env(monkeypatch)
        for prods in ("dsm", "pointclouds", "dsm,pointclouds"):
            monkeypatch.setenv("EXPORT_DIR", str(tmp_path / f"blk_{prods.replace(',', '_')}"))
            monkeypatch.setenv("EXPORT_PRODUCTS", prods)
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
            assert export_products.main() == 1

        dest_ok = tmp_path / "exp_p3_ok"
        monkeypatch.setenv("EXPORT_DIR", str(dest_ok))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm,pointclouds")
        monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
        monkeypatch.setenv("EXPORT_EPSG", "source")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
        assert export_products.main() == 0
        man = json.loads((dest_ok / "export_manifest.json").read_text(encoding="utf-8"))
        assert man["vertical_datum"] == "gcp_orthometric"

    def test_path4_quitar_gcp_rgb_falla_termico_termina_conserva_sidecar_dsm(self, tmp_path, monkeypatch):
        """Path 4: se quita GCP, RGB falla antes de reemplazar outputs/dsm.tif, térmico termina en RTK
        y collect-summary borra outputs/gcp_summary.json -> el sidecar viejo de outputs/dsm.tif permanece
        intacto en 'orthometric' y sigue bloqueando egm96 sobre dsm."""
        pytest.importorskip("osgeo")
        import export_products

        monkeypatch.chdir(tmp_path)
        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        out.mkdir(parents=True)

        # Estado previo: dsm.tif ortométrico + gcp_summary.json viejo
        tmp_dsm = tmp_path / "prev_dsm.tif"
        self._create_noisy_dsm(tmp_dsm)
        gcp_utils.publish_with_vertical(
            tmp_dsm,
            out / "dsm.tif",
            {
                "schema": 1,
                "sensor": "rgb",
                "gcp_applied": True,
                "vertical_datum": "orthometric",
                "gcp_sha256": "old_ortho",
            },
        )
        (out / "gcp_summary.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
        (out / "ground_control_points.geojson").write_text("{}", encoding="utf-8")

        # Nueva corrida sin GCP: RGB purgó y falló; térmico terminó en RTK y publicó su nube RTK
        th_proj = proc / "thermal_native_odm"
        (th_proj / "opensfm").mkdir(parents=True)
        (th_proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        tmp_th_pc = out / ".tmp_th.copc.laz"
        tmp_th_pc.write_bytes(b"th-copc")
        gcp_utils.publish_with_vertical(
            tmp_th_pc,
            out / "point_cloud_thermal.copc.laz",
            gcp_utils.project_vertical_provenance(th_proj, "thermal"),
        )

        # collect_gcp_summary ve 0 sensores con GCP -> borra gcp_summary.json y geojson
        assert gcp_utils.collect_gcp_summary(proc, out) is None
        assert not (out / "gcp_summary.json").exists()
        assert not (out / "ground_control_points.geojson").exists()

        # outputs/dsm.tif sigue bloqueando egm96 por su sidecar propio
        self._clear_export_env(monkeypatch)
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_p4_blk"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1

        # En cambio la nube térmica RTK NO está bloqueada por GCP
        v_th = gcp_utils.inspect_vertical_products(out, products=["pointclouds"])
        assert v_th["blocks_geoid"] is False

    def test_path5_redeclarar_ellipsoidal_fallo_antes_de_run_odm_y_skip_odm_1(self, tmp_path, monkeypatch):
        """Path 5: proyecto rgb_odm comprometido como 'orthometric' en .raptor_gcp_used.json;
        se reintenta declarando 'ellipsoidal' (o quitando GCP) pero falla ANTES de run_odm, seguido de
        SKIP_ODM=1 (dsm_clean.py + export_copc.py + collect-summary) -> republica como 'orthometric'."""
        pytest.importorskip("osgeo")
        import export_copc

        monkeypatch.chdir(tmp_path)
        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        rgb_proj = proc / "rgb_odm"
        (rgb_proj / "opensfm").mkdir(parents=True)
        (rgb_proj / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")
        (rgb_proj / "odm_georeferencing").mkdir(parents=True)
        (rgb_proj / "odm_georeferencing" / "odm_georeferenced_model.laz").write_bytes(b"laz")
        self._create_noisy_dsm(rgb_proj / "odm_dem" / "dsm.tif")

        # Compromiso real de la corrida ODM previa: orthometric
        (rgb_proj / ".raptor_gcp_used.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "rgb",
                    "applied": True,
                    "vertical_datum": "orthometric",
                    "sha256": "committed_ortho_sha",
                    "crs": {"raw": "EPSG:32618", "kind": "epsg", "epsg": 32618},
                    "submitted_unique_points": 5,
                    "triangulable_points": 5,
                }
            ),
            encoding="utf-8",
        )
        # Incluso si .raptor_gcp_meta.json de staging tuviera 'ellipsoidal' (o hubiera sido borrado)
        # porque la corrida abortó antes de entrar a run_odm:
        (rgb_proj / ".raptor_gcp_meta.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "sensor": "rgb",
                    "applied": True,
                    "vertical_datum": "ellipsoidal",
                    "sha256": "staged_uncommitted_ellip",
                }
            ),
            encoding="utf-8",
        )

        # Verifica además en entrypoint.sh que el staging ocurre DESPUÉS de read -u "$SEM_FD" y FALLOFLAG
        ep_txt = ENTRYPOINT.read_text(encoding="utf-8")
        pos_sem = ep_txt.index('read -u "$SEM_FD"')
        pos_fallo = ep_txt.index('if [[ -f "$FALLOFLAG" ]]; then', pos_sem)
        pos_stage = ep_txt.index("python3 scripts/gcp_utils.py stage", pos_sem)
        assert pos_sem < pos_fallo < pos_stage

        # Ejecuta SKIP_ODM=1: dsm_clean.py + export_copc.py + collect_gcp_summary
        r_clean = subprocess.run(
            [sys.executable, str(SCRIPTS / "dsm_clean.py")],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r_clean.returncode == 0, r_clean.stdout + r_clean.stderr

        monkeypatch.setattr(export_copc, "_pdal", lambda: "pdal")

        def _fake_pdal_run(cmd, **kw):
            Path(cmd[3]).write_bytes(b"copc-out")

            class _R:
                returncode = 0
                stderr = ""

            return _R()

        monkeypatch.setattr(subprocess, "run", _fake_pdal_run)
        monkeypatch.setattr(sys, "argv", ["export_copc.py", "rgb"])
        export_copc.main()

        dsm_prov = gcp_utils.read_product_vertical_provenance(out / "dsm.tif")
        pc_prov = gcp_utils.read_product_vertical_provenance(out / "point_cloud_rgb.copc.laz")
        assert dsm_prov["vertical_datum"] == "orthometric" and dsm_prov["gcp_sha256"] == "committed_ortho_sha"
        assert pc_prov["vertical_datum"] == "orthometric" and pc_prov["gcp_sha256"] == "committed_ortho_sha"

        summary = gcp_utils.collect_gcp_summary(proc, out)
        assert summary is not None
        assert summary["vertical_datum"] == "orthometric"
        assert summary["sensors"]["rgb"]["vertical_datum"] == "orthometric"

        vcheck = gcp_utils.inspect_vertical_products(out)
        assert vcheck["blocks_geoid"] is True
        assert set(vcheck["blocked_products"]) == {"dsm", "pointclouds"}

    def test_crash_recovery_publishing_corrupt_presidecar_legacy_y_orden_purga(self, tmp_path, monkeypatch):
        """Caso 6: fail-closed para state='publishing', sidecar corrupto, .raptor_gcp_used.json corrupto,
        marcador ODM sin .raptor_gcp_used.json y misión pre-sidecar con gcp_summary.json; compatibilidad
        hacia atrás para misión legacy sin GCP (permite egm96); orden de purga en run_odm."""
        pytest.importorskip("osgeo")
        import export_products

        monkeypatch.chdir(tmp_path)
        out = tmp_path / "outputs"
        self._create_noisy_dsm(out / "dsm.tif")
        dsm_file = out / "dsm.tif"
        dsm_side = gcp_utils.vertical_sidecar_path(dsm_file)

        # A) Misión legacy sin sidecar y sin gcp_summary.json -> state='legacy', NO bloquea egm96
        p_leg = gcp_utils.read_product_vertical_provenance(dsm_file)
        assert p_leg["state"] == "legacy" and p_leg["gcp_applied"] is False
        assert gcp_utils.product_blocks_geoid(p_leg) is False
        if export_products._find_egm96_grid() is not None:
            self._clear_export_env(monkeypatch)
            dest_leg = tmp_path / "exp_legacy_egm"
            monkeypatch.setenv("EXPORT_DIR", str(dest_leg))
            monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
            monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
            monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
            assert export_products.main() == 0

        # B) Pre-sidecar con gcp_summary.json pero sin dsm.tif.vertical.json -> fail-closed
        (out / "gcp_summary.json").write_text('{"enabled": true}', encoding="utf-8")
        p_pre = gcp_utils.read_product_vertical_provenance(dsm_file)
        assert p_pre["state"] == "unknown" and gcp_utils.product_blocks_geoid(p_pre) is True
        self._clear_export_env(monkeypatch)
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_pre_blk"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1
        (out / "gcp_summary.json").unlink()

        # C) Sidecar interrumpido en state='publishing' -> fail-closed + etiqueta gcp_unknown en source
        dsm_side.write_text('{"schema": 1, "state": "publishing"}\n', encoding="utf-8")
        p_pub = gcp_utils.read_product_vertical_provenance(dsm_file)
        assert p_pub["state"] == "unknown" and gcp_utils.product_blocks_geoid(p_pub) is True
        monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exp_pub_blk"))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "egm96")
        assert export_products.main() == 1

        dest_pub_src = tmp_path / "exp_pub_src"
        monkeypatch.setenv("EXPORT_DIR", str(dest_pub_src))
        monkeypatch.setenv("EXPORT_PRODUCTS", "dsm")
        monkeypatch.setenv("EXPORT_RASTER_FORMAT", "gtiff")
        monkeypatch.setenv("EXPORT_VERTICAL_DATUM", "ellipsoidal")
        assert export_products.main() == 0
        man_pub = json.loads((dest_pub_src / "export_manifest.json").read_text(encoding="utf-8"))
        assert man_pub["vertical_datum"] == "gcp_unknown"

        # D) Sidecar con JSON corrupto -> fail-closed
        dsm_side.write_text("{corrupt_json", encoding="utf-8")
        p_cor = gcp_utils.read_product_vertical_provenance(dsm_file)
        assert p_cor["state"] == "unknown" and gcp_utils.product_blocks_geoid(p_cor) is True

        # E) project_vertical_provenance con .raptor_gcp_used.json corrupto o marcador ODM sin JSON -> fail-closed
        proj_c = tmp_path / "processing" / "rgb_odm"
        proj_c.mkdir(parents=True)
        (proj_c / ".raptor_gcp_used.json").write_text("{truncated", encoding="utf-8")
        pv_cor = gcp_utils.project_vertical_provenance(proj_c, "rgb")
        assert pv_cor["gcp_applied"] is True and pv_cor["vertical_datum"] == "unknown"

        (proj_c / ".raptor_gcp_used.json").unlink()
        (proj_c / "odm_georeferencing").mkdir(parents=True)
        (proj_c / "odm_georeferencing" / "gcp_list_utm.txt").write_text("utm", encoding="utf-8")
        pv_untracked = gcp_utils.project_vertical_provenance(proj_c, "rgb")
        assert pv_untracked["gcp_applied"] is True and pv_untracked["vertical_datum"] == "unknown"

        # F) Orden de purga en run_odm: los artefactos ODM se borran ANTES de .raptor_gcp_used.json
        fn_run_odm = _extraer_funcion(ENTRYPOINT.read_text(encoding="utf-8"), "run_odm")
        idx_rm_odm = fn_run_odm.index('"${proj_dir}/odm_dem"')
        idx_rm_used = fn_run_odm.index('rm -f "$gcp_used_marker" "$gcp_used_json"', idx_rm_odm)
        assert idx_rm_odm < idx_rm_used

    def test_trim_resolve_dsm_rechaza_cruce_orthometric_vs_ellipsoidal_y_publishing(self, tmp_path):
        """Caso 7: trim_low_overlap_edges._resolve_dsm_for_sensor compara TANTO gcp_applied COMO
        vertical_datum (y rechaza state='publishing'/'unknown'), evitando mezclar GCP ortométrico con GCP elipsoidal."""
        pytest.importorskip("osgeo")
        import trim_low_overlap_edges as T

        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        rgb_proj = proc / "rgb_odm"
        ms_proj = proc / "multispectral_odm"
        (rgb_proj / "opensfm").mkdir(parents=True)
        (ms_proj / "opensfm").mkdir(parents=True)
        out.mkdir(parents=True)
        dsm_out = out / "dsm.tif"
        dsm_out.write_bytes(b"dsm")
        ms_recon = str(ms_proj / "opensfm" / "reconstruction.json")

        # Ambos con GCP pero datums distintos (RGB orthometric vs MS ellipsoidal) -> RECHAZADO
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(dsm_out),
            {"schema": 1, "sensor": "rgb", "gcp_applied": True, "vertical_datum": "orthometric", "gcp_sha256": "a"},
        )
        (ms_proj / ".raptor_gcp_used.json").write_text(
            json.dumps({"schema": 1, "sensor": "multispectral", "applied": True, "vertical_datum": "ellipsoidal"}),
            encoding="utf-8",
        )
        eff_diff, mismatch_diff = T._resolve_dsm_for_sensor(ms_recon, str(dsm_out))
        assert eff_diff == "" and mismatch_diff is True

        # Ambos con GCP y MISMO datum (orthometric) -> PERMITIDO
        (ms_proj / ".raptor_gcp_used.json").write_text(
            json.dumps({"schema": 1, "sensor": "multispectral", "applied": True, "vertical_datum": "orthometric"}),
            encoding="utf-8",
        )
        eff_same, mismatch_same = T._resolve_dsm_for_sensor(ms_recon, str(dsm_out))
        assert eff_same == str(dsm_out) and mismatch_same is False

        # Sidecar del DSM en state='publishing' -> RECHAZADO fail-closed
        gcp_utils._write_json_atomic(
            gcp_utils.vertical_sidecar_path(dsm_out),
            {"schema": 1, "state": "publishing"},
        )
        eff_pub, mismatch_pub = T._resolve_dsm_for_sensor(ms_recon, str(dsm_out))
        assert eff_pub == "" and mismatch_pub is True

    def test_collect_gcp_summary_reporta_unknown_corrupt_gcp_used(self, tmp_path):
        """Obs #2: si un sensor reconstruido tiene .raptor_gcp_used.json corrupto o marcadores
        GCP sin used.json válido, collect_gcp_summary reporta 'unknown_corrupt_gcp_used'
        (no 'not_staged_rtk_only')."""
        proc = tmp_path / "processing"
        out = tmp_path / "outputs"
        rgb_proj = proc / "rgb_odm"
        th_proj = proc / "thermal_native_odm"
        ms_proj = proc / "multispectral_odm"
        for p in (rgb_proj, th_proj, ms_proj):
            (p / "opensfm").mkdir(parents=True)
            (p / "opensfm" / "reconstruction.json").write_text("{}", encoding="utf-8")

        (rgb_proj / ".raptor_gcp_used.json").write_text(
            json.dumps({"schema": 1, "sensor": "rgb", "applied": True, "vertical_datum": "orthometric"}),
            encoding="utf-8",
        )
        # Thermal: .raptor_gcp_used.json corrupto
        (th_proj / ".raptor_gcp_used.json").write_text("{corrupt json", encoding="utf-8")
        # Multispectral: marcador .raptor_gcp_used sin .raptor_gcp_used.json válido
        (ms_proj / ".raptor_gcp_used").write_text("deadbeef\n", encoding="utf-8")

        summary = gcp_utils.collect_gcp_summary(proc, out)
        assert summary is not None
        assert summary["applied_sensors"] == ["rgb"]
        for s in ("thermal", "multispectral"):
            assert s in summary["skipped_sensors"]
            assert summary["sensors"][s]["status"] == "unknown"
            assert summary["sensors"][s]["reason"] == "unknown_corrupt_gcp_used"
            assert summary["sensors"][s]["vertical_datum"] == "unknown"
