#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# setup-data.sh — Organiza las imágenes desde la tarjeta SD del dron
#
# Uso:
#   ./docker/setup-data.sh /media/usb/DCIM    # desde la SD del dron
#   ./docker/setup-data.sh ~/vuelo_2024/      # desde una carpeta local
#
# Busca recursivamente archivos *_V.JPG, *_W.JPG (RGB) y *_T.JPG
# (térmicos) y los copia a data/rgb_mosaico/ y data/termica_mosaico/.
# ═════════════════════════════════════════════════════════════════════
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
DATA_DIR="$REPO_DIR/data"
SOURCE_FILTER="$REPO_DIR/scripts/source_filter.py"
# Ver el comentario largo en docker/setup-data-multispectral.sh: cp
# secuencial uno por uno es el cuello de botella real, PERO paralelizarlo a
# lo bruto con todos los núcleos (sin mirar RAM) coincidió con un crash por
# memoria de toda la PC del usuario probándolo en vivo. 12.3 MP: mismo perfil
# que usa ODM para las fotos RGB del H20T/M3T (safe_concurrency en
# entrypoint.sh) — más conservador de lo que hace falta para las térmicas
# (mucho más chicas), pero es un solo NPROCS para todo el script y ante la
# duda gana el número más chico.
NPROCS="$(python3 "$REPO_DIR/scripts/hardware.py" concurrency 12.3 2>/dev/null || echo 4)"

if [[ $# -lt 1 ]]; then
  echo "Uso: $0 <directorio_fuente>"
  echo ""
  echo "  <directorio_fuente> = carpeta raíz de la SD del dron, o donde"
  echo "  estén las fotos del vuelo. Se buscan recursivamente."
  echo ""
  echo "Ejemplos:"
  echo "  $0 /media/usb/DCIM"
  echo "  $0 ~/Descargas/vuelo_2024-06-15"
  exit 1
fi

SRC="$1"

if [[ ! -d "$SRC" ]]; then
  echo "❌ ERROR: '$SRC' no existe o no es un directorio."
  exit 1
fi

echo "═══ Organizando imágenes desde: $SRC"
echo ""

mkdir -p "$DATA_DIR/rgb_mosaico" "$DATA_DIR/termica_mosaico"

_non_dirp_enabled() {
  local v="${RAPTOR_THERMAL_NON_DIRP:-1}"
  v="${v//[[:space:]]/}"
  v="${v,,}"
  case "$v" in
    0|false|no|off) return 1 ;;
    *) return 0 ;;
  esac
}

# Copia archivos desde $1 (src_root) hacia $2 (dst_dir) a partir de la lista
# newline-separada $3, calculando src_path -> dst_name de forma determinista
# ANTES de paralelizar con xargs -P:
#   - Si un basename aparece una sola vez, se conserva intacto (preserva pares
#     _V<->_T, emparejamiento MRK y firmas ODM al reanudar).
#   - Si hay colisión real de basename entre subcarpetas distintas (p. ej.
#     100MEDIA/DJI_0001.jpg y 101MEDIA/DJI_0001.jpg), genera un nombre único
#     prefijado con la subcarpeta relativa saneada ([A-Za-z0-9._-], sin
#     espacios: 100MEDIA__DJI_0001.jpg) preservando sufijo y extensión.
_copiar_con_mapeo() {
  local src_root="$1" dst_dir="$2" files_list="$3"
  local plan_file
  plan_file="$(mktemp)"
  local copied
  if ! copied="$(printf '%s\n' "$files_list" | python3 -c '
import collections, os, re, sys

src_root, dst_dir, plan_path = sys.argv[1], sys.argv[2], sys.argv[3]
paths = sorted(line.rstrip("\r\n") for line in sys.stdin if line.strip())
counts = collections.Counter(os.path.basename(p) for p in paths)
used = {b for b, c in counts.items() if c == 1}
abs_root = os.path.abspath(src_root)
real_root = os.path.realpath(src_root)

pairs = []
for p in paths:
    base = os.path.basename(p)
    if counts[base] == 1:
        dst_name = base
    else:
        parent_abs = os.path.abspath(os.path.dirname(p))
        rel_dir = os.path.relpath(parent_abs, abs_root)
        if rel_dir.startswith(".."):
            rel_dir = os.path.relpath(os.path.realpath(parent_abs), real_root)
        if rel_dir in ("", ".") or rel_dir.startswith(".."):
            prefix = "root"
        else:
            norm_rel = rel_dir.replace("\\", "/").replace("/", "_")
            prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", norm_rel).strip("._") or "sub"
        cand = f"{prefix}__{base}"
        idx = 2
        while cand in used:
            cand = f"{prefix}_{idx}__{base}"
            idx += 1
        used.add(cand)
        dst_name = cand
    dst_path = os.path.join(dst_dir, dst_name)
    if not os.path.isfile(dst_path):
        pairs.append((p, dst_path))

if pairs:
    with open(plan_path, "wb") as fh:
        for src_p, dst_p in pairs:
            fh.write(src_p.encode("utf-8", errors="surrogateescape") + b"\0")
            fh.write(dst_p.encode("utf-8", errors="surrogateescape") + b"\0")
print(len(pairs))
' "$src_root" "$dst_dir" "$plan_file")"; then
    rm -f "$plan_file"
    return 1
  fi
  if [[ "$copied" -gt 0 ]]; then
    if ! xargs -0 -r -n 2 -P "$NPROCS" cp --reflink=auto -- < "$plan_file"; then
      rm -f "$plan_file"
      return 1
    fi
  fi
  rm -f "$plan_file"
  printf '%s\n' "$copied"
}

# find -L (no el default -P): la webapp puede dejar $SRC como un SYMLINK
# directo a la carpeta del usuario (ver import_local() en webapp/main.py —
# evita duplicar las fotos). find sin -L NO sigue un symlink que sea el
# argumento de partida cuando no termina en "/" — lo trata como un
# archivo suelto de tipo symlink, no como un directorio, así que nunca
# entra a buscar adentro y devuelve 0 resultados aunque las fotos estén
# ahí y sean perfectamente legibles con `ls`. Bug real: rompía el primer
# uso end-to-end de "Usar esta carpeta" con "No se encontraron imágenes".
#
# ── RGB ────────────────────────────────────────────────────────────
echo "Buscando imágenes RGB (*_V.JPG, *_W.JPG o genéricas) ..."
if [[ -f "$SOURCE_FILTER" ]] && _non_dirp_enabled; then
  if ! SF_OUT=$(python3 "$SOURCE_FILTER" "$SRC" rgb); then
    echo "❌ ERROR: falló scripts/source_filter.py clasificando imágenes RGB en '$SRC' (abortando para no volcar imágenes térmicas a data/rgb_mosaico/)." >&2
    exit 1
  fi
  RGB_FILES="$SF_OUT"
  RGB_COUNT=$(printf '%s\n' "$RGB_FILES" | grep -c . || true)
elif [[ -f "$SOURCE_FILTER" ]] && SF_OUT=$(python3 "$SOURCE_FILTER" "$SRC" rgb 2>/dev/null); then
  RGB_FILES="$SF_OUT"
  RGB_COUNT=$(printf '%s\n' "$RGB_FILES" | grep -c . || true)
else
  [[ -f "$SOURCE_FILTER" ]] && echo "  ⚠ Falló source_filter.py — usando find de respaldo sin poda" \
    || echo "  ⚠ source_filter.py no disponible — usando find sin poda de subcarpetas"
  RGB_FILES=$(find -L "$SRC" -type f \( -iname "*_V.JPG" -o -iname "*_W.JPG" \) 2>/dev/null || true)
  RGB_COUNT=$(echo "$RGB_FILES" | grep -c -i "\.JPG" || true)

  if [[ "$RGB_COUNT" -eq 0 ]]; then
    RGB_FILES=$(find -L "$SRC" -type f \( -iname "*.JPG" -o -iname "*.JPEG" -o -iname "*.PNG" -o -iname "*.TIF" -o -iname "*.TIFF" \) ! -iname "*_T.*" ! -iname "*_D.*" ! -iname "*_MS_*" 2>/dev/null || true)
    RGB_COUNT=$(echo "$RGB_FILES" | grep -c -E "\.(JPG|JPEG|PNG|TIF|TIFF|jpg|jpeg|png|tif|tiff)" || true)
  fi
fi

if [[ "$RGB_COUNT" -eq 0 ]]; then
  echo "  ⚠ No se encontraron imágenes RGB."
else
  echo "  Encontradas: $RGB_COUNT"
  COPIED="$(_copiar_con_mapeo "$SRC" "$DATA_DIR/rgb_mosaico" "$RGB_FILES")"
  echo "  ✅ $COPIED copiadas a data/rgb_mosaico/"
fi

# ── Térmicas ───────────────────────────────────────────────────────
echo ""
echo "Buscando imágenes térmicas (*_T.JPG / R-JPEG FLIR / TIFF radiométrico) ..."
if [[ -f "$SOURCE_FILTER" ]] && _non_dirp_enabled; then
  if ! SF_TH=$(python3 "$SOURCE_FILTER" "$SRC" thermal); then
    echo "❌ ERROR: falló scripts/source_filter.py clasificando imágenes térmicas en '$SRC'." >&2
    exit 1
  fi
  TH_FILES="$SF_TH"
  TH_COUNT=$(printf '%s\n' "$TH_FILES" | grep -c . || true)
elif [[ -f "$SOURCE_FILTER" ]] && SF_TH=$(python3 "$SOURCE_FILTER" "$SRC" thermal 2>/dev/null); then
  TH_FILES="$SF_TH"
  TH_COUNT=$(printf '%s\n' "$TH_FILES" | grep -c . || true)
else
  TH_FILES=$(find -L "$SRC" -type f -iname "*_T.JPG" 2>/dev/null || true)
  TH_COUNT=$(echo "$TH_FILES" | grep -c -i "\.JPG" || true)
fi

if [[ "$TH_COUNT" -eq 0 ]]; then
  echo "  ⚠ No se encontraron imágenes térmicas."
else
  echo "  Encontradas: $TH_COUNT"
  COPIED="$(_copiar_con_mapeo "$SRC" "$DATA_DIR/termica_mosaico" "$TH_FILES")"
  echo "  ✅ $COPIED copiadas a data/termica_mosaico/"
fi

# ── Logs DJI RTK/PPK (*Timestamp.MRK) en carpeta aislada ───────────
# Se limpia data/mrk/rgb/ en cada corrida para no mezclar efemérides de otra
# misión previa, y se mantiene separado de data/*_mosaico/ para no alterar los
# conteos de imágenes ni competir con setup-data-multispectral.sh.
rm -rf "$DATA_DIR/mrk/rgb"
if [[ -f "$SOURCE_FILTER" ]]; then
  MRK_FILES=$(python3 "$SOURCE_FILTER" "$SRC" mrk 2>/dev/null || true)
  MRK_COUNT=$(printf '%s\n' "$MRK_FILES" | grep -c . || true)
  if [[ "$MRK_COUNT" -gt 0 ]]; then
    mkdir -p "$DATA_DIR/mrk/rgb"
    mrk_idx=0
    while IFS= read -r f; do
      [[ -z "$f" ]] && continue
      base="$(basename "$f")"
      dst="$DATA_DIR/mrk/rgb/$base"
      while [[ -e "$dst" ]]; do
        mrk_idx=$((mrk_idx + 1))
        dst="$DATA_DIR/mrk/rgb/${mrk_idx}_$base"
      done
      cp --reflink=auto -- "$f" "$dst"
    done <<< "$MRK_FILES"
    echo ""
    echo "  🛰️  $MRK_COUNT archivo(s) Timestamp.MRK copiado(s) a data/mrk/rgb/"
  fi
fi

echo ""
echo "═══ Resumen ──────────────────────────────────"
echo "  RGB:     $(find "$DATA_DIR/rgb_mosaico" -maxdepth 1 -type f 2>/dev/null | wc -l) imágenes"
echo "  Térmico: $(find "$DATA_DIR/termica_mosaico" -maxdepth 1 -type f 2>/dev/null | wc -l) imágenes"
echo ""
echo "Siguiente paso: docker run --gpus all -v $SRC:/input -p 8080:8080 raptor run"
