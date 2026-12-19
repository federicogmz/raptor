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

    def test_despike_consciente_de_clusteres_elimina_spikes_aislados_y_conserva_foco_real(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.chdir(tmp_path)
        gt, W, H = extent_para(n_lado=6, paso_m=20.0, px=1.0, margen_m=40.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=6, altura=2491.0, paso_m=20.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_path, [2300.0 + (i % 5) * 3.0 for i in range(40)])

        # Fondo uniforme a 20.0 °C completamente cubierto por el casco (AGL ~185 m)
        temp = np.full((H, W), 20.0, dtype=np.float32)
        cy, cx = H // 2, W // 2
        # 1) Spike caliente aislado de 1 px (+40 °C sobre fondo 20 °C -> 60.0 °C)
        temp[cy - 20, cx - 20] = 60.0
        # 2) Spike caliente aislado de 2 px (65.0 °C < 3 px mínimos)
        temp[cy - 20, cx + 20 : cx + 22] = 65.0
        # 3) Spike frío aislado de 1 px (-30.0 °C sobre fondo 20 °C; despike lo corrige a 20 °C antes de cota dura)
        temp[cy + 20, cx - 20] = -30.0
        # 4) Foco caliente real de 3×4 px (12 px) a 77.3 °C rodeado de 20.0 °C
        temp[cy : cy + 3, cx : cx + 4] = 77.3

        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        out = capsys.readouterr().out
        assert "focos calientes protegidos=12 px" in out

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        # Spikes aislados (1 px caliente, 2 px caliente, 1 px frío) reemplazados por la mediana local (20.0 °C)
        assert arr[cy - 20, cx - 20] == pytest.approx(20.0, abs=1e-3)
        assert np.allclose(arr[cy - 20, cx + 20 : cx + 22], 20.0, atol=1e-3)
        assert arr[cy + 20, cx - 20] == pytest.approx(20.0, abs=1e-3)
        # Foco real 3×4 a 77.3 °C intacto al 100 %
        assert np.allclose(arr[cy : cy + 3, cx : cx + 4], 77.3, atol=1e-2)
        assert float(np.nanmax(arr)) == pytest.approx(77.3, abs=1e-2)

    def test_estimate_relief_from_reconstruction_robusto_a_outliers_y_validaciones(self, tmp_path):
        recon_path = str(tmp_path / "reconstruction.json")
        reconstruccion(recon_path, n_lado=3, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)

        # 98 puntos distribuidos linealmente entre 2140 y 2536 m + 2 outliers extremos SfM (-969,991 m y +850,000 m)
        inliers = list(np.linspace(2140.0, 2536.0, 98))
        pts_with_outliers = [-969991.0] + inliers + [850000.0]
        self._set_sparse_points(recon_path, pts_with_outliers)

        expected_p95_p5 = float(np.percentile(pts_with_outliers, 95) - np.percentile(pts_with_outliers, 5))
        relief = T._estimate_relief_from_reconstruction(recon_path)
        assert relief == pytest.approx(expected_p95_p5, abs=1e-3)
        assert 340.0 < relief < 380.0  # inmune a -969,991 m y +850,000 m

        # Menos de 10 puntos finitos -> None
        self._set_sparse_points(recon_path, [2200.0 + i for i in range(9)])
        assert T._estimate_relief_from_reconstruction(recon_path) is None

        # Sin reference_lla -> None
        self._set_sparse_points(recon_path, inliers[:20])
        data = json.loads(open(recon_path, encoding="utf-8").read())
        data[0].pop("reference_lla", None)
        no_ref = str(tmp_path / "no_ref.json")
        with open(no_ref, "w", encoding="utf-8") as f:
            json.dump(data, f)
        assert T._estimate_relief_from_reconstruction(no_ref) is None

        # Archivo inexistente -> None
        assert T._estimate_relief_from_reconstruction(str(tmp_path / "no_existe.json")) is None

    def test_guarda_relieve_fuerte_omite_casco_en_auto_y_aplica_en_terreno_plano(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("RAPTOR_TRIM_THERMAL_HULL", raising=False)

        # Geometría: cámaras 4×4 (90×90 m) a Z=2491 m, mediana terreno Z=2300 m (AGL=191 m).
        # Con margen_m=80 m (raster 250×250 m), las filas superiores y=0..10 quedan fuera del casco (~15% recorte).
        gt, W, H = extent_para(n_lado=4, paso_m=30.0, px=1.0, margen_m=80.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=4, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)

        temp = np.full((H, W), 20.0, dtype=np.float32)
        # 1) Foco en ladera alta desplazado lejos del casco de plano único (y=4..6, ~10 px fuera de mask y=16..233):
        #    DEBE sobrevivir en relieve fuerte (al omitir el casco) pero recortarse en terreno plano (sin rescate lejano).
        temp[4:7, W // 2 : W // 2 + 4] = 77.3
        # 2) Foco que sí cruza el borde real del casco (y=14..17 cruza y=16): sobrevive tanto en relieve fuerte como en plano.
        temp[14:18, W // 2 + 20 : W // 2 + 24] = 68.0
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        # Caso A: relieve fuerte (p95 - p5 ≈ 356 m vs AGL ≈ 191 m > max(80, 0.75*191=143.25))
        # Construimos distribución simétrica centrada en 2300 m cuyo p95 - p5 = 356.0 m
        pts_steep = list(np.linspace(2300.0 - 197.78, 2300.0 + 197.78, 101))
        assert T._estimate_relief_from_reconstruction(recon_path) is None  # antes de escribir puntos
        self._set_sparse_points(recon_path, pts_steep)
        assert T._estimate_relief_from_reconstruction(recon_path) == pytest.approx(356.0, abs=0.2)
        assert T._estimate_agl_from_reconstruction(recon_path) == pytest.approx(191.0, abs=0.2)

        T.trim_thermal_native()
        out_steep = capsys.readouterr().out
        assert "relieve fuerte" in out_steep
        assert "se omite recorte por casco de plano único" in out_steep

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr_steep = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        assert int(np.isfinite(arr_steep).sum()) == W * H, "en relieve fuerte debe conservar 100 % de cobertura válida"
        assert float(np.nanmax(arr_steep)) == pytest.approx(77.3, abs=1e-2)
        assert np.isfinite(arr_steep[2, 10])  # borde frío también conservado porque no se aplicó casco

        # Caso B: terreno plano (p95 - p5 ≈ 15 m vs AGL ≈ 191 m <= 143.25 m) -> SÍ aplica casco
        pts_flat = list(np.linspace(2300.0 - 8.33, 2300.0 + 8.33, 101))
        self._set_sparse_points(recon_path, pts_flat)
        assert T._estimate_relief_from_reconstruction(recon_path) == pytest.approx(15.0, abs=0.2)

        T.trim_thermal_native()
        out_flat = capsys.readouterr().out
        assert "relieve fuerte" not in out_flat
        assert "casco convexo de huellas (térmico)" in out_flat

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr_flat = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        assert int(np.isfinite(arr_flat).sum()) < W * H, "en terreno plano el casco debe recortar los bordes"
        assert np.isnan(arr_flat[2, 10]), "píxel frío fuera del casco debe recortarse en terreno plano"
        # El parche lejano en y=4..6 (sin tocar mask y=16..233) se recorta en terreno plano, mientras el foco de borde sobrevive
        assert np.isnan(arr_flat[4:7, W // 2 : W // 2 + 4]).all()
        assert float(np.nanmax(arr_flat)) == pytest.approx(68.0, abs=1e-2)

    def test_max_trim_frac_y_control_hull_off_on(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        # Con margen_m=155 m (raster 400×400 = 160,000 px) y casco ~53,200 px, el casco recortaría ~67% (> 35%)
        gt, W, H = extent_para(n_lado=4, paso_m=30.0, px=1.0, margen_m=155.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=4, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)
        pts_flat = list(np.linspace(2300.0 - 8.33, 2300.0 + 8.33, 101))  # relieve plano ~15 m
        self._set_sparse_points(recon_path, pts_flat)

        temp = np.full((H, W), 22.0, dtype=np.float32)
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        # 1) Default auto (THNAT_MAX_TRIM_FRAC=0.35): aborta casco al superar 35% y conserva 100%
        monkeypatch.delenv("RAPTOR_TRIM_THERMAL_HULL", raising=False)
        monkeypatch.delenv("RAPTOR_THNAT_MAX_TRIM_FRAC", raising=False)
        T.trim_thermal_native()
        out_auto = capsys.readouterr().out
        assert "RAPTOR_THNAT_MAX_TRIM_FRAC" in out_auto
        assert not (tmp_path / "outputs" / "hull_thermal.geojson").exists()
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        n_auto = int(np.isfinite(ds.GetRasterBand(1).ReadAsArray()).sum())
        ds = None
        assert n_auto == W * H

        # 1b) Con RAPTOR_THNAT_MAX_TRIM_FRAC=0.80 en auto: 67% <= 80%, así que SÍ aplica el casco
        monkeypatch.setenv("RAPTOR_THNAT_MAX_TRIM_FRAC", "0.80")
        T.trim_thermal_native()
        out_relaxed = capsys.readouterr().out
        assert "casco convexo de huellas (térmico)" in out_relaxed
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        n_relaxed = int(np.isfinite(ds.GetRasterBand(1).ReadAsArray()).sum())
        ds = None
        assert 0 < n_relaxed < int(0.65 * W * H)
        monkeypatch.delenv("RAPTOR_THNAT_MAX_TRIM_FRAC", raising=False)

        # 2) Con RAPTOR_TRIM_THERMAL_HULL=on (y tope default 0.35): aplica el casco aunque recorte > 35%
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "on")
        T.trim_thermal_native()
        out_on = capsys.readouterr().out
        assert "casco convexo de huellas (térmico)" in out_on
        assert (tmp_path / "outputs" / "hull_thermal.geojson").is_file()
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        n_on = int(np.isfinite(ds.GetRasterBand(1).ReadAsArray()).sum())
        ds = None
        assert n_on == n_relaxed

        # 3) Con RAPTOR_TRIM_THERMAL_HULL=off: omite el casco espacial pero mantiene despike + cotas físicas
        temp_off = temp.copy()
        temp_off[10, 10] = 60.0  # spike aislado 1 px -> mediana 22 °C
        temp_off[20:40, 20:40] = 200.0  # parche 20×20 fuera de THNAT_HARD_HI (150 °C) -> interior NaN
        escribir_raster(str(th_src), np.stack([temp_off, alpha]), gt, alpha_last=True, nodata=float("nan"))
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "off")
        T.trim_thermal_native()
        out_off = capsys.readouterr().out
        assert "RAPTOR_TRIM_THERMAL_HULL=off" in out_off
        assert not (tmp_path / "outputs" / "hull_thermal.geojson").exists()
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr_off = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        assert arr_off[10, 10] == pytest.approx(22.0, abs=1e-3)
        assert np.isnan(arr_off[30, 30])
        # Todo píxel fuera del parche 200 °C (incluidos los bordes lejanos fuera del casco) sigue finito
        assert int(np.isfinite(arr_off).sum()) >= W * H - 20 * 20
        assert np.isfinite(arr_off[0, 0]) and np.isfinite(arr_off[H - 1, W - 1])

    def test_proteccion_foco_caliente_en_borde_cuando_casco_se_aplica(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "auto")
        monkeypatch.delenv("RAPTOR_THNAT_HOTSPOT_PROTECT_C", raising=False)

        gt, W, H = extent_para(n_lado=4, paso_m=30.0, px=1.0, margen_m=80.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=4, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_path, list(np.linspace(2292.0, 2308.0, 50)))

        temp = np.full((H, W), 20.0, dtype=np.float32)
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        # Foco caliente real que CRUZA el borde superior del casco (mask y=16..233 en x=120..123):
        # y=13..15 fuera del casco, y=16..17 dentro del casco, con gradiente PSF realista (58 -> 70 -> 77.3 °C)
        temp[13:18, 120:124] = 58.0
        temp[14:16, 121:123] = 70.0
        temp[14, 121] = 77.3
        # Píxel inválido de origen (alpha=0) dentro del anillo de dilatación de 2 px (y=11..12): NUNCA debe volverse válido
        alpha[12, 120] = 0.0
        # Spike aislado de 1 px (55 °C) fuera del casco: debe despicarse y quedar recortado
        temp[5, 40] = 55.0

        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        out = capsys.readouterr().out
        assert "casco convexo de huellas (térmico)" in out
        assert "protección de focos (>=40.0°C)" in out
        assert "recorte neto" in out

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        # El foco que cruza el borde del casco sobrevive íntegro (incluido su pico 77.3 °C en y=14 fuera del casco)
        assert arr[14, 121] == pytest.approx(77.3, abs=1e-2)
        assert np.isfinite(arr[13:18, 120:124]).all()
        # Su anillo de dilatación de 2 px fuera del casco (y=11..12) se preserva excepto donde alpha original era 0
        assert arr[11, 121] == pytest.approx(20.0, abs=1e-2)
        assert np.isnan(arr[12, 120]), "la dilatación de foco jamás debe habilitar píxeles con alpha=0 en ODM"
        # Fuera del anillo de 2 px (y=10, x=121) y en el spike aislado fuera del casco (y=5, x=40) sí queda recortado
        assert np.isnan(arr[10, 121])
        assert np.isnan(arr[5, 40])

        # En RAPTOR_TRIM_THERMAL_HULL=on se fuerza casco puro sin rescate en borde
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "on")
        T.trim_thermal_native()
        out_on = capsys.readouterr().out
        assert "protección de focos" not in out_on
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr_on = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        assert np.isnan(arr_on[14, 121]), "con RAPTOR_TRIM_THERMAL_HULL=on no debe rescatarse y=14 fuera del casco"
        assert arr_on[16, 121] == pytest.approx(58.0, abs=1e-2)

    def test_despike_caso_a_fondo_uniforme_45c_elimina_spike_140c(self, tmp_path, monkeypatch):
        """Caso A: escena caliente uniforme a 45 °C + spike 1 px a 140 °C -> despike lo elimina (~45 °C)."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "off")

        gt, W, H = extent_para(n_lado=4, paso_m=20.0, px=1.0, margen_m=30.0)
        temp = np.full((H, W), 45.0, dtype=np.float32)
        cy, cx = H // 2, W // 2
        temp[cy, cx] = 140.0
        alpha = np.full((H, W), 255.0, dtype=np.float32)

        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        assert arr[cy, cx] == pytest.approx(45.0, abs=1e-3)
        assert float(np.nanmax(arr)) == pytest.approx(45.0, abs=1e-3)

    def test_despike_caso_f2_spike_140c_adyacente_a_techo_41c(self, tmp_path, monkeypatch):
        """Caso F2: fondo 30 °C + techo 41 °C + spike 1 px a 140 °C adyacente al techo -> despike lo elimina (< 50 °C)."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "off")

        gt, W, H = extent_para(n_lado=4, paso_m=20.0, px=1.0, margen_m=30.0)
        temp = np.full((H, W), 30.0, dtype=np.float32)
        cy, cx = H // 2, W // 2
        # Techo caliente 6×6 a 41.0 °C (en su borde med_9x9 = 30.0 °C -> hot_support=True en >=3 vecinos)
        temp[cy : cy + 6, cx : cx + 6] = 41.0
        # Spike 1 px a 140 °C pegado al borde exterior del techo y otro en la esquina misma del techo
        temp[cy - 1, cx + 2] = 140.0
        temp[cy + 5, cx + 5] = 140.0
        alpha = np.full((H, W), 255.0, dtype=np.float32)

        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        assert arr[cy - 1, cx + 2] < 50.0
        assert arr[cy + 5, cx + 5] < 50.0
        # El resto del techo a 41 °C se conserva intacto
        assert arr[cy + 2, cx + 2] == pytest.approx(41.0, abs=1e-3)
        assert arr[cy, cx + 1] == pytest.approx(41.0, abs=1e-3)
        assert float(np.nanmax(arr)) == pytest.approx(41.0, abs=1e-2)

    def test_cluster_lejano_18px_fuera_del_casco_no_se_rescata(self, tmp_path, monkeypatch, capsys):
        """Foco 60 °C situado a 18 px fuera del casco sin tocarlo -> NO se rescata."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "auto")
        monkeypatch.delenv("RAPTOR_THNAT_HOTSPOT_PROTECT_C", raising=False)

        # Con n_lado=6, paso_m=30, margen_m=95 (raster 340×340): mask cubre y≈24..315 (trim ~26% <= 35%)
        gt, W, H = extent_para(n_lado=6, paso_m=30.0, px=1.0, margen_m=95.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=6, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_path, list(np.linspace(2295.0, 2305.0, 60)))

        mask = T._footprint_hull_mask(recon_path, gt, W, H, _wkt(UTM18N))
        capsys.readouterr()
        assert mask is not None
        cx = W // 2
        y_hull_min = int(np.where(mask[:, cx])[0].min())
        # Colocamos un clúster 3×4 a 60 °C cuyo borde más cercano queda exactamente 18 px fuera del casco
        y1 = y_hull_min - 18
        y0 = y1 - 3
        assert y0 >= 0, f"margen insuficiente para 18 px fuera del casco (y_hull_min={y_hull_min})"
        assert not mask[y0:y1, cx : cx + 4].any()

        temp = np.full((H, W), 20.0, dtype=np.float32)
        temp[y0:y1, cx : cx + 4] = 60.0
        alpha = np.full((H, W), 255.0, dtype=np.float32)

        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        out = capsys.readouterr().out
        assert "casco convexo de huellas (térmico)" in out
        assert "protección de focos" not in out

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        assert np.isnan(arr[y0:y1, cx : cx + 4]).all(), "clúster a 18 px fuera del casco no debe rescatarse"
        assert float(np.nanmax(arr)) == pytest.approx(20.0, abs=1e-2)

    def test_escena_ambiente_45c_casco_recorta_normalmente(self, tmp_path, monkeypatch, capsys):
        """Escena ambiente uniforme a 45 °C (>= 40 °C): el casco SÍ recorta normalmente y no se anula al 0%."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "auto")
        monkeypatch.delenv("RAPTOR_THNAT_HOTSPOT_PROTECT_C", raising=False)

        gt, W, H = extent_para(n_lado=4, paso_m=30.0, px=1.0, margen_m=80.0)
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=4, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(recon_path, list(np.linspace(2295.0, 2305.0, 50)))

        mask_expected = T._footprint_hull_mask(recon_path, gt, W, H, _wkt(UTM18N))
        capsys.readouterr()
        assert mask_expected is not None

        temp = np.full((H, W), 45.0, dtype=np.float32)
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        out = capsys.readouterr().out
        assert "casco convexo de huellas (térmico)" in out
        assert "protección de focos" not in out

        ds = gdal.Open(str(tmp_path / "outputs" / "thermal_orthomosaic.tif"))
        arr = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        kept = np.isfinite(arr)
        assert np.array_equal(kept, mask_expected), "en escena uniforme a 45 °C el recorte debe coincidir con el casco"
        trim_frac = 1.0 - (int(kept.sum()) / (W * H))
        assert 0.05 < trim_frac <= 0.35

    def test_validacion_env_hotspot_protect_c_y_limpieza_hull_geojson(self, tmp_path, monkeypatch, capsys):
        """RAPTOR_THNAT_HOTSPOT_PROTECT_C fuera de [20, 150] o inválido cae a 40.0 con ⚠; limpia hull_thermal.geojson obsoleto."""
        monkeypatch.chdir(tmp_path)

        for bad_val in ("0", "-50", "19.9", "150.1", "no-es-numero"):
            monkeypatch.setenv("RAPTOR_THNAT_HOTSPOT_PROTECT_C", bad_val)
            val = T._parse_thnat_hotspot_protect_c(40.0)
            out = capsys.readouterr().out
            assert val == pytest.approx(40.0)
            assert "⚠" in out and "RAPTOR_THNAT_HOTSPOT_PROTECT_C" in out

        for ok_val, expected in (("20", 20.0), ("55.5", 55.5), ("150", 150.0)):
            monkeypatch.setenv("RAPTOR_THNAT_HOTSPOT_PROTECT_C", ok_val)
            val = T._parse_thnat_hotspot_protect_c(40.0)
            out = capsys.readouterr().out
            assert val == pytest.approx(expected)
            assert "⚠" not in out
        monkeypatch.delenv("RAPTOR_THNAT_HOTSPOT_PROTECT_C", raising=False)

        # Limpieza de hull_thermal.geojson obsoleto cuando mask is None y cuando no hay superposición
        gt, W, H = extent_para(n_lado=3, paso_m=30.0, px=1.0, margen_m=40.0)
        temp = np.full((H, W), 22.0, dtype=np.float32)
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        hull_geojson = tmp_path / "outputs" / "hull_thermal.geojson"
        hull_geojson.parent.mkdir(parents=True, exist_ok=True)

        # 1) Sin reconstruction.json (mask is None): borra hull_thermal.geojson obsoleto
        hull_geojson.write_text('{"stale": true}', encoding="utf-8")
        T.trim_thermal_native()
        capsys.readouterr()
        assert not hull_geojson.exists()

        # 2) Con reconstruction.json desplazado lejos (sin superposición con píxeles válidos): borra hull_thermal.geojson
        recon_path = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(recon_path, n_lado=3, altura=120.0, paso_m=30.0, w=640, h=512, focal=0.85)
        data = json.loads(open(recon_path, encoding="utf-8").read())
        data[0]["reference_lla"]["latitude"] += 1.0  # >100 km al norte: 0 px de superposición
        with open(recon_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        hull_geojson.write_text('{"stale": true}', encoding="utf-8")
        T.trim_thermal_native()
        out_no_ov = capsys.readouterr().out
        assert "no se superpone" in out_no_ov
        assert not hull_geojson.exists()

    def test_prioridad_reference_agl_rgb_para_casco_y_th_agl_para_guarda_relieve(self, tmp_path, monkeypatch, capsys):
        """En misión mixta RGB+térmico (tipo M4), _reference_agl_m mantiene prioridad RGB+DSM para el casco,
        pero la guarda de relieve evalúa contra el AGL propio de la nube térmica (th_agl)."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("RAPTOR_TRIM_THERMAL_HULL", "auto")

        gt, W, H = extent_para(n_lado=4, paso_m=30.0, px=1.0, margen_m=80.0)
        # RGB a Z=2825 m con DSM a Z=2300 m -> _reference_agl_m() = 525.0 m (0.75 * 525 = 393.75 m > 356 m)
        rgb_recon = str(tmp_path / "processing" / "rgb_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(rgb_recon, n_lado=4, altura=2825.0, paso_m=30.0, w=4000, h=3000, focal=0.85)
        dsm_path = tmp_path / "outputs" / "dsm.tif"
        dsm_path.parent.mkdir(parents=True, exist_ok=True)
        escribir_raster(str(dsm_path), np.full((H, W), 2300.0, dtype=np.float32), gt, nodata=float("nan"))

        # Térmico a Z=2491 m con puntos en 2300 ± 197.78 m -> th_agl = 191.0 m, p95-p5 = 356.0 m (> 0.75 * 191 = 143.25 m)
        th_recon = str(tmp_path / "processing" / "thermal_native_odm" / "opensfm" / "reconstruction.json")
        reconstruccion(th_recon, n_lado=4, altura=2491.0, paso_m=30.0, w=640, h=512, focal=0.85)
        self._set_sparse_points(th_recon, list(np.linspace(2300.0 - 197.78, 2300.0 + 197.78, 101)))

        assert T._reference_agl_m(recon_path=th_recon) == pytest.approx(525.0, abs=0.5)
        assert T._estimate_agl_from_reconstruction(th_recon) == pytest.approx(191.0, abs=0.5)

        temp = np.full((H, W), 20.0, dtype=np.float32)
        alpha = np.full((H, W), 255.0, dtype=np.float32)
        th_src = tmp_path / "processing" / "thermal_native_odm" / "odm_orthophoto" / "odm_orthophoto.tif"
        th_src.parent.mkdir(parents=True)
        escribir_raster(str(th_src), np.stack([temp, alpha]), gt, alpha_last=True, nodata=float("nan"))

        T.trim_thermal_native()
        out = capsys.readouterr().out
        assert "relieve fuerte" in out
        assert "AGL=191.0 m" in out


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
