#!/usr/bin/env python3
"""Filtrado único de subdirectorios no cartográficos para escaneo de fuentes.

Evita mezclar vuelos cartográficos (RTK FIX) con subcarpetas auxiliares
(`audiovisual`, `panoramicas`, `rgb_360`, `videos`, `calib`) que suelen traer
tomas oblicuas/SINGLE sin RTK y desplazan la reconstrucción si ODM las junta en
el mismo bloque (caso real Barbosa: +4.53 m de offset vertical).

Regla clave para `webapp/main.py::_link_one_folder()`: la raíz elegida y los
symlinks de profundidad 1 dentro de `raw/<kind>/` NUNCA se podan por nombre (un
usuario puede importar una carpeta cuyo nombre contenga esos términos); solo se
podan subcarpetas internas debajo de cada fuente real. Con
`RAPTOR_INCLUDE_ALL_DIRS=1` se desactiva toda poda.
"""

import os
import sys

_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _cand in (_REPO_DIR, "/app"):
    if os.path.isdir(os.path.join(_cand, "core")) and _cand not in sys.path:
        sys.path.insert(0, _cand)
        break

try:
    from core.thermal_sensors import detect_thermal_backend, is_thermal_image, non_dirp_enabled
except ImportError:  # pragma: no cover - fallback si source_filter.py se copia aislado fuera del repo

    def non_dirp_enabled():
        return False

    def is_thermal_image(path):
        return os.path.basename(str(path)).upper().endswith(("_T.JPG", "_T.JPEG"))

    def detect_thermal_backend(paths, **_kwargs):
        if not list(paths):
            raise ValueError("No se encontraron imágenes térmicas.")
        return "dji_dirp"


EXCLUDED_EXACT = {"videos", "video", "calib", "360", "rgb_360"}
RGB_PREFERRED_SUFFIXES = ("_V.JPG", "_W.JPG")
RGB_FALLBACK_SUFFIXES = (".JPG", ".JPEG", ".PNG", ".TIF", ".TIFF")
THERMAL_PREFERRED_SUFFIXES = ("_T.JPG", "_T.JPEG")
MS_BAND_SUFFIXES = ("_MS_G.TIF", "_MS_R.TIF", "_MS_RE.TIF", "_MS_NIR.TIF")


def es_subdir_excluido(dirname):
    """True si el nombre de subcarpeta corresponde a material no cartográfico."""
    if os.environ.get("RAPTOR_INCLUDE_ALL_DIRS") == "1":
        return False
    low = dirname.strip().lower()
    if not low:
        return False
    if "audiovisual" in low or "panoramica" in low or "panorama" in low:
        return True
    return low in EXCLUDED_EXACT or low.endswith("_360")


def iter_source_files(src_root):
    """Devuelve rutas de archivos válidos bajo `src_root`, siguiendo symlinks
    sin bucles y podando subdirectorios auxiliares no cartográficos."""
    src_str = str(src_root)
    if not os.path.isdir(src_str):
        return []
    resultados = []
    visitados = set()
    root_real = os.path.normcase(os.path.realpath(src_str))
    for curr_root, dirs, files in os.walk(src_str, followlinks=True):
        try:
            st = os.stat(curr_root)
            if st.st_ino != 0:
                clave = ("ino", st.st_dev, st.st_ino)
            else:
                clave = ("path", os.path.normcase(os.path.realpath(curr_root)))
            if clave in visitados:
                dirs[:] = []
                continue
            visitados.add(clave)
        except OSError:
            dirs[:] = []
            continue

        en_raiz = os.path.normcase(os.path.realpath(curr_root)) == root_real
        filtrados = []
        for d in sorted(dirs):
            ruta_d = os.path.join(curr_root, d)
            # Los symlinks de primer nivel son raíces elegidas por el usuario vía
            # webapp import-local() (p. ej. raw/rgb_thermal/panoramicas_vuelo).
            if en_raiz and os.path.islink(ruta_d):
                filtrados.append(d)
                continue
            if not es_subdir_excluido(d):
                filtrados.append(d)
        dirs[:] = filtrados

        for f in sorted(files):
            resultados.append(os.path.join(curr_root, f))
    return resultados


def find_sensor_files(src_root, mode):
    """Lista rutas ordenadas según el modo de setup (`rgb`, `thermal`, `ms`,
    `ms_nir`, `dband`, `mrk`)."""
    all_files = iter_source_files(src_root)
    if mode == "rgb":
        pref = [p for p in all_files if os.path.basename(p).upper().endswith(RGB_PREFERRED_SUFFIXES)]
        if pref:
            return pref
        check_thermal = non_dirp_enabled()
        rgb_files = []
        for p in all_files:
            bname_u = os.path.basename(p).upper()
            if not bname_u.endswith(RGB_FALLBACK_SUFFIXES):
                continue
            stem_u = bname_u.rsplit(".", 1)[0]
            if stem_u.endswith(("_T", "_D", "_MASK")):
                continue
            if "_MS_" in bname_u:
                continue
            if check_thermal and is_thermal_image(p):
                continue
            rgb_files.append(p)
        return rgb_files
    if mode == "thermal":
        pref = [p for p in all_files if os.path.basename(p).upper().endswith(THERMAL_PREFERRED_SUFFIXES)]
        if pref:
            return pref
        return [p for p in all_files if is_thermal_image(p)]
    if mode == "ms":
        return [p for p in all_files if os.path.basename(p).upper().endswith(MS_BAND_SUFFIXES)]
    if mode == "ms_nir":
        return [p for p in all_files if os.path.basename(p).upper().endswith("_MS_NIR.TIF")]
    if mode == "dband":
        return [p for p in all_files if os.path.basename(p).upper().endswith("_D.JPG")]
    if mode == "mrk":
        return [p for p in all_files if os.path.basename(p).upper().endswith("TIMESTAMP.MRK")]
    raise ValueError(f"Modo desconocido: {mode}")


def main():
    if len(sys.argv) < 3:
        print(
            "uso: python3 scripts/source_filter.py <src_root> <rgb|thermal|thermal-backend|ms|ms_nir|dband|mrk>",
            file=sys.stderr,
        )
        return 1
    src_root, mode = sys.argv[1], sys.argv[2]
    if mode == "thermal-backend":
        thermal_files = find_sensor_files(src_root, "thermal")
        if not thermal_files:
            print(f"No se encontraron imágenes térmicas en {src_root}", file=sys.stderr)
            return 1
        try:
            print(detect_thermal_backend(thermal_files))
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    for path in find_sensor_files(src_root, mode):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
