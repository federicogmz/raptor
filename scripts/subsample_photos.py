#!/usr/bin/env python3
"""Submuestreo de fotos de un proyecto ODM para respuesta de emergencia.

Reduce a 1 de cada N las fotos que ODM va a procesar, moviendo las demás a
`images_full/` (a un lado, sin borrar nada) y filtrando `geo.txt` a las que
quedaron. Es la palanca más grande para acortar una corrida en modo
`vistazo`/`rapido` con terreno escarpado: la reconstrucción incremental es
secuencial (~12 s/foto de bundle adjustment, no paralelizable entre fotos),
así que procesar la tercera parte de las fotos recorta ese costo casi a la
tercera parte, y el matching/undistort —también proporcionales al número de
fotos— bajan igual. El ortomosaico a 15 cm sigue cubriendo la zona; pierde
detalle de solape, que es exactamente el trade-off que un "vistazo" de
emergencia ya acepta.

POR QUÉ ES SEGURO TOCAR `images/` DEL PROYECTO:
  - El conjunto completo queda intacto en `data/<sensor>_mosaico/` (la
    organización) y en `runs/<misión>/raw/` (la webapp). `images_full/` es
    solo una copia a un lado para que nada se pierda aunque la preparación
    no se repita.
  - En la SIGUIENTE corrida, `_odm_prep` vuelve a poblar `images/` desde
    `data/` (la preparación siempre regenera el conjunto completo), así que
    submuestrear de nuevo simplemente re-aplica el mismo recorte — no hay
    estado que limpiar. Este script borra cualquier `images_full/` previo
    (los originales viven en data/, no ahí).
  - MS/banda D/térmico usan `geo.txt`: se filtra a las imágenes que quedan
    y el original se guarda en `images_full/geo.txt`.

Uso (desde /app, como el resto del pipeline):
  python3 scripts/subsample_photos.py processing/rgb_odm 3
"""

import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from gcp_utils import extract_gcp_stems  # noqa: E402

USO = "uso: python3 scripts/subsample_photos.py <proyecto_odm> <n> [--gcp <gcp_list.txt>]  (n>=2; n=1 o menor no hace nada)"

# Mismo set que BAND_SUFFIXES en prepare_multispectral_odm.py — las 4 bandas
# de UNA captura M3M tienen que submuestrear SIEMPRE juntas (ver _capture_key).
MS_BAND_SUFFIXES = ("_MS_G.TIF", "_MS_R.TIF", "_MS_RE.TIF", "_MS_NIR.TIF")


def _is_mask_file(fname):
    """True si `fname` es una máscara auxiliar de ODM (`<stem>_mask.<ext>`)."""
    stem, ext = os.path.splitext(fname)
    return bool(ext) and len(stem) > 5 and stem.lower().endswith("_mask")


def _capture_key(fname):
    """Clave de agrupación para el submuestreo: el `<stem>` de captura común,
    quitando sufijo `_mask.<ext>` (máscaras térmicas/ODM) y sufijos de banda
    multiespectral (`_MS_G/_R/_RE/_NIR`) — así todas las bandas y máscaras de
    una misma captura quedan SIEMPRE en el mismo grupo.

    Bugs reales que esto arregla:
      1. `files[::n]` sobre la lista plana de 4 bandas MS intercaladas
         alfabéticamente (..._G, ..._NIR, ..._R, ..._RE) desfasa el patrón y
         deja conteos distintos por banda ("Cannot match bands by filename...").
      2. En `radiometric_tiff` con máscaras nodata (`<stem>.tif` +
         `<stem>_mask.png`), tratar la máscara como captura independiente
         desempareja imagen y máscara o deja `_mask.png` huérfanas en `images/`."""
    stem, _ext = os.path.splitext(fname)
    if len(stem) > 5 and stem.lower().endswith("_mask"):
        stem = stem[:-5]
    for suf in MS_BAND_SUFFIXES:
        band_stem = os.path.splitext(suf)[0]
        if stem.upper().endswith(band_stem.upper()):
            return stem[: -len(band_stem)]
    return stem


def _parse_args(argv):
    gcp_path = None
    pos = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--gcp":
            if i + 1 >= len(argv):
                return None, None, None, False
            gcp_path = argv[i + 1]
            i += 2
        elif arg.startswith("--gcp="):
            gcp_path = arg.split("=", 1)[1]
            i += 1
        else:
            pos.append(arg)
            i += 1
    if len(pos) < 2:
        return None, None, None, False
    try:
        return pos[0], int(pos[1]), gcp_path, True
    except ValueError:
        return None, None, None, False


def main():
    proj, n, gcp_path, ok = _parse_args(sys.argv[1:])
    if not ok:
        print(USO)
        return 1
    if n < 2:
        print(f"  n={n} → sin submuestreo")
        return 0
    images = os.path.join(proj, "images")
    if not os.path.isdir(images):
        print(f"❌ ERROR: {images} no existe (¿ya corrió la preparación?)")
        return 1

    # Bug real, visto en una corrida real (M3M): ODM cachea el resultado de
    # escanear images/ en <proyecto>/images.json y, sin --rerun, lo REUSA
    # ciegamente si el archivo existe (stages/dataset.py: `if not
    # file_exists(images_database_file) or self.rerun()`) — sin comparar
    # contra el contenido actual de images/. Un reintento de esta misma
    # misión que cambia CUÁL captura submuestrea (p.ej. porque se corrigió
    # este mismo script) deja ese caché desincronizado: ODM sigue viendo el
    # set de la corrida anterior, con conteos de banda que no coinciden con
    # los archivos reales — "band Red has only 151 images (instead of 152)"
    # y revienta con "Cannot match bands by filename" antes de reconstruir
    # nada. Este script es el único lugar que CAMBIA qué queda en images/
    # (solo se invoca en modo urgencia, ver docker/entrypoint.sh), así que
    # es el lugar correcto para invalidar ese caché — se borra siempre que
    # corre, no solo cuando el N efectivamente recorta algo.
    images_json = os.path.join(proj, "images.json")
    if os.path.isfile(images_json):
        os.remove(images_json)

    full = os.path.join(proj, "images_full")
    os.makedirs(full, exist_ok=True)
    # Limpiar un images_full/ de un submuestreo anterior: los archivos ahí
    # son solo los descartados de la corrida previa — los originales están
    # en data/ y la preparación ya repobló images/ con el conjunto completo.
    for prev in os.listdir(full):
        os.remove(os.path.join(full, prev))

    # Orden alfabético = cronológico en los nombres DJI (DJI_<fecha>_<seq>),
    # así cada línea de vuelo queda espaciada uniformemente: se toma 1 de
    # cada N consecutivas en vez de un muestreo aleatorio que dejaría huecos.
    files = sorted(f for f in os.listdir(images) if os.path.isfile(os.path.join(images, f)))
    photo_files = [f for f in files if not _is_mask_file(f)]
    if len(photo_files) < n:
        print(f"  ⚠ solo {len(photo_files)} fotos — menos que el factor {n}, sin submuestreo")
        return 0
    # Agrupar por captura (ver _capture_key): 1 de cada N se aplica a
    # CAPTURAS, no a archivos sueltos (mantiene juntas las 4 bandas MS y
    # cada imagen con su `<stem>_mask.<ext>`).
    groups = {}
    for f in files:
        groups.setdefault(_capture_key(f), []).append(f)
    capturas = sorted(groups)
    if len(capturas) < n:
        print(f"  ⚠ solo {len(capturas)} capturas — menos que el factor {n}, sin submuestreo")
        return 0
    base_keys = set(capturas[::n])
    pinned_keys = set()
    if gcp_path and os.path.isfile(gcp_path):
        gcp_stems = extract_gcp_stems(gcp_path)
        if gcp_stems:
            for clave, gfiles in groups.items():
                if clave.lower() in gcp_stems:
                    pinned_keys.add(clave)
                    continue
                for gf in gfiles:
                    if _is_mask_file(gf):
                        continue
                    gf_low = gf.lower()
                    if gf_low in gcp_stems or os.path.splitext(gf_low)[0] in gcp_stems:
                        pinned_keys.add(clave)
                        break
    keep_keys = base_keys | pinned_keys
    extra_pinned = pinned_keys - base_keys
    if extra_pinned:
        print(
            f"  📌 GCP: {len(extra_pinned)} captura(s) adicional(es) fijada(s) "
            f"para preservar puntos de control ({len(pinned_keys)} con GCP en total)"
        )
    keep = {f for clave in keep_keys for f in groups[clave]}
    keep_photos = {f for f in keep if not _is_mask_file(f)}
    keep_masks = keep - keep_photos
    moved_photos = 0
    moved_masks = 0
    for f in files:
        if f not in keep:
            os.replace(os.path.join(images, f), os.path.join(full, f))
            if _is_mask_file(f):
                moved_masks += 1
            else:
                moved_photos += 1

    # geo.txt (térmico nativo, multiespectral, banda D): primera columna =
    # nombre de imagen; se filtra a las imágenes que quedaron (las máscaras no
    # figuran en geo.txt) y el original se guarda.
    # El separador puede ser tab O espacio según quién lo haya escrito
    # (odm_staging.py usa tab; algunos preparadores, espacios) — split()
    # corta por cualquier whitespace y cubre los dos.
    geo = os.path.join(proj, "geo.txt")
    if os.path.isfile(geo):
        with open(geo, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        # La primera línea NO es una imagen — es el header de proyección que
        # escribe escribir_geo_txt() (odm_staging.py), típicamente "EPSG:4326".
        # Filtrarla junto con el resto (bug real: su primer token nunca
        # matchea un nombre de archivo, así que siempre caía) le borra el SRS
        # a geo.txt — ODM entonces lee la primera fila de datos como si fuera
        # el header y revienta con "Bad SRS supplied: DJI_..." en vez de
        # reconstruir. Se preserva sin condición; el filtro por `keep_photos`
        # corre solo sobre las filas de imagen (línea 2 en adelante).
        header, filas = (lines[:1], lines[1:]) if lines else ([], [])
        kept_lines = header + [
            ln for ln in filas if ln.split() and os.path.basename(ln.split()[0].strip()) in keep_photos
        ]
        os.replace(geo, os.path.join(full, "geo.txt"))
        with open(geo, "w", encoding="utf-8") as fh:
            fh.write("\n".join(kept_lines) + ("\n" if kept_lines else ""))

    with open(os.path.join(proj, ".subsampled_n"), "w", encoding="utf-8") as fh:
        fh.write(str(n))
    if keep_masks or moved_masks:
        print(
            f"  Submuestreo x{n}: {len(keep_photos)} imágenes (+{len(keep_masks)} máscaras) en images/ "
            f"({moved_photos} imágenes +{moved_masks} máscaras movidas a images_full/)"
        )
    else:
        print(f"  Submuestreo x{n}: {len(keep_photos)} imágenes en images/ ({moved_photos} movidas a images_full/)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
