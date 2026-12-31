#!/bin/bash
# ═══════════════════════════════════════════════════════════════════
# Entrypoint del contenedor único de producción (FROM opendronemap/odm:gpu:
# ODM y el post-procesamiento propio en el mismo filesystem, sin
# docker-in-docker).
#
#   raptor:latest              webapp interactiva (default) → :8080
#   raptor:latest run          pipeline batch, sin interacción
#   raptor:latest serve        solo geovisor sobre outputs ya existentes
#   raptor:latest shell        debug
#
# Batch necesita /input montado (y /input_ms para el vuelo multiespectral
# del M3M, que es otro dron: si no está montado, ese módulo ni se toca).
#
# GPU: pasá `--gpus all` SIEMPRE que la máquina lo permita. Sin NVIDIA el
# binario de reconstrucción densa ni carga (libcuda.so.1) y la corrida muere
# con "Child returned 127" DESPUÉS de pagar todo el SfM — por eso se chequea
# al arrancar, no cuando explota. Los presets con fast_orthophoto no la usan.
#
# Variables de entorno:
#   MODE            rgb | rgb+thermal | thermal | none   (default rgb+thermal)
#                    `none` = misión sin vuelo RGB/térmico (solo M3M).
#   SOURCE_DIR      fuente de imágenes            (default /input)
#   MS_SOURCE_DIR   fuente multiespectral         (default /input_ms)
#   DBAND           1 = además la banda D del M3M (opt-in)
#   SUB_SAMPLE      N>=2: procesar 1 de cada N fotos (modo urgencia)
#   SKIP_ODM        1 = reusar processing/ ya reconstruido
#   PRESET          vistazo | rapido | estandar | alta | maxima
#                    (QUALITY 0-100 se sigue aceptando y se mapea al preset)
#   TERRENO         plano | escarpado — escarpado fuerza SfM incremental
#   MAX_CONCURRENCY fuerza los hilos de ODM (default: según RAM disponible)
#   RAPTOR_ODM_PARALELO  cuántas reconstrucciones a la vez (default: auto)
#   RAPTOR_OPTIMIZE_DISK 1 (default) = purga de intermedios al cerrar run_odm y tras exportar; 0 = conservar todo
#   RAPTOR_FORCE_ODM     1 = purgar artefactos previos y reconstruir desde cero (ignora .raptor_odm_ok)
#   RAPTOR_BUILD_3DMODEL 0 (default, pasa --skip-3dmodel en GIS 2.5D) | 1 (malla 3D con techo --mesh-size 200000)
#   RAPTOR_FEATURE_TYPE  override extractor de features (default: sift/PopSift con GPU, dspsift sin GPU)
#   RAPTOR_THERMAL_FEATURE_TYPE override extractor térmico (default: sift para bajo contraste LWIR)
#   RAPTOR_ODM_SPLIT     0 (default, off) | N>0 activa --split N (pasada única; auto-off si hay GCP salvo RAPTOR_ODM_SPLIT_ALLOW_GCP=1)
#   RAPTOR_ODM_SPLIT_OVERLAP  solape entre submodelos en metros (default: 150)
#   RAPTOR_MERGE_SKIP_BLENDING 1 = pasa --merge-skip-blending cuando --split está activo
#   PORT / SERVE / VERBOSE
#
# Entrega opcional (sin EXPORT_DIR no se exporta nada):
#   EXPORT_DIR, EXPORT_PRODUCTS ("all" o claves separadas por coma),
#   EXPORT_RASTER_FORMAT (cog|gtiff), EXPORT_VECTOR_FORMAT
#   (geojson|gpkg|shp|kml), EXPORT_EPSG (9377 nacional, o "source").
#
# La tabla de presets/terrenos vive en scripts/hardware.py — fuente única
# compartida con la webapp y el CLI.
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail
# RAPTOR_APP_DIR pensado para tests aislados de `quality-estimate`; los caminos
# de ejecución completa (`run`, `webapp`, `serve`) asumen el layout `/app` del contenedor.
cd "${RAPTOR_APP_DIR:-/app}"

# Tiempos por etapa: registrados desde acá, impresos + escritos a JSON al
# final (ver el resumen antes de "Pipeline completo" más abajo) — sin esto,
# saber dónde se va el tiempo real de una corrida significaba reconstruirlo
# a mano con `ps`/mtimes de archivos, como hubo que hacer para encontrar el
# cuello de botella de esta misma sesión (35 min de preparación antes de que
# ODM arrancara siquiera).
T_MISSION_START=$(date +%s)

MODE="${MODE:-rgb+thermal}"
SOURCE_DIR="${SOURCE_DIR:-/input}"
MS_SOURCE_DIR="${MS_SOURCE_DIR:-/input_ms}"
# Banda D del M3M (cámara RGB, mosaico visible rápido) — opt-in explícito,
# no automático solo porque haya archivos *_D.JPG: es procesamiento extra
# (su propio ODM) que no todas las misiones quieren pagar.
DBAND="${DBAND:-0}"
# Submuestreo de emergencia: procesar 1 de cada N fotos (SUB_SAMPLE=N, N>=2).
# Ver scripts/subsample_photos.py — la palanca más grande para acortar una
# corrida en modo vistazo/rápido con terreno escarpado (la reconstrucción
# incremental es secuencial y proporcional al número de fotos).
SUB_SAMPLE="${SUB_SAMPLE:-0}"
SKIP_ODM="${SKIP_ODM:-0}"
RAPTOR_OPTIMIZE_DISK="${RAPTOR_OPTIMIZE_DISK:-1}"
RAPTOR_FORCE_ODM="${RAPTOR_FORCE_ODM:-0}"
RAPTOR_CAMERA_SEED="${RAPTOR_CAMERA_SEED:-1}"
RAPTOR_CAMERA_SEED="${RAPTOR_CAMERA_SEED//[[:space:]]/}"
PORT="${PORT:-8080}"
SERVE="${SERVE:-1}"
VERBOSE="${VERBOSE:-0}"
# PRESET es la forma actual de pedir calidad (vistazo / rapido / estandar /
# alta / maxima — ver PRESETS en scripts/hardware.py). QUALITY 0-100 era la
# anterior: un número que no le decía a nadie cuánto iba a tardar ni para qué
# servía, y donde 71 y 89 daban exactamente lo mismo. Se sigue aceptando
# porque hay corridas guardadas, scripts y CI que lo pasan; se mapea al
# preset equivalente.
PRESET="${PRESET:-${QUALITY:-estandar}}"
# TERRENO: "plano" (default) o "escarpado" — ver TERRENOS en
# scripts/hardware.py. "escarpado" fuerza sfm_algorithm=incremental incluso
# en vistazo/rápido (que por defecto usan planar): en terreno con relieve
# fuerte, la reconstrucción planar puede descartar la mayoría de las fotos
# en silencio — confirmado en vivo, ver el comentario de TERRENOS.
TERRENO="${TERRENO:-plano}"
EXTERNAL_DEM="${EXTERNAL_DEM:-}"
GCP_FILE="${GCP_FILE:-}"
GCP_VERTICAL_DATUM="${GCP_VERTICAL_DATUM:-unspecified}"
GCP_ON_INSUFFICIENT="${GCP_ON_INSUFFICIENT:-ask}"
export MODE VERBOSE EXTERNAL_DEM RAPTOR_CAMERA_SEED GCP_FILE GCP_VERTICAL_DATUM GCP_ON_INSUFFICIENT

# ── Perfil de calidad ───────────────────────────────────────────────
# La tabla completa (qué significa cada campo y por qué su valor) vive en
# scripts/hardware.py: fuente única que leen también la webapp y el CLI, así
# el tiempo que se le promete al usuario ANTES de arrancar es el que corre
# después. Acá solo se lee el perfil ya resuelto — `--shell` devuelve una
# línea por campo, en orden fijo, en una sola invocación de python3.
if ! _PRESET_TXT=$(python3 scripts/hardware.py preset "$PRESET" --terreno "$TERRENO" --shell 2>&1); then
  echo "$_PRESET_TXT"; exit 1
fi
{
  read -r PRESET_NOMBRE
  read -r PRESET_TITULO
  read -r PC_QUALITY
  read -r FEAT_QUALITY
  read -r ODM_RES_CM
  read -r MIN_FEATURES
  read -r MATCHER_NEIGHBORS
  read -r SFM_ALGORITHM
  read -r HYBRID_BA
  read -r FAST_ORTHOPHOTO_RGB
} <<< "$_PRESET_TXT"
HYBRID_BA_FLAG=()
[[ "$HYBRID_BA" == "1" ]] && HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
# Térmico: mismo criterio que RGB (vistazo/rápido → --fast-orthophoto).
# Confirmado en vivo (mision_2026-08-08, vistazo+escarpado): el térmico
# pagó ~3.3 h SOLO en DensifyPointCloud (openmvs) para un sensor de
# 640×512 (0.33 MP) cuyo producto final es el ortomosaico en °C — la nube
# densa no alimenta ningún producto (no pide --dsm). Con fast-orthophoto la
# malla del render nativo de ODM sale de la nube dispersa de SfM (mismo
# mecanismo que banda D), que a esa escala es suficiente.
FAST_ORTHOPHOTO_THERMAL="$FAST_ORTHOPHOTO_RGB"

# Resumen JSON también cuando la corrida FALLA: para CI, "en qué etapa murió y
# qué alcanzó a producir" vale tanto como el código de salida. Solo se arma en
# modo `run` (los demás modos ni siquiera llegan hasta acá).
resumen_al_salir() {
  local codigo=$?
  if [[ "${RAPTOR_EN_RUN:-0}" -eq 1 && $codigo -ne 0 ]]; then
    python3 scripts/run_summary.py "$codigo" >/dev/null 2>&1 || true
  fi
  return $codigo
}
trap resumen_al_salir EXIT

_ENTRYPOINT_CMD="${1:-run}"
_ND_INIT="${RAPTOR_THERMAL_NON_DIRP:-1}"
_ND_INIT="${_ND_INIT//[[:space:]]/}"; _ND_INIT="${_ND_INIT,,}"

if [[ "$MODE" == "2.5d" || "$MODE" == "zenith" ]]; then
  MODE="2.5d"
elif [[ "$MODE" == "3d" ]]; then
  # Modo 3D ODM: autodetección de sensores acotada únicamente a comandos que
  # procesan o estiman imágenes (run y quality-estimate), NUNCA en
  # serve/webapp/shell/etc.
  if [[ "$_ENTRYPOINT_CMD" == "run" || "$_ENTRYPOINT_CMD" == "quality-estimate" ]]; then
    _SF_DET="scripts/source_filter.py"
    [[ -f "$_SF_DET" ]] || _SF_DET="$(dirname "$0")/../scripts/source_filter.py"
    if [[ "$_ND_INIT" != "0" && "$_ND_INIT" != "false" && "$_ND_INIT" != "no" && "$_ND_INIT" != "off" && -f "$_SF_DET" ]]; then
      if ! _SF_DET_RGB=$(python3 "$_SF_DET" "$SOURCE_DIR" rgb); then
        echo "❌ ERROR: falló scripts/source_filter.py detectando imágenes RGB en '${SOURCE_DIR}'." >&2
        exit 1
      fi
      if ! _SF_DET_TH=$(python3 "$_SF_DET" "$SOURCE_DIR" thermal); then
        echo "❌ ERROR: falló scripts/source_filter.py detectando imágenes térmicas en '${SOURCE_DIR}'." >&2
        exit 1
      fi
      _N_RGB_DET=$(printf '%s\n' "$_SF_DET_RGB" | grep -c . || true)
      _N_TH_DET=$(printf '%s\n' "$_SF_DET_TH" | grep -c . || true)
      if [[ "$_N_RGB_DET" -gt 0 && "$_N_TH_DET" -gt 0 ]]; then
        MODE="rgb+thermal"
      elif [[ "$_N_RGB_DET" -gt 0 ]]; then
        MODE="rgb"
      elif [[ "$_N_TH_DET" -gt 0 ]]; then
        MODE="thermal"
      else
        MODE="none"
      fi
    else
      RUN_RGB=0
      RUN_THERMAL=0
      if compgen -G "${SOURCE_DIR}/*_T.JPG" >/dev/null 2>&1 || compgen -G "${SOURCE_DIR}/*_T.jpg" >/dev/null 2>&1; then
        RUN_THERMAL=1
      fi
      for f in "${SOURCE_DIR}"/*.jpg "${SOURCE_DIR}"/*.JPG; do
        if [[ -f "$f" && "$f" != *"_T.jpg"* && "$f" != *"_T.JPG"* ]]; then
          RUN_RGB=1
          break
        fi
      done
      if [[ "$RUN_RGB" -eq 1 && "$RUN_THERMAL" -eq 1 ]]; then
        MODE="rgb+thermal"
      elif [[ "$RUN_RGB" -eq 1 ]]; then
        MODE="rgb"
      elif [[ "$RUN_THERMAL" -eq 1 ]]; then
        MODE="thermal"
      else
        MODE="none"
      fi
    fi
  fi
elif [[ "$MODE" != "rgb" && "$MODE" != "rgb+thermal" && "$MODE" != "thermal" && "$MODE" != "thermal-convert" && "$MODE" != "none" ]]; then
  echo "❌ ERROR: MODE debe ser '2.5d' o '3d' (recibido: $MODE)"; exit 1
fi

RUN_MULTISPECTRAL=0
[[ -d "$MS_SOURCE_DIR" ]] && RUN_MULTISPECTRAL=1

# MODE=none: misión sin vuelo RGB/térmico (el M3M es otro dron, puede volarse
# solo). Sin él tampoco habría nada que procesar, así que se exige el MS.
# MODE=thermal: el vuelo RGB/térmico SÍ está (SOURCE_DIR sigue montado y hace
# falta para organizar las fotos térmicas), pero no se reconstruye el RGB —
# simétrico a MODE=rgb (que sí reconstruye RGB y salta el térmico). RGB y
# térmico son proyectos ODM independientes (processing/rgb_odm vs.
# processing/thermal_native_odm), así que saltarse uno no le hace falta al
# otro para nada — confirmado al agregar el módulo de banda D, que hace lo
# mismo con el M3M.
# MODE=thermal-convert: solo convierte R-JPEG a GeoTIFF Float32 calibrado
# en °C para procesar en fotogrametría externa (Agisoft Metashape, Pix4D, Terra).
RUN_RGB=1
[[ "$MODE" == "none" || "$MODE" == "thermal" || "$MODE" == "thermal-convert" ]] && RUN_RGB=0
# Corre el vuelo RGB/térmico completo en rgb+thermal Y en thermal — en
# thermal no se reconstruye el RGB, pero SOURCE_DIR sigue siendo la misma
# carpeta del vuelo y hay que organizarla igual para llegar a las fotos
# térmicas.
RUN_THERMAL=0
[[ "$MODE" == "rgb+thermal" || "$MODE" == "thermal" ]] && RUN_THERMAL=1
if [[ ( "$_ENTRYPOINT_CMD" == "run" || "$_ENTRYPOINT_CMD" == "quality-estimate" ) \
      && "$RUN_RGB" -eq 0 && "$RUN_THERMAL" -eq 0 && "$RUN_MULTISPECTRAL" -eq 0 && "$MODE" != "thermal-convert" ]]; then
  echo "❌ ERROR: MODE=none (sin vuelo RGB/térmico) requiere un vuelo multiespectral"
  echo "   en MS_SOURCE_DIR ('$MS_SOURCE_DIR'), pero ese directorio no existe."
  exit 1
fi

case "${1:-run}" in
  serve)
    # Ver una misión ya procesada. Es la misma webapp: sirve el geovisor en
    # /geovisor/ y además trae el HUD de progreso y el muestreo por punto.
    # Había un servidor aparte para esto (geovisor/serve.py) que
    # reimplementaba una parte de lo mismo.
    export RAPTOR_RUNS_ROOT="${RAPTOR_RUNS_ROOT:-/app/runs}"
    exec python3 -m webapp.main "$PORT"
    ;;
  shell)
    exec bash
    ;;
  webapp)
    # Modo DEFAULT de la imagen (ver Dockerfile CMD): webapp interactiva —
    # subir fotos crudas desde el navegador, elegir modo/parámetros, ver
    # progreso en vivo y el geovisor al terminar, todo en un solo puerto.
    # Orquestador en core/runner.py (activate_mission + PipelineRun +
    # PROGRESS_FILE) — ver webapp/main.py. No requiere SOURCE_DIR montado
    # de antemano: las fotos se suben por HTTP a /app/runs/<misión>/raw/.
    export RAPTOR_RUNS_ROOT="${RAPTOR_RUNS_ROOT:-/app/runs}"
    exec python3 -m webapp.main "$PORT"
    ;;
  run)
    RAPTOR_EN_RUN=1
    ;;
  quality-estimate)
    # Mensaje de "a qué resolución y en cuánto tiempo" SIN arrancar el
    # pipeline — cuenta las fotos montadas con los mismos patrones que
    # docker/setup-data.sh, pero sin copiarlas a data/ (no hace falta para
    # solo contar, y así no interfiere si después se corre `run` de verdad
    # sobre el mismo montaje). Lo usa ./raptor run para mostrar el mensaje
    # antes de lanzar la corrida real.
    N_RGB=0; N_TH=0; N_MS=0
    SF_SCRIPT="scripts/source_filter.py"
    [[ -f "$SF_SCRIPT" ]] || SF_SCRIPT="$(dirname "$0")/../scripts/source_filter.py"
    if [[ -d "$SOURCE_DIR" ]]; then
      if [[ "$MODE" != "thermal" && "$RUN_RGB" -ne 0 ]]; then
        if [[ -f "$SF_SCRIPT" ]] && SF_RGB=$(python3 "$SF_SCRIPT" "$SOURCE_DIR" rgb 2>/dev/null); then
          N_RGB=$(printf '%s\n' "$SF_RGB" | grep -c . || true)
        else
          N_RGB=$(find -L "$SOURCE_DIR" -type f \( -iname "*_V.JPG" -o -iname "*_W.JPG" \) 2>/dev/null | grep -c . || true)
          [[ "$N_RGB" -eq 0 ]] && N_RGB=$(find -L "$SOURCE_DIR" -type f \( -iname "*.JPG" -o -iname "*.JPEG" \) ! -iname "*_T.*" ! -iname "*_D.*" ! -iname "*_MS_*" 2>/dev/null | grep -c . || true)
        fi
      fi
      if [[ -f "$SF_SCRIPT" ]] && SF_TH=$(python3 "$SF_SCRIPT" "$SOURCE_DIR" thermal 2>/dev/null); then
        N_TH=$(printf '%s\n' "$SF_TH" | grep -c . || true)
      else
        N_TH=$(find -L "$SOURCE_DIR" -type f -iname "*_T.JPG" 2>/dev/null | grep -c . || true)
      fi
    fi
    if [[ -d "$MS_SOURCE_DIR" ]]; then
      if [[ -f "$SF_SCRIPT" ]] && SF_MS=$(python3 "$SF_SCRIPT" "$MS_SOURCE_DIR" ms_nir 2>/dev/null); then
        N_MS=$(printf '%s\n' "$SF_MS" | grep -c . || true)
      else
        N_MS=$(find -L "$MS_SOURCE_DIR" -type f -iname "*_MS_NIR.TIF" 2>/dev/null | grep -c . || true)
      fi
    fi
    # Modo urgencia (SUB_SAMPLE=N): ODM va a procesar 1 de cada N, así que la
    # estimación usa el conteo REAL de lo que correrá, no el de la tarjeta.
    # Multiespectral NO se submuestrea (ver el comentario grande junto a
    # `python3 scripts/subsample_photos.py` más abajo — se fragmenta con
    # menos solape) así que su conteo se deja completo acá también.
    if [[ "${SUB_SAMPLE:-0}" -gt 1 ]]; then
      N_RGB=$((N_RGB / SUB_SAMPLE)); N_TH=$((N_TH / SUB_SAMPLE))
    fi
    python3 -c "
import sys
sys.path.insert(0, 'scripts')
from hardware import estimate_message
m = estimate_message('$PRESET', $N_RGB + $N_TH + $N_MS * 4, terreno='$TERRENO',
                     por_sensor={'rgb': $N_RGB, 'thermal': $N_TH, 'multispectral': $N_MS * 4})
hw = m['hardware']
print('🖥️  Hardware detectado: {} núcleos, {} — {}'.format(
    hw['cores'],
    f\"{hw['mem_available_mb']/1024:.0f} GB RAM libres\" if hw['mem_available_mb'] else 'RAM no detectada',
    (hw['gpu_name'] or 'GPU disponible') if hw['gpu'] else 'sin GPU (corre en CPU)'))
print('🎚️  ' + m['modelo_texto'])
print('📐 ' + m['resolucion_texto'])
print('⏱️  ' + m['tiempo_texto'])
"
    exit 0
    ;;
  *)
    exec "$@"
    ;;
esac

# Validación fail-fast de GCP antes de 2.5D, thermal-convert, CUDA y setup-data.
if [[ -n "${GCP_FILE:-}" ]]; then
  case "$MODE" in
    2.5d|zenith|thermal-convert)
      echo "❌ ERROR: --gcp solo aplica al pipeline 3D ODM; MODE='${MODE}' no soporta puntos de control (agregá --mode 3d)." >&2
      exit 2 ;;
  esac
  if [[ "${SKIP_ODM:-0}" -eq 1 ]]; then
    echo "❌ ERROR: --gcp no se puede combinar con --reuse-odm / SKIP_ODM=1 porque requiere re-ejecutar el bundle adjustment 3D." >&2
    exit 2
  fi
  if ! python3 scripts/gcp_utils.py validate-syntax \
    --gcp "$GCP_FILE" \
    --vertical-datum "${GCP_VERTICAL_DATUM:-unspecified}" \
    --on-insufficient "${GCP_ON_INSUFFICIENT:-ask}"; then
    exit 2
  fi
fi

if [[ "$MODE" == "2.5d" ]]; then
  source scripts/progress.sh
  echo "═══════════════════════════════════════════════════"
  echo "  Pipeline Mosaico — MODO 2.5D (ZENITH DIRECT ORTHO)"
  echo "  Fuente: ${SOURCE_DIR}"
  echo "═══════════════════════════════════════════════════"
  python3 scripts/run_zenith_pipeline.py --input "$SOURCE_DIR" --output outputs
  exit $?
fi

# ── Chequeo del runtime de CUDA, ANTES de tocar nada ────────────────
# El binario de reconstrucción densa de la imagen base está enlazado contra
# libcuda.so.1. Si el `docker run` externo no pasó `--gpus all` (o el runtime
# de NVIDIA no está instalado en el host), ese enlace no resuelve y la corrida
# muere con "Child returned 127" en la etapa openmvs — DESPUÉS de haber
# pagado la preparación y todo el SfM. Comprobado en vivo: en una misión real
# eso son horas tiradas para terminar en un error que no dice qué pasó.
#
# Se chequea acá, en el primer segundo, y solo cuando esta misión de verdad va
# a correr la etapa densa: banda D usa --fast-orthophoto (no la toca) y con
# SKIP_ODM=1 no hay reconstrucción ninguna. RGB en vistazo/rápido (ver
# FAST_ORTHOPHOTO_RGB más abajo) tampoco la toca — mismo caso que banda D,
# así que sale del disparador igual que ella.
_DENSIFY=/code/SuperBuild/install/bin/DensifyPointCloud
if [[ "$SKIP_ODM" -eq 0 \
      && ( ( "$RUN_RGB" -eq 1 && "$FAST_ORTHOPHOTO_RGB" != "1" ) \
           || ( "$RUN_THERMAL" -eq 1 && "$FAST_ORTHOPHOTO_THERMAL" != "1" ) \
           || ( "$RUN_MULTISPECTRAL" -eq 1 && "$FAST_ORTHOPHOTO_RGB" != "1" ) ) \
      && -x "$_DENSIFY" ]] && ldd "$_DENSIFY" 2>/dev/null | grep -q "libcuda.so.1 => not found"; then
  echo "❌ ERROR: falta el runtime de CUDA dentro del contenedor."
  echo "   La reconstrucción densa (DensifyPointCloud) está enlazada contra"
  echo "   libcuda.so.1 y no puede ni cargar sin él — la corrida moriría en la"
  echo "   etapa openmvs, después de horas de SfM."
  echo ""
  echo "   Agregá --gpus all al docker run:"
  echo "     docker run --gpus all -v /ruta/mision:/input ... raptor run"
  echo "   (./raptor run ya lo hace salvo que le pases --no-gpu)."
  echo ""
  echo "   Si la máquina NO tiene GPU, hace falta igual el NVIDIA Container"
  echo "   Toolkit instalado en el host; sin eso esta imagen no puede correr"
  echo "   la etapa densa. Alternativa sin GPU: PRESET=vistazo o rapido"
  echo "   (RGB y térmico usan --fast-orthophoto y no tocan DensifyPointCloud),"
  echo "   o una misión de banda D."
  exit 1
fi

if [[ ( "$RUN_RGB" -eq 1 || "$RUN_THERMAL" -eq 1 ) && ! -d "$SOURCE_DIR" ]]; then
  echo "❌ ERROR: SOURCE_DIR ('$SOURCE_DIR') no existe. Montá la carpeta de la misión, p.ej.:"
  echo "   docker run -v /ruta/mision:/input ..."
  exit 1
fi

source scripts/progress.sh



echo "═══════════════════════════════════════════════════"
echo "  Pipeline Mosaico — MODE=${MODE}"
[[ "$RUN_RGB" -eq 1 || "$RUN_THERMAL" -eq 1 ]] && echo "  Fuente: ${SOURCE_DIR}"
[[ "$RUN_MULTISPECTRAL" -eq 1 ]] && echo "  Fuente multiespectral: ${MS_SOURCE_DIR}"
echo "═══════════════════════════════════════════════════"

# Organizar RGB+térmico y multiespectral EN PARALELO: leen de carpetas
# fuente distintas (SOURCE_DIR vs MS_SOURCE_DIR) y escriben a carpetas
# destino distintas (data/{rgb,termica}_mosaico vs data/multiespectral_
# mosaico) — no comparten nada, así que no hay razón para que uno espere al
# otro. Antes corrían uno detrás del otro sin necesidad real.
ORG_PIDS=()
if [[ "$RUN_RGB" -eq 1 || "$RUN_THERMAL" -eq 1 ]]; then
  ( echo "--- [0/5] Organizando imágenes desde: ${SOURCE_DIR} ---"
    ./docker/setup-data.sh "$SOURCE_DIR" ) &
  ORG_PIDS+=($!)
fi
if [[ "$RUN_MULTISPECTRAL" -eq 1 ]]; then
  ( echo "--- [0b/5] Organizando bandas multiespectrales desde: ${MS_SOURCE_DIR} ---"
    ./docker/setup-data-multispectral.sh "$MS_SOURCE_DIR" ) &
  ORG_PIDS+=($!)
fi
ORG_FAILED=0
for pid in "${ORG_PIDS[@]}"; do wait "$pid" || ORG_FAILED=1; done
if [[ "$ORG_FAILED" -eq 1 ]]; then
  echo "❌ ERROR: falló la organización de imágenes (RGB/térmico o multiespectral)."
  echo "   Revisá los mensajes de arriba para saber cuál."
  exit 1
fi

_count_termica_mosaico() {
  [[ -d data/termica_mosaico ]] || { echo 0; return 0; }
  find -L data/termica_mosaico -maxdepth 1 -type f \
    \( -iname "*.jpg" -o -iname "*.jpeg" -o -iname "*.tif" -o -iname "*.tiff" \) \
    ! -iname "*_mask.*" 2>/dev/null | wc -l | tr -d '[:space:]'
}

if [[ "$MODE" == "thermal-convert" ]]; then
  TH_COUNT=$(_count_termica_mosaico)
  if [[ "$TH_COUNT" -eq 0 ]]; then
    echo "❌ ERROR: MODE=thermal-convert pero no hay imágenes térmicas (.jpg/.jpeg/.tif/.tiff) en ${SOURCE_DIR}."
    exit 1
  fi
  echo "   Térmico: ${TH_COUNT} imágenes (modo conversión directa)"
elif [[ "$RUN_RGB" -eq 1 || "$RUN_THERMAL" -eq 1 ]]; then
  RGB_COUNT=$(ls data/rgb_mosaico/*_V.JPG data/rgb_mosaico/*_W.JPG 2>/dev/null | wc -l | tr -d '[:space:]' || true)
  if [[ "${RGB_COUNT:-0}" -eq 0 && -d data/rgb_mosaico ]]; then
    RGB_COUNT=$(find -L data/rgb_mosaico -maxdepth 1 -type f \( -iname "*.JPG" -o -iname "*.JPEG" -o -iname "*.PNG" -o -iname "*.TIF" -o -iname "*.TIFF" \) 2>/dev/null | wc -l | tr -d '[:space:]' || true)
  fi
  RGB_COUNT="${RGB_COUNT:-0}"
  if [[ "$RUN_RGB" -eq 1 ]]; then
    [[ "$RGB_COUNT" -eq 0 ]] && { echo "❌ ERROR: No hay imágenes RGB en ${SOURCE_DIR}"; exit 1; }
    echo "   RGB: ${RGB_COUNT} imágenes"
  fi

  if [[ "$RUN_THERMAL" -eq 1 ]]; then
    TH_COUNT=$(_count_termica_mosaico)
    if [[ "$TH_COUNT" -eq 0 ]]; then
      echo "❌ ERROR: MODE=${MODE} pero no hay imágenes térmicas (.jpg/.jpeg/.tif/.tiff) en ${SOURCE_DIR}."
      echo "   Agregá las fotos térmicas del vuelo, o corré con MODE=rgb para procesar solo RGB."
      exit 1
    fi
    if [[ "$RUN_RGB" -eq 0 && "$RGB_COUNT" -eq 0 ]]; then
      echo "   Modo solo térmico (thermal-only): ${TH_COUNT} imágenes térmicas, 0 RGB"
    elif [[ "$RUN_RGB" -eq 0 ]]; then
      echo "   Modo solo térmico (thermal-only): ${TH_COUNT} imágenes térmicas (${RGB_COUNT} RGB no reconstruidas)"
    else
      echo "   Térmico: ${TH_COUNT} imágenes"
    fi
  fi
fi

if [[ "$RUN_MULTISPECTRAL" -eq 1 ]]; then
  MS_COUNT=$(ls data/multiespectral_mosaico/*_MS_NIR.TIF 2>/dev/null | wc -l || true)
  [[ "$MS_COUNT" -eq 0 ]] && { echo "❌ ERROR: No hay bandas multiespectrales en data/multiespectral_mosaico/"; exit 1; }
  echo "   Multiespectral: ${MS_COUNT} capturas (4 bandas c/u)"
fi
# Banda D (RGB del M3M) — opcional y opt-in (DBAND=1): un mosaico visible
# rápido, independiente de si hay vuelo M3T/H20T o no. Sin archivos *_D.JPG
# no es un error, DO_DBAND simplemente queda en 0 — la mayoría de las
# misiones no la usan.
D_COUNT=$(ls data/dband_mosaico/*_D.JPG 2>/dev/null | wc -l || true)
DO_DBAND=0
if [[ "$DBAND" -eq 1 && "$D_COUNT" -gt 0 ]]; then
  DO_DBAND=1
  echo "   Banda D: ${D_COUNT} imágenes"
elif [[ "$DBAND" -eq 1 ]]; then
  echo "  ⚠ Se pidió el mosaico de banda D pero no hay archivos *_D.JPG — se omite."
fi

# Validación multi-sensor de GCP y prompt interactivo ANTES de subshells en
# segundo plano (M8): resuelve GCP_ON_INSUFFICIENT a 'skip' o 'include' para
# que cada sensor corra de forma no interactiva.
if [[ -n "${GCP_FILE:-}" ]]; then
  _gcp_dir_args=()
  [[ "$RUN_RGB" -eq 1 && -d data/rgb_mosaico ]] && _gcp_dir_args+=(--rgb-dir data/rgb_mosaico)
  [[ "$RUN_THERMAL" -eq 1 && -d data/termica_mosaico ]] && _gcp_dir_args+=(--thermal-dir data/termica_mosaico)
  [[ "$RUN_MULTISPECTRAL" -eq 1 && -d data/multiespectral_mosaico ]] && _gcp_dir_args+=(--ms-dir data/multiespectral_mosaico)
  [[ "$DO_DBAND" -eq 1 && -d data/dband_mosaico ]] && _gcp_dir_args+=(--dband-dir data/dband_mosaico)
  _gcp_dec_file="$(mktemp)"
  if ! python3 scripts/gcp_utils.py validate-staged \
    --gcp "$GCP_FILE" \
    ${_gcp_dir_args[@]+"${_gcp_dir_args[@]}"} \
    --on-insufficient "${GCP_ON_INSUFFICIENT:-ask}" \
    --vertical-datum "${GCP_VERTICAL_DATUM:-unspecified}" \
    --decision-out "$_gcp_dec_file"; then
    rm -f "$_gcp_dec_file"
    exit 2
  fi
  _gcp_resolved="$(tr -d '[:space:]' < "$_gcp_dec_file" 2>/dev/null || true)"
  rm -f "$_gcp_dec_file"
  if [[ "$_gcp_resolved" == "skip" || "$_gcp_resolved" == "include" ]]; then
    GCP_ON_INSUFFICIENT="$_gcp_resolved"
  else
    echo "❌ ERROR: decisión GCP inválida devuelta por validate-staged: '${_gcp_resolved}'" >&2
    exit 2
  fi
fi

# Ruta de vuelo EN SEGUNDO PLANO, apenas las fotos están organizadas.
# export_flight_path.py lee GPS/tiempo del EXIF de
# data/{rgb,termica,multiespectral}_mosaico (ya completos acá arriba), así
# que no necesita nada de la preparación ni de ODM — y nada de la
# reconstrucción la necesita a ella: sus únicos consumidores
# (compute_flight_quality, compute_coverage, situation-summary,
# export-products) corren mucho después, en el análisis cruzado.
#
# Corría SINCRÓNICA acá y era puro tiempo serial al frente de la corrida:
# medido en vivo, 10 min 54 s sobre 2335 fotos con TODO lo demás parado
# esperándola — el 7% de una misión de 2 h 46 min, antes de que el primer
# sensor empezara siquiera a preparar. Se lanza al fondo y se cosecha antes
# del análisis cruzado (ver _wait_flight_path más abajo), que es el primero
# que de verdad la necesita.
mkdir -p outputs/logs
_FLIGHT_PATH_STATUS="outputs/logs/.flight_path_status"
rm -f "$_FLIGHT_PATH_STATUS"
(
  set +e
  make flight-path
  echo "$?" > "$_FLIGHT_PATH_STATUS"
) &
_PID_FLIGHT_PATH=$!
_FLIGHT_PATH_OK=1
_wait_flight_path() {
  if [[ -n "${_PID_FLIGHT_PATH:-}" ]]; then
    wait "$_PID_FLIGHT_PATH" 2>/dev/null || true
    _PID_FLIGHT_PATH=""
  fi
  while [[ ! -f "$_FLIGHT_PATH_STATUS" ]]; do sleep 0.2; done
  if [[ "$(cat "$_FLIGHT_PATH_STATUS" 2>/dev/null)" == "0" ]]; then
    _FLIGHT_PATH_OK=1
  else
    _FLIGHT_PATH_OK=0
    PIPELINE_HAD_FAILURE=1
    echo "❌ ERROR: falló la ruta de vuelo (outputs/flight_path.geojson)."
  fi
}

if [[ "$MODE" == "thermal-convert" ]]; then
  echo ""
  echo "═══ RAPTOR: Modo Solo Conversión Térmica (R-JPEG → GeoTIFF Float32 / °C) ═══"
  echo "   Extrayendo datos radiométricos para Agisoft Metashape, Pix4D o DJI Terra..."
  mkdir -p outputs/thermal_converted outputs/logs

  # Ejecutar conversión usando DJI Thermal SDK
  make sdk-convert

  # Triage Térmico Nivel 0 (< 2 min): geolocalización inmediata de hotspots
  ( make triage-thermal-level0 || true )

  # Copiar TIFFs convertidos a outputs/thermal_converted
  cp -a preprocessing/thermal_dji_sdk/*.tif outputs/thermal_converted/ 2>/dev/null || true
  N_CONV=$(ls outputs/thermal_converted/*.tif 2>/dev/null | wc -l || echo 0)

  # Esperar a que termine la ruta de vuelo
  _wait_flight_path

  # Generar LEEME para software de fotogrametría
  cat <<'EOF' > outputs/thermal_converted/LEEME_FOTOGRAMETRIA.txt
================================================================================
RAPTOR - IMÁGENES TÉRMICAS RADIOMÉTRICAS CONVERTIDAS (Float32 / °C)
================================================================================
Estas imágenes fueron convertidas directamente desde los R-JPEG de DJI usando
el DJI Thermal SDK v1.8 y etiquetadas con metadatos EXIF / GPS completos.

ESPECIFICACIONES:
- Formato: GeoTIFF Float32 (1 banda, valores en grados Celsius °C).
- Metadatos EXIF embebidos en cada TIFF:
  * Posición GPS completa (Latitud, Longitud, Altitud WGS84 y Altitud Relativa).
  * Orientación del gimbal y del dron (Yaw, Pitch, Roll).
  * Marca, modelo de cámara y distancia focal (Make, Model, FocalLength).
  * Fecha y hora precisa de captura (DateTimeOriginal, SubSecTimeOriginal).

COMPATIBILIDAD CON SOFTWARE DE FOTOGRAMETRÍA:
1. Agisoft Metashape:
   - Importar carpeta 'thermal_converted' como Photos / Cameras.
   - Metashape detectará automáticamente las coordenadas GPS y ángulos de orientación.
   - En Camera Calibration, seleccionar tipo de cámara (Frame) y calibrar normalmente.
   - Al construir el Ortomosaico, seleccionar la banda Float32 para mantener los valores
     de temperatura en °C.
2. Pix4Dmapper / Pix4Dmatic:
   - Crear proyecto seleccionando las imágenes de esta carpeta.
   - Seleccionar plantilla térmica o procesar como cámara estándar con geotags.
3. DJI Terra / DroneDeploy / WebODM:
   - Cargar los archivos .tif como conjunto de imágenes aéreas.
4. QGIS / ArcGIS:
   - Cada archivo individual puede cargarse como capa ráster con escala de temperatura.
================================================================================
EOF

  echo "   Empaquetando outputs/termicas_convertidas_tiff.zip..."
  (cd outputs && zip -q -r termicas_convertidas_tiff.zip thermal_converted/)

  python3 -c "
import json, time, os, glob
tifs = glob.glob('outputs/thermal_converted/*.tif')
summary = {
    'ok': True,
    'modo': 'thermal-convert',
    'total_convertidos': len(tifs),
    'fecha': time.strftime('%Y-%m-%d %H:%M:%S'),
    'salidas': [
        'outputs/termicas_convertidas_tiff.zip',
        'outputs/thermal_converted/',
        'outputs/flight_path.geojson'
    ]
}
with open('outputs/run_summary.json', 'w') as f:
    json.dump(summary, f, indent=2)
"

  if [[ -n "${EXPORT_DIR:-}" && -d "${EXPORT_DIR:-}" ]]; then
    echo "   Copiando productos a carpeta de entrega: $EXPORT_DIR"
    cp -a outputs/termicas_convertidas_tiff.zip "$EXPORT_DIR/" 2>/dev/null || true
    cp -a outputs/thermal_converted "$EXPORT_DIR/" 2>/dev/null || true
  fi

  echo ""
  echo "✅ Conversión térmica completada: ${N_CONV} imágenes procesadas."
  echo "   Descarga ZIP disponible: outputs/termicas_convertidas_tiff.zip"
  exit 0
fi

# Hardware detectado + qué implica el preset elegido, ANTES de arrancar ODM.
# Mismo texto que puede pedirse sin lanzar nada:
#   python3 scripts/hardware.py estimate --preset "$PRESET" --photos N
# Total de fotos = todas las que ODM va a procesar de verdad (RGB + térmico +
# multiespectral cuentan cada una su propio SfM), no una mezcla rara. Con
# SUB_SAMPLE>1 (modo urgencia) se usa el conteo reducido y se avisa —
# multiespectral queda FUERA de esa reducción (no se submuestrea, ver el
# comentario grande junto a `python3 scripts/subsample_photos.py` más abajo).
_N_RGB_EST=${RGB_COUNT:-0}
[[ "$MODE" == "thermal" || "$RUN_RGB" -eq 0 ]] && _N_RGB_EST=0
_N_TH_EST=${TH_COUNT:-0}; _N_MS_EST=$(( ${MS_COUNT:-0} * 4 ))
if [[ "$SUB_SAMPLE" -gt 1 ]]; then
  _N_RGB_EST=$((_N_RGB_EST / SUB_SAMPLE)); _N_TH_EST=$((_N_TH_EST / SUB_SAMPLE))
fi
_TOTAL_FOTOS=$(( _N_RGB_EST + _N_TH_EST + _N_MS_EST ))
echo ""
python3 -c "
import json, sys
sys.path.insert(0, 'scripts')
from hardware import estimate_message
m = estimate_message('$PRESET', $_TOTAL_FOTOS,
                     por_sensor={'rgb': $_N_RGB_EST, 'thermal': $_N_TH_EST,
                                 'multispectral': $_N_MS_EST})
hw = m['hardware']
print('🖥️  Hardware detectado: {} núcleos, {} — {}'.format(
    hw['cores'],
    f\"{hw['mem_available_mb']/1024:.0f} GB RAM libres\" if hw['mem_available_mb'] else 'RAM no detectada',
    (hw['gpu_name'] or 'GPU disponible') if hw['gpu'] else 'sin GPU (corre en CPU)'))
print('🎚️  ' + m['modelo_texto'])
print('📐 ' + m['resolucion_texto'])
print('⏱️  ' + m['tiempo_texto'])
"
[[ "$SUB_SAMPLE" -gt 1 ]] && echo "   ⚡ Modo urgencia: se procesarán 1 de cada $SUB_SAMPLE fotos — las originales quedan intactas en la fuente."
echo ""

# ── Concurrencia acotada por MEMORIA ────────────────────────────────
# ODM documenta ~1 GB por hilo cada 2 MP y por defecto usa todos los núcleos:
# en una máquina grande con fotos grandes eso se traduce en decenas de GB y
# el kernel mata el proceso sin dejar traza (pasó con el band alignment del
# M3M). La cuenta vive en scripts/hardware.py — bash no puede hacer esta
# aritmética con megapíxeles fraccionarios sin arrastrar redondeo, y así la
# reusa también la webapp para estimar tiempos.
safe_concurrency() {
  python3 scripts/hardware.py concurrency "${1:-2}"
}

echo "--- [1/5] Preparación + reconstrucción, por sensor ---"
pipeline_header
mkdir -p outputs/logs
[[ "${SKIP_ODM:-0}" -eq 0 ]] && rm -f outputs/logs/odm_*_failure.json

# Presupuesto de concurrencia COMPARTIDO para la PREPARACIÓN: multiespectral,
# térmico y banda D paralelizan CADA UNO puertas adentro (copia+exiftool /
# dji_irp por imagen, ver safe_concurrency() en prepare_multispectral_odm.py/
# convert_thermal_tiff.py/prepare_dband_odm.py). Si cada uno pidiera su
# propia cuenta memory-aware sin saber de los demás, correrlos todos A LA VEZ
# podría sumar más hilos de los que la RAM disponible banca — el mismo tipo
# de riesgo que ya causó un cuelgue real de la PC esta sesión. Se calcula UN
# presupuesto con el perfil más pesado (5 MP) y se reparte entre los streams
# que de verdad van a correr Y paralelizan puertas adentro. prepare-rgb no
# entra en la cuenta: es una sola llamada a exiftool, sin hilos propios.
PREP_BUDGET=$(safe_concurrency 5)
# El térmico (sdk-convert) NO entra en este reparto — mide ~9MB RSS por
# proceso (dji_irp, confirmado en vivo), nada que ver con el perfil de 5 MP
# de multiespectral que calibra PREP_BUDGET. Usa su propio perfil liviano
# (safe_concurrency(0.33) adentro del script).
N_PARALLEL_STREAMS=0
[[ "$RUN_MULTISPECTRAL" -eq 1 ]] && N_PARALLEL_STREAMS=$((N_PARALLEL_STREAMS + 1))
[[ "$DO_DBAND" -eq 1 ]] && N_PARALLEL_STREAMS=$((N_PARALLEL_STREAMS + 1))
[[ "$N_PARALLEL_STREAMS" -eq 0 ]] && N_PARALLEL_STREAMS=1
PREP_SPLIT=$(( (PREP_BUDGET + N_PARALLEL_STREAMS - 1) / N_PARALLEL_STREAMS ))
[[ "$PREP_SPLIT" -lt 1 ]] && PREP_SPLIT=1

# Publica en el geovisor lo que YA esté listo, sin anunciar una etapa nueva
# (el usuario está mirando la fase real en curso; una etapa "Tiles" acá lo
# haría saltar de fase y volver). generate_tiles.py saltea lo que no cambió
# y usa la ortofoto cruda de ODM como vista previa si el producto recortado
# todavía no existe.
publish_partial() {
  # Los tiles parciales NO se llevan todos los núcleos: mientras esto corre
  # el sensor siguiente puede estar en pleno SfM (con su concurrencia
  # liviana), y gdal2tiles con NPROCS completos le pelearía la CPU (ver
  # RAPTOR_TILES_PROCESSES en scripts/generate_tiles.py). Con la mitad de los
  # núcleos el teselado tarda más pero el SfM en curso no se degrada; el
  # `make tiles` final corre SIN esta env y usa la máquina entera. El sello
  # de "al día" hace que lo ya teselado acá no se repita en el pase final.
  RAPTOR_TILES_PROCESSES=$(python3 -c "import os;print(max(1, os.cpu_count() // 2))") \
    python3 scripts/generate_tiles.py >> outputs/logs/tiles_parciales.log 2>&1 || true
  chmod -R a+rwX geovisor/tiles 2>/dev/null || true
}

# ── ODM: invocado directamente (mismo binario del contenedor base,
# sin docker-in-docker). nvidia-smi es detectado por ODM en runtime —
# si el `docker run` externo no pasó --gpus, ODM cae a CPU solo.
# La salida de ODM es MUY verbosa (miles de líneas) — por defecto se
# filtra a una barra de progreso por etapa (scripts/odm_progress_filter.py);
# el log crudo completo siempre queda en outputs/logs/odm_<label>.log y se
# vuelca entero si el proceso falla, para no perder nunca un traceback.

# Concurrencia liviana para detect_features/match_features/create_tracks/
# undistort: ODM las corre sobre fotos reducidas a feature_process_size
# (~2048px de lado mayor, high quality — no importa la resolución nativa del
# sensor, siempre se downsamplea a eso), un footprint de memoria muy por
# debajo del ~1GB/hilo que sí hace falta cuidar en MVS/DensifyPointCloud más
# abajo. Antes esas etapas usaban la MISMA concurrencia acotada que el resto
# de la corrida (2 hilos en una máquina de 16 hilos) sin necesidad real —
# bump manual en vivo a 10 confirmó ~700%+ CPU sin subir la memoria de forma
# apreciable. 2 MP de "peso" por hilo (no 12.3 como el RGB completo) es
# conservador para lo que en la práctica pesa mucho menos, así que sigue
# acotado por RAM en máquinas chicas pero escala con los núcleos reales en
# cualquier otra — nunca un número fijo.
LIGHT_CONCURRENCY=$(safe_concurrency 2)

# Calcula la lista de CPUs segura para acotar afinidad (taskset) y contener el
# bug C++ de mvs-texturing/texrecon.cpp:59 (TBB ignora --max-concurrency y usa
# todos los cores visibles por sched_getaffinity). Respeta la afinidad real del
# proceso (--cpuset-cpus parcial), prioriza 1 hilo por core físico antes de
# hermanos HT y asigna rangos disjuntos cuando hay múltiples slots en paralelo.
_odm_taskset_cpus() {
  local conc="$1"
  local slot_idx="${2:-${RAPTOR_ODM_SLOT_IDX:-0}}"
  local total_slots="${3:-${RAPTOR_ODM_SLOTS:-1}}"
  command -v taskset >/dev/null 2>&1 || return 1
  [[ "$conc" =~ ^[0-9]+$ && "$conc" -ge 1 ]] || return 1
  [[ "$slot_idx" =~ ^[0-9]+$ ]] || slot_idx=0
  [[ "$total_slots" =~ ^[0-9]+$ && "$total_slots" -ge 1 ]] || total_slots=1
  local cand=""
  cand="$(command python3 - "$conc" "$slot_idx" "$total_slots" <<'PY' 2>/dev/null || true
import os, sys

conc = int(sys.argv[1])
slot_idx = int(sys.argv[2])
total_slots = max(1, int(sys.argv[3]))
topo_dir = os.environ.get("RAPTOR_CPU_TOPOLOGY_DIR", "/sys/devices/system/cpu")

try:
    allowed = sorted(os.sched_getaffinity(0))
except (AttributeError, OSError):
    sys.exit(1)

if not allowed:
    sys.exit(1)

by_core = {}
for cpu in allowed:
    core_id = str(cpu)
    pkg_id = "0"
    try:
        with open(os.path.join(topo_dir, f"cpu{cpu}", "topology", "core_id"), encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                core_id = v
    except OSError:
        pass
    try:
        with open(os.path.join(topo_dir, f"cpu{cpu}", "topology", "physical_package_id"), encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                pkg_id = v
    except OSError:
        pass
    by_core.setdefault((pkg_id, core_id), []).append(cpu)

# Primera pasada: 1 hilo por core físico; siguientes pasadas: hermanos HT.
ordered = []
queues = list(by_core.values())
while queues:
    nxt = []
    for q in queues:
        ordered.append(q.pop(0))
        if q:
            nxt.append(q)
    queues = nxt

if total_slots > 1:
    pool = ordered[slot_idx % total_slots :: total_slots]
    if not pool:
        pool = ordered
else:
    pool = ordered

picked = pool[:conc]
if not picked:
    sys.exit(1)
print(",".join(str(c) for c in picked))
PY
)"
  [[ -n "$cand" ]] || return 1
  if taskset -c "$cand" true >/dev/null 2>&1; then
    printf '%s\n' "$cand"
    return 0
  fi
  return 1
}

# Una invocación de ODM (run.py) con su filtro de progreso. Devuelve el exit
# code de ODM, NO el del filtro (de ahí PIPESTATUS): el filtro consume el
# pipe y termina bien aunque ODM haya reventado.
#
# $1 proyecto ODM, $2 concurrencia, $3 logfile, $4 label, $5 resume_from
# (vacío = mostrar todas las etapas); el resto son los args de ODM.
_odm_invocar() {
  local name="$1" conc="$2" logfile="$3" label="$4" resume="$5"; shift 5
  local filtro=(python3 /app/scripts/odm_progress_filter.py "ODM ${label^^}" "$logfile")
  [[ -n "$resume" ]] && filtro+=("$resume")
  local _ts_cpus="" _ncpus=0 _slots="${RAPTOR_ODM_SLOTS:-1}"
  _ncpus="$(nproc 2>/dev/null || echo 0)"
  if declare -F _odm_taskset_cpus >/dev/null 2>&1 \
     && [[ "$resume" == "mvs_texturing" || ( "$_slots" =~ ^[0-9]+$ && "$_slots" -gt 1 ) || ( "$_ncpus" =~ ^[0-9]+$ && "$_ncpus" -gt 0 && "$conc" -lt "$_ncpus" ) ]]; then
    _ts_cpus="$(_odm_taskset_cpus "$conc" "${RAPTOR_ODM_SLOT_IDX:-0}" "$_slots" 2>/dev/null || true)"
  fi
  (
    export OMP_NUM_THREADS="$conc" OPENBLAS_NUM_THREADS="$conc" MKL_NUM_THREADS="$conc"
    if [[ -n "$_ts_cpus" ]]; then
      taskset -pc "$_ts_cpus" "$BASHPID" >/dev/null 2>&1 || true
    fi
    cd /code && python3 run.py --project-path /app/processing "$name" "$@" \
        --max-concurrency "$conc"
  ) 2>&1 | "${filtro[@]}"
  return "${PIPESTATUS[0]}"
}

# Firma SHA-1 del proyecto ODM; invalida el reuso ante cambios en flags,
# nombres/tamaños en images/, geo.txt, manifiesto fuente (.exif_limpio_v1.json),
# semilla/GCP, split o decisión efectiva de skip_3dmodel.
_firma_proyecto_odm() {
  local proj_dir="$1"; shift
  {
    printf 'flags=%s\n' "$*"
    if [[ -d "$proj_dir/images" ]]; then
      find -L "$proj_dir/images" -maxdepth 1 -type f -printf '%f %s\n' 2>/dev/null | LC_ALL=C sort
    fi
    if [[ -f "$proj_dir/geo.txt" ]]; then
      sha1sum "$proj_dir/geo.txt" 2>/dev/null | awk '{print "geo=" $1}'
    else
      printf 'geo=none\n'
    fi
    if [[ -f "$proj_dir/.exif_limpio_v1.json" ]]; then
      sha1sum "$proj_dir/.exif_limpio_v1.json" 2>/dev/null | awk '{print "clean=" $1}'
    fi
    local _seed_env="${RAPTOR_CAMERA_SEED:-1}"
    _seed_env="${_seed_env//[[:space:]]/}"
    _seed_env="${_seed_env,,}"
    local _has_cam=0 _fast_ortho=0 _skip_3d=0 _use_3d=0 _arg
    for _arg in "$@"; do
      [[ "$_arg" == "--cameras" || "$_arg" == --cameras=* ]] && _has_cam=1
      [[ "$_arg" == "--fast-orthophoto" ]] && _fast_ortho=1
      [[ "$_arg" == "--skip-3dmodel" ]] && _skip_3d=1
      [[ "$_arg" == "--use-3dmesh" ]] && _use_3d=1
    done
    if [[ "$_seed_env" != "0" && "$_seed_env" != "false" && "$_seed_env" != "no" && "$_seed_env" != "off" \
       && "$_has_cam" -eq 0 && -s "$proj_dir/.raptor_camera_seed.json" ]]; then
      sha1sum "$proj_dir/.raptor_camera_seed.json" 2>/dev/null | awk '{print "camseed=" $1}'
    fi
    if [[ -f "$proj_dir/gcp_list.txt" ]]; then
      sha1sum "$proj_dir/gcp_list.txt" 2>/dev/null | awk '{print "gcp=" $1}'
    fi
    local _sp_cfg="${RAPTOR_ODM_SPLIT:-0}"
    _sp_cfg="${_sp_cfg//[[:space:]]/}"
    if [[ "$_sp_cfg" =~ ^[0-9]+$ && "$_sp_cfg" -gt 0 ]]; then
      local _sp_ov="${RAPTOR_ODM_SPLIT_OVERLAP:-150}"
      _sp_ov="${_sp_ov//[[:space:]]/}"
      [[ "$_sp_ov" =~ ^[0-9]+$ ]] || _sp_ov=150
      local _sp_nb="${RAPTOR_MERGE_SKIP_BLENDING:-0}"
      _sp_nb="${_sp_nb//[[:space:]]/}"; _sp_nb="${_sp_nb,,}"
      local _sp_ag="${RAPTOR_ODM_SPLIT_ALLOW_GCP:-0}"
      _sp_ag="${_sp_ag//[[:space:]]/}"; _sp_ag="${_sp_ag,,}"
      printf 'split=%s:%s:%s:%s\n' "$_sp_cfg" "$_sp_ov" "$_sp_nb" "$_sp_ag"
    fi
    local _pcount=0 _ls_thr="${RAPTOR_LARGE_SCENE_PHOTOS:-1000}" _is_ls=0
    [[ "$_ls_thr" =~ ^[0-9]+$ ]] || _ls_thr=1000
    if [[ -d "$proj_dir/images" ]]; then
      _pcount="$(find -L "$proj_dir/images" -maxdepth 1 -type f \
        \( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.tif' -o -iname '*.tiff' -o -iname '*.png' \) \
        2>/dev/null | wc -l | tr -d '[:space:]')"
      [[ "$_pcount" =~ ^[0-9]+$ ]] || _pcount=0
    fi
    [[ "$_fast_ortho" -eq 0 && "$_pcount" -gt "$_ls_thr" ]] && _is_ls=1
    local _b3d="${RAPTOR_BUILD_3DMODEL:-}"
    _b3d="${_b3d//[[:space:]]/}"; _b3d="${_b3d,,}"
    local _s3d_ls="${RAPTOR_SKIP_3DMODEL_LARGE_SCENE:-1}"
    _s3d_ls="${_s3d_ls//[[:space:]]/}"; _s3d_ls="${_s3d_ls,,}"
    local _s3d_ls_off=0
    if [[ "$_s3d_ls" == "0" || "$_s3d_ls" == "false" || "$_s3d_ls" == "no" || "$_s3d_ls" == "off" ]]; then
      _s3d_ls_off=1
    fi
    local _want_3d=0
    if [[ "$_use_3d" -eq 1 ]]; then
      _want_3d=1
    elif [[ "$_b3d" == "1" || "$_b3d" == "true" || "$_b3d" == "yes" || "$_b3d" == "on" ]]; then
      _want_3d=1
    elif [[ -z "$_b3d" && -n "${RAPTOR_SKIP_3DMODEL_LARGE_SCENE:-}" && "$_s3d_ls_off" -eq 1 ]]; then
      _want_3d=1
    fi
    if [[ "$_use_3d" -eq 1 ]]; then
      _skip_3d=0
    elif [[ "$_skip_3d" -eq 1 ]]; then
      :
    elif [[ "$_want_3d" -eq 0 ]]; then
      _skip_3d=1
    elif [[ "$_is_ls" -eq 1 && "$_s3d_ls_off" -eq 0 ]]; then
      _skip_3d=1
    fi
    if [[ "$_skip_3d" -eq 0 ]]; then
      printf 'skip3d=0\n'
    fi
  } | sha1sum | awk '{print $1}'
}

_verificar_semilla_camara() {
  local proj_dir="$1" seed_file="$2" logfile="$3"
  local models_file="${proj_dir}/opensfm/camera_models.json"
  local recon_file="${proj_dir}/opensfm/reconstruction.json"
  [[ -s "$seed_file" ]] || return 0
  if [[ ! -s "$models_file" ]]; then
    echo "⚠  ADVERTENCIA: no existe ${models_file} tras Fase 1; no se pudo verificar la semilla intrínseca." | tee -a "$logfile"
    return 0
  fi
  python3 - "$seed_file" "$models_file" "$recon_file" <<'PY' | tee -a "$logfile" || true
import json, os, sys

seed = json.load(open(sys.argv[1], encoding="utf-8"))
models = json.load(open(sys.argv[2], encoding="utf-8"))
recon_cams = {}
if len(sys.argv) > 3 and os.path.isfile(sys.argv[3]):
    try:
        recons = json.load(open(sys.argv[3], encoding="utf-8"))
        if isinstance(recons, list) and recons and isinstance(recons[0], dict):
            recon_cams = recons[0].get("cameras") or {}
    except Exception:
        recon_cams = {}
for k, cfg in seed.items():
    osfm_key = k if k.startswith("v2 ") else f"v2 {k}"
    m = models.get(osfm_key)
    if not isinstance(m, dict):
        print(f"⚠  ADVERTENCIA: OpenSfM no aplicó la semilla para {osfm_key} (claves: {list(models.keys())})")
        continue
    fx_seed = float(cfg.get("focal_x", cfg.get("focal", 0.0)))
    fx_osfm = float(m.get("focal_x", m.get("focal", 0.0)))
    suf = ""
    rc = recon_cams.get(osfm_key)
    if isinstance(rc, dict) and ("focal_x" in rc or "focal" in rc):
        fx_rec = float(rc.get("focal_x", rc.get("focal", 0.0)))
        delta_pct = ((fx_rec - fx_seed) / fx_seed * 100.0) if fx_seed else 0.0
        suf = f" · focal_x final SfM={fx_rec:.4f} (Δ={delta_pct:+.2f}%)"
    if abs(fx_osfm - fx_seed) <= 1e-4:
        print(f"✅ Semilla intrínseca aplicada en OpenSfM: {osfm_key} (focal_x={fx_osfm:.4f}){suf}")
    else:
        print(f"⚠  ADVERTENCIA: OpenSfM divergió de semilla en {osfm_key} (focal_x={fx_osfm:.4f} vs {fx_seed:.4f}){suf}")
PY
}

_odm_stage_finished() {
  local stage="$1" logfile="${2:-}" proj_dir="${3:-}"
  if [[ -n "$proj_dir" && -f "${proj_dir}/.raptor_stage_done_${stage}" ]]; then
    return 0
  fi
  if [[ -n "$logfile" ]]; then
    if [[ -s "$logfile" ]] && grep -Fq "Finished ${stage} stage" "$logfile" 2>/dev/null; then
      return 0
    fi
    local _att_prefix="${logfile%.log}.attempt" _att
    for _att in "${_att_prefix}"*.log; do
      [[ -s "$_att" ]] || continue
      if grep -Fq "Finished ${stage} stage" "$_att" 2>/dev/null; then
        return 0
      fi
    done
  fi
  return 1
}

_odm_tex_dir_ok() {
  local tex_dir="$1" proj_dir="$2" check_bands="${3:-0}"
  [[ -s "${tex_dir}/odm_textured_model_geo.obj" && -s "${tex_dir}/odm_textured_model.mtl" ]] || return 1
  if [[ "$check_bands" -eq 1 ]]; then
    local n_nvm=0 f
    for f in "${proj_dir}/opensfm/undistorted/"reconstruction_*.nvm; do
      [[ -s "$f" ]] && n_nvm=$((n_nvm + 1))
    done
    if [[ "$n_nvm" -gt 1 ]]; then
      local n_obj=0 n_mtl=0
      n_obj="$(find "$tex_dir" -maxdepth 2 -type f -name 'odm_textured_model_geo.obj' -size +0c 2>/dev/null | wc -l | tr -d '[:space:]')"
      n_mtl="$(find "$tex_dir" -maxdepth 2 -type f -name 'odm_textured_model.mtl' -size +0c 2>/dev/null | wc -l | tr -d '[:space:]')"
      [[ "${n_obj:-0}" -ge "$n_nvm" && "${n_mtl:-0}" -ge "$n_nvm" ]] || return 1
    fi
    local sub base
    for sub in "${tex_dir}"/*/; do
      [[ -d "$sub" ]] || continue
      base="$(basename "$sub")"
      [[ "$base" == "tmp" || "$base" == "packed" ]] && continue
      [[ -s "${sub}odm_textured_model_geo.obj" && -s "${sub}odm_textured_model.mtl" ]] || return 1
    done
  fi
  return 0
}

# Detecta la etapa exacta de ODM desde donde reanudar cuando Fase 1
# (opensfm/reconstruction.json) ya está íntegra. Exige para CADA etapa tanto
# artefacto no vacío (-s) como evidencia explícita de finalización
# (_odm_stage_finished: "Finished <stage> stage" en log o .raptor_stage_done_*).
_odm_detect_resume_stage() {
  local proj_dir="$1" fast_ortho="$2" needs_dsm="$3" needs_dtm="$4" \
        skip_3dmodel="$5" use_3dmesh="$6" has_gcp="$7" logfile="${8:-}"

  if [[ -z "$logfile" ]]; then
    local _pbase
    _pbase="$(basename "$proj_dir")"
    case "$_pbase" in
      thermal_native_odm) logfile="outputs/logs/odm_thermal.log" ;;
      *_odm)              logfile="outputs/logs/odm_${_pbase%_odm}.log" ;;
      *)                  logfile="outputs/logs/odm_${_pbase}.log" ;;
    esac
  fi

  [[ "$fast_ortho" -eq 1 && "$use_3dmesh" -eq 0 ]] && skip_3dmodel=1

  local openmvs_ok=0
  if [[ "$fast_ortho" -eq 1 ]]; then
    openmvs_ok=1
  elif [[ -s "${proj_dir}/opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply" ]] \
       && _odm_stage_finished "openmvs" "$logfile" "$proj_dir"; then
    openmvs_ok=1
  fi

  local filter_ok=0
  if [[ -s "${proj_dir}/odm_filterpoints/point_cloud.ply" ]] \
     && _odm_stage_finished "odm_filterpoints" "$logfile" "$proj_dir"; then
    filter_ok=1
  fi

  local mesh_ok=0
  if _odm_stage_finished "odm_meshing" "$logfile" "$proj_dir"; then
    if [[ "$use_3dmesh" -eq 1 ]]; then
      [[ -s "${proj_dir}/odm_meshing/odm_mesh.ply" ]] && mesh_ok=1
    else
      [[ -s "${proj_dir}/odm_meshing/odm_25dmesh.ply" \
         && ( "$skip_3dmodel" -eq 1 || -s "${proj_dir}/odm_meshing/odm_mesh.ply" ) ]] && mesh_ok=1
    fi
  fi

  local tex_ok=0
  if _odm_stage_finished "mvs_texturing" "$logfile" "$proj_dir"; then
    if [[ "$use_3dmesh" -eq 1 ]]; then
      _odm_tex_dir_ok "${proj_dir}/odm_texturing" "$proj_dir" 1 && tex_ok=1
    else
      if _odm_tex_dir_ok "${proj_dir}/odm_texturing_25d" "$proj_dir" 1 \
         && ( [[ "$skip_3dmodel" -eq 1 ]] || _odm_tex_dir_ok "${proj_dir}/odm_texturing" "$proj_dir" 0 ); then
        tex_ok=1
      fi
    fi
  fi

  if [[ "$openmvs_ok" -eq 1 && "$filter_ok" -eq 1 && "$mesh_ok" -eq 1 && "$tex_ok" -eq 1 ]]; then
    local georef_ok=0
    if [[ -s "${proj_dir}/odm_georeferencing/odm_georeferenced_model.laz" ]] \
       && _odm_stage_finished "odm_georeferencing" "$logfile" "$proj_dir"; then
      georef_ok=1
    fi
    if [[ "$georef_ok" -eq 1 ]]; then
      local dem_ok=0
      if [[ "$needs_dsm" -eq 0 && "$needs_dtm" -eq 0 ]]; then
        dem_ok=1
      elif _odm_stage_finished "odm_dem" "$logfile" "$proj_dir" \
           && [[ ( "$needs_dsm" -eq 0 || -s "${proj_dir}/odm_dem/dsm.tif" ) \
              && ( "$needs_dtm" -eq 0 || -s "${proj_dir}/odm_dem/dtm.tif" ) ]]; then
        dem_ok=1
      fi
      if [[ "$dem_ok" -eq 0 ]]; then
        echo "odm_dem"
      elif [[ -s "${proj_dir}/odm_orthophoto/odm_orthophoto.tif" ]] \
           && _odm_stage_finished "odm_orthophoto" "$logfile" "$proj_dir"; then
        echo "odm_report"
      else
        echo "odm_orthophoto"
      fi
      return 0
    fi
    echo "odm_georeferencing"
    return 0
  fi

  local has_undist=0
  if [[ -d "${proj_dir}/opensfm/undistorted/images" \
     && -n "$(ls -A "${proj_dir}/opensfm/undistorted/images" 2>/dev/null || true)" ]]; then
    has_undist=1
  fi
  if [[ "$has_undist" -eq 0 ]]; then
    echo "needs_undistort"
    return 0
  fi

  if [[ "$openmvs_ok" -eq 0 ]]; then
    echo "openmvs"
    return 0
  fi
  if [[ "$filter_ok" -eq 0 ]]; then
    echo "odm_filterpoints"
    return 0
  fi
  if [[ "$mesh_ok" -eq 0 ]]; then
    echo "odm_meshing"
    return 0
  fi
  echo "mvs_texturing"
}

# Limpia al cierre exitoso de run_odm() los intermedios pesados que antes
# borraba --optimize-disk-space durante la corrida, conservando intactos los
# productos consumidos aguas abajo (reconstruction.json, stats, ortofoto, .laz, DSM).
_odm_cleanup_intermediates() {
  local p="${1:-}"
  local skip_3d="${2:-1}"
  [[ -n "$p" && -d "$p" ]] || return 0
  rm -rf \
    "$p/opensfm/features" \
    "$p/opensfm/matches" \
    "$p/opensfm/reports" \
    "$p/opensfm/tracks.csv" \
    "$p/opensfm/.tracks.csv.bak" \
    "$p/opensfm/reconstruction.backup.json" \
    "$p/opensfm/undistorted/tracks.csv" \
    "$p/opensfm/undistorted/images" \
    "$p/opensfm/undistorted/depthmaps" \
    "$p/opensfm/undistorted/openmvs/depthmaps" \
    "$p/opensfm/undistorted/openmvs"/scene_dense* \
    "$p/odm_filterpoints/point_cloud.ply" \
    "$p/odm_meshing/odm_25dmesh.ply" \
    "$p/submodels"
  if [[ "$skip_3d" != "0" ]]; then
    rm -rf "$p/odm_meshing/odm_mesh.ply"
  fi
}

run_odm() {
  # $3/$4: concurrencia liviana (SfM) / "segura" (MVS). ODM solo acepta UN
  # --max-concurrency por invocación, así que para darle a cada fase la suya
  # hay que partir la corrida en dos (y en escenas grandes > 1000 fotos,
  # separar 2a openmvs..odm_meshing, 2b mvs_texturing y 2c odm_georeferencing+).
  # NO se pasa --optimize-disk-space durante la ejecución para preservar todos
  # los centinelas reales de ODM 3.6.2 y reanudar 100% nativo; los intermedios
  # se purgan al cerrar run_odm() con status == 0 (y depthmaps/ tras 2a).
  local label="$1" name="$2" light_conc="$3" heavy_conc="$4"; shift 4
  local logfile="outputs/logs/odm_${label}.log"
  local failure_json="outputs/logs/odm_${label}_failure.json"
  local proj_dir="processing/${name}"
  local opt_disk="${RAPTOR_OPTIMIZE_DISK:-1}"
  [[ "$opt_disk" == "1" ]] && opt_disk=1 || opt_disk=0
  local force_odm="${RAPTOR_FORCE_ODM:-0}"
  [[ "$force_odm" == "1" ]] && force_odm=1 || force_odm=0
  local ok_marker="${proj_dir}/.raptor_odm_ok"
  local sig_marker="${proj_dir}/.raptor_sig"
  local phase1_marker="${proj_dir}/.raptor_phase1_ok"
  local purgado_marker="${proj_dir}/.raptor_purgado"
  local reused_flag="outputs/logs/.reusado_${label}"
  local attempt="${RAPTOR_ODM_ATTEMPT:-1}"
  [[ "$attempt" =~ ^[0-9]+$ ]] || attempt=1
  mkdir -p "$(dirname "$logfile")"
  rm -f "$reused_flag"
  # Preserva evidencia forense de intentos previos antes de truncar en retry;
  # en intento 1 limpia logs de intentos viejos para no contaminar _odm_stage_finished.
  if [[ "$attempt" -gt 1 && -s "$logfile" ]]; then
    local prev_attempt=$((attempt - 1))
    cp -f "$logfile" "outputs/logs/odm_${label}.attempt${prev_attempt}.log" 2>/dev/null || true
  elif [[ "$attempt" -eq 1 ]]; then
    rm -f "$failure_json" "outputs/logs/odm_${label}.attempt"*.log
  fi
  : > "$logfile"

  local fast_ortho=0 needs_dsm=0 needs_dtm=0 has_user_cameras=0 skip_3dmodel=0 use_3dmesh=0 has_mesh_size=0 a
  for a in "$@"; do
    [[ "$a" == "--fast-orthophoto" ]] && fast_ortho=1
    [[ "$a" == "--dsm" ]] && needs_dsm=1
    [[ "$a" == "--dtm" ]] && needs_dtm=1
    [[ "$a" == "--cameras" || "$a" == --cameras=* ]] && has_user_cameras=1
    [[ "$a" == "--skip-3dmodel" ]] && skip_3dmodel=1
    [[ "$a" == "--use-3dmesh" ]] && use_3dmesh=1
    [[ "$a" == "--mesh-size" || "$a" == --mesh-size=* ]] && has_mesh_size=1
  done

  local seed_file="${proj_dir}/.raptor_camera_seed.json"
  local seed_used_marker="${proj_dir}/.raptor_camseed_used"
  local seed_cfg="${RAPTOR_CAMERA_SEED:-1}"
  seed_cfg="${seed_cfg//[[:space:]]/}"
  seed_cfg="${seed_cfg,,}"
  local current_camseed="none"
  if [[ "$seed_cfg" != "0" && "$seed_cfg" != "false" && "$seed_cfg" != "no" && "$seed_cfg" != "off" \
     && "$has_user_cameras" -eq 0 && -s "$seed_file" ]]; then
    current_camseed="$(sha1sum "$seed_file" 2>/dev/null | awk '{print $1}')"
    [[ -n "$current_camseed" ]] || current_camseed="none"
  fi

  local gcp_file="${proj_dir}/gcp_list.txt"
  local gcp_meta_file="${proj_dir}/.raptor_gcp_meta.json"
  local gcp_used_marker="${proj_dir}/.raptor_gcp_used"
  local gcp_used_json="${proj_dir}/.raptor_gcp_used.json"
  local current_gcp="none"
  if [[ -f "$gcp_file" ]]; then
    current_gcp="$(sha1sum "$gcp_file" 2>/dev/null | awk '{print $1}')"
    [[ -n "$current_gcp" ]] || current_gcp="none"
  fi

  local firma
  firma="$(_firma_proyecto_odm "$proj_dir" "$@")"

  if [[ "$opt_disk" -eq 1 && "$force_odm" -eq 0 && -f "$ok_marker" ]]; then
    local firma_ok
    firma_ok="$(cat "$ok_marker" 2>/dev/null || true)"
    if [[ "$firma" == "$firma_ok" \
       && ( -s "${proj_dir}/opensfm/reconstruction.json" || -f "${proj_dir}/opensfm/split_done.txt" ) \
       && -s "${proj_dir}/odm_orthophoto/odm_orthophoto.tif" \
       && -s "${proj_dir}/odm_georeferencing/odm_georeferenced_model.laz" \
       && ( "$needs_dsm" -eq 0 || -s "${proj_dir}/odm_dem/dsm.tif" ) \
       && ( "$needs_dtm" -eq 0 || -s "${proj_dir}/odm_dem/dtm.tif" ) ]]; then
      printf '%s\n' "$firma" > "$sig_marker" || return 1
      if [[ ! -f "${proj_dir}/images.json" && -f "${proj_dir}/.raptor_images.json.bak" ]]; then
        cp -f "${proj_dir}/.raptor_images.json.bak" "${proj_dir}/images.json"
      fi
      if [[ -f "$gcp_file" && -f "$gcp_meta_file" ]]; then
        cp -f "$gcp_meta_file" "${gcp_used_json}.tmp.$$" && mv -f "${gcp_used_json}.tmp.$$" "$gcp_used_json" || return 1
      elif [[ ! -f "$gcp_file" ]]; then
        rm -f "$gcp_used_marker" "$gcp_used_json" || return 1
      fi
      echo "♻  ODM (${label}): firma y artefactos íntegros — reusando ${proj_dir} (RAPTOR_FORCE_ODM=1 para forzar)" \
        | tee -a "$logfile"
      rm -f "outputs/logs/odm_${label}_substages.json" "$failure_json"
      touch "$reused_flag"
      return 0
    fi
  fi

  local prev_camseed="none"
  if [[ -f "$seed_used_marker" ]]; then
    prev_camseed="$(cat "$seed_used_marker" 2>/dev/null || echo none)"
  elif [[ -d "${proj_dir}/opensfm" && "$current_camseed" != "none" ]]; then
    prev_camseed="legacy_unseeded"
  fi

  local prev_gcp="none"
  if [[ -f "$gcp_used_marker" ]]; then
    prev_gcp="$(cat "$gcp_used_marker" 2>/dev/null || echo none)"
  elif [[ -f "$gcp_used_json" || -f "${proj_dir}/odm_georeferencing/gcp_list_utm.txt" || -f "${proj_dir}/opensfm/gcp_list.txt" ]]; then
    prev_gcp="legacy_gcp"
  fi

  local phase1_mismatch=0
  if [[ -f "$phase1_marker" ]]; then
    local phase1_firma
    phase1_firma="$(cat "$phase1_marker" 2>/dev/null || true)"
    [[ "$phase1_firma" != "$firma" ]] && phase1_mismatch=1
  fi

  local has_prev_artifacts=0 _art
  if [[ -d "$proj_dir" ]]; then
    for _art in \
      "$ok_marker" "$phase1_marker" "$sig_marker" \
      "${proj_dir}/.raptor_images.json.bak" \
      "${proj_dir}/options.json" "${proj_dir}/images.json" \
      "${proj_dir}/img_list.txt" "${proj_dir}/cameras.json" \
      "${proj_dir}/opensfm" "${proj_dir}/openmvs" \
      "${proj_dir}/odm_filterpoints" "${proj_dir}/odm_meshing" \
      "${proj_dir}/odm_texturing" "${proj_dir}/odm_texturing_25d" \
      "${proj_dir}/odm_georeferencing" "${proj_dir}/odm_orthophoto" \
      "${proj_dir}/odm_dem" "${proj_dir}/odm_report" \
      "${proj_dir}/entwine_pointcloud" "${proj_dir}/submodels"; do
      if [[ -e "$_art" || -L "$_art" ]]; then
        has_prev_artifacts=1
        break
      fi
    done
    if [[ "$has_prev_artifacts" -eq 0 ]] && compgen -G "${proj_dir}/.raptor_stage_done_*" >/dev/null 2>&1; then
      has_prev_artifacts=1
    fi
  fi

  local sig_mismatch=0
  if [[ "$has_prev_artifacts" -eq 1 ]]; then
    local prev_sig=""
    [[ -f "$sig_marker" ]] && prev_sig="$(cat "$sig_marker" 2>/dev/null || true)"
    [[ "$prev_sig" != "$firma" ]] && sig_mismatch=1
  fi

  if [[ -d "$proj_dir" && ( "$force_odm" -eq 1 || -f "$ok_marker" || -f "$purgado_marker" || -L "$purgado_marker" || "$current_camseed" != "$prev_camseed" || "$current_gcp" != "$prev_gcp" || "$phase1_mismatch" -eq 1 || "$sig_mismatch" -eq 1 ) ]]; then
    if [[ "$current_camseed" != "$prev_camseed" && -d "${proj_dir}/opensfm" ]]; then
      echo "📷 Semilla intrínseca cambió (${prev_camseed:0:8} → ${current_camseed:0:8}) — limpiando proyecto previo en ${proj_dir}" | tee -a "$logfile"
    fi
    if [[ "$current_gcp" != "$prev_gcp" && -d "${proj_dir}/opensfm" ]]; then
      echo "📍 Configuración GCP cambió (${prev_gcp:0:8} → ${current_gcp:0:8}) — limpiando proyecto previo en ${proj_dir}" | tee -a "$logfile"
    fi
    if [[ "$phase1_mismatch" -eq 1 ]]; then
      echo "♻  ODM (${label}): firma cambió respecto a .raptor_phase1_ok — limpiando proyecto previo en ${proj_dir}" | tee -a "$logfile"
    elif [[ "$sig_mismatch" -eq 1 ]]; then
      echo "♻  ODM (${label}): firma previa ausente o distinta (.raptor_sig) — limpiando proyecto previo en ${proj_dir}" | tee -a "$logfile"
    fi
    # Garantiza .raptor_purgado en disco antes de borrar artefactos y solo lo
    # remueve al final: si la purga se interrumpe a mitad, la siguiente corrida
    # la reintenta aunque .raptor_odm_ok ya se haya borrado o RAPTOR_FORCE_ODM=0.
    # No dependemos de set -e: run_odm se invoca dentro de `if ( run_odm ... )`,
    # donde Bash desactiva errexit.
    if [[ -L "$purgado_marker" && ! -e "$purgado_marker" ]]; then
      rm -f "$purgado_marker" || return 1
    fi
    [[ -e "$purgado_marker" ]] || touch "$purgado_marker" || return 1
    rm -rf "$ok_marker" "$phase1_marker" "$sig_marker" "$seed_used_marker" \
           "${proj_dir}/.raptor_keep_3dmodel" \
           "${proj_dir}"/.raptor_stage_done_* \
           "${proj_dir}/.raptor_images.json.bak" \
           "${proj_dir}/options.json" \
           "${proj_dir}/images.json" "${proj_dir}/img_list.txt" "${proj_dir}/cameras.json" \
           "${proj_dir}/opensfm" "${proj_dir}/openmvs" \
           "${proj_dir}/odm_filterpoints" "${proj_dir}/odm_meshing" \
           "${proj_dir}/odm_texturing" "${proj_dir}/odm_texturing_25d" \
           "${proj_dir}/odm_georeferencing" "${proj_dir}/odm_orthophoto" \
           "${proj_dir}/odm_dem" "${proj_dir}/odm_report" \
           "${proj_dir}/entwine_pointcloud" "${proj_dir}/submodels" \
      || { echo "❌ Purga incompleta en ${proj_dir}" | tee -a "$logfile" || true; return 1; }
    rm -f "$gcp_used_marker" "$gcp_used_json" || return 1
    rm -rf "$purgado_marker" || return 1
  fi
  mkdir -p "$proj_dir" || return 1
  printf '%s\n' "$firma" > "$sig_marker" || return 1
  printf '%s\n' "$current_camseed" > "$seed_used_marker" || return 1
  if [[ "$current_gcp" != "none" ]]; then
    printf '%s\n' "$current_gcp" > "$gcp_used_marker" || return 1
    if [[ -f "$gcp_meta_file" ]]; then
      cp -f "$gcp_meta_file" "${gcp_used_json}.tmp.$$" && mv -f "${gcp_used_json}.tmp.$$" "$gcp_used_json" || return 1
    else
      local _gcp_sha256
      _gcp_sha256="$(sha256sum "$gcp_file" 2>/dev/null | awk '{print $1}')"
      printf '{"schema": 1, "sensor": "%s", "applied": true, "vertical_datum": "unspecified", "sha256": "%s"}\n' \
        "$label" "${_gcp_sha256:-$current_gcp}" > "${gcp_used_json}.tmp.$$" \
        && mv -f "${gcp_used_json}.tmp.$$" "$gcp_used_json" || return 1
    fi
  else
    rm -f "$gcp_used_marker" "$gcp_used_json"
  fi

  # Conteo de fotos para protección de RAM/concurrencia en mvs_texturing (texrecon)
  # en escenas grandes (> RAPTOR_LARGE_SCENE_PHOTOS, default 1000).
  local photo_count=0
  if [[ -d "${proj_dir}/images" ]]; then
    photo_count="$(find -L "${proj_dir}/images" -maxdepth 1 -type f \
      \( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.tif' -o -iname '*.tiff' -o -iname '*.png' \) \
      2>/dev/null | wc -l | tr -d '[:space:]')"
    [[ "$photo_count" =~ ^[0-9]+$ ]] || photo_count=0
  fi
  local large_scene_thresh="${RAPTOR_LARGE_SCENE_PHOTOS:-1000}"
  [[ "$large_scene_thresh" =~ ^[0-9]+$ ]] || large_scene_thresh=1000
  local is_large_scene=0
  [[ "$fast_ortho" -eq 0 && "$photo_count" -gt "$large_scene_thresh" ]] && is_large_scene=1

  # Por defecto (RAPTOR_BUILD_3DMODEL=0), toda corrida GIS 2.5D pasa
  # --skip-3dmodel (0% pérdida en ortofoto, DSM, DTM y COPC).
  # Opt-in explícito: RAPTOR_BUILD_3DMODEL=1 (o --use-3dmesh, o compatibilidad
  # 57fd410 RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0 con RAPTOR_BUILD_3DMODEL sin definir)
  # habilita malla 3D texturizada con techo --mesh-size 200000 si no se fijó.
  # En escenas grandes (> 1000 fotos), RAPTOR_SKIP_3DMODEL_LARGE_SCENE=1 (default)
  # sigue protegiendo incluso si RAPTOR_BUILD_3DMODEL=1 (salvo --use-3dmesh).
  local skip_3d_flag=() mesh_size_flag=()
  local build_3d_raw="${RAPTOR_BUILD_3DMODEL:-}"
  build_3d_raw="${build_3d_raw//[[:space:]]/}"; build_3d_raw="${build_3d_raw,,}"
  local skip_3d_large="${RAPTOR_SKIP_3DMODEL_LARGE_SCENE:-1}"
  skip_3d_large="${skip_3d_large//[[:space:]]/}"; skip_3d_large="${skip_3d_large,,}"
  local skip_3d_large_off=0
  if [[ "$skip_3d_large" == "0" || "$skip_3d_large" == "false" || "$skip_3d_large" == "no" || "$skip_3d_large" == "off" ]]; then
    skip_3d_large_off=1
  fi
  local want_3d=0
  if [[ "$use_3dmesh" -eq 1 ]]; then
    want_3d=1
  elif [[ "$build_3d_raw" == "1" || "$build_3d_raw" == "true" || "$build_3d_raw" == "yes" || "$build_3d_raw" == "on" ]]; then
    want_3d=1
  elif [[ -z "$build_3d_raw" && -n "${RAPTOR_SKIP_3DMODEL_LARGE_SCENE:-}" && "$skip_3d_large_off" -eq 1 ]]; then
    want_3d=1
  fi

  if [[ "$use_3dmesh" -eq 1 ]]; then
    skip_3dmodel=0
  elif [[ "$skip_3dmodel" -eq 1 ]]; then
    : # --skip-3dmodel ya viene en "$@" (p. ej. desde _odm_args)
  elif [[ "$want_3d" -eq 0 ]]; then
    skip_3dmodel=1
    skip_3d_flag=(--skip-3dmodel)
  elif [[ "$is_large_scene" -eq 1 && "$skip_3d_large_off" -eq 0 ]]; then
    skip_3dmodel=1
    skip_3d_flag=(--skip-3dmodel)
    echo "🛡  ODM (${label}): escena grande (${photo_count} fotos > ${large_scene_thresh}) — aplicando --skip-3dmodel pese a RAPTOR_BUILD_3DMODEL=1 (fija RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0 para forzar malla 3D)" | tee -a "$logfile"
  fi
  if [[ "$skip_3dmodel" -eq 0 && "$fast_ortho" -eq 0 && "$has_mesh_size" -eq 0 ]]; then
    mesh_size_flag=(--mesh-size 200000)
  fi

  local tex_conc="$heavy_conc"
  if [[ "$is_large_scene" -eq 1 ]]; then
    local sensor_mp="${RAPTOR_SENSOR_MP:-}"
    if [[ -z "$sensor_mp" ]]; then
      if declare -F _odm_mp >/dev/null 2>&1; then
        sensor_mp="$(_odm_mp "$label" 2>/dev/null || echo 12.3)"
      else
        case "$label" in
          thermal) sensor_mp="0.33" ;;
          multispectral|dband) sensor_mp="5.0" ;;
          *) sensor_mp="12.3" ;;
        esac
      fi
    fi
    local _hw_script="scripts/hardware.py"
    [[ -f "$_hw_script" ]] || _hw_script="/app/scripts/hardware.py"
    local _tc_out=""
    if [[ -f "$_hw_script" ]]; then
      _tc_out="$(python3 "$_hw_script" texturing-conc "$sensor_mp" "$photo_count" "$heavy_conc" </dev/null 2>/dev/null || true)"
    fi
    if [[ "$_tc_out" =~ ^[0-9]+$ && "$_tc_out" -ge 1 ]]; then
      tex_conc="$_tc_out"
    elif [[ -n "${RAPTOR_TEXTURING_CONCURRENCY:-}" && "${RAPTOR_TEXTURING_CONCURRENCY}" =~ ^[0-9]+$ && "${RAPTOR_TEXTURING_CONCURRENCY}" -ge 1 ]]; then
      tex_conc="${RAPTOR_TEXTURING_CONCURRENCY}"
    elif [[ "$heavy_conc" -gt 1 ]]; then
      if [[ "$photo_count" -gt 1500 ]]; then
        tex_conc=1
      elif [[ "$heavy_conc" -gt 2 ]]; then
        tex_conc=2
      fi
    fi
  fi
  case "${RAPTOR_ODM_RETRY_SIGNAL:-}" in
    137|143|SIGKILL|SIGTERM)
      if [[ "$tex_conc" -gt 1 ]]; then
        tex_conc=$(( tex_conc / 2 ))
        [[ "$tex_conc" -lt 1 ]] && tex_conc=1
      fi
      ;;
  esac
  [[ "$tex_conc" -gt "$heavy_conc" ]] && tex_conc="$heavy_conc"
  [[ "$tex_conc" -lt 1 ]] && tex_conc=1

  # Detección stage-aware estrictamente bajo firma verificada (.raptor_sig == firma):
  # solo salta Fase 1 cuando .raptor_phase1_ok coincide con firma (o en 1-pass
  # --fast-orthophoto cuando el intento previo del mismo vuelo registró Finished opensfm stage).
  local has_gcp=0
  [[ "$current_gcp" != "none" ]] && has_gcp=1

  # Split-merge opt-in seguro (RAPTOR_ODM_SPLIT > 0 y photo_count > split_val).
  # Default 0: evita issue #2034 (merge single-thread) y conserva resume 2a/2b/2c.
  # Guarda GCP fail-safe: splitmerge.py descarta gcp_list.txt en submodelos con
  # < 3 GCPs visibles; se desactiva automáticamente ante GCP salvo opt-in explícito.
  local split_val="${RAPTOR_ODM_SPLIT:-0}"
  split_val="${split_val//[[:space:]]/}"
  [[ "$split_val" =~ ^[0-9]+$ ]] || split_val=0
  local split_overlap="${RAPTOR_ODM_SPLIT_OVERLAP:-150}"
  split_overlap="${split_overlap//[[:space:]]/}"
  [[ "$split_overlap" =~ ^[0-9]+$ ]] || split_overlap=150
  local split_allow_gcp_raw="${RAPTOR_ODM_SPLIT_ALLOW_GCP:-0}"
  split_allow_gcp_raw="${split_allow_gcp_raw//[[:space:]]/}"; split_allow_gcp_raw="${split_allow_gcp_raw,,}"
  local split_allow_gcp=0
  if [[ "$split_allow_gcp_raw" == "1" || "$split_allow_gcp_raw" == "true" || "$split_allow_gcp_raw" == "yes" || "$split_allow_gcp_raw" == "on" ]]; then
    split_allow_gcp=1
  fi
  local merge_skip_blend_raw="${RAPTOR_MERGE_SKIP_BLENDING:-0}"
  merge_skip_blend_raw="${merge_skip_blend_raw//[[:space:]]/}"; merge_skip_blend_raw="${merge_skip_blend_raw,,}"
  local use_split=0
  local split_flags=()
  if [[ "$split_val" -gt 0 && "$photo_count" -gt "$split_val" ]]; then
    if [[ "$has_gcp" -eq 1 && "$split_allow_gcp" -eq 0 ]]; then
      echo "⚠  ODM (${label}): --split ${split_val} desactivado automáticamente porque hay GCPs activos — splitmerge.py descarta gcp_list.txt en submodelos con < 3 GCPs visibles (usa RAPTOR_ODM_SPLIT_ALLOW_GCP=1 solo si cada submodelo tiene >= 3 GCPs)." | tee -a "$logfile"
    else
      use_split=1
      split_flags=(--split "$split_val" --split-overlap "$split_overlap")
      if [[ "$merge_skip_blend_raw" == "1" || "$merge_skip_blend_raw" == "true" || "$merge_skip_blend_raw" == "yes" || "$merge_skip_blend_raw" == "on" ]]; then
        split_flags+=(--merge-skip-blending)
      fi
    fi
  fi

  local phase1_intact=0
  if [[ "$use_split" -eq 0 && -s "${proj_dir}/opensfm/reconstruction.json" ]]; then
    if [[ -f "$phase1_marker" && "$(cat "$phase1_marker" 2>/dev/null || true)" == "$firma" ]]; then
      phase1_intact=1
    elif _odm_stage_finished "opensfm" "$logfile" "$proj_dir"; then
      phase1_intact=1
    fi
  fi

  local resume_stage=""
  if [[ "$phase1_intact" -eq 1 ]]; then
    resume_stage="$(_odm_detect_resume_stage "$proj_dir" "$fast_ortho" "$needs_dsm" "$needs_dtm" "$skip_3dmodel" "$use_3dmesh" "$has_gcp" "$logfile")"
  fi

  local tracks="${proj_dir}/opensfm/tracks.csv"
  if [[ "$resume_stage" == "needs_undistort" ]]; then
    local tracks_sz=0
    [[ -f "$tracks" ]] && tracks_sz="$(wc -c < "$tracks" 2>/dev/null || echo 0)"
    if [[ "$tracks_sz" -le 10 ]]; then
      rm -rf "${proj_dir}/opensfm"
    elif [[ -d "${proj_dir}/opensfm/undistorted" ]]; then
      rm -f "${proj_dir}/opensfm/undistorted/"*_done.txt
    fi
    resume_stage=""
  elif [[ -z "$resume_stage" && -f "${proj_dir}/opensfm/reconstruction.json" ]]; then
    local tracks_sz=0
    [[ -f "$tracks" ]] && tracks_sz="$(wc -c < "$tracks" 2>/dev/null || echo 0)"
    if [[ "$tracks_sz" -le 10 ]]; then
      rm -rf "${proj_dir}/opensfm"
    elif [[ "$fast_ortho" -eq 0 && -d "${proj_dir}/opensfm" ]]; then
      if [[ ! -s "${proj_dir}/opensfm/undistorted/tracks.csv" \
         || ! -d "${proj_dir}/opensfm/undistorted/images" \
         || -z "$(ls -A "${proj_dir}/opensfm/undistorted/images" 2>/dev/null || true)" ]]; then
        rm -f "${proj_dir}/opensfm/undistorted/"*_done.txt
      fi
    fi
  fi

  # Si no hay etapa de reanudación certificada (resume_stage vacío), purga
  # artefactos aguas abajo huérfanos para impedir mezclar etapas viejas o
  # truncadas (p. ej. relanzar --fast-orthophoto con attempt=1 tras un fallo).
  # Conserva opensfm/ intacto cuando opensfm/reconstruction.json sigue válido.
  if [[ -z "$resume_stage" ]]; then
    local _missing_recon=0
    [[ ! -s "${proj_dir}/opensfm/reconstruction.json" ]] && _missing_recon=1
    local _orphan _found_orphan=0
    for _orphan in \
      "${proj_dir}/openmvs" \
      "${proj_dir}/odm_filterpoints" "${proj_dir}/odm_meshing" \
      "${proj_dir}/odm_texturing" "${proj_dir}/odm_texturing_25d" \
      "${proj_dir}/odm_georeferencing" "${proj_dir}/odm_dem" \
      "${proj_dir}/odm_orthophoto" "${proj_dir}/odm_report" \
      "${proj_dir}/entwine_pointcloud"; do
      if [[ -e "$_orphan" || -L "$_orphan" ]]; then
        _found_orphan=1
        break
      fi
    done
    if [[ "$_found_orphan" -eq 0 ]] && compgen -G "${proj_dir}/.raptor_stage_done_*" >/dev/null 2>&1; then
      _found_orphan=1
    fi
    if [[ "$_missing_recon" -eq 1 && ( -e "${proj_dir}/cameras.json" || -L "${proj_dir}/cameras.json" || -f "$phase1_marker" ) ]]; then
      _found_orphan=1
    fi
    if [[ "$_found_orphan" -eq 1 ]]; then
      if [[ "$_missing_recon" -eq 1 ]]; then
        echo "🧹 ODM (${label}): purgando artefactos aguas abajo huérfanos sin opensfm/reconstruction.json" | tee -a "$logfile"
        rm -rf "$phase1_marker" "${proj_dir}/cameras.json"
      else
        echo "🧹 ODM (${label}): purgando artefactos aguas abajo huérfanos sin etapa de reanudación certificada" | tee -a "$logfile"
      fi
      rm -rf "${proj_dir}"/.raptor_stage_done_* \
             "${proj_dir}/openmvs" \
             "${proj_dir}/odm_filterpoints" "${proj_dir}/odm_meshing" \
             "${proj_dir}/odm_texturing" "${proj_dir}/odm_texturing_25d" \
             "${proj_dir}/odm_georeferencing" "${proj_dir}/odm_dem" \
             "${proj_dir}/odm_orthophoto" "${proj_dir}/odm_report" \
             "${proj_dir}/entwine_pointcloud"
    fi
  fi

  local cam_flag=() gcp_flags=()
  [[ "$current_camseed" != "none" ]] && cam_flag=(--cameras "$(pwd)/${seed_file}")
  [[ "$current_gcp" != "none" ]] && gcp_flags=(--gcp "$(pwd)/${gcp_file}" --force-gps)

  set +e
  local status=0
  local last_stage="opensfm"
  if [[ "$use_split" -eq 1 ]]; then
    # Split-merge (ODMSplitStage -> ODMMergeStage) es incompatible con
    # --end-with opensfm / --rerun-from openmvs en el grafo de ODM 3.6.2:
    # se invoca en pasada única con concurrencia CPU/RAM segura ($heavy_conc).
    rm -f "${proj_dir}/options.json"
    last_stage="split"
    echo "🔀 ODM (${label}): split-merge activo (${photo_count} fotos > ${split_val}, overlap=${split_overlap}m) — pasada única con ${heavy_conc} hilos" | tee -a "$logfile"
    _odm_invocar "$name" "$heavy_conc" "$logfile" "$label" "" "$@" \
      ${split_flags[@]+"${split_flags[@]}"} \
      ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} \
      ${mesh_size_flag[@]+"${mesh_size_flag[@]}"} \
      ${cam_flag[@]+"${cam_flag[@]}"} \
      ${gcp_flags[@]+"${gcp_flags[@]}"}
    status=$?
    if [[ $status -eq 0 && ! -s "${proj_dir}/opensfm/reconstruction.json" ]]; then
      echo "⚠  ODM (${label}): modo --split completó sin opensfm/reconstruction.json en la raíz del proyecto — el recorte por casco (trim_low_overlap_edges) y la métrica '% fotos reconstruidas' de compute_flight_quality quedan degradados/no disponibles para este sensor." | tee -a "$logfile"
    fi
  elif [[ "$has_gcp" -eq 0 && "$fast_ortho" -eq 1 && -z "$resume_stage" ]]; then
    # Elimina options.json antes de invocar ODM: solo lo lee run.py:find_rerun_stage()
    # y ODM 3.6.2 muta args.cameras con *_prior, lo que dispararía cameras [changed] -> rmtree(opensfm).
    rm -f "${proj_dir}/options.json"
    last_stage="opensfm"
    _odm_invocar "$name" "$light_conc" "$logfile" "$label" "" "$@" ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} ${cam_flag[@]+"${cam_flag[@]}"}
    status=$?
    if [[ $status -eq 0 && "$current_camseed" != "none" ]]; then
      _verificar_semilla_camara "$proj_dir" "$seed_file" "$logfile"
    fi
  else
    local phase2_start=""
    local filter_resume=""
    if [[ -n "$resume_stage" ]]; then
      phase2_start="$resume_stage"
      filter_resume="$resume_stage"
      echo "♻  ODM (${label}): reanudando desde etapa '${phase2_start}' sin re-ejecutar OpenSfM" | tee -a "$logfile"
    else
      # Fase 1 (--end-with opensfm) SIN --optimize-disk-space.
      # Con GCP activo (M6) omite --skip-report en Fase 1 para generar stats/ground_control_points.json.
      local args_phase1=()
      if [[ "$has_gcp" -eq 1 ]]; then
        for a in "$@"; do
          [[ "$a" == "--skip-report" ]] && continue
          args_phase1+=("$a")
        done
      else
        args_phase1=("$@")
      fi
      rm -f "${proj_dir}/options.json" "${proj_dir}/.raptor_stage_done_opensfm"
      last_stage="opensfm"
      _odm_invocar "$name" "$light_conc" "$logfile" "$label" "" ${args_phase1[@]+"${args_phase1[@]}"} ${cam_flag[@]+"${cam_flag[@]}"} ${gcp_flags[@]+"${gcp_flags[@]}"} --end-with opensfm
      status=$?
      if [[ $status -eq 0 ]]; then
        if [[ "$current_camseed" != "none" ]]; then
          _verificar_semilla_camara "$proj_dir" "$seed_file" "$logfile"
        fi
        printf '%s\n' "$firma" > "$phase1_marker"
        touch "${proj_dir}/.raptor_stage_done_opensfm"
        if [[ "$fast_ortho" -eq 1 && "$has_gcp" -eq 1 ]]; then
          phase2_start="odm_georeferencing"
          filter_resume="odm_filterpoints"
        else
          phase2_start="openmvs"
          filter_resume="openmvs"
        fi
      fi
    fi

    if [[ $status -eq 0 && -n "$phase2_start" ]]; then
      if [[ "$fast_ortho" -eq 1 ]]; then
        rm -f "${proj_dir}/options.json"
        last_stage="$phase2_start"
        _odm_invocar "$name" "$light_conc" "$logfile" "$label" "$filter_resume" "$@" ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} ${cam_flag[@]+"${cam_flag[@]}"} ${gcp_flags[@]+"${gcp_flags[@]}"} --rerun-from "$phase2_start"
        status=$?
      elif [[ "$is_large_scene" -eq 1 ]]; then
        echo "🛡  ODM (${label}): escena grande (${photo_count} fotos > ${large_scene_thresh}) — Fase 2 desde '${phase2_start}' (densa/post=${heavy_conc} hilos, mvs_texturing=${tex_conc} hilo(s) CPU/RAM$([[ "$skip_3dmodel" -eq 1 ]] && echo ', --skip-3dmodel'))" | tee -a "$logfile"
        if [[ "$phase2_start" == "openmvs" || "$phase2_start" == "odm_filterpoints" || "$phase2_start" == "odm_meshing" ]]; then
          rm -f "${proj_dir}/options.json" \
                "${proj_dir}/.raptor_stage_done_odm_meshing" \
                "${proj_dir}/.raptor_stage_done_mvs_texturing"
          [[ "$phase2_start" == "openmvs" ]] && rm -f "${proj_dir}/.raptor_stage_done_openmvs" "${proj_dir}/.raptor_stage_done_odm_filterpoints"
          [[ "$phase2_start" == "odm_filterpoints" ]] && rm -f "${proj_dir}/.raptor_stage_done_odm_filterpoints"
          last_stage="$phase2_start"
          _odm_invocar "$name" "$heavy_conc" "$logfile" "$label" "$filter_resume" "$@" ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} ${mesh_size_flag[@]+"${mesh_size_flag[@]}"} ${cam_flag[@]+"${cam_flag[@]}"} ${gcp_flags[@]+"${gcp_flags[@]}"} --rerun-from "$phase2_start" --end-with odm_meshing
          status=$?
          if [[ $status -eq 0 ]]; then
            touch "${proj_dir}/.raptor_stage_done_openmvs" \
                  "${proj_dir}/.raptor_stage_done_odm_filterpoints" \
                  "${proj_dir}/.raptor_stage_done_odm_meshing"
            if [[ "$opt_disk" -eq 1 ]]; then
              rm -rf "${proj_dir}/opensfm/undistorted/openmvs/depthmaps" \
                     "${proj_dir}/opensfm/undistorted/openmvs/scene_dense.mvs" \
                     "${proj_dir}/opensfm/undistorted/openmvs/scene_dense.ply"
            fi
            phase2_start="mvs_texturing"
          fi
        fi
        if [[ $status -eq 0 && "$phase2_start" == "mvs_texturing" ]]; then
          rm -f "${proj_dir}/options.json" "${proj_dir}/.raptor_stage_done_mvs_texturing"
          last_stage="mvs_texturing"
          _odm_invocar "$name" "$tex_conc" "$logfile" "$label" mvs_texturing "$@" ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} ${mesh_size_flag[@]+"${mesh_size_flag[@]}"} ${cam_flag[@]+"${cam_flag[@]}"} ${gcp_flags[@]+"${gcp_flags[@]}"} --rerun-from mvs_texturing --end-with mvs_texturing
          status=$?
          if [[ $status -eq 0 ]]; then
            touch "${proj_dir}/.raptor_stage_done_mvs_texturing"
            phase2_start="odm_georeferencing"
          fi
        fi
        if [[ $status -eq 0 ]]; then
          rm -f "${proj_dir}/options.json"
          last_stage="$phase2_start"
          _odm_invocar "$name" "$heavy_conc" "$logfile" "$label" "$phase2_start" "$@" ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} ${mesh_size_flag[@]+"${mesh_size_flag[@]}"} ${cam_flag[@]+"${cam_flag[@]}"} ${gcp_flags[@]+"${gcp_flags[@]}"} --rerun-from "$phase2_start"
          status=$?
        fi
      else
        rm -f "${proj_dir}/options.json"
        last_stage="$phase2_start"
        _odm_invocar "$name" "$heavy_conc" "$logfile" "$label" "$filter_resume" "$@" ${skip_3d_flag[@]+"${skip_3d_flag[@]}"} ${mesh_size_flag[@]+"${mesh_size_flag[@]}"} ${cam_flag[@]+"${cam_flag[@]}"} ${gcp_flags[@]+"${gcp_flags[@]}"} --rerun-from "$phase2_start"
        status=$?
      fi
    fi
  fi
  set -e
  if [[ $status -ne 0 ]]; then
    local sig_name="null" sig_label="none" likely_oom="false" detected_stage="$last_stage"
    if [[ $status -eq 137 ]]; then
      sig_name='"SIGKILL"'; sig_label="SIGKILL"; likely_oom="true"
    elif [[ $status -eq 143 ]]; then
      sig_name='"SIGTERM"'; sig_label="SIGTERM"; likely_oom="true"
    elif [[ $status -gt 128 ]]; then
      local _sig_num=$((status - 128))
      sig_label="SIG${_sig_num}"
      case "$_sig_num" in
        2)  sig_label="SIGINT" ;;
        6)  sig_label="SIGABRT" ;;
        9)  sig_label="SIGKILL"; likely_oom="true" ;;
        11) sig_label="SIGSEGV" ;;
        15) sig_label="SIGTERM"; likely_oom="true" ;;
      esac
      sig_name="\"${sig_label}\""
    elif [[ $status -eq 1 && -s "$logfile" ]]; then
      # /code/opendm/system.py atrapa SIGTERM/SIGINT y sale con os._exit(1), o
      # ODM propaga exit 1 tras registrar la muerte por señal/OOM de un subproceso.
      local _tail_log
      _tail_log="$(tail -n 200 "$logfile" 2>/dev/null || true)"
      if printf '%s\n' "$_tail_log" | grep -Eq 'Child returned 137|Child was terminated by signal 9'; then
        sig_name='"SIGKILL"'; sig_label="SIGKILL"; likely_oom="true"
      elif printf '%s\n' "$_tail_log" | grep -Eq 'Child returned 143|Child was terminated by signal 15|Caught TERM/INT signal|Sending TERM signal|Terminated'; then
        sig_name='"SIGTERM"'; sig_label="SIGTERM"; likely_oom="true"
      fi
      if printf '%s\n' "$_tail_log" | grep -Eqi 'ran out of memory'; then
        likely_oom="true"
      fi
    fi
    if [[ -s "$logfile" ]]; then
      local _log_stage
      _log_stage="$(LC_ALL=C awk 'match($0, /Running [A-Za-z0-9_]+ stage/) { s=substr($0, RSTART+8, RLENGTH-14) } END { if (s != "") print s }' "$logfile" 2>/dev/null || true)"
      [[ -n "$_log_stage" ]] && detected_stage="$_log_stage"
    fi
    local mem_total_gb="null" mem_avail_gb="null" swap_total_gb="null" swap_free_gb="null" loadavg_str=""
    if [[ -r /proc/meminfo ]]; then
      local _mi
      _mi="$(LC_ALL=C awk '
        /^MemTotal:/     { mt = $2 / 1048576 }
        /^MemAvailable:/ { ma = $2 / 1048576 }
        /^SwapTotal:/    { st = $2 / 1048576 }
        /^SwapFree:/     { sf = $2 / 1048576 }
        END { printf "%.2f %.2f %.2f %.2f\n", mt+0, ma+0, st+0, sf+0 }
      ' /proc/meminfo 2>/dev/null || true)"
      if [[ -n "$_mi" ]]; then
        read -r mem_total_gb mem_avail_gb swap_total_gb swap_free_gb <<< "$_mi"
      fi
    fi
    if [[ -r /proc/loadavg ]]; then
      loadavg_str="$(LC_ALL=C awk '{print $1, $2, $3}' /proc/loadavg 2>/dev/null || true)"
    fi
    local fail_ts
    fail_ts="$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "")"
    local fail_tmp="${failure_json}.tmp.$$"
    printf '{\n  "sensor": "%s",\n  "exit_code": %d,\n  "signal": %s,\n  "likely_oom": %s,\n  "stage": "%s",\n  "attempt": %d,\n  "mem_snapshot": "post_failure",\n  "mem_total_gb": %s,\n  "mem_available_gb": %s,\n  "swap_total_gb": %s,\n  "swap_free_gb": %s,\n  "loadavg": "%s",\n  "timestamp": "%s"\n}\n' \
      "$label" "$status" "$sig_name" "$likely_oom" "$detected_stage" "$attempt" \
      "$mem_total_gb" "$mem_avail_gb" "$swap_total_gb" "$swap_free_gb" "$loadavg_str" "$fail_ts" \
      > "$fail_tmp" 2>/dev/null && mv -f "$fail_tmp" "$failure_json" 2>/dev/null || rm -f "$fail_tmp" 2>/dev/null || true
    if [[ -n "${PROGRESS_FILE:-}" ]]; then
      printf 'odm_failure\tt=%s\tsensor=%s\texit_code=%d\tsignal=%s\tlikely_oom=%s\tstage=%s\tattempt=%d\n' \
        "$(date +%s)" "$label" "$status" "$sig_label" "$likely_oom" "$detected_stage" "$attempt" \
        >> "$PROGRESS_FILE" 2>/dev/null || true
    fi
    {
      echo ""
      echo "❌ ODM (${label}) falló en etapa '${detected_stage}' (intento ${attempt}, exit ${status}, señal=${sig_label}, likely_oom=${likely_oom}). Log completo: ${logfile}"
      # 137 = 128+9 (SIGKILL) y 143 = 128+15 (SIGTERM): al proceso lo MATÓ el
      # sistema (OOM killer o earlyoom), no falló por sí solo.
      if [[ $status -eq 137 || $status -eq 143 || "$sig_label" == "SIGKILL" || "$sig_label" == "SIGTERM" ]]; then
        echo ""
        echo "   ⚠ El sistema MATÓ el proceso (señal ${sig_label}) — ODM no falló solo."
        if [[ $status -eq 143 || "$sig_label" == "SIGTERM" ]]; then
          echo "     SIGTERM suele indicar terminación por earlyoom o cancelación externa por presión de RAM."
        else
          echo "     SIGKILL suele indicar OOM killer del kernel por agotamiento de memoria."
        fi
        echo "     Snapshot memoria (post_failure): RAM libre ${mem_avail_gb}/${mem_total_gb} GB · Swap libre ${swap_free_gb}/${swap_total_gb} GB · loadavg=${loadavg_str}"
        echo "     Probá bajando la concurrencia (menos hilos = menos memoria pico):"
        echo "       docker run ... -e MAX_CONCURRENCY=4 ... raptor run"
        echo "     Si corriste con Docker Desktop/WSL, revisá también el límite de"
        echo "     memoria asignado a la VM (.wslconfig / Settings > Resources)."
      elif [[ $status -gt 128 ]]; then
        echo "   ⚠ Terminado por señal ${sig_label} ($((status - 128))). RAM libre ${mem_avail_gb}/${mem_total_gb} GB · Swap libre ${swap_free_gb}/${swap_total_gb} GB · loadavg=${loadavg_str}"
      fi
    } | tee -a "$logfile"
    echo "─── últimas 150 líneas ───"
    tail -150 "$logfile"
    exit $status
  fi
  rm -f "$failure_json"
  mkdir -p "$proj_dir"
  printf '%s\n' "$firma" > "$sig_marker"
  if [[ "$skip_3dmodel" -eq 0 ]]; then
    : > "${proj_dir}/.raptor_keep_3dmodel"
  else
    rm -f "${proj_dir}/.raptor_keep_3dmodel"
  fi
  if [[ "$opt_disk" -eq 1 ]]; then
    _odm_cleanup_intermediates "$proj_dir" "$skip_3dmodel"
    printf '%s\n' "$firma" > "$ok_marker"
    if [[ -f "${proj_dir}/images.json" ]]; then
      cp -f "${proj_dir}/images.json" "${proj_dir}/.raptor_images.json.bak"
    fi
  fi
  return 0
}

# ── Etapas: banderas + contador ────────────────────────────────────
# Qué etapas corren en ESTA misión se decide una sola vez, y esa misma
# decisión se usa dos veces: para el total de la barra de progreso y para
# ejecutar (o no) cada bloque.
DO_THERMAL=0; [[ "$RUN_THERMAL" -eq 1 ]] && DO_THERMAL=1
DO_MS=0;      [[ "$RUN_MULTISPECTRAL" -eq 1 ]] && DO_MS=1
DO_ENTREGA=0; [[ -n "${EXPORT_DIR:-}" ]] && DO_ENTREGA=1
# confidence-mask es "RGB ∩ térmico" — confidence_mask.py abre
# outputs/rgb_orthomosaic.tif sin chequear que exista, y en MODE=thermal
# (RUN_RGB=0) nunca existe. Sin este gate, toda misión solo-térmico
# terminaba en un traceback acá mismo, después de horas de ODM.
#
# Además de eso: confidence_mask.tif no lo usa NADA más en el pipeline —
# no aparece en
# coincide el nombre con un indicador de calidad de vuelo sin relación). Su
# único consumidor real es la exportación opcional a la carpeta de entrega
# (EXPORT_PRODUCTS=confidence). Calcularlo siempre que hay RGB+térmico,
# tenga o no sentido para ESTA corrida, es trabajo tirado en el caso común
# (sin entrega, o con entrega mismo pero sin pedir ese producto puntual)
# — reportado en vivo. Se gatea también contra eso.
_export_incluye() {
  local clave="$1" lista="${EXPORT_PRODUCTS:-all}"
  [[ ",${lista}," == *",all,"* || ",${lista}," == *",${clave},"* ]]
}
DO_CONFIANZA=0
if [[ "$RUN_RGB" -eq 1 && "$DO_THERMAL" -eq 1 && "$DO_ENTREGA" -eq 1 ]] && _export_incluye confidence; then
  DO_CONFIANZA=1
fi
# Reconstrucción + recorte + exportación: UNA sola etapa en el contador
# aunque adentro corran varios sensores en simultáneo (mismo criterio que ya
# usaba el recorte) — el detalle real se ve en los sub-encabezados que cada
# make target ya imprime por su cuenta.
DO_TRIM=0; [[ "$RUN_RGB" -eq 1 || "$DO_THERMAL" -eq 1 || "$DO_MS" -eq 1 || "$DO_DBAND" -eq 1 ]] && DO_TRIM=1

STAGE_FLAGS=("$DO_TRIM" "$DO_CONFIANZA" 1 1 "$DO_ENTREGA")
TOTAL_STAGES=0
for _f in "${STAGE_FLAGS[@]}"; do TOTAL_STAGES=$((TOTAL_STAGES + _f)); done

# Avanza el contador solo: ningún bloque tiene que acordarse de incrementarlo.
STAGE=0
stage_begin() {
  STAGE=$((STAGE + 1))
  pipeline_progress_start "$1" "$STAGE" "$TOTAL_STAGES"
}

# T_POST_START se setea más abajo, DESPUÉS de este bloque (ver ahí por qué):
# si se seteara acá, la etapa "post" del resumen de tiempos incluiría toda la
# reconstrucción (ver también scripts/print_timings.py).

[[ "$DO_TRIM" -eq 1 ]] && stage_begin "Preparación + reconstrucción + recorte, por sensor"

_detect_rgb_mp() {
  if [[ -n "${RGB_SENSOR_MP:-}" ]]; then
    echo "$RGB_SENSOR_MP"
    return
  fi
  if [[ -d "${SOURCE_DIR:-}" ]]; then
    local primera_foto
    primera_foto="$(find "${SOURCE_DIR}" -maxdepth 2 -type f \( -iname "*.jpg" -o -iname "*.jpeg" \) ! -iname "*_T.*" ! -iname "*_T_*" 2>/dev/null | head -n 1)"
    if [[ -n "$primera_foto" && -f "$primera_foto" ]]; then
      local mp
      mp="$(python3 -c '
import sys
try:
    from PIL import Image
    with Image.open(sys.argv[1]) as img:
        w, h = img.size
        print(f"{(w * h) / 1e6:.1f}")
except Exception:
    print("12.3")
' "$primera_foto" 2>/dev/null || echo "12.3")"
      if [[ -n "$mp" ]]; then
        echo "$mp"
        return
      fi
    fi
  fi
  echo "12.3"
}

# Megapíxeles del sensor de cada proyecto — lo que decide su footprint de
# memoria por hilo en la fase pesada (MVS / band alignment), y por lo tanto
# cuántos proyectos entran a la vez en odm_slots() (scripts/hardware.py).
_odm_mp() {
  case "$1" in
    rgb)
      local sensor_mp
      sensor_mp="$(_detect_rgb_mp)"
      local is_high_mp=0
      is_high_mp="$(python3 -c '
import sys
try:
    val = float(sys.argv[1])
    print("1" if val >= 30.0 else "0")
except Exception:
    print("0")
' "$sensor_mp" 2>/dev/null || echo 0)"

      if [[ "$is_high_mp" == "1" ]]; then
        # Sensor de alta resolución (ej. Zenmuse P1 45 MP, 8192x5460)
        # En MVS cada hilo requiere ~3.5x más RAM que en sensores de 12 MP
        if [[ "$FAST_ORTHOPHOTO_RGB" == "1" ]]; then echo 22.0; else echo 45.0; fi
      else
        if [[ "$FAST_ORTHOPHOTO_RGB" == "1" ]]; then echo 6.15; else echo 12.3; fi
      fi
      ;;
    thermal)       echo 0.33 ;;   # 640x512
    # Mismo criterio que RGB: sin etapa densa el pico de memoria por hilo cae
    # (ya no hay depthmaps a resolución nativa simultáneos).
    multispectral) if [[ "$FAST_ORTHOPHOTO_RGB" == "1" ]]; then echo 2.5; else echo 5; fi ;;
    dband)         echo 5 ;;      # cámara RGB del M3M
  esac
}
_odm_proyecto() {
  case "$1" in
    rgb)           echo rgb_odm ;;
    thermal)       echo thermal_native_odm ;;
    multispectral) echo multispectral_odm ;;
    dband)         echo dband_odm ;;
  esac
}
# Preparación de cada sensor — YA paralela entre sí (presupuesto arriba),
# ahora además INDEPENDIENTE de cuándo terminan las de los demás: cada una
# se llama desde la cadena de SU propio sensor (ver el bucle de despacho más
# abajo), no desde una barrera común. RGB/multiespectral/banda D preparan en
# segundos u minutos; el térmico invoca dji_irp foto por foto (20-40 min
# cada 200) — antes las 4 esperaban a que terminaran las 4 antes de que
# CUALQUIERA pudiera empezar a reconstruir. Confirmado en vivo (misión
# mision_2026-08-08): eso solo no explica una demora de horas, pero sí deja
# núcleos ociosos gratis mientras dura.
_odm_prep() {
  case "$1" in
    rgb)           make prepare-rgb ;;
    thermal)
      local _nd_prep="${RAPTOR_THERMAL_NON_DIRP:-1}"
      _nd_prep="${_nd_prep//[[:space:]]/}"; _nd_prep="${_nd_prep,,}"
      local _th_backend="${THERMAL_BACKEND:-}"
      _th_backend="${_th_backend//[[:space:]]/}"; _th_backend="${_th_backend,,}"
      if [[ "$_nd_prep" == "0" || "$_nd_prep" == "false" || "$_nd_prep" == "no" || "$_nd_prep" == "off" ]]; then
        if [[ -z "$_th_backend" || "$_th_backend" == "auto" ]]; then
          _th_backend="dji_dirp"
        fi
      elif [[ -z "$_th_backend" || "$_th_backend" == "auto" ]]; then
        if [[ -f scripts/source_filter.py ]]; then
          if ! _th_backend="$(python3 scripts/source_filter.py data/termica_mosaico thermal-backend)"; then
            echo "❌ ERROR: falló la detección del backend térmico en data/termica_mosaico." >&2
            return 1
          fi
          _th_backend="${_th_backend//[[:space:]]/}"; _th_backend="${_th_backend,,}"
        else
          _th_backend="dji_dirp"
        fi
      fi
      case "$_th_backend" in
        dji_dirp)
          make sdk-convert && ( make triage-thermal-level0 || true ) && make denoise-thermal && make prepare-thermal-native ;;
        flir_rjpeg_native)
          THERMAL_BACKEND=flir_rjpeg_native make prepare-thermal-native ;;
        radiometric_tiff)
          THERMAL_BACKEND=radiometric_tiff make prepare-thermal-native ;;
        *)
          echo "❌ ERROR: THERMAL_BACKEND inválido o desconocido: '${_th_backend}' (válidos: dji_dirp, flir_rjpeg_native, radiometric_tiff)" >&2
          return 1 ;;
      esac
      ;;
    multispectral) MAX_CONCURRENCY=$PREP_SPLIT make prepare-multispectral ;;
    dband)         MAX_CONCURRENCY=$PREP_SPLIT make prepare-dband ;;
  esac
}
# Argumentos propios de cada sensor. Se expanden SIN comillas donde se
# usan: ninguno contiene espacios (son banderas y números), y así se
# pueden devolver desde una función sin arrastrar arrays anidados, que
# bash no tiene.
# INVARIANTE DE ORDEN: _odm_args SIEMPRE se evalúa DESPUÉS de _odm_prep
# (ver el bucle de despacho por sensor más abajo), de modo que
# processing/thermal_native_odm/.raptor_thermal_meta.json ya exista desde la
# primera corrida y _firma_proyecto_odm no diverja entre corrida 1 y 2.
_odm_args() {
  local EXTREME=""
  local FEAT_QUALITY="$FEAT_QUALITY"
  local PC_QUALITY="${PC_QUALITY:-medium}"
  local ODM_RES_CM="$ODM_RES_CM"
  local MIN_FEATURES="$MIN_FEATURES"
  local MATCHER_NEIGHBORS="$MATCHER_NEIGHBORS"
  if [[ "${PRESET_NOMBRE:-}" == "vistazo" || "${PRESET_NOMBRE:-}" == "tactico" ]]; then
    EXTREME="--mesh-size 20000 --mesh-octree-depth 7"
  fi

  # GPU CUDA disponible: con GPU activa PopSift (--feature-type sift) en RGB/MS/dband;
  # sin GPU conserva default ODM (dspsift). Override manual vía RAPTOR_FEATURE_TYPE.
  local _gpu_avail="${GPU_DISPONIBLE:-${RAPTOR_GPU_AVAILABLE:-}}"
  if [[ -z "$_gpu_avail" ]]; then
    if [[ -z "${ODM_NO_GPU:-}" ]] && command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
      _gpu_avail=1
    else
      _gpu_avail=0
    fi
  fi
  local _ft_override="${RAPTOR_FEATURE_TYPE:-}"
  _ft_override="${_ft_override//[[:space:]]/}"; _ft_override="${_ft_override,,}"
  local _ft_flag=""
  if [[ -n "$_ft_override" ]]; then
    _ft_flag="--feature-type $_ft_override"
  elif [[ "$_gpu_avail" == "1" ]]; then
    _ft_flag="--feature-type sift"
  fi

  # Modelo 3D: --skip-3dmodel por defecto en flujos GIS 2.5D (RAPTOR_BUILD_3DMODEL=0).
  # Opt-in RAPTOR_BUILD_3DMODEL=1 (o compatibilidad RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0
  # con RAPTOR_BUILD_3DMODEL sin definir) habilita malla 3D con techo --mesh-size 200000
  # cuando el preset no fija --mesh-size.
  local _b3d_raw="${RAPTOR_BUILD_3DMODEL:-}"
  _b3d_raw="${_b3d_raw//[[:space:]]/}"; _b3d_raw="${_b3d_raw,,}"
  local _s3d_ls="${RAPTOR_SKIP_3DMODEL_LARGE_SCENE:-}"
  _s3d_ls="${_s3d_ls//[[:space:]]/}"; _s3d_ls="${_s3d_ls,,}"
  local _model3d_flag="--skip-3dmodel"
  if [[ "$_b3d_raw" == "1" || "$_b3d_raw" == "true" || "$_b3d_raw" == "yes" || "$_b3d_raw" == "on" ]] \
     || [[ -z "$_b3d_raw" && ( "$_s3d_ls" == "0" || "$_s3d_ls" == "false" || "$_s3d_ls" == "no" || "$_s3d_ls" == "off" ) ]]; then
    if [[ "$EXTREME" == *"--mesh-size"* ]]; then
      _model3d_flag=""
    else
      _model3d_flag="--mesh-size 200000"
    fi
  fi

  case "$1" in
    rgb)
      # --dsm: el modelo de superficie de la misión sale de acá cuando hay
      # vuelo RGB.
      # --fast-orthophoto (solo vistazo/rápido, ver FAST_ORTHOPHOTO_RGB más
      # arriba): salta DensifyPointCloud (MVS) — el DSM sale entonces de la
      # nube DISPERSA de SfM en vez de la densa. Mismo trade-off que banda D
      # ya asume siempre; acá queda atado al preset porque RGB SÍ tiene
      # sentido en calidad completa (es la fuente del DSM de la misión).
      echo "--feature-quality $FEAT_QUALITY $_ft_flag --matcher-type flann"\
           "--orthophoto-resolution $ODM_RES_CM"\
           "--dsm --dem-resolution $ODM_RES_CM --crop 0 --dem-gapfill-steps 3"\
           "--min-num-features $MIN_FEATURES --matcher-neighbors $MATCHER_NEIGHBORS"\
           "--pc-quality $PC_QUALITY --sfm-algorithm $SFM_ALGORITHM --skip-report"\
           "$([[ "$FAST_ORTHOPHOTO_RGB" == "1" ]] && echo --fast-orthophoto)"\
           "$_model3d_flag $EXTREME" ;;
    thermal)
      # --radiometric-calibration camera: dispara la conversión Kelvin×100→°C
      # nativa de ODM para DJI H20T (opendm/thermal.py) sobre los TIFF que
      # prepare_thermal_native_odm.py ya re-encodeó + etiquetó (Make=DJI,
      # Model=ZH20T, XMP Camera:BandName=LWIR), o ecuación de Planck nativa
      # sobre R-JPEG FLIR con BandName=LWIR.
      # Tuning LWIR: --feature-type sift (reducción adaptativa de
      # sift_peak_threshold en bajo contraste térmico) y, en presets no-tácticos,
      # --pc-quality ultra (640 px 1:1 en 0.33 MP), >=18000 features y >=16 vecinos.
      local _th_ft="${RAPTOR_THERMAL_FEATURE_TYPE:-${RAPTOR_FEATURE_TYPE:-sift}}"
      _th_ft="${_th_ft//[[:space:]]/}"; _th_ft="${_th_ft,,}"
      [[ -n "$_th_ft" ]] || _th_ft="sift"
      if [[ "${FAST_ORTHOPHOTO_THERMAL:-0}" != "1" ]]; then
        PC_QUALITY="ultra"
        [[ "$MIN_FEATURES" =~ ^[0-9]+$ && "$MIN_FEATURES" -lt 18000 ]] && MIN_FEATURES=18000
        [[ "$MATCHER_NEIGHBORS" =~ ^[0-9]+$ && "$MATCHER_NEIGHBORS" -lt 16 ]] && MATCHER_NEIGHBORS=16
      fi
      local _th_meta="processing/thermal_native_odm/.raptor_thermal_meta.json"
      local _no_auto="${RAPTOR_THERMAL_NO_AUTOTUNE:-0}"
      _no_auto="${_no_auto//[[:space:]]/}"; _no_auto="${_no_auto,,}"
      local _nd_arg="${RAPTOR_THERMAL_NON_DIRP:-1}"
      _nd_arg="${_nd_arg//[[:space:]]/}"; _nd_arg="${_nd_arg,,}"
      local _user_res="${THERMAL_ORTHO_RES_CM:-}"
      _user_res="${_user_res//[[:space:]]/}"
      if [[ -f "$_th_meta" \
            && "$_no_auto" != "1" && "$_no_auto" != "true" && "$_no_auto" != "yes" && "$_no_auto" != "on" \
            && "$_nd_arg" != "0" && "$_nd_arg" != "false" && "$_nd_arg" != "no" && "$_nd_arg" != "off" ]]; then
        local _ovr_out=""
        if _ovr_out="$(python3 -c '
import json, math, re, sys
meta_path, fq, res_s, mn_s = sys.argv[1:5]
try:
    d = json.load(open(meta_path, encoding="utf-8"))
except Exception:
    d = {}
if isinstance(d, dict) and d.get("backend") and d.get("backend") != "dji_dirp":
    ovr = d.get("recommended_odm_overrides") or {}
    if isinstance(ovr, dict):
        cand_fq = str(ovr.get("feature_quality") or "").strip().lower()
        if cand_fq in ("lowest", "low", "medium", "high", "ultra"):
            fq = cand_fq
        try:
            cand_mn = max(int(mn_s), int(ovr["matcher_neighbors"]))
            mn_s = str(cand_mn)
        except Exception:
            pass
        try:
            raw_res = str(ovr["orthophoto_resolution_cm"]).strip()
            cand_res = float(raw_res)
            if math.isfinite(cand_res) and cand_res > float(res_s) and re.fullmatch(r"\d+(?:\.\d+)?", raw_res):
                res_s = raw_res
        except Exception:
            pass
print(f"{fq}\n{res_s}\n{mn_s}")
' "$_th_meta" "$FEAT_QUALITY" "$ODM_RES_CM" "$MATCHER_NEIGHBORS" 2>/dev/null)" && [[ -n "$_ovr_out" ]]; then
          {
            read -r FEAT_QUALITY
            read -r ODM_RES_CM
            read -r MATCHER_NEIGHBORS
          } <<< "$_ovr_out"
        fi
      fi
      if [[ -n "$_user_res" && "$_user_res" =~ ^([0-9]+(\.[0-9]+)?|\.[0-9]+)$ && "$_user_res" =~ [1-9] ]]; then
        ODM_RES_CM="$_user_res"
      fi
      # --texturing-skip-global-seam-leveling: preserva la calibración absoluta
      # en °C entre cuadros al texturizar la malla (mvs-texturing no normaliza
      # ganancias/offsets de brillo entre costuras sobre datos radiométricos).
      echo "--feature-quality $FEAT_QUALITY --feature-type $_th_ft --matcher-type flann"\
           "--radiometric-calibration camera"\
           "--texturing-skip-global-seam-leveling"\
           "--orthophoto-resolution $ODM_RES_CM --crop 0"\
           "--min-num-features $MIN_FEATURES --matcher-neighbors $MATCHER_NEIGHBORS"\
           "--pc-quality $PC_QUALITY --sfm-algorithm $SFM_ALGORITHM --skip-report"\
           "$([[ "$FAST_ORTHOPHOTO_THERMAL" == "1" ]] && echo --fast-orthophoto)"\
           "$_model3d_flag $EXTREME" ;;
    multispectral)
      # --radiometric-calibration camera+sun: usa el sensor de sol embebido en
      # cada banda (DJI M3M) para calibrar a reflectancia sin panel físico.
      # ODM agrupa las 4 bandas por captura vía el tag XMP Camera:BandName —
      # nada que armar de nuestro lado, ya viene correcto en los TIFF del M3M.
      # --fast-orthophoto con el mismo criterio que RGB/térmico (lo fija el
      # preset): ningún producto multiespectral consume la nube densa —
      # ortomosaico e índices (NDVI/GNDVI/NDRE/MSAVI2) salen igual de la
      # dispersa. Sin esto el multiespectral quedaba como nuevo camino
      # crítico apenas RGB dejó de correr MVS: 60 min contra los ~50 de RGB.
      echo "--feature-quality $FEAT_QUALITY $_ft_flag --matcher-type flann"\
           "--radiometric-calibration camera+sun"\
           "--dsm --dem-resolution $ODM_RES_CM --crop 0 --dem-gapfill-steps 3"\
           "--min-num-features $MIN_FEATURES --matcher-neighbors $MATCHER_NEIGHBORS"\
           "--pc-quality $PC_QUALITY --sfm-algorithm $SFM_ALGORITHM --skip-report"\
           "$([[ "$FAST_ORTHOPHOTO_RGB" == "1" ]] && echo --fast-orthophoto)"\
           "$_model3d_flag $EXTREME" ;;
    dband)
      # Sin --dsm: el objetivo es un mosaico visible RÁPIDO para análisis
      # preliminar, no un modelo de superficie — si la misión también tiene
      # RGB/multiespectral con --dsm, ya hay uno.
      #
      # --fast-orthophoto: sin esto, "rápida" era mentira — ODM corre
      # DensifyPointCloud (MVS) igual aunque no se le pida --dsm (la nube
      # densa alimenta el mesh/textura de la ortofoto de todos modos), y esa
      # etapa es la más cara de TODA la corrida, casi tanto como un vuelo RGB
      # completo. Confirmado en vivo: 39 capturas tardaron ~5h50m en un vuelo
      # que en el resto de la misión tardó menos. --fast-orthophoto salta
      # directo de SfM a filterpoints (stages/odm_app.py) y arma la ortofoto
      # desde la nube DISPERSA — exactamente lo que banda D necesita.
      # pc-quality deja de aplicar (no hay MVS que lo use).
      echo "--feature-quality $FEAT_QUALITY $_ft_flag --matcher-type flann"\
           "--orthophoto-resolution $ODM_RES_CM"\
           "--crop 0 --min-num-features $MIN_FEATURES"\
           "--matcher-neighbors $MATCHER_NEIGHBORS --fast-orthophoto"\
           "--sfm-algorithm $SFM_ALGORITHM --skip-report" ;;
  esac
}
# Recorte + índices de CADA sensor — corre síncrono dentro de la cadena de
# ESE sensor (que ya es su propio job de fondo, ver el despacho más abajo),
# así que "en paralelo con la reconstrucción del sensor siguiente" sigue
# siendo cierto: este paso corre DESPUÉS de liberar el cupo de reconstrucción
# de este sensor (ver _liberar_cupo en el despacho), momento en el que el
# siguiente sensor en cola ya puede entrar a reconstruir.
_odm_post() {
  case "$1" in
    rgb)
      make clean-dsm && make trim-edges-dsm && make trim-edges-rgb
      ;;
    thermal)
      make trim-edges-thermal
      # Resumen de situación TEMPRANO: apenas el térmico está recortado se
      # generan el hotspot y situation.json para que el geovisor muestre los
      # focos activos mientras los demás sensores siguen reconstruyendo — en
      # una emergencia los focos llegan antes. El análisis cruzado (etapa 5)
      # corre estrictamente DESPUÉS de todas las cadenas de sensor y los
      # vuelve a generar (ver más abajo) una vez que flight_path.geojson está
      # garantizado listo, por si esta primera pasada corrió antes de tiempo.
      make compute-thermal-hotspot
      make situation-summary
      python3 scripts/notify_alert.py || true
      ;;
    multispectral)
      if [[ "$RUN_RGB" -eq 0 ]]; then
        # Sin vuelo RGB el DSM sale del proyecto multiespectral (también
        # corre con --dsm). Mismos scripts que el caso RGB, solo apuntados
        # por env a processing/multispectral_odm — la limpieza y el recorte
        # por solape de cámaras no dependen de qué sensor produjo la
        # reconstrucción.
        DSM_SRC=processing/multispectral_odm/odm_dem/dsm.tif make clean-dsm
        ODM_RGB_DIR=processing/multispectral_odm make trim-edges-dsm
      fi
      make trim-edges-multispectral
      make compute-indices
      make classify-vegetation-indices ;;
    dband)   make trim-edges-dband ;;
  esac
}
# Exportación cloud-optimized de LO QUE PRODUJO este sensor — COG para sus
# rásters, COPC para su nube de puntos georreferenciada — apenas termina SU
# post-procesamiento, no al final de toda la misión. El COG de cada archivo
# es idempotente (export_cog.py se saltea lo que ya sea COG en el pase de
# seguridad final), así que no hay costo por teselar/exportar temprano acá Y
# tener igual el pase final que cubre lo que cruza sensores (confidence_mask,
# hotspot, etc. — ver el análisis cruzado más abajo).
# COG y COPC son productos independientes (un ráster, una nube de puntos) —
# si uno falla igual se intenta el otro, y se reporta fallo si CUALQUIERA de
# los dos falló. Con un `&&`/`set -e` ingenuo, un COG roto salteaba el COPC
# entero sin necesidad: son artefactos distintos con causas de falla distintas.
_odm_export() {
  local ok=0
  case "$1" in
    rgb) python3 scripts/export_cog.py outputs/rgb_orthomosaic.tif outputs/dsm.tif || ok=1 ;;
    thermal) python3 scripts/export_cog.py outputs/thermal_orthomosaic.tif || ok=1 ;;
    multispectral)
      if [[ "$RUN_RGB" -eq 0 ]]; then
        python3 scripts/export_cog.py outputs/multispectral_orthomosaic.tif outputs/dsm.tif outputs/indices/*.tif || ok=1
      else
        python3 scripts/export_cog.py outputs/multispectral_orthomosaic.tif outputs/indices/*.tif || ok=1
      fi ;;
    dband)   python3 scripts/export_cog.py outputs/dband_orthomosaic.tif || ok=1 ;;
  esac
  python3 scripts/export_copc.py "$1" || ok=1
  return "$ok"
}

# Purga intermedios pesados que ODM no borra por sí solo una vez que COG y COPC
# ya salieron a disco; conserva reconstruction.json, images.json, ortomosaico,
# DSM, nube georreferenciada (.laz) y, si la corrida pidió modelo 3D
# (skip_3dmodel == 0 / .raptor_keep_3dmodel), odm_meshing/ y odm_texturing/.
_purgar_intermedios_odm() {
  [[ "${RAPTOR_OPTIMIZE_DISK:-1}" == "1" ]] || return 0
  local p="${1:-}"
  local keep_3d="${2:-}"
  [[ -n "$p" && -d "$p/opensfm" ]] || return 0
  if [[ -z "$keep_3d" ]]; then
    if [[ -f "$p/.raptor_keep_3dmodel" ]]; then
      keep_3d=1
    elif [[ -f "$p/.raptor_odm_ok" ]]; then
      keep_3d=0
    else
      local _b3d="${RAPTOR_BUILD_3DMODEL:-}"
      _b3d="${_b3d//[[:space:]]/}"; _b3d="${_b3d,,}"
      if [[ "$_b3d" == "1" || "$_b3d" == "true" || "$_b3d" == "yes" || "$_b3d" == "on" ]]; then
        keep_3d=1
      else
        keep_3d=0
      fi
    fi
  fi
  local targets=(
    "$p/opensfm/.tracks.csv.bak"
    "$p/opensfm/undistorted"
    "$p/opensfm/features"
    "$p/opensfm/matches"
    "$p/opensfm/reports"
    "$p/opensfm/tracks.csv"
    "$p/openmvs"
    "$p/odm_filterpoints"
    "$p/odm_texturing_25d"
    "$p/submodels"
  )
  if [[ "$keep_3d" == "1" ]]; then
    targets+=("$p/odm_meshing/odm_25dmesh.ply")
  else
    targets+=("$p/odm_meshing" "$p/odm_texturing")
  fi
  local freed_kb=0 purged_any=0 target kb
  for target in "${targets[@]}"; do
    if [[ -e "$target" ]]; then
      purged_any=1
      if [[ "${VERBOSE:-0}" == "1" ]]; then
        kb="$(du -sk "$target" 2>/dev/null | awk 'NR==1{print $1}' || true)"
        freed_kb=$((freed_kb + ${kb:-0}))
      fi
      rm -rf "$target"
    fi
  done
  [[ "$purged_any" -eq 1 ]] && : > "$p/.raptor_purgado"
  if [[ "$purged_any" -eq 1 && "${VERBOSE:-0}" == "1" ]]; then
    local freed_mb=$(( (freed_kb + 512) / 1024 ))
    echo "🧹 Purga disco ${p}: liberados ~${freed_mb} MB de intermedios ODM"
  fi
}

ODM_ORDEN=()
[[ "$RUN_RGB" -eq 1 ]] && ODM_ORDEN+=(rgb)
[[ "$RUN_THERMAL" -eq 1 ]] && ODM_ORDEN+=(thermal)
[[ "$RUN_MULTISPECTRAL" -eq 1 ]] && ODM_ORDEN+=(multispectral)
[[ "$DO_DBAND" -eq 1 ]] && ODM_ORDEN+=(dband)

# ── Independencia real entre etapas ─────────────────────────────────
# Cada etapa espera SOLO a los sensores que necesita, nunca a todos. Antes un
# único `wait` sobre las cuatro cadenas serializaba dos cosas distintas:
#   · fallo — un sensor caído cortaba etapas que no dependían de él (banda D
#     tumbaba la exportación de RGB y térmico ya terminados);
#   · tiempo — hotspot térmico (térmico, listo a 1 h 20) arrancaba recién a
#     las 2 h 34 esperando a RGB, del que no depende. Medido en palmas.
#
# El estado de cada sensor viaja por ARCHIVO (outputs/logs/.sensor_estado_X,
# lo escribe el trap de su subshell) y no por `wait $pid`: las etapas del
# análisis cruzado corren cada una en su propio subshell para no bloquearse
# entre sí, y bash solo permite `wait` sobre hijos DIRECTOS — un subshell no
# puede esperar al pid de otro. Mismo patrón que FALLOFLAG, por lo mismo.
# PIPELINE_HAD_FAILURE acumula para el código de salida final.
declare -A _SENSOR_OK=()
declare -A _SENSOR_CODE=()
declare -A _SENSOR_WAITED=()
PIPELINE_HAD_FAILURE=0
_sensor_status_file() { echo "outputs/logs/.sensor_estado_${1}"; }
_wait_sensor() {
  local lbl="$1"
  [[ " ${ODM_ORDEN[*]:-} " == *" $lbl "* ]] || return 0
  [[ "${_SENSOR_WAITED[$lbl]:-0}" -eq 1 ]] && return 0
  local f _code
  f=$(_sensor_status_file "$lbl")
  while [[ ! -f "$f" ]]; do sleep 0.2; done
  _SENSOR_WAITED[$lbl]=1
  _code="$(tr -d '[:space:]' < "$f" 2>/dev/null || true)"
  [[ "$_code" =~ ^[0-9]+$ ]] || _code=1
  _SENSOR_CODE[$lbl]="$_code"
  if [[ "$_code" -eq 0 ]]; then
    _SENSOR_OK[$lbl]=1
  else
    _SENSOR_OK[$lbl]=0
    PIPELINE_HAD_FAILURE=1
  fi
}
_fatal_sensor_exit_code() {
  local _lbl _c _sig_code=0 _first_nonzero=0
  for _lbl in "${ODM_ORDEN[@]}"; do
    _c="${_SENSOR_CODE[$_lbl]:-0}"
    [[ "$_c" =~ ^[0-9]+$ ]] || _c=1
    if [[ "$_c" -eq 137 ]]; then
      echo 137
      return 0
    elif [[ "$_c" -eq 143 && "$_sig_code" -ne 137 ]]; then
      _sig_code=143
    elif [[ "$_c" -gt 128 && "$_sig_code" -eq 0 ]]; then
      _sig_code="$_c"
    elif [[ "$_c" -ne 0 && "$_first_nonzero" -eq 0 ]]; then
      _first_nonzero="$_c"
    fi
  done
  if [[ "$_sig_code" -ne 0 ]]; then
    echo "$_sig_code"
  elif [[ "$_first_nonzero" -ne 0 ]]; then
    echo "$_first_nonzero"
  else
    echo 1
  fi
}
_dep_ok() {
  local lbl="$1"
  if [[ " ${ODM_ORDEN[*]:-} " == *" $lbl "* ]]; then
    _wait_sensor "$lbl"
    [[ "${_SENSOR_OK[$lbl]:-0}" -eq 1 ]]
  fi
}

if [[ "$SKIP_ODM" -eq 0 && "${#ODM_ORDEN[@]}" -gt 0 ]]; then
  # ── Reparto de la máquina entre las reconstrucciones que van a coincidir ──
  # Los cuatro proyectos son INDEPENDIENTES (distinta carpeta fuente, distinta
  # carpeta destino, ningún archivo compartido) — ver el comentario de
  # odm_slots() en scripts/hardware.py.
  _MPS=()
  for _l in "${ODM_ORDEN[@]}"; do _MPS+=("$(_odm_mp "$_l")"); done
  # Si algún sensor activo supera el umbral de escena grande (> 1000 fotos),
  # forzar ejecución secuencial (slots=1) salvo override explícito RAPTOR_ODM_PARALELO.
  _ls_thresh="${RAPTOR_LARGE_SCENE_PHOTOS:-1000}"
  [[ "$_ls_thresh" =~ ^[0-9]+$ ]] || _ls_thresh=1000
  _has_large_sensor=0
  _eff_rgb="${RGB_COUNT:-0}"; _eff_th="${TH_COUNT:-0}"; _eff_ms=$(( ${MS_COUNT:-0} * 4 )); _eff_db="${D_COUNT:-0}"
  if [[ "${SUB_SAMPLE:-0}" -gt 1 ]]; then
    _eff_rgb=$(( _eff_rgb / SUB_SAMPLE ))
    _eff_th=$(( _eff_th / SUB_SAMPLE ))
    _eff_db=$(( _eff_db / SUB_SAMPLE ))
  fi
  if [[ ( "${RUN_RGB:-0}" -eq 1 && "$_eff_rgb" -gt "$_ls_thresh" ) \
     || ( "${RUN_THERMAL:-0}" -eq 1 && "$_eff_th" -gt "$_ls_thresh" ) \
     || ( "${RUN_MULTISPECTRAL:-0}" -eq 1 && "$_eff_ms" -gt "$_ls_thresh" ) \
     || ( "${DO_DBAND:-0}" -eq 1 && "$_eff_db" -gt "$_ls_thresh" ) ]]; then
    _has_large_sensor=1
  fi
  # RAPTOR_ODM_PARALELO=0/1 fuerza el modo secuencial de siempre.
  _MAXPAR_FLAG=()
  if [[ -n "${RAPTOR_ODM_PARALELO:-}" ]]; then
    _MAXPAR_FLAG=(--max-paralelo "$RAPTOR_ODM_PARALELO")
  elif [[ "$_has_large_sensor" -eq 1 ]]; then
    _MAXPAR_FLAG=(--max-paralelo 1)
  fi
  # --shell devuelve las tres cosas en tres líneas: un solo arranque de
  # Python (~0.3 s) en vez de tres.
  {
    read -r ODM_SLOTS
    read -ra ODM_HILOS
    read -ra ODM_HILOS_LIGHT
  } < <(python3 scripts/hardware.py odm-slots "${_MPS[@]}" "${_MAXPAR_FLAG[@]}" --shell)
  if [[ "$_has_large_sensor" -eq 1 && -z "${RAPTOR_ODM_PARALELO:-}" && "$ODM_SLOTS" -gt 1 ]]; then
    ODM_SLOTS=1
  fi

  echo "--- Reconstrucciones ODM: ${ODM_ORDEN[*]} ---"
  echo "    preset «${PRESET_TITULO}» → pc-quality=${PC_QUALITY}, feature-quality=${FEAT_QUALITY}, ${MIN_FEATURES} features/foto, sfm=${SFM_ALGORITHM}, hybrid-bundle-adjustment=$([[ "$HYBRID_BA" == "1" ]] && echo sí || echo no)"
  if [[ "$ODM_SLOTS" -gt 1 ]]; then
    echo "    hasta ${ODM_SLOTS} reconstrucciones a la vez (de $(nproc) núcleos y la RAM disponible; RAPTOR_ODM_PARALELO=1 para forzar de a una)"
  elif [[ "$_has_large_sensor" -eq 1 && -z "${RAPTOR_ODM_PARALELO:-}" ]]; then
    echo "    de a una (escena grande > ${_ls_thresh} fotos — protección de RAM)"
  else
    echo "    de a una (el reparto de memoria no da para solapar en esta máquina)"
  fi
  echo "    cada sensor arranca a reconstruir apenas SU preparación termina — no espera a los demás"

  # ── Semáforo de reconstrucción: FIFO con ODM_SLOTS fichas ──────────
  # Cada sensor prepara de forma independiente (ya paralelo entre sí, ver
  # PREP_SPLIT arriba) y recién compite por una ficha al llegar a
  # RECONSTRUIR — así RGB/multiespectral/banda D (preparación de segundos a
  # minutos) no esperan a que el térmico termine la suya (20-40 min cada 200
  # fotos) para empezar a reconstruir, que es lo que de verdad pesa. La ficha
  # se libera apenas termina la reconstrucción de ese sensor (ANTES de su
  # recorte/exportación, que son livianos) para que el siguiente en cola
  # entre lo antes posible.
  _SEM_DIR=$(mktemp -d)
  mkfifo "$_SEM_DIR/tokens"
  exec {SEM_FD}<>"$_SEM_DIR/tokens"
  rm -rf "$_SEM_DIR"   # el fd ya quedó abierto; el archivo en sí no hace falta más
  for ((_s = 0; _s < ODM_SLOTS; _s++)); do printf '%d\n' "$_s" >&"$SEM_FD"; done

  # Bandera de fallo compartida por archivo, no por variable: las cadenas de
  # sensor corren en subshells separados, que no pueden ver ni modificar una
  # variable del padre entre sí.
  FALLOFLAG="outputs/logs/.odm_fallo"
  rm -f "$FALLOFLAG" outputs/logs/.timing_* outputs/logs/odm_*_failure.json

  for _i in "${!ODM_ORDEN[@]}"; do
    _label="${ODM_ORDEN[$_i]}"
    _hilos_light="${ODM_HILOS_LIGHT[$_i]}"
    _hilos="${ODM_HILOS[$_i]}"
    (
      set -e
      # Trap único, instalado ANTES de _odm_prep (no después de agarrar la
      # ficha del semáforo, como antes): tiene que cubrir un fallo en
      # CUALQUIER punto de la cadena, incluida la preparación — si el
      # archivo de estado no se escribiera en ese caso, _wait_sensor() de
      # cualquier otro subshell que pregunte por este sensor esperaría ese
      # archivo PARA SIEMPRE. _liberado empieza en 1 (todavía no se agarró
      # ficha) para que _liberar_cupo no libere una ficha que nunca se tomó.
      _slot_idx=0
      _liberado=1
      _liberar_cupo() { [[ "$_liberado" -eq 1 ]] && return; _liberado=1; printf '%s\n' "$_slot_idx" >&"$SEM_FD" 2>/dev/null || true; }
      _marcar_salida() {
        local _codigo=$?
        _liberar_cupo
        echo "$_codigo" > "$(_sensor_status_file "$_label")" 2>/dev/null || true
      }
      trap _marcar_salida EXIT

      _t_prep0=$(date +%s)
      _odm_prep "$_label"
      # Submuestreo de emergencia: 1 de cada N fotos, apenas termina SU
      # preparación. El set completo queda intacto en data/.
      # EXCEPTO multispectral: medido en vivo (terreno escarpado,
      # SUB_SAMPLE=3) RGB y térmico conservaron el 99% de sus fotos
      # reconstruidas pero el MS apenas el 15% (93/608) — sus bandas son
      # monocromáticas, con features débiles, y al bajar el solape el SfM se
      # fragmentó en 8 componentes sueltos. Se prioriza cobertura real.
      if [[ "${SUB_SAMPLE:-0}" -gt 1 && "$_label" != "multispectral" ]]; then
        echo "--- ${_label}: modo urgencia — procesando 1 de cada $SUB_SAMPLE fotos ---"
        _sub_gcp_flag=()
        [[ -n "${GCP_FILE:-}" ]] && _sub_gcp_flag=(--gcp "$GCP_FILE")
        python3 scripts/subsample_photos.py "processing/$(_odm_proyecto "$_label")" "$SUB_SAMPLE" ${_sub_gcp_flag[@]+"${_sub_gcp_flag[@]}"} || true
      elif [[ "${SUB_SAMPLE:-0}" -gt 1 ]]; then
        echo "--- ${_label}: modo urgencia activo, pero SIN submuestrear este sensor — su reconstrucción se fragmenta con menos solape (medido en vivo) ---"
      fi
      echo "⏱  Preparación de ${_label} completa en $(( $(date +%s) - _t_prep0 ))s"

      # Ficha del semáforo — bloquea ACÁ si los cupos de reconstrucción están
      # ocupados, no antes: la preparación de arriba ya corrió sin esperar a
      # nadie. _liberar_cupo y su trap ya están instalados desde el principio
      # (ver arriba) — acá solo se marca que HAY algo que liberar.
      read -u "$SEM_FD" _slot_idx
      [[ "$_slot_idx" =~ ^[0-9]+$ ]] || _slot_idx=0
      _liberado=0
      export RAPTOR_ODM_SLOT_IDX="$_slot_idx" RAPTOR_ODM_SLOTS="$ODM_SLOTS"

      if [[ -f "$FALLOFLAG" ]]; then
        echo "⏭  ${_label}: se salta — otra reconstrucción de esta misión ya falló"
        exit 1
      fi

      if [[ -n "${_FLIGHT_PATH_STATUS:-}" && -f "$_FLIGHT_PATH_STATUS" ]]; then
        if [[ "$(cat "$_FLIGHT_PATH_STATUS" 2>/dev/null)" != "0" ]]; then
          echo "❌ ${_label}: se cancela — falló la validación inicial de ruta de vuelo/extensión geográfica."
          touch "$FALLOFLAG"
          exit 1
        fi
      fi

      _gcp_proj_dir="processing/$(_odm_proyecto "$_label")"
      if [[ -n "${GCP_FILE:-}" ]]; then
        if ! python3 scripts/gcp_utils.py stage \
          --gcp "$GCP_FILE" \
          --project-dir "$_gcp_proj_dir" \
          --sensor "$_label" \
          --on-insufficient "${GCP_ON_INSUFFICIENT:-ask}" \
          --vertical-datum "${GCP_VERTICAL_DATUM:-unspecified}"; then
          touch "$FALLOFLAG"
          exit 1
        fi
      else
        rm -f "${_gcp_proj_dir}/gcp_list.txt" "${_gcp_proj_dir}/.raptor_gcp_meta.json"
      fi

      echo "--- ODM ${_label}: ${_hilos_light} hilos en SfM, ${_hilos} en la fase densa ---"
      _t0=$(date +%s)
      # run_odm EN UN SUBSHELL PROPIO — ver el cuerpo de run_odm(): en un
      # fallo hace `exit $status` (para imprimir el diagnóstico de SIGKILL/
      # volcar el log y cortar ahí mismo, ver más abajo). Sin este subshell
      # extra, ese `exit` mata DIRECTO la cadena de este sensor —incluido
      # este `if`— y el `touch "$FALLOFLAG"` de abajo nunca llega a
      # ejecutarse: la bandera de fallo queda sin marcar y un sensor
      # pendiente, todavía preparando, no se entera y arranca a reconstruir
      # igual. Comprobado en vivo con un test de este mismo cambio. Con el
      # subshell, el `exit` de run_odm solo termina ESE subshell interno; el
      # `if !` de acá SÍ ve su código de salida.
      #
      # REINTENTO: reportado en vivo, dos veces en misiones reales distintas
      # —multiespectral las dos— ODM/OpenSfM abortó con un "No such file or
      # directory" sobre un archivo que en el momento de revisar SÍ existía
      # en disco (una vez en mvs_texturing sobre un TIFF undistorted, otra
      # en el undistort de OpenSfM sobre un TIFF fuente, ambas vía workers
      # paralelos de joblib/loky). No es un bug de este repo — pasa adentro
      # de OpenSfM/rasterio, código de la imagen base, no de acá — y las dos
      # veces el archivo estaba perfectamente bien; todo apunta a un hiccup
      # transitorio de I/O bajo la carga concurrente pesada que este
      # pipeline genera a propósito (varios sensores reconstruyendo a la vez,
      # cada uno con su propio pool de workers). run.py es resumible (cada
      # ODM_Stage detecta sola lo que ya está hecho y lo saltea) así que un
      # reintento inmediato retoma cerca de donde cortó, no repite la
      # reconstrucción entera.
      _odm_proj="$(_odm_proyecto "$_label")"
      # Congela los argumentos de ODM una sola vez antes del bucle de reintentos
      # (ya tras _odm_prep) para que una caída transitoria de nvidia-smi entre
      # intentos no cambie --feature-type ni invalide .raptor_sig purgando opensfm/.
      _sensor_args_raw="$(_odm_args "$_label")"
      _sensor_args=()
      IFS=$' \t\n' read -r -a _sensor_args <<< "${_sensor_args_raw//$'\n'/ }"
      _ODM_REINTENTOS=2
      _odm_intento=1
      _odm_ok=0
      _odm_last_status=0
      _odm_retry_signal=""
      while [[ "$_odm_intento" -le "$_ODM_REINTENTOS" ]]; do
        set +e
        (
          # En reintentos tras fallo transitorio (p. ej. Fase 2), evitar re-purgar
          # Fase 1 ya completada si RAPTOR_FORCE_ODM=1: .raptor_odm_ok ya fue
          # borrado en el intento 1, y si la purga falló a mitad, .raptor_purgado
          # sobrevive en disco para completarla aunque RAPTOR_FORCE_ODM=0.
          if [[ "$_odm_intento" -gt 1 && ! -e "processing/${_odm_proj}/.raptor_odm_ok" ]]; then
            RAPTOR_FORCE_ODM=0
          fi
          export RAPTOR_ODM_ATTEMPT="$_odm_intento"
          export RAPTOR_ODM_RETRY_SIGNAL="$_odm_retry_signal"
          run_odm "$_label" "$_odm_proj" "$_hilos_light" "$_hilos" \
            ${_sensor_args[@]+"${_sensor_args[@]}"} "${HYBRID_BA_FLAG[@]}"
        )
        _odm_last_status=$?
        set -e
        if [[ "$_odm_last_status" -eq 0 ]]; then
          _odm_ok=1
          break
        fi
        if [[ "$_odm_intento" -lt "$_ODM_REINTENTOS" ]]; then
          _sig_lbl=""
          if [[ "$_odm_last_status" -eq 137 ]]; then
            _sig_lbl="SIGKILL"
          elif [[ "$_odm_last_status" -eq 143 ]]; then
            _sig_lbl="SIGTERM"
          elif [[ "$_odm_last_status" -eq 1 && -s "outputs/logs/odm_${_label}_failure.json" ]]; then
            if grep -Eq '"signal":[[:space:]]*"SIGKILL"' "outputs/logs/odm_${_label}_failure.json" 2>/dev/null; then
              _sig_lbl="SIGKILL"
            elif grep -Eq '"signal":[[:space:]]*"SIGTERM"' "outputs/logs/odm_${_label}_failure.json" 2>/dev/null \
              || grep -Eq '"likely_oom":[[:space:]]*true' "outputs/logs/odm_${_label}_failure.json" 2>/dev/null; then
              _sig_lbl="SIGTERM"
            fi
          fi
          if [[ -n "$_sig_lbl" ]]; then
            _odm_retry_signal="$_sig_lbl"
            _prev_hilos="$_hilos"
            _prev_hilos_light="$_hilos_light"
            _hilos=$(( _hilos / 2 ))
            [[ "$_hilos" -lt 1 ]] && _hilos=1
            _hilos_light=$(( _hilos_light / 2 ))
            [[ "$_hilos_light" -lt 1 ]] && _hilos_light=1
            echo "⚠ ODM ${_label}: intento ${_odm_intento}/${_ODM_REINTENTOS} terminó con exit ${_odm_last_status} (${_sig_lbl}/posible OOM) — bajando concurrencia (${_prev_hilos_light}→${_hilos_light} SfM, ${_prev_hilos}→${_hilos} densa) y reintentando"
          else
            _odm_retry_signal=""
            echo "⚠ ODM ${_label}: falló el intento ${_odm_intento}/${_ODM_REINTENTOS} (exit ${_odm_last_status}) — reintentando (posible hiccup transitorio de I/O, ver comentario arriba)"
          fi
        fi
        _odm_intento=$((_odm_intento + 1))
      done
      if [[ "$_odm_ok" -eq 0 ]]; then
        if [[ "${_odm_last_status:-1}" -eq 1 && -s "outputs/logs/odm_${_label}_failure.json" ]]; then
          if grep -Eq '"signal":[[:space:]]*"SIGKILL"' "outputs/logs/odm_${_label}_failure.json" 2>/dev/null; then
            _odm_last_status=137
          elif grep -Eq '"signal":[[:space:]]*"SIGTERM"' "outputs/logs/odm_${_label}_failure.json" 2>/dev/null; then
            _odm_last_status=143
          fi
        fi
        touch "$FALLOFLAG"
        exit "${_odm_last_status:-1}"
      fi
      _t1=$(date +%s)
      if [[ -f "outputs/logs/.reusado_${_label}" ]]; then
        echo "♻  ODM ${_label} reusado en $((_t1 - _t0))s"
      else
        echo "⏱  ODM ${_label} completo en $((_t1 - _t0))s"
        _LABEL_MAY=$(printf '%s' "$_label" | tr a-z A-Z)
        printf 'T_ODM_%s_START=%s\nT_ODM_%s_END=%s\n' "$_LABEL_MAY" "$_t0" "$_LABEL_MAY" "$_t1" \
          > "outputs/logs/.timing_${_label}"
      fi

      # Se libera EXPLÍCITAMENTE acá (no solo en el trap de salida): el
      # siguiente sensor en cola tiene que poder entrar a reconstruir
      # mientras ESTE sensor todavía está en su recorte/exportación, que son
      # livianos (scipy/GDAL sobre un ráster) comparados con SfM/MVS.
      _liberar_cupo

      # Vista previa apenas ODM renderiza, sin esperar al recorte. El
      # térmico NO se publica crudo a propósito (ver THERMAL_IN en
      # generate_tiles.py): su calibración Kelvin→°C se aplica recién en el
      # recorte, y una escala de temperatura falsa en una herramienta de
      # incendios es peor que no mostrar nada todavía.
      [[ "$_label" != "thermal" ]] && publish_partial

      _odm_post "$_label"

      # Tiles + exportación cloud-optimized de ESTE sensor, apenas SU post
      # termina — no se espera a los otros sensores ni al análisis cruzado.
      publish_partial
      _odm_export "$_label"
      _purgar_intermedios_odm "processing/$(_odm_proyecto "$_label")"
    ) &
  done

  # SIN wait colectivo acá a propósito (ver el comentario grande de más
  # arriba, problema 2): cada sensor se espera LAZY, on-demand, la primera
  # vez que confianza/área/flight-quality/etc. preguntan por él vía
  # _dep_ok() — que ahora lee el archivo de estado que cada subshell escribe
  # al salir (ver el trap _marcar_salida más arriba), no un `wait $pid` que
  # solo el hilo principal podría hacer. El cierre del semáforo, el resumen
  # de fallos y el sourcing de tiempos quedan más abajo, DESPUÉS del análisis
  # cruzado — ahí sí hace falta que los cuatro sensores estén resueltos
  # (aunque no hayan hecho falta antes) para que tiles/COG/entrega vean el
  # estado final real.
elif [[ "$DO_TRIM" -eq 1 ]]; then
  # SKIP_ODM=1 (reusar lo ya reconstruido): sin reconstrucción que correr, el
  # recorte + exportación de los sensores presentes igual arrancan todos
  # juntos entre sí en vez de uno atrás de otro — mismo _odm_post/_odm_export
  # que usa el camino con ODM, así que el caso "sin RGB" de multiespectral
  # (limpieza de DSM propia) se resuelve exactamente igual en los dos casos.
  declare -A _REUSE_PID_LABEL=()
  for _label in rgb thermal multispectral dband; do
    case "$_label" in
      rgb)           _va=$RUN_RGB ;;
      thermal)       _va=$DO_THERMAL ;;
      multispectral) _va=$DO_MS ;;
      dband)         _va=$DO_DBAND ;;
    esac
    if [[ "$_va" -eq 1 ]]; then
      # set -e acá adentro es necesario, no cosmético: _odm_post() para
      # multispectral tiene un `if` con statements sueltos (no encadenados
      # con &&) — sin errexit, un `make clean-dsm` que falla ahí no corta la
      # cadena, sigue a trim-edges-dsm sobre un DSM roto y el exit code final
      # termina siendo el de `make compute-indices`, no el del paso que
      # realmente falló.
      ( set -e; _odm_post "$_label"; publish_partial; _odm_export "$_label" ) &
      _REUSE_PID_LABEL[$!]="$_label"
    fi
  done
  for pid in "${!_REUSE_PID_LABEL[@]}"; do
    _label="${_REUSE_PID_LABEL[$pid]}"
    # Ya esperado acá mismo: marcado para que _wait_sensor()/_dep_ok() más
    # abajo no intenten un `wait` de nuevo sobre un pid ya cosechado (error
    # en bash) — este camino (reuso) no necesita el `wait` lazy del camino
    # con ODM: son operaciones livianas, todas terminan rápido de todos modos.
    _SENSOR_WAITED[$_label]=1
    if wait "$pid"; then
      _SENSOR_OK[$_label]=1
      _SENSOR_CODE[$_label]=0
    else
      _SENSOR_CODE[$_label]=$?
      _SENSOR_OK[$_label]=0
      PIPELINE_HAD_FAILURE=1
    fi
  done
  if [[ "$PIPELINE_HAD_FAILURE" -eq 1 ]]; then
    echo "⚠ ADVERTENCIA: falló al menos un recorte/exportación de post-procesamiento — se continúa con lo que sí terminó bien."
    for _label in rgb thermal multispectral dband; do
      [[ "${_SENSOR_OK[$_label]:-1}" -eq 0 ]] && echo "   ❌ ${_label}: falló"
    done
  fi
fi

[[ "$DO_TRIM" -eq 1 ]] && pipeline_progress_done "Reconstrucción y recortes listos"

# Reloj de "post" recién ACÁ, después del bloque de reconstrucción de
# arriba: antes T_POST_START se seteaba ANTES de la reconstrucción y la
# etapa "post" del resumen de tiempos tragaba TODO el ODM — en una corrida
# completa con ODM (barbosa-chorrera: ~9.5 h de reconstrucción) habría
# reportado ~10.5 h de "post" y nada decía dónde estaba el tiempo real.
T_POST_START=$(date +%s)

# La ruta de vuelo se lanzó al fondo al principio de la corrida (ver arriba);
# acá es donde recién hace falta de verdad — compute_flight_quality lee
# outputs/flight_path.geojson para la velocidad de vuelo. En la práctica ya
# terminó hace rato (tarda minutos, la reconstrucción tarda horas), así que
# esto no bloquea nada: solo garantiza el orden.
if declare -f _wait_flight_path >/dev/null; then
  _wait_flight_path
fi

# ── Análisis cruzado ─────────────────────────────────────────────────
# confidence-mask es de SOLO LECTURA: confidence_mask.py lee
# outputs/{rgb,thermal}_orthomosaic.tif (ya definitivos — el único recorte
# espacial de la misión es el casco convexo de trim_low_overlap_edges.py, que
# ya corrió) y solo escribe outputs/confidence_mask.tif, que nadie más lee.
# Antes reescribía esos mismos ortomosaicos in-place con su propia limpieza
# morfológica (motas + parches sueltos), lo que era una condición de carrera
# real contra flight-quality/área corriendo en paralelo — eliminada junto con
# esa limpieza (ver confidence_mask.py).
#
# Antes TAMBIÉN corría sincrónica y primera en el hilo principal del script
# (tenía sentido cuando reescribía archivos compartidos: nadie más podía
# tocarlos mientras tanto). Sin esa razón, correrla sincrónica-primera pasó
# a ser un problema nuevo: confianza SÍ depende de RGB (rgb+térmico), así
# que un `_dep_ok rgb` sincrónico en el hilo principal bloqueaba TODO lo que
# viene después en el script —incluida área, que NO depende de RGB— detrás
# de la reconstrucción de RGB, mucho más lenta (SfM incremental, secuencial
# por diseño). Reportado en vivo. Por eso ahora confianza se lanza en su
# propio subshell de fondo, igual que flight-quality/área — cada una bloquea
# solo contra lo que a ELLA le corresponde, nunca contra las demás.
# Las tres etapas de acá abajo lanzan su subshell SIEMPRE que están pedidas
# (DO_X==1) — la pregunta "¿mi dependencia terminó bien?" (_dep_ok) se
# evalúa DENTRO de cada subshell, no antes de lanzarlo, para que evaluarla
# no bloquee el hilo principal (ver el comentario grande de _wait_sensor()
# más arriba sobre por qué esto importa: confianza sí depende de RGB, y
# evaluar esa pregunta en el hilo principal bloqueaba a área detrás de RGB
# también, aunque área no lo necesite). Cada subshell hace `exit 1` si su
# propia dependencia falló — el wait loop de más abajo lo trata igual que
# cualquier otro fallo real.
declare -A _CROSS_PID_LABEL=()
if [[ "$DO_CONFIANZA" -eq 1 ]]; then
  stage_begin "Máscara de confianza"
  (
    if _dep_ok rgb && _dep_ok thermal; then
      make confidence-mask && python3 scripts/export_cog.py outputs/confidence_mask.tif
    else
      echo "⏭  Máscara de confianza: se salta — depende de RGB y térmico, y al menos uno falló."
      exit 1
    fi
  ) &
  _CROSS_PID_LABEL[$!]="máscara de confianza"
fi
if [[ "$DO_THERMAL" -eq 1 ]]; then
  # Calidad del LEVANTAMIENTO (solape de cámaras, velocidad de vuelo, % de
  # imágenes reconstruidas) — no depende de multiespectral, así que corre
  # siempre que haya térmico. Liviano — no tiene stage_begin propio.
  (
    if _dep_ok thermal; then
      make flight-quality
      # Regenera hotspot+situation.json una vez que TODOS los sensores
      # terminaron y flight_path.geojson está garantizado listo (ver
      # _wait_flight_path más arriba) — la primera pasada de _odm_post()
      # puede haber corrido antes de que la fecha de captura estuviera
      # disponible.
      make compute-thermal-hotspot
      make situation-summary
    else
      echo "⏭  Calidad de vuelo: se salta — depende del térmico, que falló."
      exit 1
    fi
  ) &
  _CROSS_PID_LABEL[$!]="calidad de vuelo"
fi

_CONFIANZA_OK=1
for pid in "${!_CROSS_PID_LABEL[@]}"; do
  if ! wait "$pid"; then
    PIPELINE_HAD_FAILURE=1
    echo "❌ ERROR: falló ${_CROSS_PID_LABEL[$pid]}."
    case "${_CROSS_PID_LABEL[$pid]}" in
      "máscara de confianza")      _CONFIANZA_OK=0 ;;
    esac
  fi
done
[[ "$DO_CONFIANZA" -eq 1 && "$_CONFIANZA_OK" -eq 1 ]] && pipeline_progress_done "Máscara de confianza lista"
[[ "${#_CROSS_PID_LABEL[@]}" -gt 0 ]] && publish_partial

# ── Cierre: acá SÍ hace falta que los cuatro sensores estén resueltos ──
# Ninguna etapa de arriba (confianza/flight-quality/área) tuvo por qué
# esperar a TODOS — cada una esperó solo lo suyo, lazy, vía _dep_ok(). Pero
# tiles/COG/entrega sí publican TODO lo que haya, así que antes de esas
# etapas se termina de esperar cualquier sensor que ninguna de las de arriba
# haya necesitado (p.ej. RGB si la misión no tiene confianza, o banda D, que
# nadie del análisis cruzado pide nunca) — sin esto, ese sensor podría seguir
# corriendo de fondo cuando tiles ya está publicando.
for _label in "${ODM_ORDEN[@]}"; do _wait_sensor "$_label"; done
[[ -n "${SEM_FD:-}" ]] && exec {SEM_FD}<&-

# Tiempos por sensor: cada cadena los dejó en su propio archivo — un
# subshell de fondo no puede exportar variables de vuelta al padre.
for _label in "${ODM_ORDEN[@]}"; do
  _f="outputs/logs/.timing_${_label}"
  [[ -f "$_f" ]] && source "$_f"
done
rm -f outputs/logs/.timing_* outputs/logs/.reusado_* outputs/logs/.sensor_estado_* "${FALLOFLAG:-outputs/logs/.odm_fallo}"

if [[ "$PIPELINE_HAD_FAILURE" -eq 1 ]]; then
  echo ""
  echo "⚠ ADVERTENCIA: al menos un sensor o etapa falló durante la corrida — se continúa con lo que sí terminó bien."
  for _label in "${ODM_ORDEN[@]}"; do
    [[ "${_SENSOR_OK[$_label]:-1}" -eq 0 ]] && echo "   ❌ ${_label}: falló (ver outputs/logs/odm_${_label}.log)"
  done
  echo "   El detalle de cada fallo está más arriba."
fi

_ANY_SENSOR_OK=0
for _label in "${ODM_ORDEN[@]}"; do
  [[ "${_SENSOR_OK[$_label]:-0}" -eq 1 ]] && _ANY_SENSOR_OK=1
done

if [[ "$_ANY_SENSOR_OK" -eq 0 && ${#ODM_ORDEN[@]} -gt 0 ]]; then
  _FATAL_EXIT="$(_fatal_sensor_exit_code)"
  echo ""
  echo "❌ ERROR FATAL: Ningún sensor completó la reconstrucción exitosamente."
  echo "   Cancelando generación de tiles y exportación."
  exit "$_FATAL_EXIT"
fi

# Refresh final de flight_quality.json tras la barrera global de _wait_sensor:
# en rgb+thermal el térmico suele terminar mucho antes que RGB y el pase
# temprano del análisis cruzado corrió mientras odm_rgb aún estaba en vuelo
# (sin reconstruction.json ni dsm.tif/rgb_orthomosaic.tif definitivos).
if [[ ( "${DO_THERMAL:-0}" -eq 1 && "${RUN_RGB:-0}" -eq 1 && "${_SENSOR_OK[rgb]:-0}" -eq 1 ) \
   || ( "${DO_THERMAL:-0}" -eq 1 && "${DO_MS:-0}" -eq 1 && "${_SENSOR_OK[multispectral]:-0}" -eq 1 ) ]]; then
  if ! make flight-quality; then
    echo "❌ ERROR: falló calidad de vuelo."
    PIPELINE_HAD_FAILURE=1
  fi
fi

# Cobertura vs. área volada (outputs/coverage.json): advierte si la
# reconstrucción dejó el mosaico recortado muy por debajo del área real
# volada — el síntoma del bug de planar en terreno con relieve (terminaba
# "bien" con 23-45% de cobertura sin ningún error visible). Corre en
# segundos y nunca corta la corrida (|| true).
python3 scripts/compute_coverage.py || true

# Alerta de focos activos (webhook, si está configurado) + informe de
# emergencia HTML imprimible — best-effort, nunca cortan la corrida.
# RAPTOR_MISSION: la webapp la pasa; en CLI se deriva de la carpeta de
# entrega (o queda 'mision').
export RAPTOR_MISSION="${RAPTOR_MISSION:-$(basename "${EXPORT_DIR:-/input}" 2>/dev/null || echo mision)}"
python3 scripts/notify_alert.py || true
if [[ -f scripts/gcp_utils.py ]]; then
  python3 scripts/gcp_utils.py collect-summary --processing-dir processing --outputs-dir outputs || true
fi
python3 scripts/export_report.py || true

stage_begin "Generación de tiles XYZ"
if make tiles; then
  pipeline_progress_done "Tiles listos para el geovisor"
else
  echo "❌ ERROR: falló la generación de tiles."
  PIPELINE_HAD_FAILURE=1
fi

stage_begin "Exportación cloud-optimized (COG + COPC)"
# Pase de SEGURIDAD, no el primer pase: cada sensor ya exportó sus propios
# productos apenas terminó su post-procesamiento (ver _odm_export en el
# bloque de reconstrucción) y el análisis cruzado exportó confidence_mask.tif
# apenas terminó el suyo — esto corre sin args, así que ambos scripts se
# saltean lo que ya esté listo (export_cog.py chequea el layout COG real,
# export_copc.py compara mtimes) y solo convierten lo que faltaba. COG y COPC
# igual corren juntos entre sí: no comparten entrada ni salida.
make export-cog &
_PID_COG=$!
make export-copc &
_PID_COPC=$!
_EXPORT_FALLO=0
wait "$_PID_COG"  || _EXPORT_FALLO=1
wait "$_PID_COPC" || _EXPORT_FALLO=1
if [[ "$_EXPORT_FALLO" -eq 1 ]]; then
  echo "❌ ERROR: falló la exportación cloud-optimized (COG o COPC)."
  echo "   Revisá los mensajes de arriba — cada una imprime su propio error."
  PIPELINE_HAD_FAILURE=1
else
  pipeline_progress_done "Rasters COG y nubes COPC listos"
fi

# Entrega opcional a la carpeta que eligió el usuario (formato + CRS propios).
if [[ "$DO_ENTREGA" -eq 1 ]]; then
  stage_begin "Exportación a carpeta de entrega"
  if make export-products; then
    pipeline_progress_done "Entrega exportada a ${EXPORT_DIR}"
  else
    echo "❌ ERROR: falló la exportación a la carpeta de entrega."
    PIPELINE_HAD_FAILURE=1
  fi
fi

# Red de seguridad: si alguien agrega un stage_begin y se olvida de su flag en
# STAGE_FLAGS (o al revés), la barra queda desfasada. Se avisa en vez de
# fallar: es cosmético y la misión ya está procesada.
if [[ "$STAGE" -ne "$TOTAL_STAGES" ]]; then
  echo "  ⚠ progreso desfasado: corrieron ${STAGE} etapas pero STAGE_FLAGS declara ${TOTAL_STAGES}."
  echo "    Revisá STAGE_FLAGS en docker/entrypoint.sh."
fi

T_POST_END=$(date +%s)
T_MISSION_END=$(date +%s)
export T_MISSION_START T_MISSION_END
export T_PREP_START="${T_PREP_START:-}" T_PREP_END="${T_PREP_END:-}"
export T_ODM_RGB_START="${T_ODM_RGB_START:-}" T_ODM_RGB_END="${T_ODM_RGB_END:-}"
export T_ODM_THERMAL_START="${T_ODM_THERMAL_START:-}" T_ODM_THERMAL_END="${T_ODM_THERMAL_END:-}"
export T_ODM_MS_START="${T_ODM_MS_START:-}" T_ODM_MS_END="${T_ODM_MS_END:-}"
# T_ODM_DBAND también se exporta (si no, print_timings.py — subproceso, solo
# ve variables exportadas — nunca mostraba la banda D en el resumen).
export T_ODM_DBAND_START="${T_ODM_DBAND_START:-}" T_ODM_DBAND_END="${T_ODM_DBAND_END:-}"
export T_POST_START T_POST_END
python3 scripts/print_timings.py || true

# Todo lo que escribe este contenedor queda dueño de root (corre como root
# adentro), lo que deja los productos ilegibles para el usuario del host —
# ArcGIS/QGIS abiertos desde Windows vía \\wsl$\ los reportan como "no
# válidos" en vez de un error de permisos claro. Se abre a todos los
# usuarios al final de cada corrida, no solo una vez a mano.
chmod -R a+rwX outputs preprocessing processing geovisor/tiles 2>/dev/null || true

# Resumen legible por máquina para automatización/CI (./raptor run --json).
# No debe tumbar la corrida si algo acá falla: los productos ya están escritos.
# El código refleja PIPELINE_HAD_FAILURE (no un 0 fijo): con etapas
# independientes la corrida puede llegar hasta acá con un fallo/salteo parcial
# en el medio (ver _dep_ok más arriba) — antes eso era imposible porque
# cualquier fallo cortaba con exit 1 mucho antes de llegar a este resumen.
python3 scripts/run_summary.py "$PIPELINE_HAD_FAILURE" || echo "  ⚠ no se pudo generar run_summary.json"

echo ""
echo "═══════════════════════════════════════════════════"
if [[ "$PIPELINE_HAD_FAILURE" -eq 1 ]]; then
  echo "  ⚠ Pipeline terminado con fallos parciales (MODE=${MODE})"
else
  echo "  ✅ Pipeline completo (MODE=${MODE})"
fi
echo "═══════════════════════════════════════════════════"
echo "Productos en outputs/ (COG):"
ls -lh outputs/*.tif outputs/indices/*.tif 2>/dev/null | awk '{printf "  %-28s %s\n", $NF, $5}' || true
echo "Nubes de puntos en outputs/ (COPC):"
ls -lh outputs/*.copc.laz 2>/dev/null | awk '{printf "  %-28s %s\n", $NF, $5}' || echo "  (ninguna)"
echo "Tiles (geovisor/tiles/):"
TILE_LAYERS=""
[[ -f "outputs/dsm.tif" || -d "geovisor/tiles/hillshade" ]] && TILE_LAYERS="hillshade"
[[ "$RUN_RGB" -eq 1 ]] && TILE_LAYERS="rgb $TILE_LAYERS"
[[ "$RUN_THERMAL" -eq 1 ]] && TILE_LAYERS="$TILE_LAYERS thermal"
[[ "$RUN_MULTISPECTRAL" -eq 1 ]] && TILE_LAYERS="$TILE_LAYERS ndvi gndvi ndre"
[[ "$DO_DBAND" -eq 1 ]] && TILE_LAYERS="$TILE_LAYERS dband"
for l in $TILE_LAYERS; do
  [[ -d "geovisor/tiles/$l" ]] || continue
  n=$(find "geovisor/tiles/$l" -name '*.png' 2>/dev/null | wc -l || true)
  echo "  $l: ${n} tiles"
done
echo "Logs de esta corrida: outputs/logs/ (VERBOSE=1 para ver todo en vivo la próxima)"

if [[ "$SERVE" -eq 1 ]]; then
  echo ""
  echo "🌐 Geovisor: http://localhost:${PORT}/geovisor/index.html"
  export RAPTOR_RUNS_ROOT="${RAPTOR_RUNS_ROOT:-/app/runs}"
  exec python3 -m webapp.main "$PORT"
fi

# Código de salida real de la corrida — SOLO se llega acá con SERVE=0 (el
# caso normal orquestado por la webapp, ver core/runner.py::PipelineRun, que
# lee este returncode para marcar la corrida como fallida en la UI). Con
# SERVE=1 el `exec` de arriba ya reemplazó este proceso, así que un fallo
# parcial en modo standalone (`docker run ... raptor run`, sin webapp
# orquestando) igual sirve el geovisor con lo que sí se pudo — mejor eso que
# no mostrar nada, que es lo que pasaba antes con el primer exit 1.
if [[ "$PIPELINE_HAD_FAILURE" -eq 1 ]]; then
  exit 1
fi
exit 0
