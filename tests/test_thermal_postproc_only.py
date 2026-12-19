"""Tests unitarios de post-procesamiento thermal-only (Ola 1B).

Validan el desacople completo de la cadena de post-procesamiento térmico sin
artefactos RGB ni DSM:
  - export_flight_path.py: recolección flexible de imágenes térmicas
  - trim_low_overlap_edges.py: RAPTOR_THNAT_TEMP_MIN, _reference_agl_m() vía
    .raptor_thermal_meta.json, _rgb_camera_overlap() con DSM térmico / plano
    estimado a 1750 m s.n.m., y trim_thermal_native() sin RGB/DSM
  - compute_flight_quality.py: _equipo() con fallback y main() thermal-only
  - compute_coverage.py y run_summary.py: validez de rasters Float32 °C con
    temperaturas <= 0 °C sin alterar rasters RGBA/clases
  - export_products.py: exportación COG Float32 °C (DEFLATE, PREDICTOR=3,
    resampleAlg=near, EPSG:9377) en modo thermal-only
"""

import json
import os
import sys

import numpy as np
import pytest

pytest.importorskip("osgeo")
from osgeo import gdal, osr

import compute_coverage
import compute_flight_quality
import export_flight_path
import export_products
import run_summary
import trim_low_overlap_edges as T
from synthetic import escribir_raster, extent_para, reconstruccion

gdal.UseExceptions()

UTM18N = 32618
MAGNA = 9377


def _wkt(epsg):
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    return srs.ExportToWkt()


def _flight_path_geojson(path, coords_lon_lat, sensor="thermal"):
    feats = [
        {
            "type": "Feature",
            "properties": {"sensor": sensor, "kind": "track", "captures": len(coords_lon_lat)},
            "geometry": {"type": "LineString", "coordinates": [list(c) for c in coords_lon_lat]},
        }
    ]
    for i, (lon, lat) in enumerate(coords_lon_lat):
        feats.append(
            {
                "type": "Feature",
                "properties": {
                    "sensor": sensor,
                    "kind": "capture",
                    "name": f"DJI_{i:04d}.jpg",
                    "alt": 1751.0,
                    "time": f"2026-08-08T11:49:{10 + i * 2:02d}",
                },
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
            }
        )
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection", "features": feats}, f)


# ─────────────────────────────────────────────────────────────────────────────
# 1. export_flight_path.py
# ─────────────────────────────────────────────────────────────────────────────
class TestExportFlightPathThermal:
    def test_recolecta_termicas_sin_sufijo_t_y_excluye_masks(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        folder = tmp_path / "data" / "termica_mosaico"
        folder.mkdir(parents=True)

        nombres = [
            "DJI_0001.jpg",
            "IMG_0002.tif",
            "DJI_0003_T.JPG",
            "FRAME_0004.jpeg",
            "FRAME_0005.TIFF",
            "DJI_0001_mask.png",
            "IMG_0002_mask.tif",
            "FRAME_0004_MASK.JPG",
            ".hidden.jpg",
            "notas.txt",
        ]
        for nombre in nombres:
            (folder / nombre).write_bytes(b"stub")

        encontrados = export_flight_path._collect_thermal_images("data/termica_mosaico")
        assert encontrados == [
            "data/termica_mosaico/DJI_0001.jpg",
            "data/termica_mosaico/DJI_0003_T.JPG",
            "data/termica_mosaico/FRAME_0004.jpeg",
            "data/termica_mosaico/FRAME_0005.TIFF",
            "data/termica_mosaico/IMG_0002.tif",
        ]

    def test_main_thermal_only_escribe_geojson_y_bounds(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        folder = tmp_path / "data" / "termica_mosaico"
        folder.mkdir(parents=True)
        for nombre in ("DJI_0001.jpg", "IMG_0002.tif", "DJI_0003_T.JPG", "DJI_0001_mask.png"):
            (folder / nombre).write_bytes(b"stub")

        recibidos = []

        def fake_read_gps(paths):
            recibidos.append(list(paths))
            return [
                {
                    "lat": 6.400 + i * 0.0005,
                    "lon": -75.500 + i * 0.0005,
                    "alt": 1751.0,
                    "name": os.path.basename(p),
                    "time": f"2026-08-08T12:00:{i * 5:02d}",
                }
                for i, p in enumerate(paths)
            ]

        monkeypatch.setattr(export_flight_path, "read_gps", fake_read_gps)
        assert export_flight_path.main() == 0

        # Solo el sensor thermal tenía archivos; los 3 válidos en orden determinista
        thermal_call = [c for c in recibidos if c]
        assert thermal_call == [
            [
                "data/termica_mosaico/DJI_0001.jpg",
                "data/termica_mosaico/DJI_0003_T.JPG",
                "data/termica_mosaico/IMG_0002.tif",
            ]
        ]

        fp = json.loads((tmp_path / "outputs" / "flight_path.geojson").read_text(encoding="utf-8"))
        captures = [ft for ft in fp["features"] if ft["properties"]["kind"] == "capture"]
        assert len(captures) == 3
        assert {ft["properties"]["sensor"] for ft in captures} == {"thermal"}
        assert (tmp_path / "geovisor" / "tiles" / "bounds.json").is_file()


# ─────────────────────────────────────────────────────────────────────────────
# 2. trim_low_overlap_edges.py
# ─────────────────────────────────────────────────────────────────────────────
class TestTrimThermalOnly:
    def test_reference_agl_lee_raptor_thermal_meta_sin_rgb_ni_dsm(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        meta_path = tmp_path / "processing" / "thermal_native_odm" / ".raptor_thermal_meta.json"
        meta_path.parent.mkdir(parents=True)
        meta_path.write_text(json.dumps({"median_relative_altitude_m": 250.5}), encoding="utf-8")

        assert T._reference_agl_m() == pytest.approx(250.5)

        # Valores inválidos (<= 0, bool, string) devuelven None
        for bad in (0, -10.0, True, "no-num", None):
            meta_path.write_text(json.dumps({"median_relative_altitude_m": bad}), encoding="utf-8")
            assert T._reference_agl_m() is None

    def test_overlap_sin_dsm_a_1750msnm_usa_plano_estimado(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=6, paso_m=30.0, px=1.0, margen_m=80.0)
        recon = reconstruccion(
            str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json"),
            n_lado=6,
            altura=1751.0,
            paso_m=30.0,
            w=640,
            h=512,
            focal=0.85,
        )
        meta_path = tmp_path / "processing" / "thermal_native_odm" / ".raptor_thermal_meta.json"
        meta_path.write_text(json.dumps({"median_relative_altitude_m": 250.0}), encoding="utf-8")

        ov_full, ov_c, ov_n, cf = T._rgb_camera_overlap(gt, W, H, recon_path=recon, proj_wkt=_wkt(UTM18N))
        out = capsys.readouterr().out

        assert ov_full is not None and ov_c is not None and ov_n is not None
        assert cf == T.RGB_OV_COARSE
        assert (ov_full > 0).any(), "el solape a 1750 m s.n.m. sin DSM no puede quedar vacío"
        assert float(np.median(ov_full[ov_full > 0])) >= 3.0
        assert "plano estimado" in out
        assert "1501.0" in out

    def test_overlap_prefiere_dsm_termico_si_existe(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=4, paso_m=40.0, px=1.0, margen_m=120.0)
        recon = reconstruccion(
            str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json"),
            n_lado=4,
            altura=1751.0,
            paso_m=40.0,
            w=640,
            h=512,
            focal=0.85,
        )
        meta_path = tmp_path / "processing" / "thermal_native_odm" / ".raptor_thermal_meta.json"
        meta_path.write_text(json.dumps({"median_relative_altitude_m": 250.0}), encoding="utf-8")

        # Caso A: sin DSM térmico -> proyecta con AGL=250 m (huellas grandes)
        ov_plane, _, _, _ = T._rgb_camera_overlap(gt, W, H, recon_path=recon, proj_wkt=_wkt(UTM18N))
        capsys.readouterr()

        # Caso B: con DSM térmico a Z=1711 m (AGL=40 m -> huellas más pequeñas y menor solape)
        thnat_dsm = tmp_path / "processing" / "thermal_native_odm" / "odm_dem" / "dsm.tif"
        thnat_dsm.parent.mkdir(parents=True)
        escribir_raster(str(thnat_dsm), np.full((H, W), 1711.0, dtype=np.float32), gt, nodata=float("nan"))

        ov_dsm, _, _, _ = T._rgb_camera_overlap(gt, W, H, recon_path=recon, proj_wkt=_wkt(UTM18N))
        out = capsys.readouterr().out

        assert ov_dsm is not None and (ov_dsm > 0).any()
        assert "DSM térmico" in out
        assert "odm_dem/dsm.tif" in out
        assert float(ov_dsm.mean()) < float(ov_plane.mean()), (
            "con DSM térmico a Z=1711 m (AGL=40 m) las huellas deben ser menores que con plano estimado AGL=250 m"
        )

    def test_overlap_ignora_dsm_termico_desalineado_en_z(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=4, paso_m=30.0, px=1.0, margen_m=120.0)
        recon = reconstruccion(
            str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json"),
            n_lado=4,
            altura=2.0,  # frame topocéntrico cercano a 0 m
            paso_m=30.0,
            w=640,
            h=512,
            focal=0.85,
        )
        meta_path = tmp_path / "processing" / "thermal_native_odm" / ".raptor_thermal_meta.json"
        meta_path.write_text(json.dumps({"median_relative_altitude_m": 120.0}), encoding="utf-8")

        # DSM térmico en cota absoluta ~1769 m (dsm_lo - 500 = 1269 > cam_z=2.0 -> desalineado)
        thnat_dsm = tmp_path / "processing" / "thermal_native_odm" / "odm_dem" / "dsm.tif"
        thnat_dsm.parent.mkdir(parents=True)
        escribir_raster(str(thnat_dsm), np.full((H, W), 1769.0, dtype=np.float32), gt, nodata=float("nan"))

        ov_full, _, _, _ = T._rgb_camera_overlap(gt, W, H, recon_path=recon, proj_wkt=_wkt(UTM18N))
        out = capsys.readouterr().out
        assert ov_full is not None and (ov_full > 0).any()
        assert "desalineado en Z" in out
        assert "plano estimado" in out
        assert "-118.0" in out

    def test_trim_thermal_native_sin_rgb_y_override_temp_min(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert T.THNAT_TEMP_MIN == -20.0

        gt, W, H = extent_para(n_lado=6, paso_m=20.0, px=1.0, margen_m=60.0)
        recon = reconstruccion(
            str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json"),
            n_lado=6,
            altura=1751.0,
            paso_m=20.0,
            w=640,
            h=512,
            focal=0.85,
        )
        assert os.path.isfile(recon)

        meta_path = tmp_path / "processing" / "thermal_native_odm" / ".raptor_thermal_meta.json"
        meta_path.write_text(json.dumps({"median_relative_altitude_m": 250.0}), encoding="utf-8")

        # Raster térmico ODM con región fría a -30 °C (mayor que ventana despike) y región cálida a 25 °C
        temp = np.full((H, W), 25.0, dtype=np.float32)
        cy, cx = H // 2, W // 2
        temp[cy - 15 : cy + 15, cx - 15 : cx + 15] = -30.0
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        # Sin artefactos RGB ni DSM: trim_rgb no falla y trim_thermal_native produce salida válida
        monkeypatch.delenv("RAPTOR_THNAT_TEMP_MIN", raising=False)
        T.trim_rgb()
        T.trim_thermal_native()
        assert (tmp_path / "outputs" / "thermal_orthomosaic.tif").is_file()
        assert (tmp_path / "outputs" / "hull_thermal.geojson").is_file()

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr_default = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        assert np.isfinite(arr_default).any()
        assert np.isnan(arr_default[cy, cx]), "con cota default -20 °C, -30 °C debe descartarse como NaN"

        # Con RAPTOR_THNAT_TEMP_MIN=-40.0, la región a -30 °C se conserva
        monkeypatch.setenv("RAPTOR_THNAT_TEMP_MIN", "-40.0")
        T.trim_thermal_native()
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr_low = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        assert arr_low[cy, cx] == pytest.approx(-30.0, abs=0.1)

    @staticmethod
    def _set_sparse_points(recon_path, z_values):
        data = json.loads(open(recon_path, encoding="utf-8").read())
        rec = data[0] if isinstance(data, list) else data
        rec["points"] = {str(i): {"coordinates": [float(i), float(i), float(z)]} for i, z in enumerate(z_values)}
        with open(recon_path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_estimate_agl_from_reconstruction_basico_y_bordes(self, tmp_path):
        recon_path = str(tmp_path / "reconstruction.json")
        reconstruccion(recon_path, n_lado=3, altura=1751.43, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_path, [1549.42 + (i - 10) * 0.05 for i in range(21)])

        agl = T._estimate_agl_from_reconstruction(recon_path)
        assert agl == pytest.approx(202.01, abs=0.05)

        # Lista con múltiples reconstrucciones: elige la principal (más shots)
        data = json.loads(open(recon_path, encoding="utf-8").read())
        main_rec = data[0]
        small_rec = {
            "cameras": main_rec["cameras"],
            "shots": dict(list(main_rec["shots"].items())[:3]),
            "points": {str(i): {"coordinates": [0.0, 0.0, 1700.0]} for i in range(15)},
            "reference_lla": main_rec["reference_lla"],
        }
        multi_path = str(tmp_path / "multi_recon.json")
        with open(multi_path, "w", encoding="utf-8") as f:
            json.dump([small_rec, main_rec], f)
        assert T._estimate_agl_from_reconstruction(multi_path) == pytest.approx(202.01, abs=0.05)

        # Reconstrucción sin reference_lla (escala arbitraria sin georreferenciar) -> None
        no_ref_data = json.loads(open(multi_path, encoding="utf-8").read())
        for rec_item in no_ref_data:
            rec_item.pop("reference_lla", None)
        no_ref_path = str(tmp_path / "no_ref_lla.json")
        with open(no_ref_path, "w", encoding="utf-8") as f:
            json.dump(no_ref_data, f)
        assert T._estimate_agl_from_reconstruction(no_ref_path) is None

        # Menos de 10 puntos -> None
        self._set_sparse_points(recon_path, [1549.42] * 9)
        assert T._estimate_agl_from_reconstruction(recon_path) is None

        # Fuera de rango físico (< 5 m o > 2000 m) -> None
        self._set_sparse_points(recon_path, [1749.0] * 15)  # AGL ~2.43 m
        assert T._estimate_agl_from_reconstruction(recon_path) is None
        self._set_sparse_points(recon_path, [-500.0] * 15)  # AGL ~2251.43 m
        assert T._estimate_agl_from_reconstruction(recon_path) is None

        # Menos de 3 cámaras válidas -> None
        few_cams = str(tmp_path / "few_cams.json")
        reconstruccion(few_cams, n_lado=1, altura=1751.43, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(few_cams, [1549.42] * 15)
        assert T._estimate_agl_from_reconstruction(few_cams) is None

        # Archivo inexistente -> None
        assert T._estimate_agl_from_reconstruction(str(tmp_path / "missing.json")) is None

    def test_prioridad_agl_nube_dispersa_sobre_meta_y_fallback_80m(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=3, paso_m=30.0, px=1.0, margen_m=150.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=3, altura=1751.42, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_path, [1549.42] * 25)

        meta_path = tmp_path / "processing" / "thermal_native_odm" / ".raptor_thermal_meta.json"
        meta_path.write_text(json.dumps({"median_relative_altitude_m": 250.1}), encoding="utf-8")

        # 1. Con nube dispersa válida (202.0 m) Y meta (250.1 m) -> prefiere nube dispersa (202.0 m)
        agl = T._reference_agl_m()
        out = capsys.readouterr().out
        assert agl == pytest.approx(202.0, abs=0.05)
        assert "AGL estimado desde nube dispersa OpenSfM: 202.0 m" in out

        # También en _rgb_camera_overlap() sin DSM
        ov_sparse, _, _, _ = T._rgb_camera_overlap(gt, W, H, recon_path=recon_path, proj_wkt=_wkt(UTM18N))
        out_ov = capsys.readouterr().out
        assert ov_sparse is not None and (ov_sparse > 0).any()
        assert "agl_hint=202.0 m" in out_ov

        # 2. Si THNAT_RECON tiene < 10 puntos -> cae a .raptor_thermal_meta.json (250.1 m)
        self._set_sparse_points(recon_path, [1549.42] * 9)
        assert T._reference_agl_m() == pytest.approx(250.1)

        # 3. Sin puntos suficientes ni meta -> _reference_agl_m() es None y el fallback es 80.0 m
        meta_path.unlink()
        assert T._reference_agl_m() is None
        ov_fallback, _, _, _ = T._rgb_camera_overlap(gt, W, H, recon_path=recon_path, proj_wkt=_wkt(UTM18N))
        out_fb = capsys.readouterr().out
        assert ov_fallback is not None and (ov_fallback > 0).any()
        assert "agl_hint=80.0 m" in out_fb

    def test_footprint_hull_mask_sin_dsm_usa_agl_nube_dispersa_y_respeta_hint_explicito(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=3, paso_m=30.0, px=1.0, margen_m=150.0)
        recon_no_pts = str(tmp_path / "recon_no_pts.json")
        recon_sparse = str(tmp_path / "recon_sparse.json")
        reconstruccion(recon_no_pts, n_lado=3, altura=1751.43, paso_m=30.0, w=640, h=512, focal=0.85)
        reconstruccion(recon_sparse, n_lado=3, altura=1751.43, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_sparse, [1549.42] * 25)  # AGL = 202.01 m

        mask_80 = T._footprint_hull_mask(recon_no_pts, gt, W, H, _wkt(UTM18N), agl_hint_m=None)
        capsys.readouterr()

        mask_sparse = T._footprint_hull_mask(recon_sparse, gt, W, H, _wkt(UTM18N), agl_hint_m=None)
        out = capsys.readouterr().out

        assert mask_80 is not None and mask_sparse is not None
        assert "AGL estimado desde nube dispersa OpenSfM: 202.0 m" in out
        assert int(mask_sparse.sum()) > int(mask_80.sum()), (
            "con AGL de puntos dispersos (~202 m) el casco debe cubrir más área que el fallback de 80 m"
        )

        # Si el caller pasa un agl_hint_m explícito, se respeta sin sobrescribir con sparse points
        mask_explicit_80 = T._footprint_hull_mask(recon_sparse, gt, W, H, _wkt(UTM18N), agl_hint_m=80.0)
        out_explicit = capsys.readouterr().out
        assert "AGL estimado desde nube dispersa OpenSfM" not in out_explicit
        assert np.array_equal(mask_explicit_80, mask_80)


# ─────────────────────────────────────────────────────────────────────────────
# 3. compute_flight_quality.py
# ─────────────────────────────────────────────────────────────────────────────
class TestComputeFlightQualityThermalOnly:
    def test_equipo_fallback_thermal_images_y_meta(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        th_dir = tmp_path / "processing" / "thermal_native_odm"
        th_dir.mkdir(parents=True)

        assert compute_flight_quality._equipo() is None

        # Fallback final: thermal_native_odm/images.json cuando NO hay .raptor_thermal_meta.json
        th_imgs = th_dir / "images.json"
        th_imgs.write_text(json.dumps([{"camera_make": "DJI", "camera_model": "ZH20T"}]), encoding="utf-8")
        assert compute_flight_quality._equipo() == "DJI Zenmuse H20T"

        # Si .raptor_thermal_meta.json existe pero está vacío / sin sensor_profile, cae a images.json
        meta = th_dir / ".raptor_thermal_meta.json"
        meta.write_text(json.dumps({"backend": "dji_dirp", "sensor_profile": None}), encoding="utf-8")
        assert compute_flight_quality._equipo() == "DJI Zenmuse H20T"

        # Cuando existen AMBOS images.json (con tag sintético ZH20T para ODM) y
        # .raptor_thermal_meta.json con el sensor real, gana .raptor_thermal_meta.json
        meta.write_text(
            json.dumps({"sensor_profile": {"make": "DJI", "model": "FLIR"}}),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "DJI FLIR"

        meta.write_text(
            json.dumps({"sensor_profile": {"make": "FLIR", "model": "Vue Pro R"}}),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "FLIR Vue Pro R"

        meta.write_text(
            json.dumps({"sensor_profile": {"make": "MicaSense", "model": "Altum"}}),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "MicaSense Altum"

        # En dji_dirp thermal-only (donde images.json siempre trae ZH20T sintético),
        # .raptor_thermal_meta.json distingue M3T / M30T / H20T reales
        for dji_model, expected_label in (
            ("M3T", "DJI Mavic 3T"),
            ("M30T", "DJI Matrice 30T"),
            ("H20T", "DJI Zenmuse H20T"),
            ("ZH20T", "DJI Zenmuse H20T"),
        ):
            meta.write_text(
                json.dumps({"sensor_profile": {"name": "dji_m3t_h20t_640", "make": "DJI", "model": dji_model}}),
                encoding="utf-8",
            )
            assert compute_flight_quality._equipo() == expected_label

        # Prioridad principal: rgb_odm/images.json cuando existe
        rgb_dir = tmp_path / "processing" / "rgb_odm"
        rgb_dir.mkdir(parents=True)
        (rgb_dir / "images.json").write_text(
            json.dumps([{"camera_make": "DJI", "camera_model": "M3T"}]), encoding="utf-8"
        )
        meta.write_text(
            json.dumps({"sensor_profile": {"make": "DJI", "model": "FLIR"}}),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "DJI Mavic 3T"

    def test_format_equipo_numerico_y_sensor_profile_sin_model_cae_a_siguiente_fuente(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert compute_flight_quality._format_equipo("FLIR", 640) == "FLIR 640"
        assert compute_flight_quality._format_equipo(123, 456.0) == "123 456.0"

        th_dir = tmp_path / "processing" / "thermal_native_odm"
        th_dir.mkdir(parents=True)
        (th_dir / ".raptor_thermal_meta.json").write_text(
            json.dumps({"sensor_profile": {"make": "DJI", "model": ""}}),
            encoding="utf-8",
        )
        (th_dir / ".raptor_src_exif.exif_cache.json").write_text(
            json.dumps(
                {
                    "entries": {
                        "DJI_0001_T.JPG": {"exif": {"Make": "DJI", "Model": "M3T"}},
                    }
                }
            ),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "DJI Mavic 3T"

        # También cae a thermal_native_odm/images.json si no hay caché EXIF de fuentes
        (th_dir / ".raptor_src_exif.exif_cache.json").unlink()
        (th_dir / "images.json").write_text(
            json.dumps([{"camera_make": "DJI", "camera_model": "ZH20T"}]),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "DJI Zenmuse H20T"

    def test_equipo_radiometric_tiff_y_dji_dirp_integrado_con_prepare_thermal_native(self, tmp_path, monkeypatch):
        import shutil
        import subprocess
        import prepare_thermal_native_odm

        if not shutil.which("exiftool"):
            pytest.skip("exiftool requerido para prueba de integración EXIF")

        monkeypatch.chdir(tmp_path)
        data_th = tmp_path / "data" / "termica_mosaico"
        data_th.mkdir(parents=True)

        # 1) radiometric_tiff con Make=DJI, Model=FLIR (prepare_thermal_native_odm reetiqueta staged a ZH20T)
        src_tif = data_th / "XT_0001.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(src_tif), 336, 256, 1, gdal.GDT_Float32)
        ds.GetRasterBand(1).WriteArray(np.full((256, 336), 23.5, dtype=np.float32))
        ds = None
        subprocess.run(
            ["exiftool", "-overwrite_original", "-Make=DJI", "-Model=FLIR", str(src_tif)],
            check=True,
            capture_output=True,
        )

        prepare_thermal_native_odm.main()
        # ODM luego escribe images.json leyendo el TIFF staged (Make=DJI, Model=ZH20T)
        th_dir = tmp_path / "processing" / "thermal_native_odm"
        (th_dir / "images.json").write_text(
            json.dumps([{"camera_make": "DJI", "camera_model": "ZH20T"}]),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "DJI FLIR"

        # 2) dji_dirp con Make=DJI, Model=M3T (prepare_thermal_native_odm también reetiqueta staged a ZH20T)
        src_tif.unlink()
        sdk_raw = tmp_path / "preprocessing" / "thermal_dji_sdk"
        sdk_raw.mkdir(parents=True)
        dji_tif = sdk_raw / "DJI_0001_T.tif"
        ds2 = gdal.GetDriverByName("GTiff").Create(str(dji_tif), 640, 512, 1, gdal.GDT_Float32)
        ds2.GetRasterBand(1).WriteArray(np.full((512, 640), 24.0, dtype=np.float32))
        ds2 = None
        subprocess.run(
            ["exiftool", "-overwrite_original", "-Make=DJI", "-Model=M3T", str(dji_tif)],
            check=True,
            capture_output=True,
        )
        mem = gdal.GetDriverByName("MEM").Create("", 640, 512, 3, gdal.GDT_Byte)
        gdal.GetDriverByName("JPEG").CreateCopy(str(data_th / "DJI_0001_T.JPG"), mem)
        mem = None
        subprocess.run(
            ["exiftool", "-overwrite_original", "-Make=DJI", "-Model=M3T", str(data_th / "DJI_0001_T.JPG")],
            check=True,
            capture_output=True,
        )

        prepare_thermal_native_odm.main()
        (th_dir / "images.json").write_text(
            json.dumps([{"camera_make": "DJI", "camera_model": "ZH20T"}]),
            encoding="utf-8",
        )
        assert compute_flight_quality._equipo() == "DJI Mavic 3T"

    def test_main_thermal_only_sin_rgb_ni_dsm(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=6, paso_m=30.0, px=1.0, margen_m=80.0)
        th_dir = tmp_path / "processing" / "thermal_native_odm"
        reconstruccion(
            str(th_dir / "opensfm" / "reconstruction.json"),
            n_lado=6,
            altura=1751.0,
            paso_m=30.0,
            w=640,
            h=512,
            focal=0.85,
        )
        (th_dir / "img_list.txt").write_text("\n".join(f"IMG_{i:04d}.tif" for i in range(36)) + "\n", encoding="utf-8")
        (th_dir / ".raptor_thermal_meta.json").write_text(
            json.dumps(
                {
                    "median_relative_altitude_m": 250.0,
                    "sensor_profile": {"make": "DJI", "model": "M3T"},
                }
            ),
            encoding="utf-8",
        )

        os.makedirs("outputs", exist_ok=True)
        escribir_raster(
            "outputs/thermal_orthomosaic.tif",
            np.full((H, W), 24.0, dtype=np.float32),
            gt,
            nodata=float("nan"),
        )
        _flight_path_geojson(
            "outputs/flight_path.geojson",
            [(-75.501, 6.400), (-75.5005, 6.400), (-75.500, 6.400)],
            sensor="thermal",
        )

        assert compute_flight_quality.main() == 0
        fq = json.loads((tmp_path / "outputs" / "flight_quality.json").read_text(encoding="utf-8"))
        assert fq["equipo"] == "DJI Mavic 3T"
        assert fq["reconstruccion"]["termico"] == {"capturadas": 36, "reconstruidas": 36, "pct": 100.0}
        assert "rgb" not in fq["reconstruccion"]
        assert fq["solape_p50"] is not None and fq["solape_p50"] >= 3.0
        assert fq["solape_pct_area_ok"] is not None and fq["solape_pct_area_ok"] > 0
        assert fq["velocidad_media_ms"] is not None and fq["velocidad_media_ms"] > 0
        assert fq["gsd_cm"] == {"termico": 100.0}
        assert fq["calidad"] == "buena"


# ─────────────────────────────────────────────────────────────────────────────
# 4. compute_coverage.py y run_summary.py
# ─────────────────────────────────────────────────────────────────────────────
class TestFloatThermalCoverageAndSummary:
    def _build_thermal_and_rgba(self, tmp_path, nodata=float("nan")):
        lon_lat = [(-75.001, 5.999), (-75.001, 6.001), (-74.999, 6.001), (-74.999, 5.999)]
        wgs = osr.SpatialReference()
        wgs.ImportFromEPSG(4326)
        wgs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        utm = osr.SpatialReference()
        utm.ImportFromEPSG(UTM18N)
        utm.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        tr = osr.CoordinateTransformation(wgs, utm)
        xs, ys = zip(*(tr.TransformPoint(lon, lat)[:2] for lon, lat in lon_lat))
        W, H = 200, 200
        gt = (min(xs), (max(xs) - min(xs)) / W, 0.0, max(ys), 0.0, -(max(ys) - min(ys)) / H)

        # 4 franjas verticales iguales (25% cada una): -5 °C, 0 °C, +25 °C, nodata/NaN
        th = np.empty((H, W), dtype=np.float32)
        th[:, 0:50] = -5.0
        th[:, 50:100] = 0.0
        th[:, 100:150] = 25.0
        th[:, 150:200] = nodata
        if np.isfinite(nodata):
            th[0:20, 150:200] = np.nan  # mezcla nodata finito + NaN dentro de la misma franja inválida

        os.makedirs(tmp_path / "outputs", exist_ok=True)
        escribir_raster(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"), th, gt, nodata=nodata)

        # RGBA con 50% alpha=255 y 50% alpha=0 (verifica no regresión en RGBA)
        rgba = np.zeros((4, H, W), dtype=np.uint8)
        rgba[:3] = 120
        rgba[3, :, :100] = 255
        escribir_raster(
            str(tmp_path / "outputs" / "rgb_orthomosaic.tif"), rgba, gt, dtype=gdal.GDT_Byte, alpha_last=True
        )

        # Clases uint8 con 50% > 0 y 50% == 0 (verifica no regresión en enteros)
        cls = np.zeros((H, W), dtype=np.uint8)
        cls[:, :100] = 2
        escribir_raster(str(tmp_path / "outputs" / "termico_hotspot_class.tif"), cls, gt, dtype=gdal.GDT_Byte)

        _flight_path_geojson(str(tmp_path / "outputs" / "flight_path.geojson"), lon_lat, sensor="thermal")

    @pytest.mark.parametrize("nodata", [float("nan"), -9999.0])
    def test_valid_mask_y_run_summary_cuentan_negativos_y_cero(self, tmp_path, monkeypatch, nodata):
        monkeypatch.chdir(tmp_path)
        self._build_thermal_and_rgba(tmp_path, nodata=nodata)

        ds_th = gdal.Open("outputs/thermal_orthomosaic.tif")
        mask_th = compute_coverage._valid_mask(ds_th)
        ds_th = None
        assert mask_th.sum() == 200 * 150  # -5 °C, 0 °C y +25 °C válidos; NaN/nodata excluidos

        ds_rgb = gdal.Open("outputs/rgb_orthomosaic.tif")
        mask_rgb = compute_coverage._valid_mask(ds_rgb)
        ds_rgb = None
        assert mask_rgb.sum() == 200 * 100

        assert compute_coverage.main() == 0
        cov = json.loads((tmp_path / "outputs" / "coverage.json").read_text(encoding="utf-8"))
        assert 73.0 <= cov["productos"]["thermal"]["cobertura_area_volada_pct"] <= 77.0
        assert 48.0 <= cov["productos"]["rgb"]["cobertura_area_volada_pct"] <= 52.0

        monkeypatch.setattr(sys, "argv", ["run_summary.py", "0"])
        monkeypatch.setenv("MODE", "thermal")
        for k in list(os.environ):
            if k.startswith("EXPORT_"):
                monkeypatch.delenv(k, raising=False)
        assert run_summary.main() == 0
        resumen = json.loads((tmp_path / "outputs" / "run_summary.json").read_text(encoding="utf-8"))
        assert resumen["productos"]["thermal"]["cobertura_pct"] == pytest.approx(75.0, abs=0.5)
        assert resumen["productos"]["rgb"]["cobertura_pct"] == pytest.approx(50.0, abs=0.5)
        assert resumen["productos"]["hotspot"]["cobertura_pct"] == pytest.approx(50.0, abs=0.5)


# ─────────────────────────────────────────────────────────────────────────────
# 5. export_products.py en modo thermal-only
# ─────────────────────────────────────────────────────────────────────────────
class TestExportProductsThermalOnly:
    def test_export_thermal_only_cog_float32_deflate_predictor3_near_9377(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        os.makedirs("outputs", exist_ok=True)

        # Antioquia en UTM 18N; 600x600 para generar overviews COG reales
        n = 600
        gt = (466000.0, 0.2, 0.0, 708900.0, 0.0, -0.2)
        temp = np.full((n, n), 22.5, dtype=np.float32)
        temp[50:150, 50:150] = -5.0
        temp[280:320, 280:320] = 118.5
        temp[:20, :] = np.nan
        escribir_raster("outputs/thermal_orthomosaic.tif", temp, gt, epsg=UTM18N, nodata=float("nan"))

        cls = np.zeros((n, n), dtype=np.uint8)
        cls[280:320, 280:320] = 4
        cls[150:250, 150:250] = 2
        escribir_raster("outputs/termico_hotspot_class.tif", cls, gt, epsg=UTM18N, dtype=gdal.GDT_Byte, nodata=0)

        _flight_path_geojson(
            "outputs/flight_path.geojson",
            [(-75.5, 6.4), (-75.499, 6.4), (-75.499, 6.401)],
            sensor="thermal",
        )
        (tmp_path / "outputs" / "situation.json").write_text(
            json.dumps({"modo": "thermal", "temp_max_c": 118.5}), encoding="utf-8"
        )

        # Asegurar cero RGB y cero DSM
        assert not (tmp_path / "outputs" / "rgb_orthomosaic.tif").exists()
        assert not (tmp_path / "outputs" / "dsm.tif").exists()

        for k in list(os.environ):
            if k.startswith("EXPORT_"):
                monkeypatch.delenv(k, raising=False)
        destino = tmp_path / "entrega_thermal"
        monkeypatch.setenv("EXPORT_DIR", str(destino))
        monkeypatch.setenv("EXPORT_PRODUCTS", "all")
        monkeypatch.setenv("EXPORT_RASTER_FORMAT", "cog")
        monkeypatch.setenv("EXPORT_EPSG", str(MAGNA))

        assert export_products._resample_alg("outputs/thermal_orthomosaic.tif", False) == "near"
        assert export_products.main() == 0

        th_out = destino / "thermal_orthomosaic.tif"
        assert th_out.is_file()
        ds = gdal.Open(str(th_out))
        try:
            band = ds.GetRasterBand(1)
            img_struct = ds.GetMetadata("IMAGE_STRUCTURE")
            assert band.DataType == gdal.GDT_Float32
            assert ds.GetSpatialRef().GetAuthorityCode(None) == str(MAGNA)
            assert img_struct.get("LAYOUT") == "COG"
            assert img_struct.get("COMPRESSION") == "DEFLATE"
            assert img_struct.get("PREDICTOR") == "3"
            assert band.GetOverviewCount() > 0

            arr = band.ReadAsArray()
            vals = arr[np.isfinite(arr)]
            assert vals.size > 0
            assert np.isclose(vals.min(), -5.0)
            assert np.isclose(vals.max(), 118.5)
            # resampleAlg=near: ningún valor interpolado inventado
            assert np.isin(np.unique(vals), np.array([-5.0, 22.5, 118.5], dtype=np.float32)).all()
        finally:
            ds = None

        manifest = json.loads((destino / "export_manifest.json").read_text(encoding="utf-8"))
        assert manifest["crs"] == f"EPSG:{MAGNA}"
        assert {a["producto"] for a in manifest["archivos"]} == {"thermal", "classes", "flight_path", "situation"}
        assert not (destino / "rgb_orthomosaic.tif").exists()
        assert not (destino / "dsm.tif").exists()
