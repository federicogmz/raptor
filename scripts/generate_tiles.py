#!/usr/bin/env python3
"""Generar tiles XYZ para geovisor Leaflet: RGB, térmico y hillshade del DSM."""

import importlib.util, os, sys, json, math, subprocess, shutil, tempfile, glob, time, numpy as np
from osgeo import gdal, osr

gdal.UseExceptions()


def _first(*paths):
    """Primer archivo que exista. Se usa para que este script pueda correrse
    a MITAD del pipeline y publique lo mejor disponible: si el producto final
    (recortado) todavía no existe pero ODM ya escribió su ortofoto cruda, se
    tesela esa como vista previa. Cuando después aparece el recortado, su
    mtime distinto invalida el sello y la capa se regenera sola (ver
    tile_layer/up_to_date). Así el geovisor muestra el mosaico apenas termina
    la reconstrucción, no al final de toda la corrida."""
    for p in paths:
        if os.path.exists(p):
            return p
    return paths[0]


RGB_IN = _first("outputs/rgb_orthomosaic.tif", "processing/rgb_odm/odm_orthophoto/odm_orthophoto.tif")
# Banda D del M3M (mosaico visible rápido, opt-in — ver DBAND en
# docker/entrypoint.sh): mismo tratamiento que RGB_IN, ruta y proyecto ODM
# propios para no pisarse con el RGB real del M3T/H20T si ambos existen.
DBAND_IN = _first("outputs/dband_orthomosaic.tif", "processing/dband_odm/odm_orthophoto/odm_orthophoto.tif")
DSM_IN = _first("outputs/dsm.tif", "processing/rgb_odm/odm_dem/dsm.tif", "processing/multispectral_odm/odm_dem/dsm.tif")
MS_IN = _first(
    "outputs/multispectral_orthomosaic.tif", "processing/multispectral_odm/odm_orthophoto/odm_orthophoto.tif"
)
# El térmico NO tiene vista previa desde la ortofoto cruda de ODM a
# propósito: su leyenda son grados reales y la calibración Kelvin→°C se
# aplica recién en el recorte. Publicar la cruda mostraría una escala de
# temperatura falsa — en una herramienta de respuesta a incendios eso es
# peor que no mostrar nada todavía.
THERMAL_IN = "outputs/thermal_orthomosaic.tif"
INDICES_DIR = "outputs/indices"
INDEX_NAMES = ["ndvi", "gndvi", "ndre", "msavi2"]
TILES_DIR = os.environ.get("RAPTOR_TILES_DIR") or "geovisor/tiles"
ZOOM_MIN = 14
# El zoom MÁXIMO se deriva de la resolución real de cada ráster (ver
# zoom_range): fijarlo desaprovecha el dato. Con un tope fijo de 20, que a 6°N
# son ~15 cm/px, un ortomosaico de 8 cm/px se veía a la mitad de la resolución
# que ya se había calculado. El tope duro evita generar pirámides absurdas si
# alguna vez llega un ráster de resolución milimétrica.
ZOOM_MAX_HARD = 23
# Núcleos detectados (scripts/hardware.py, misma fuente que la concurrencia de
# ODM en el entrypoint) — antes era un 4 fijo que no aprovechaba máquinas más
# grandes ni se cuidaba en las más chicas. gdal2tiles.py reparte por zoom, no
# por RAM por hilo como ODM, así que acá alcanza con los núcleos sin acotar
# por memoria. NPROCS sigue pudiéndose forzar a mano si hace falta.
# RAPTOR_TILES_PROCESSES: techo de procesos de gdal2tiles para las
# publicaciones PARCIALES (docker/entrypoint.sh::publish_partial) — mientras
# el sensor siguiente puede estar en pleno SfM, los tiles no se llevan todos
# los núcleos (antes lo hacían: gdal2tiles usa NPROCS completos y peleaba la
# CPU con la concurrencia liviana de ODM). El `make tiles` final corre SIN
# esta env y usa la máquina entera.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hardware import cpu_count

NPROCS = cpu_count()
if os.environ.get("RAPTOR_TILES_PROCESSES"):
    try:
        NPROCS = max(1, int(os.environ["RAPTOR_TILES_PROCESSES"]))
    except ValueError:
        NPROCS = cpu_count()  # valor inválido → default
elif os.environ.get("NPROCS"):
    NPROCS = int(os.environ["NPROCS"])
# Nombre de banda (GetDescription(), lo pone ODM vía XMP Camera:BandName) ->
# id corto de capa/tile. El compositor client-side (app.js) arma composites
# RGB en el navegador combinando estas capas de a 3 — no se generan
# combinaciones fijas en disco, así el usuario elige/cambia la combinación
# sin tener que re-generar tiles.
MS_BAND_LAYER_IDS = {"Red": "ms_red", "Green": "ms_green", "NIR": "ms_nir", "RedEdge": "ms_rededge"}


# Techo de píxeles a leer para calcular un percentil de color. Los rangos de
# leyenda salen de percentiles (1-99 / 0.5-99.9), y un percentil sobre una
# submuestra uniforme de 4 Mpx no se distingue del mismo percentil sobre los
# 103 Mpx del ortomosaico multiespectral — pero leerlo entero son ~414 MB por
# banda, y hay 4 bandas más 4 índices, en un script que el entrypoint invoca
# ~6 veces por corrida (publish_partial). GDAL decima al vuelo con
# buf_xsize/buf_ysize, así que ni siquiera se materializa el array completo.
MAX_PX_MUESTRA = 4_000_000


def _tamano_muestra(ds):
    """(buf_xsize, buf_ysize) para leer como mucho MAX_PX_MUESTRA píxeles,
    conservando la relación de aspecto. Devuelve el tamaño nativo si ya
    entra."""
    w, h = ds.RasterXSize, ds.RasterYSize
    total = w * h
    if total <= MAX_PX_MUESTRA:
        return w, h
    f = (MAX_PX_MUESTRA / total) ** 0.5
    return max(1, int(w * f)), max(1, int(h * f))


def _muestra_valida(path, band_idx, alpha_idx=None):
    """Valores válidos de una banda, submuestreados. `alpha_idx` (si el ráster
    lo tiene) es la única señal confiable de "fuera de cobertura": ODM rellena
    el área sin datos con un valor arbitrario en la banda de dato (no
    necesariamente NaN — se vio literalmente 2**32 en una corrida real), pero
    SÍ marca alpha=0 ahí. isfinite() sola no alcanza para excluirlo."""
    ds = gdal.Open(path)
    bx, by = _tamano_muestra(ds)
    band = ds.GetRasterBand(band_idx)
    a = band.ReadAsArray(buf_xsize=bx, buf_ysize=by)
    nodata = band.GetNoDataValue()
    mask = np.isfinite(a)
    if nodata is not None:
        mask &= ~np.isclose(a, nodata) & (a > -1e30) & (a < 1e30)
    else:
        mask &= (a > -1e30) & (a < 1e30)
    if alpha_idx is not None and ds.RasterCount >= alpha_idx:
        alpha = ds.GetRasterBand(alpha_idx).ReadAsArray(buf_xsize=bx, buf_ysize=by)
        mask &= alpha > 0
    ds = None
    return a[mask]


def _index_clip_range(path):
    """Rango de color para un índice de vegetación (NDVI/GNDVI/NDRE): la
    fórmula (a-b)/(a+b) está matemáticamente acotada a [-1,1], pero
    reflectancias ruidosas (a+b≈0) pueden producir artefactos fuera de ese
    rango — se usa percentil 1-99 del dato real (mismo criterio que el
    térmico, ver _thermal_clip_range) recortado siempre a [-1,1]."""
    valid = _muestra_valida(path, 1, alpha_idx=2)
    if valid.size == 0:
        return (-1.0, 1.0)
    lo, hi = np.percentile(valid, [1, 99])
    lo, hi = max(-1.0, float(lo)), min(1.0, float(hi))
    if hi - lo < 0.1:
        mid = (hi + lo) / 2
        lo, hi = mid - 0.05, mid + 0.05
    return (lo, hi)


def _band_clip_range(path, band_idx):
    """Rango de color (percentil 1-99) para una banda espectral CRUDA
    (reflectancia/radiancia, no acotada a [-1,1] como los índices) — mismo
    criterio percentil que _index_clip_range, sin el clamp específico de
    índice."""
    ds = gdal.Open(path)
    n = ds.RasterCount
    ds = None
    valid = _muestra_valida(path, band_idx, alpha_idx=n if n >= 2 else None)
    if valid.size == 0:
        return (0.0, 1.0)
    lo, hi = np.percentile(valid, [1, 99])
    lo, hi = float(lo), float(hi)
    if hi - lo < 1e-6:
        mid = (hi + lo) / 2
        lo, hi = mid - 0.5, mid + 0.5
    return (lo, hi)


def _thermal_clip_range():
    """Rango de color para el 8-bit térmico, calculado del dato REAL de esta
    misión (no un valor fijo): un rango fijo calibrado para un vuelo con
    variación térmica amplia (p.ej. 14-60°C) comprime a una franja angosta
    de color cualquier misión con rango real más chico (p.ej. 30-36°C en
    zonas de vegetación uniforme), y el mosaico se ve como un bloque sólido
    sin detalle. Se usa percentil 0.5-99.9 (no min/max crudo, sensible a
    spikes residuales de 1-2 píxeles) con un piso de 5°C de span para no
    reventar el contraste si la escena es EXTREMADAMENTE uniforme.
    El extremo superior es 99.9, no 99: en misiones de incendio los puntos
    calientes reales (>1% del área en focos activos) son justo el dato de
    interés: recortar en el percentil 99 los satura todos al mismo blanco
    plano y se pierde el detalle de intensidad entre focos — con ~1% del área
    repartida entre 33°C y 45°C, todo ese rango colapsaría a un único tono."""
    if not os.path.exists(THERMAL_IN):
        return (15.0, 55.0)
    valid = _muestra_valida(THERMAL_IN, 1, alpha_idx=2)
    if valid.size == 0:
        return (15.0, 55.0)
    lo, hi = np.percentile(valid, [0.5, 99.9])
    lo = max(-40.0, float(lo))
    hi = min(1500.0, float(hi))
    if hi - lo < 5.0:
        mid = (hi + lo) / 2
        lo, hi = mid - 2.5, mid + 2.5
    return (float(lo), float(hi))


os.makedirs(TILES_DIR, exist_ok=True)

# ── Caché de rangos de color ────────────────────────────────────────────
# bounds.json necesita el rango de CADA capa aunque esta pasada no la haya
# re-teselado, y el entrypoint invoca este script ~6 veces por corrida
# (publish_partial). Sin caché, cada pasada recalculaba todos los percentiles
# —incluidos los de las capas que después reportaba como "ya al día,
# omitiendo"— releyendo el ortomosaico multiespectral entero, banda por
# banda. Se cachea contra el mtime del ráster fuente, el mismo criterio que
# ya usa up_to_date() para los tiles.
RANGES_CACHE = os.path.join(TILES_DIR, ".ranges.json")


def _cargar_cache():
    try:
        with open(RANGES_CACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


_RANGOS = _cargar_cache()


def rango_cacheado(clave, src_ref, calcular):
    """(lo, hi) para `clave`, recalculado solo si `src_ref` cambió."""
    try:
        mtime = os.path.getmtime(src_ref)
    except OSError:
        return calcular()
    guardado = _RANGOS.get(clave)
    if guardado and abs(guardado.get("mtime", -1) - mtime) < 1e-6 and os.environ.get("FORCE_TILES") != "1":
        return tuple(guardado["rango"])
    lo, hi = calcular()
    _RANGOS[clave] = {"mtime": mtime, "rango": [lo, hi]}
    try:
        with open(RANGES_CACHE, "w") as f:
            json.dump(_RANGOS, f)
    except OSError:
        pass
    return (lo, hi)


THERMAL_CLIP = rango_cacheado("thermal", THERMAL_IN, _thermal_clip_range)
print(f"Rango de color térmico (percentil 0.5-99.9 del dato real): {THERMAL_CLIP[0]:.1f}-{THERMAL_CLIP[1]:.1f}°C")


def _resolve_gdal2tiles_cmd():
    """Resuelve el comando `gdal2tiles` (O5): `shutil.which("gdal2tiles.py")` primero,
    luego `gdal2tiles`, y respaldo `[sys.executable, "-m", "osgeo_utils.gdal2tiles"]`."""
    script = shutil.which("gdal2tiles.py")
    if script:
        if sys.platform == "win32" and script.lower().endswith(".py"):
            return [sys.executable, script]
        return ["gdal2tiles.py"] if sys.platform != "win32" else [script]
    exe = shutil.which("gdal2tiles")
    if exe:
        return [exe]
    if importlib.util.find_spec("osgeo_utils.gdal2tiles") is not None:
        return [sys.executable, "-m", "osgeo_utils.gdal2tiles"]
    return None


if _resolve_gdal2tiles_cmd() is None:
    print("❌ gdal2tiles.py no encontrado en el PATH ni osgeo_utils.gdal2tiles disponible.")
    sys.exit(1)


def to_8bit(src, dst, bands=3, clip_range=None):
    """Convertir a 8-bit para tiles.

    Por FRANJAS (mismo patrón que _banda_a_8bit), no un ReadAsArray() del
    ráster entero: el ortomosaico RGB de un preset alto es de decenas de
    miles de píxeles por lado, y leerlo completo (3-4 bandas a resolución
    nativa) disparaba un pico de memoria de varios GB justo antes de lanzar
    gdal2tiles. Por franjas el pico es proporcional a FILAS_POR_BLOQUE y no
    al alto del ráster; el resultado es idéntico (misma clip a 0-255, misma
    alpha, mismo nodata).
    """
    ds = gdal.Open(src)
    w, h = ds.RasterXSize, ds.RasterYSize
    n = ds.RasterCount
    if bands == 3:
        has_alpha = n >= 4
        nb = 4 if has_alpha else 3
        # Ortófoto RGB de ODM: 3-4 bandas (R,G,B[,alpha]). Si por algo llega
        # con menos, se replica la primera para no escribir un raster inválido
        # (mismo criterio que el np.stack de la versión original).
        leer = [b + 1 for b in range(nb)] if n >= nb else [1] * nb
        drv = gdal.GetDriverByName("GTiff")
        out = drv.Create(dst, w, h, nb, gdal.GDT_Byte, ["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_SAFER"])
        out.SetGeoTransform(ds.GetGeoTransform())
        out.SetProjection(ds.GetProjection())
        for y0 in range(0, h, FILAS_POR_BLOQUE):
            alto = min(FILAS_POR_BLOQUE, h - y0)
            franja = [np.clip(ds.GetRasterBand(b).ReadAsArray(0, y0, w, alto), 0, 255).astype(np.uint8) for b in leer]
            for i, arr in enumerate(franja):
                out.GetRasterBand(i + 1).WriteArray(arr, 0, y0)
        if has_alpha:
            out.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)
        out = None
    else:
        ds = None
        _banda_a_8bit(src, dst, 1, clip_range)
        return
    ds = None
    print(f"  8-bit: {dst} ({os.path.getsize(dst) / (1024 * 1024):.0f} MB)")


# Filas por bloque al convertir a 8 bits. El ortomosaico multiespectral de una
# misión real es 11128×9294 float32: leer una banda entera son ~414 MB, y con
# la máscara de alpha y el resultado en vuelo el pico se iba a más de 1 GB por
# capa. Por franjas el pico es proporcional a esto y no al alto del ráster.
FILAS_POR_BLOQUE = 2048


def _banda_a_8bit(src, dst, band_idx, clip_range):
    """Escribe la banda `band_idx` de `src` como GeoTIFF Byte, por franjas.

    Máscara de validez real: alpha=0 (si el ráster tiene banda alpha) es la
    única señal confiable de "fuera de cobertura" — el relleno de ODM en la
    banda de dato no siempre es NaN (visto: 2**32 exacto en una corrida
    real), así que isfinite() sola deja pasar basura.
    """
    ds = gdal.Open(src)
    w, h = ds.RasterXSize, ds.RasterYSize
    banda = ds.GetRasterBand(band_idx)
    # La alpha es la ÚLTIMA banda: en el ortomosaico MS de 5 bandas la 2 es
    # Green, no la transparencia.
    alpha = ds.GetRasterBand(ds.RasterCount) if ds.RasterCount >= 2 else None

    drv = gdal.GetDriverByName("GTiff")
    out = drv.Create(dst, w, h, 1, gdal.GDT_Byte, ["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_SAFER"])
    out.SetGeoTransform(ds.GetGeoTransform())
    out.SetProjection(ds.GetProjection())
    out_banda = out.GetRasterBand(1)

    nodata = banda.GetNoDataValue()
    for y0 in range(0, h, FILAS_POR_BLOQUE):
        alto = min(FILAS_POR_BLOQUE, h - y0)
        a = banda.ReadAsArray(0, y0, w, alto)
        invalido = ~np.isfinite(a)
        if nodata is not None:
            invalido |= np.isclose(a, nodata) | (a <= -1e30) | (a >= 1e30)
        else:
            invalido |= (a <= -1e30) | (a >= 1e30)
        if alpha is not None:
            invalido |= alpha.ReadAsArray(0, y0, w, alto) <= 0
        a = np.nan_to_num(a, nan=0.0)
        if clip_range:
            lo, hi = clip_range
            a = np.clip(a, lo, hi)
            a = ((a - lo) / (hi - lo) * 255).astype(np.uint8)
        else:
            a = np.clip(a, 0, 255).astype(np.uint8)
        a[invalido] = 0
        out_banda.WriteArray(a, 0, y0)

    out_banda.SetNoDataValue(0)
    out_banda = None
    out = None
    ds = None
    print(f"  8-bit: {dst} ({os.path.getsize(dst) / (1024 * 1024):.0f} MB)")


def band_to_8bit(src, dst, band_idx, clip_range):
    """Como to_8bit(bands=1) pero para un índice de banda específico de un
    raster MULTIbanda (p.ej. una banda espectral individual del ortomosaico
    MS de 5 bandas: Red/Green/NIR/RedEdge/alpha) — to_8bit() solo sabía leer
    la banda 1."""
    _banda_a_8bit(src, dst, band_idx, clip_range)


def zoom_range(src):
    """Rango de zoom XYZ que cubre la resolución REAL del ráster.

    El nivel z de la pirámide web tiene 156543.03 * cos(lat) / 2^z metros por
    píxel. Se elige el primer z cuya resolución es igual o más fina que la del
    ráster: teselar más allá solo interpola, y quedarse corto tira detalle ya
    calculado.
    """
    ds = gdal.Open(src)
    gt = ds.GetGeoTransform()
    px_m = abs(gt[1])
    # Centro del ráster en lat/lon, para el cos(lat) de la fórmula
    srs = ds.GetSpatialRef()
    lat = 0.0
    if srs is not None:
        wgs = osr.SpatialReference()
        wgs.ImportFromEPSG(4326)
        wgs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        try:
            tr = osr.CoordinateTransformation(srs, wgs)
            cx = gt[0] + gt[1] * ds.RasterXSize / 2
            cy = gt[3] + gt[5] * ds.RasterYSize / 2
            lat = tr.TransformPoint(cx, cy)[1]
        except RuntimeError:
            lat = 0.0
    ds = None
    z = ZOOM_MIN
    while z < ZOOM_MAX_HARD:
        res = 156543.03392 * math.cos(math.radians(lat)) / (2**z)
        if res <= px_m:
            break
        z += 1
    return z


def generate(src_8bit, out_dir, resampling="average"):
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)
    zmax = zoom_range(src_8bit)
    _ds_info = gdal.Open(src_8bit)
    px_cm = abs(_ds_info.GetGeoTransform()[1]) * 100
    _ds_info = None
    print(f"  zoom {ZOOM_MIN}-{zmax} (resolución del ráster: {px_cm:.1f} cm/px)")
    g2t_cmd = _resolve_gdal2tiles_cmd()
    if g2t_cmd is None:
        raise RuntimeError("gdal2tiles.py no encontrado en el PATH ni osgeo_utils.gdal2tiles disponible.")
    subprocess.run(
        [
            *g2t_cmd,
            "--xyz",
            "--no-kml",
            "--resampling",
            resampling,
            f"--processes={NPROCS}",
            "-z",
            f"{ZOOM_MIN}-{zmax}",
            src_8bit,
            out_dir,
        ],
        check=True,
    )
    # gdal2tiles.py con --processes reparte el trabajo en subprocesos: un OOM
    # kill de UNO de ellos no siempre hace que el proceso padre salga con
    # código de error (`check=True` no lo detecta) — deja carpetas de zoom a
    # medias en out_dir, indistinguibles de una corrida completa para
    # cualquiera que sirva esos tiles después. Reportado como "hay un nivel
    # de zoom en el que la capa no renderiza" — un hueco real de tiles, no un
    # bug del geovisor. Se verifica acá que TODOS los niveles pedidos
    # existan y tengan al menos un PNG antes de darlo por bueno; tile_layer()
    # no llama a mark_done() si esto revienta, así que la próxima pasada de
    # `make tiles` reintenta desde cero en vez de quedar con el hueco para
    # siempre.
    faltantes = [z for z in range(ZOOM_MIN, zmax + 1) if not glob.glob(os.path.join(out_dir, str(z), "*", "*.png"))]
    if faltantes:
        raise RuntimeError(
            f"{out_dir}: gdal2tiles.py terminó pero faltan tiles en zoom "
            f"{faltantes} (rango pedido {ZOOM_MIN}-{zmax}) — probable OOM kill "
            f"de un subproceso de --processes={NPROCS}"
        )
    n = sum(1 for _ in os.walk(out_dir) for f in _[2] if f.endswith(".png"))
    print(f"  {n} tiles PNG")


# ── Teselado incremental ────────────────────────────────────────────────
# El entrypoint invoca `make tiles` VARIAS veces durante una corrida (apenas
# termina cada producto) para que el geovisor los vaya publicando en vez de
# aparecer todo junto al final. Sin este salteo, cada pasada volvería a
# teselar lo ya hecho — minutos por capa — y el costo se comería la ventaja.
# Se compara contra un sello con el mtime del raster fuente: si no cambió, la
# capa está al día. FORCE_TILES=1 rehace todo.
STAMP = ".src_mtime"


def up_to_date(src_ref, out_dir):
    if os.environ.get("FORCE_TILES") == "1":
        return False
    stamp = os.path.join(out_dir, STAMP)
    if not os.path.isdir(out_dir) or not os.path.exists(stamp):
        return False
    try:
        with open(stamp) as f:
            return abs(float(f.read().strip()) - os.path.getmtime(src_ref)) < 1e-6
    except (OSError, ValueError):
        return False


def mark_done(src_ref, out_dir):
    try:
        with open(os.path.join(out_dir, STAMP), "w") as f:
            f.write(repr(os.path.getmtime(src_ref)))
    except OSError:
        pass


def tile_layer(src_ref, out_dir, build=None, resampling="average"):
    """Tesela una capa si hace falta. `build(tmp)` escribe el TIFF 8-bit a
    teselar; si es None se tesela `src_ref` directamente (ya viene en Byte)."""
    name = os.path.basename(out_dir)
    if up_to_date(src_ref, out_dir):
        print(f"  ✓ {name}: ya al día, omitiendo")
        return False
    if build is None:
        generate(src_ref, out_dir, resampling=resampling)
        mark_done(src_ref, out_dir)
        return True
    with tempfile.NamedTemporaryFile(suffix=".tif", delete=False) as tf:
        tmp = tf.name
    try:
        build(tmp)
        generate(tmp, out_dir, resampling=resampling)
        mark_done(src_ref, out_dir)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


def make_hillshade(src_dsm, dst_hs):
    """Genera un hillshade 8-bit desde el DSM usando gdaldem."""
    print("  Calculando hillshade...")
    subprocess.run(
        [
            "gdaldem",
            "hillshade",
            src_dsm,
            dst_hs,
            "-z",
            "2",
            "-az",
            "315",
            "-alt",
            "45",
            "-compute_edges",
            "-co",
            "COMPRESS=LZW",
            "-co",
            "TILED=YES",
        ],
        check=True,
    )
    # Convertir a 8-bit para tiles (cerrar ds antes de drv.Create para evitar WinError 32)
    ds = gdal.Open(dst_hs)
    band = ds.GetRasterBand(1)
    arr = band.ReadAsArray()
    xsize, ysize = ds.RasterXSize, ds.RasterYSize
    gt, proj = ds.GetGeoTransform(), ds.GetProjection()
    band = None
    ds = None
    arr = np.nan_to_num(arr, nan=0)
    arr = np.clip(arr, 0, 255).astype(np.uint8)
    drv = gdal.GetDriverByName("GTiff")
    out = drv.Create(dst_hs, xsize, ysize, 1, gdal.GDT_Byte, ["COMPRESS=LZW", "TILED=YES"])
    out.SetGeoTransform(gt)
    out.SetProjection(proj)
    out_band = out.GetRasterBand(1)
    out_band.WriteArray(arr)
    out_band.SetNoDataValue(0)
    out.FlushCache()
    out_band = None
    out = None
    print(f"  Hillshade: {dst_hs} ({os.path.getsize(dst_hs) / (1024 * 1024):.0f} MB)")


# Capas cuyo LAYER_REGISTRY del geovisor las registra SIN condición propia
# (a diferencia de los índices continuos o las bandas MS, que ya se gatean
# solos por bounds.json/fetch): antes de esto, una misión sin térmico igual
# ofrecía en el panel "Hotspot" y los 4 índices clasificados, con tiles que
# no existen — confuso, y en el caso de rgb/thermal, un panel que promete un
# sensor que la misión ni siquiera voló.
# Se registra acá cuáles existen DE VERDAD para que app.js registre solo esas.
capas_disponibles = []

# RGB
print("=== RGB Tiles ===")
if os.path.exists(RGB_IN):
    tile_layer(RGB_IN, os.path.join(TILES_DIR, "rgb"), lambda t: to_8bit(RGB_IN, t, bands=3))
    capas_disponibles.append("rgb")
else:
    print(f"  ⚠ {RGB_IN} no existe, omitiendo")

# Banda D (mosaico visible rápido del M3M, opt-in)
print("\n=== Banda D Tiles ===")
if os.path.exists(DBAND_IN):
    tile_layer(DBAND_IN, os.path.join(TILES_DIR, "dband"), lambda t: to_8bit(DBAND_IN, t, bands=3))
    capas_disponibles.append("dband")
else:
    print(f"  ⚠ {DBAND_IN} no existe, omitiendo")

# Thermal
print("\n=== Thermal Tiles ===")
if os.path.exists(THERMAL_IN):
    tile_layer(
        THERMAL_IN,
        os.path.join(TILES_DIR, "thermal"),
        lambda t: to_8bit(THERMAL_IN, t, bands=1, clip_range=THERMAL_CLIP),
    )
    capas_disponibles.append("thermal")
else:
    print(f"  ⚠ {THERMAL_IN} no existe, omitiendo")

# Hillshade (DSM)
print("\n=== Hillshade Tiles (DSM) ===")
if os.path.exists(DSM_IN):
    tile_layer(DSM_IN, os.path.join(TILES_DIR, "hillshade"), lambda t: make_hillshade(DSM_IN, t))
    capas_disponibles.append("hillshade")
else:
    print(f"  ⚠ {DSM_IN} no existe, omitiendo")

# Índices de vegetación (NDVI/GNDVI/NDRE)
index_ranges = {}
print("\n=== Índices de vegetación (Tiles) ===")
for name in INDEX_NAMES:
    idx_in = os.path.join(INDICES_DIR, f"{name}.tif")
    if not os.path.exists(idx_in):
        print(f"  ⚠ {idx_in} no existe, omitiendo")
        continue
    clip = rango_cacheado(f"index:{name}", idx_in, lambda p=idx_in: _index_clip_range(p))
    index_ranges[name] = clip
    print(f"  {name.upper()} rango de color: {clip[0]:.2f}..{clip[1]:.2f}")
    tile_layer(idx_in, os.path.join(TILES_DIR, name), lambda t, p=idx_in, c=clip: to_8bit(p, t, bands=1, clip_range=c))
    capas_disponibles.append(name)

# Bandas espectrales individuales del multiespectral (Red/Green/NIR/RedEdge)
# — se sirven CRUDAS, sin componer, para que el geovisor arme composites RGB
# en el navegador (presets tipo falso-color-IR, RedEdge, o combinación
# personalizada) sin tener que pre-generar cada combinación posible.
ms_band_ranges = {}
print("\n=== Bandas multiespectrales individuales (Tiles) ===")
if os.path.exists(MS_IN):
    ds = gdal.Open(MS_IN)
    n_bands = ds.RasterCount
    has_alpha = n_bands >= 2 and ds.GetRasterBand(n_bands).GetColorInterpretation() == gdal.GCI_AlphaBand
    n_spectral = n_bands - 1 if has_alpha else n_bands
    band_desc = {i + 1: (ds.GetRasterBand(i + 1).GetDescription() or f"band{i + 1}") for i in range(n_spectral)}
    ds = None
    for band_idx, desc in band_desc.items():
        layer_id = MS_BAND_LAYER_IDS.get(desc, f"ms_band{band_idx}")
        clip = rango_cacheado(f"ms:{layer_id}", MS_IN, lambda b=band_idx: _band_clip_range(MS_IN, b))
        ms_band_ranges[layer_id] = clip
        print(f"  {desc} ({layer_id}) rango: {clip[0]:.3f}..{clip[1]:.3f}")
        tile_layer(MS_IN, os.path.join(TILES_DIR, layer_id), lambda t, b=band_idx, c=clip: band_to_8bit(MS_IN, t, b, c))
        capas_disponibles.append(layer_id)
else:
    print(f"  ⚠ {MS_IN} no existe, omitiendo")

# Hotspot térmico + índices clasificados (clases 0-4, ya en Byte con
# nodata=0 desde compute_thermal_hotspot.py/classify_vegetation_indices.py —
# sin escalar). resampling "near", NO "average": son clases discretas,
# promediar valores vecinos inventaría una clase intermedia que no existe
# (p.ej. 2.5 entre "elevado" y "caliente" no significa nada).
print("\n=== Hotspot térmico / Índices clasificados (Tiles) ===")
for name, path in [
    ("hotspot_termico", "outputs/termico_hotspot_class.tif"),
    ("ndvi_class", "outputs/indices/ndvi_class.tif"),
    ("gndvi_class", "outputs/indices/gndvi_class.tif"),
    ("ndre_class", "outputs/indices/ndre_class.tif"),
    ("msavi2_class", "outputs/indices/msavi2_class.tif"),
]:
    if not os.path.exists(path):
        print(f"  ⚠ {path} no existe, omitiendo")
        continue
    tile_layer(path, os.path.join(TILES_DIR, name), resampling="near")
    capas_disponibles.append(name)

# Centro real (lat/lon WGS84) para que el geovisor abra sobre los datos de
# ESTA misión en vez de un centro hardcodeado de una misión anterior — cada
# corrida procesa un sitio distinto (ver index.html, que lee este archivo).
# La cadena de respaldo importa: una misión puede NO tener vuelo RGB/térmico
# (solo multiespectral M3M) — sin bounds.json el geovisor no abre en ningún
# lado, así que se toma el centro del primer producto que exista.
src_for_center = next((p for p in (RGB_IN, THERMAL_IN, MS_IN, DBAND_IN, DSM_IN) if os.path.exists(p)), RGB_IN)
if os.path.exists(src_for_center):
    ds = gdal.Open(src_for_center)
    gt = ds.GetGeoTransform()
    w, h = ds.RasterXSize, ds.RasterYSize
    cx = gt[0] + gt[1] * w / 2
    cy = gt[3] + gt[5] * h / 2
    srs = osr.SpatialReference()
    srs.ImportFromWkt(ds.GetProjection())
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tgt = osr.SpatialReference()
    tgt.ImportFromEPSG(4326)
    tgt.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    lon, lat, _ = osr.CoordinateTransformation(srs, tgt).TransformPoint(cx, cy)
    # Resolución REAL de cada producto, para que el geovisor la muestre medida
    # en vez de escrita a mano. La fija el GSD del vuelo (altura y sensor), no
    # una constante: las leyendas tenían números fijos que no correspondían a
    # ninguna misión concreta.
    resoluciones = {}
    for clave, ruta in (
        ("rgb", RGB_IN),
        ("thermal", THERMAL_IN),
        ("dsm", DSM_IN),
        ("multispectral", MS_IN),
        ("dband", DBAND_IN),
    ):
        if os.path.exists(ruta):
            d = gdal.Open(ruta)
            resoluciones[clave] = round(abs(d.GetGeoTransform()[1]) * 100, 1)
            d = None
    with open(os.path.join(TILES_DIR, "bounds.json"), "w") as f:
        json.dump(
            {
                "center": [lat, lon],
                "zoom": 17,
                "thermal_range": [THERMAL_CLIP[0], THERMAL_CLIP[1]],
                "resolucion_cm": resoluciones,
                # Qué capas se tesela DE VERDAD en esta misión — de acá lee
                # el geovisor para no ofrecer en el panel "Hotspot" o los
                # índices clasificados cuando no hay multiespectral (o
                # "Térmico" cuando no hubo vuelo H20T): antes esas
                # entradas del panel eran incondicionales y prometían una
                # capa sin tiles detrás.
                "capas_disponibles": capas_disponibles,
                "index_ranges": {k: [v[0], v[1]] for k, v in index_ranges.items()},
                "ms_band_ranges": {k: [v[0], v[1]] for k, v in ms_band_ranges.items()},
                # Token de caché para las URLs de tile del geovisor
                # (?v=<esto>, ver app.js): un "Corregir y reintentar" sobre
                # la MISMA misión regenera los tiles en el MISMO path, y
                # cualquier navegador que ya los haya pedido antes (aunque
                # el header Cache-Control ya no sea "immutable") puede
                # tener esa respuesta guardada de una corrida anterior —
                # cambiar la URL entera es la única forma de garantizar
                # que se vuelva a pedir, sin depender de que el caché
                # revalide bien. Cambia en CADA corrida de generate_tiles.py
                # (se llama varias veces por corrida, publish_partial
                # incluido), no solo al reintentar — así una misión en
                # curso también ve los tiles parciales más nuevos.
                "tiles_v": int(time.time()),
            },
            f,
        )
    print(f"  centro: [{lat:.5f}, {lon:.5f}] -> {TILES_DIR}/bounds.json")
    ds = None

print(f"\n✅ Tiles en {TILES_DIR}/")
