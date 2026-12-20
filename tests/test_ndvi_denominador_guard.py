"""compute_vegetation_indices.py calcula NDVI = (nir-red)/(nir+red) —
matemáticamente acotado a [-1,1] con reflectancias no negativas, PERO un
denominador apenas distinto de cero (ruido de calibración en píxeles
oscuros/sombra) dispara valores absurdos. Por eso el módulo exige
np.abs(a+b) > 1e-4 antes de dividir (documentado ahí: "sin este piso, NDVI
salía hasta ±14000 en <0.01% de los píxeles") — sin ese piso, un píxel de
puro ruido numérico podía colarse con un NDVI de cientos/miles.

Nota histórica: esta fórmula estaba DUPLICADA (sin el piso) en
detect_area_afectada.py, que confirmó en vivo NDVI entre -166 y 486 en una
misión real. Ese módulo (y detect_polygon()/NDVI_CEILING, que consumían ese
NDVI sin piso) fue eliminado por completo junto con la funcionalidad de área
afectada — compute_vegetation_indices.py es ahora la ÚNICA fuente de NDVI,
y siempre tuvo el piso, así que el bug de raíz ya no puede repetirse por
duplicación de fórmula.
"""

import os
import sys

import numpy as np
import pytest

pytest.importorskip("osgeo")
from osgeo import gdal, osr

gdal.UseExceptions()

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))

GT = (466000.0, 0.1, 0.0, 708900.0, 0.0, -0.1)
EPSG = 32618


def _ms_raster(path, red, green, nir, rededge, alpha=None):
    h, w = red.shape
    n_bands = 5 if alpha is not None else 4
    ds = gdal.GetDriverByName("GTiff").Create(path, w, h, n_bands, gdal.GDT_Float32)
    ds.SetGeoTransform(GT)
    s = osr.SpatialReference()
    s.ImportFromEPSG(EPSG)
    ds.SetProjection(s.ExportToWkt())
    for i, (desc, arr) in enumerate([("Red", red), ("Green", green), ("NIR", nir), ("RedEdge", rededge)], start=1):
        b = ds.GetRasterBand(i)
        b.WriteArray(arr.astype(np.float32))
        b.SetDescription(desc)
    if alpha is not None:
        ab = ds.GetRasterBand(5)
        ab.WriteArray(alpha.astype(np.uint8))
        ab.SetColorInterpretation(gdal.GCI_AlphaBand)
    ds = None


@pytest.fixture
def mision(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("outputs")
    import compute_vegetation_indices as mod

    return mod


class TestPisoDeNdvi:
    def test_pixel_con_denominador_casi_cero_no_produce_ndvi_absurdo(self, mision):
        h, w = 6, 6
        red = np.full((h, w), 0.05, np.float32)
        nir = np.full((h, w), 0.12, np.float32)
        # Un píxel de "ruido puro": nir+red ~1e-6, con nir-red no nulo —
        # antes del fix esto disparaba NDVI de cientos/miles.
        red[3, 3] = 1e-7
        nir[3, 3] = -1e-7
        rededge = np.full((h, w), 0.08, np.float32)
        green = np.full((h, w), 0.06, np.float32)
        alpha = np.full((h, w), 255, np.uint8)

        _ms_raster("outputs/multispectral_orthomosaic.tif", red, green, nir, rededge, alpha)

        mision.main()
        ds = gdal.Open("outputs/indices/ndvi.tif")
        ndvi = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        valid = np.isfinite(ndvi)
        assert np.all(np.abs(ndvi[valid]) <= 1.0 + 1e-6), f"NDVI fuera de [-1,1] en píxeles válidos: {ndvi[valid]}"
        assert not valid[3, 3], "el píxel con denominador casi-cero debería quedar como NaN"

    def test_pixeles_normales_no_se_ven_afectados(self, mision):
        h, w = 4, 4
        red = np.full((h, w), 0.05, np.float32)
        nir = np.full((h, w), 0.15, np.float32)
        rededge = np.full((h, w), 0.08, np.float32)
        green = np.full((h, w), 0.06, np.float32)
        alpha = np.full((h, w), 255, np.uint8)

        _ms_raster("outputs/multispectral_orthomosaic.tif", red, green, nir, rededge, alpha)

        mision.main()
        ds = gdal.Open("outputs/indices/ndvi.tif")
        ndvi = ds.GetRasterBand(1).ReadAsArray()
        ds = None

        esperado = (0.15 - 0.05) / (0.15 + 0.05)
        assert np.isfinite(ndvi).all()
        assert np.allclose(ndvi, esperado)

    def test_indices_descartan_2e32_reflectancias_negativas_y_acotan_msavi2(self, mision, monkeypatch):
        monkeypatch.delenv("RAPTOR_MS_REFLECTANCE_MIN", raising=False)
        monkeypatch.delenv("RAPTOR_MS_REFLECTANCE_MAX", raising=False)
        h, w = 6, 6
        red = np.full((h, w), 0.10, np.float32)
        green = np.full((h, w), 0.08, np.float32)
        rededge = np.full((h, w), 0.25, np.float32)
        nir = np.full((h, w), 0.50, np.float32)
        alpha = np.full((h, w), 255, np.uint8)

        # (0, 0): relleno 2^32 de ODM con alpha=255 -> debe salir NaN (nunca 0.0 falso)
        for arr in (red, green, rededge, nir):
            arr[0, 0] = np.float32(4294967296.0)
        # (1, 1): reflectancia negativa por ringing (nir=0.0202, red=-0.0200 -> antes daba NDVI ~ +201)
        nir[1, 1] = 0.0202
        red[1, 1] = -0.0200
        green[1, 1] = -0.0100
        rededge[1, 1] = -0.0150
        # (2, 2): denominador pequeño positivo (nir + red = 2e-5 <= 1e-4) -> NaN en normalizados
        nir[2, 2] = 1e-5
        red[2, 2] = 1e-5
        green[2, 2] = 1e-5
        rededge[2, 2] = 1e-5
        # (3, 3): especular extremo red=1.8, nir=0.0 -> MSAVI2 analítico ~ -1.43 < -1.0 -> NaN en msavi2, -1.0 en ndvi
        nir[3, 3] = 0.0
        red[3, 3] = 1.8
        # (4, 4): alpha=0 aunque bandas sean válidas -> NaN en todos
        alpha[4, 4] = 0

        _ms_raster("outputs/multispectral_orthomosaic.tif", red, green, nir, rededge, alpha)
        mision.main()

        for name in ("ndvi", "gndvi", "ndre", "msavi2"):
            ds = gdal.Open(f"outputs/indices/{name}.tif")
            band = ds.GetRasterBand(1)
            nd = band.GetNoDataValue()
            arr = band.ReadAsArray()
            ds = None

            assert np.isnan(nd), f"{name}: NoData debe ser NaN"
            fin = np.isfinite(arr)
            assert fin.any(), f"{name}: debe haber píxeles válidos"
            assert np.all((arr[fin] >= -1.0) & (arr[fin] <= 1.0)), (
                f"{name} fuera de [-1, 1]: [{arr[fin].min()}, {arr[fin].max()}]"
            )
            assert np.isnan(arr[0, 0]), f"{name}: 2^32 en alpha=255 debe quedar NaN"
            assert np.isnan(arr[1, 1]), f"{name}: reflectancia negativa debe quedar NaN"
            assert np.isnan(arr[4, 4]), f"{name}: alpha=0 debe quedar NaN"
            if name != "msavi2":
                assert np.isnan(arr[2, 2]), f"{name}: denominador <= 1e-4 debe quedar NaN"
            else:
                assert np.isnan(arr[3, 3]), "msavi2 fuera de [-1, 1] con red especular debe quedar NaN"

        # Verifica valores exactos en píxel sano (5, 5)
        ds_ndvi = gdal.Open("outputs/indices/ndvi.tif")
        ndvi_ok = ds_ndvi.GetRasterBand(1).ReadAsArray()[5, 5]
        ds_ndvi = None
        assert ndvi_ok == pytest.approx((0.50 - 0.10) / (0.50 + 0.10), abs=1e-6)

        ds_msavi = gdal.Open("outputs/indices/msavi2.tif")
        msavi_ok = ds_msavi.GetRasterBand(1).ReadAsArray()[5, 5]
        ds_msavi = None
        assert msavi_ok == pytest.approx((2.0 - np.sqrt(4.0 - 3.2)) / 2.0, abs=1e-6)

    def test_msavi2_sin_alfa_descarta_cero_muerto_y_preserva_reflectancia_pequena(self, mision, monkeypatch, capsys):
        monkeypatch.setenv("RAPTOR_MS_REFLECTANCE_MIN", "-0.5")
        monkeypatch.setenv("RAPTOR_MS_REFLECTANCE_MAX", "2.0")
        h, w = 4, 4
        red = np.full((h, w), 0.10, np.float32)
        green = np.full((h, w), 0.08, np.float32)
        rededge = np.full((h, w), 0.25, np.float32)
        nir = np.full((h, w), 0.50, np.float32)

        # (0, 0): relleno muerto (0.0, 0.0) en ráster 4 bandas sin canal alfa -> NaN
        nir[0, 0] = 0.0
        red[0, 0] = 0.0
        # (1, 1): reflectancia pequeña válida (1e-5, 1e-5) -> preservada en MSAVI2
        nir[1, 1] = 1e-5
        red[1, 1] = 1e-5
        # (2, 2): reflectancia negativa -> debe descartarse pese a RAPTOR_MS_REFLECTANCE_MIN=-0.5
        nir[2, 2] = 0.10
        red[2, 2] = -0.10

        _ms_raster("outputs/multispectral_orthomosaic.tif", red, green, nir, rededge, alpha=None)
        mision.main()
        out = capsys.readouterr().out
        assert "⚠" in out

        ds_msavi = gdal.Open("outputs/indices/msavi2.tif")
        msavi = ds_msavi.GetRasterBand(1).ReadAsArray()
        ds_msavi = None

        assert np.isnan(msavi[0, 0]), "MSAVI2 sobre (0.0, 0.0) sin canal alfa debe ser NaN"
        assert np.isfinite(msavi[1, 1]), "MSAVI2 debe preservar reflectancias pequeñas válidas (1e-5, 1e-5)"
        assert np.isnan(msavi[2, 2]), "RAPTOR_MS_REFLECTANCE_MIN negativo debe revertir a [0, 2]"

        import trim_low_overlap_edges as trim_mod

        assert trim_mod._parse_ms_reflectance_bounds(0.0, 2.0) == (0.0, 2.0)
        assert "⚠" in capsys.readouterr().out
