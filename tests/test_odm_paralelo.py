"""Reparto de la máquina entre proyectos ODM concurrentes, Y el despacho
asíncrono por sensor (preparación → semáforo de reconstrucción → recorte →
exportación) que reemplazó a la barrera global de preparación.

Los cuatro proyectos (rgb_odm, thermal_native_odm, multispectral_odm,
dband_odm) son independientes, pero corrían estrictamente en serie: en
barbosa-picodegallo la fase de SfM incremental de la banda D usó ~1 núcleo
durante 4 h 27 min con los otros 19 esperando su turno.

El riesgo de solaparlos tampoco es teórico — en esta misma máquina ya hubo un
cuelgue por memoria con UN proceso pidiendo demasiados hilos. De ahí que el
reparto sea explícito y memory-aware: correr N a la vez significa que cada uno
se lleva 1/N del presupuesto de RAM Y de los núcleos, no que cada uno pida lo
que pediría solo.

Además, antes había una SEGUNDA barrera: TODAS las preparaciones (RGB,
multiespectral, térmico, banda D) tenían que terminar antes de que
CUALQUIERA pudiera empezar a reconstruir — aunque la preparación del térmico
(20-40 min cada 200 fotos, invoca el SDK de DJI foto por foto) no tiene nada
que ver con la de los demás (segundos a minutos). Ahora cada sensor prepara
y recién compite por un cupo de reconstrucción cuando SU preparación termina
— ver TestDespachoAsincronoPorSensor.
"""

import json
import os
import re
import subprocess

import pytest

import hardware
from hardware import MIN_HILOS_POR_PROYECTO, odm_slots

ENTRYPOINT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docker", "entrypoint.sh")

RGB_MP, MS_MP, TERMICO_MP = 12.3, 5.0, 0.33


@pytest.fixture
def maquina(monkeypatch):
    """Fija núcleos y RAM disponible: el reparto no puede depender de en qué
    máquina corran los tests."""
    monkeypatch.setattr(hardware, "_gpu_dense_offload", lambda: False)

    def _fijar(cores, mem_mb):
        monkeypatch.setattr(hardware, "cpu_count", lambda: cores)
        monkeypatch.setattr(hardware, "mem_available_mb", lambda: mem_mb)

    return _fijar


class TestOdmSlots:
    def test_reparte_el_presupuesto_no_lo_duplica(self, maquina):
        """Lo que este módulo existe para evitar: dos proyectos pidiendo cada
        uno lo que pedirían solos."""
        maquina(64, 96 * 1024)
        solo = odm_slots([RGB_MP])["hilos"][0]
        juntos = odm_slots([RGB_MP, RGB_MP])

        assert juntos["slots"] == 2
        assert sum(juntos["hilos"]) <= solo + 1, (
            f"dos proyectos juntos ({juntos['hilos']}) no pueden sumar más "
            f"hilos que uno solo con toda la máquina ({solo})"
        )

    def test_el_rgb_no_comparte_en_una_maquina_chica(self, maquina):
        """12.3 MP son ~6.3 GB por hilo en MVS: en 23 GB no entra con nadie
        más sin quedar por debajo del mínimo, y ahí correr solo es lo
        correcto — su etapa densa necesita de verdad esa memoria."""
        maquina(20, 20480)
        assert odm_slots([RGB_MP, MS_MP])["slots"] == 1

    def test_en_64gb_y_72gb_no_solapa_rgb_y_termico_en_modo_auto(self, maquina, monkeypatch):
        """En máquinas de <= 72 GB RAM libres (p. ej. 64 GB reales con GPU),
        modo auto fuerza slots=1 para evitar OOM al correr RGB + térmico juntos."""
        monkeypatch.setattr(hardware, "_gpu_dense_offload", lambda: True)
        maquina(16, 60 * 1024)
        assert odm_slots([RGB_MP, TERMICO_MP])["slots"] == 1
        maquina(32, 72 * 1024)
        assert odm_slots([RGB_MP, TERMICO_MP])["slots"] == 1

    def test_en_96gb_y_256gb_si_solapa_en_modo_auto(self, maquina):
        """Nada de esto puede ser un número fijo: en un servidor con RAM de
        sobra (> 72 GB libres) los mismos proyectos tienen que solaparse."""
        maquina(32, 96 * 1024)
        assert odm_slots([RGB_MP, TERMICO_MP])["slots"] == 2
        maquina(64, 256 * 1024)
        assert odm_slots([RGB_MP, MS_MP])["slots"] == 2

    def test_max_paralelo_explicito_permite_forzar_si_cabe_en_ram(self, maquina):
        """RAPTOR_ODM_PARALELO=2 explícito permite solapar por debajo de 72 GB
        siempre que la cuenta memory-aware mantenga MIN_HILOS_POR_PROYECTO."""
        maquina(20, 20480)
        assert odm_slots([MS_MP, MS_MP])["slots"] == 1
        assert odm_slots([MS_MP, MS_MP], max_paralelo=2)["slots"] == 2

    def test_hilos_fase2_no_se_inflan_por_gpu_dense_ram_factor(self, maquina, monkeypatch):
        """Fase 2 ejecuta etapas 100% CPU (odm_meshing, mvs_texturing, odm_dem):
        odm_slots() no debe duplicar hilos por GPU_DENSE_RAM_FACTOR=0.5."""
        maquina(16, 56 * 1024)
        monkeypatch.setattr(hardware, "_gpu_dense_offload", lambda: False)
        sin_gpu = odm_slots([RGB_MP])["hilos"]
        monkeypatch.setattr(hardware, "_gpu_dense_offload", lambda: True)
        con_gpu = odm_slots([RGB_MP])["hilos"]
        assert con_gpu == sin_gpu

    def test_nunca_por_debajo_del_minimo_util(self, maquina):
        maquina(20, 20480)
        r = odm_slots([MS_MP, MS_MP, TERMICO_MP], max_paralelo=2)
        for h in r["hilos"][: r["slots"]]:
            assert h >= MIN_HILOS_POR_PROYECTO

    def test_reparte_tambien_la_fase_liviana(self, maquina):
        """Si solo se repartiera la fase pesada, dos proyectos solapados
        pedirían CADA UNO la concurrencia liviana entera — 16 hilos a ~1 GB
        cada uno, o sea 32 GB entre los dos. Exactamente la suma sin
        coordinar que ya causó un cuelgue."""
        maquina(20, 20480)
        solo = odm_slots([MS_MP])["hilos_light"][0]
        juntos = odm_slots([MS_MP, MS_MP], max_paralelo=2)
        assert juntos["slots"] == 2
        assert sum(juntos["hilos_light"]) <= solo + 1

    def test_nunca_mas_hilos_que_nucleos(self, maquina):
        maquina(4, 512 * 1024)  # RAM de sobra, pocos núcleos
        r = odm_slots([MS_MP, MS_MP])
        assert sum(r["hilos"][: r["slots"]]) <= 4
        assert sum(r["hilos_light"][: r["slots"]]) <= 4

    def test_max_concurrency_cae_a_secuencial(self, maquina):
        """MAX_CONCURRENCY es la perilla de 'cuidame la memoria': respetarla
        lanzando varios proyectos con ese valor cada uno sería lo contrario
        de lo que pide."""
        maquina(64, 256 * 1024)
        r = odm_slots([RGB_MP, MS_MP], override=4)
        assert r["slots"] == 1
        assert r["hilos"] == [4, 4]

    def test_sin_dato_de_memoria_no_arriesga(self, maquina):
        maquina(20, None)
        assert odm_slots([MS_MP, MS_MP])["slots"] == 1

    def test_un_solo_proyecto(self, maquina):
        maquina(20, 20480)
        r = odm_slots([MS_MP])
        assert r["slots"] == 1 and len(r["hilos"]) == 1

    def test_sin_proyectos(self, maquina):
        maquina(20, 20480)
        assert odm_slots([]) == {"slots": 0, "hilos": [], "hilos_light": []}

    def test_cli_devuelve_json(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        r = subprocess.run(
            ["python3", os.path.join(repo, "scripts", "hardware.py"), "odm-slots", "5", "5", "--max-paralelo", "1"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stderr
        datos = json.loads(r.stdout)
        assert datos["slots"] == 1
        assert len(datos["hilos"]) == 2


def _bloque_odm_args():
    """Solo la función _odm_args() — para probar el string de argumentos por
    sensor sin tener que correr todo el despacho."""
    src = open(ENTRYPOINT, encoding="utf-8").read()
    ini = src.index("_odm_args() {")
    fin = src.index("\n}\n", ini) + 3
    return src[ini:fin]


class TestFastOrthophotoEnRgb:
    """--fast-orthophoto en RGB (vistazo/rápido, ver FAST_ORTHOPHOTO_RGB en
    entrypoint.sh): salta DensifyPointCloud, el mismo salto que banda D ya
    usa siempre. Confirmado en vivo (misión mision_2026-08-08, 1199 fotos):
    esa sola etapa se llevó ~11 de ~15h con GPU activa — el costo es ~lineal
    por foto y "pc-quality low" no lo evita. A diferencia de banda D, en RGB
    queda atado al preset: RGB es la fuente del DSM de la misión, así que
    estándar/alta/máxima mantienen la nube densa completa."""

    def _args_rgb(self, fast, extra_vars=""):
        guion = (
            f"""
set -uo pipefail
FEAT_QUALITY=medium; ODM_RES_CM=15; MIN_FEATURES=4000; MATCHER_NEIGHBORS=8
PC_QUALITY=low; SFM_ALGORITHM=planar
FAST_ORTHOPHOTO_RGB={fast}
{extra_vars}
"""
            + _bloque_odm_args()
            + "\n_odm_args rgb\n"
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout

    def test_rapido_agrega_fast_orthophoto(self):
        assert "--fast-orthophoto" in self._args_rgb(fast=1)

    def test_estandar_no_lo_agrega(self):
        assert "--fast-orthophoto" not in self._args_rgb(fast=0)

    def test_dsm_se_pide_en_los_dos_casos(self):
        """--fast-orthophoto no reemplaza --dsm: sigue pidiéndose, solo que
        va a salir de la nube dispersa en vez de la densa."""
        assert "--dsm" in self._args_rgb(fast=1)
        assert "--dsm" in self._args_rgb(fast=0)

    def _args_ms(self, fast):
        guion = (
            f"""
set -uo pipefail
FEAT_QUALITY=medium; ODM_RES_CM=15; MIN_FEATURES=4000; MATCHER_NEIGHBORS=8
PC_QUALITY=low; SFM_ALGORITHM=planar
FAST_ORTHOPHOTO_RGB={fast}
RUN_RGB=1
"""
            + _bloque_odm_args()
            + "\n_odm_args multispectral\n"
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout

    def test_multispectral_sigue_la_misma_decision_que_rgb(self):
        """El preset decide para TODOS los sensores, no solo RGB: ningún
        producto multiespectral (ortomosaico, NDVI/GNDVI/NDRE/MSAVI2) consume
        la nube densa. Cuando solo RGB la saltaba, el multiespectral quedaba
        como nuevo camino crítico — 60 min contra los ~50 de RGB, medido en
        medellin_palmas."""
        assert "--fast-orthophoto" in self._args_ms(fast=1)
        assert "--fast-orthophoto" not in self._args_ms(fast=0)
        # --dsm se sigue pidiendo en los dos casos (sale de la dispersa).
        assert "--dsm" in self._args_ms(fast=1)


class TestB1OdmArgsPopsiftSkip3dYTermico:
    """Hardening B1 en _odm_args(): --skip-3dmodel default + opt-in 3D con
    techo --mesh-size 200000, PopSift GPU (--feature-type sift), --matcher-type flann
    y tuning LWIR para térmico no-táctico."""

    def _eval(self, sensor, extra_vars=""):
        guion = (
            f"""
set -uo pipefail
PRESET_NOMBRE=cartografico
FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000; MATCHER_NEIGHBORS=12
PC_QUALITY=medium; SFM_ALGORITHM=incremental
FAST_ORTHOPHOTO_RGB=0; FAST_ORTHOPHOTO_THERMAL=0
{extra_vars}
"""
            + _bloque_odm_args()
            + f"\n_odm_args {sensor}\n"
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stdout + r.stderr
        return " ".join(r.stdout.split())

    def test_rgb_y_ms_gpu_popsift_flann_y_skip_3dmodel_por_defecto(self):
        rgb_gpu = self._eval("rgb", "GPU_DISPONIBLE=1")
        assert "--feature-type sift" in rgb_gpu
        assert "--matcher-type flann" in rgb_gpu
        assert "--skip-3dmodel" in rgb_gpu
        assert "--mesh-size" not in rgb_gpu

        rgb_cpu = self._eval("rgb", "GPU_DISPONIBLE=0")
        assert "--feature-type" not in rgb_cpu
        assert "--matcher-type flann" in rgb_cpu
        assert "--skip-3dmodel" in rgb_cpu

        rgb_ovr = self._eval("rgb", "GPU_DISPONIBLE=1; RAPTOR_FEATURE_TYPE=dspsift")
        assert "--feature-type dspsift" in rgb_ovr

        ms_gpu = self._eval("multispectral", "GPU_DISPONIBLE=1")
        assert "--feature-type sift" in ms_gpu
        assert "--matcher-type flann" in ms_gpu
        assert "--skip-3dmodel" in ms_gpu

    def test_opt_in_3d_aplica_techo_mesh_size_200000_sin_pisar_tactico(self):
        rgb_3d = self._eval("rgb", "GPU_DISPONIBLE=0; RAPTOR_BUILD_3DMODEL=1")
        assert "--skip-3dmodel" not in rgb_3d
        assert "--mesh-size 200000" in rgb_3d

        tactico_3d = self._eval(
            "rgb", "PRESET_NOMBRE=tactico; FAST_ORTHOPHOTO_RGB=1; GPU_DISPONIBLE=0; RAPTOR_BUILD_3DMODEL=1"
        )
        assert "--skip-3dmodel" not in tactico_3d
        assert "--mesh-size 20000" in tactico_3d
        assert "--mesh-size 200000" not in tactico_3d

    def test_termico_lwir_sift_ultra_18000_16_solo_en_no_tactico(self):
        th_cart = self._eval("thermal", "GPU_DISPONIBLE=0; FAST_ORTHOPHOTO_THERMAL=0")
        assert "--feature-type sift" in th_cart
        assert "--matcher-type flann" in th_cart
        assert "--pc-quality ultra" in th_cart
        assert "--min-num-features 18000" in th_cart
        assert "--matcher-neighbors 16" in th_cart
        assert "--radiometric-calibration camera" in th_cart
        assert "--texturing-skip-global-seam-leveling" in th_cart
        assert "--skip-3dmodel" in th_cart

        # Táctico no infla innecesariamente
        th_tac = self._eval(
            "thermal",
            "PRESET_NOMBRE=tactico; PC_QUALITY=low; MIN_FEATURES=3000; MATCHER_NEIGHBORS=4; FAST_ORTHOPHOTO_THERMAL=1",
        )
        assert "--feature-type sift" in th_tac
        assert "--pc-quality low" in th_tac
        assert "--min-num-features 3000" in th_tac
        assert "--matcher-neighbors 4" in th_tac

        # Respeta override RAPTOR_THERMAL_FEATURE_TYPE
        th_ovr = self._eval("thermal", "RAPTOR_THERMAL_FEATURE_TYPE=dspsift")
        assert "--feature-type dspsift" in th_ovr


def _bloque_odm_mp():
    """Solo la función _odm_mp() — para probar el perfil de MP por sensor
    sin correr todo el despacho."""
    src = open(ENTRYPOINT, encoding="utf-8").read()
    ini = src.index("_odm_mp() {")
    fin = src.index("\n}\n", ini) + 3
    return src[ini:fin]


class TestPerfilDeMemoriaRgbConFastOrthophoto:
    """Bug real, encontrado en vivo (misión mision_2026-08-08, vistazo +
    escarpado): con --fast-orthophoto, RGB NUNCA corre DensifyPointCloud (ver
    run_odm() — sin esa bandera en los args no hay fase pesada separada), así
    que reservarle la máquina entera con el perfil de 12.3 MP (calibrado para
    la etapa que ya no corre) le negaba el solapamiento con otro sensor sin
    necesidad real. Confirmado en vivo: 10% CPU y >15 GB libres mientras RGB
    reconstruía solo, con térmico ya terminado."""

    def _mp(self, fast, tmp_path):
        guion = (
            f"""
set -uo pipefail
FAST_ORTHOPHOTO_RGB={fast}
"""
            + _bloque_odm_mp()
            + "\n_odm_mp rgb\n"
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stdout + r.stderr
        return float(r.stdout.strip())

    def test_perfil_completo_sin_fast_orthophoto(self, tmp_path):
        assert self._mp(fast=0, tmp_path=tmp_path) == 12.3

    def test_perfil_reducido_con_fast_orthophoto(self, tmp_path):
        """Reducido, no al nivel de térmico: texturizar sobre las imágenes
        "undistorted" (casi resolución nativa) sigue siendo más caro que el
        perfil liviano del SfM (LIGHT_MP en hardware.py)."""
        mp = self._mp(fast=1, tmp_path=tmp_path)
        assert mp < 12.3
        assert mp > 0.33

    def _mps_otros(self, fast):
        guion = (
            f"""
set -uo pipefail
FAST_ORTHOPHOTO_RGB={fast}
"""
            + _bloque_odm_mp()
            + "\n_odm_mp thermal\n_odm_mp multispectral\n_odm_mp dband\n"
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout.split()

    def test_multispectral_baja_su_perfil_con_fast_orthophoto(self):
        """El multiespectral también saltea la densa con el preset (ver
        _odm_args), así que su pico de memoria por hilo baja igual que el de
        RGB. Térmico (0.33, ya mínimo) y banda D (que usa --fast-orthophoto
        siempre por su cuenta, no por esta variable) no cambian."""
        th_f, ms_f, db_f = self._mps_otros(fast=1)
        th_n, ms_n, db_n = self._mps_otros(fast=0)
        assert (th_f, db_f) == (th_n, db_n) == ("0.33", "5")
        assert float(ms_f) < float(ms_n) == 5.0


def _bloque_despacho():
    """El bloque REAL de entrypoint.sh: las funciones _odm_mp/_odm_proyecto/
    _odm_prep/_odm_args/_odm_post/_odm_export, la lista ODM_ORDEN, y el
    despacho asíncrono por sensor (semáforo de reconstrucción + camino de
    reuso con SKIP_ODM=1) — hasta el chequeo de fallo inclusive, que es
    parte de lo que hay que probar (sin él, un fallo de reconstrucción
    seguiría de largo)."""
    src = open(ENTRYPOINT, encoding="utf-8").read()
    ini = src.index("_odm_mp() {")
    fin = src.index('[[ "$DO_TRIM" -eq 1 ]] && pipeline_progress_done "Reconstrucción y recortes listos"', ini)
    return src[ini:fin]


STUBS_COMUNES = r"""
set -uo pipefail
SKIP_ODM=0
PRESET=estandar; PRESET_NOMBRE=estandar; PRESET_TITULO=Estándar
PC_QUALITY=medium; FEAT_QUALITY=high; ODM_RES_CM=4; MIN_FEATURES=8000
SFM_ALGORITHM=incremental; MATCHER_NEIGHBORS=8
HYBRID_BA=1; HYBRID_BA_FLAG=(--use-hybrid-bundle-adjustment)
FAST_ORTHOPHOTO_RGB=0
PREP_SPLIT=4
nproc() { echo 20; }
publish_partial() { :; }
"""


class TestDespachoAsincronoPorSensor:
    """El despacho REAL: cada sensor prepara (make prepare-X / la cadena
    térmica) de forma independiente, y recién compite por un cupo de
    reconstrucción cuando SU preparación termina — no cuando terminan las
    de los demás."""

    def _correr(self, tmp_path, orden, slots="1", extra=""):
        guion = (
            STUBS_COMUNES
            + f"""
cd "{tmp_path}"
mkdir -p outputs/logs scripts
RUN_RGB=0; RUN_THERMAL=0; RUN_MULTISPECTRAL=0; DO_DBAND=0
{chr(10).join(f"{v}=1" for v in orden)}
T0=$(date +%s%N)
marca() {{ echo "MARCA $1 $(( ($(date +%s%N)-T0)/1000000 ))" >> traza.txt; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '%s\n4 4 4 4\n8 8 8 8\n' {slots}
    return 0
  fi
  if [[ "$1" == scripts/export_* ]]; then
    echo "$*" >> exports.txt
    return 0
  fi
  command python3 "$@"
}}
"""
            + extra
            + "\n"
            + _bloque_despacho()
            + '\necho "SALIDA=$?"\n'
        )
        return subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=30, cwd=str(tmp_path))

    def _marcas(self, tmp_path):
        eventos = {}
        f = tmp_path / "traza.txt"
        if not f.is_file():
            return eventos
        for linea in f.read_text().splitlines():
            _, resto = linea.split(" ", 1)
            nombre, t = resto.rsplit(" ", 1)
            eventos[nombre] = int(t)
        return eventos

    def test_un_sensor_rapido_no_espera_la_preparacion_del_lento(self, tmp_path):
        """El caso central: RGB (preparación instantánea) tiene que poder
        arrancar A RECONSTRUIR antes de que el térmico (preparación lenta)
        termine la SUYA — antes, una barrera común los igualaba a todos por
        el más lento."""
        extra = r"""
make() {
  case "$1" in
    prepare-rgb) marca "rgb-prep-lista" ;;
    sdk-convert) sleep 0.4 ;;
    denoise-thermal) : ;;
    prepare-thermal-native) marca "thermal-prep-lista" ;;
    *) : ;;
  esac
}
run_odm() {
  marca "$1-reconstruccion-inicio"
  [[ "$1" == "rgb" ]] && sleep 0.05
  return 0
}
"""
        r = self._correr(tmp_path, ["RUN_RGB", "RUN_THERMAL"], slots="2", extra=extra)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        m = self._marcas(tmp_path)
        assert set(m) >= {"rgb-prep-lista", "thermal-prep-lista", "rgb-reconstruccion-inicio"}
        # RGB entró a reconstruir ANTES de que el térmico terminara de
        # preparar — la barrera vieja lo hubiera obligado a esperar hasta
        # thermal-prep-lista.
        assert m["rgb-reconstruccion-inicio"] < m["thermal-prep-lista"], m

    def test_la_cadena_termica_sigue_siendo_secuencial_puertas_adentro(self, tmp_path):
        """sdk-convert → denoise-thermal → prepare-thermal-native sigue
        siendo una cadena (cada uno depende del anterior) aunque el sensor
        entero corra independiente de los demás."""
        extra = r"""
make() {
  case "$1" in
    sdk-convert) sleep 0.1; echo "orden:sdk-convert" ;;
    denoise-thermal) echo "orden:denoise-thermal" ;;
    prepare-thermal-native) echo "orden:prepare-thermal-native" ;;
    *) : ;;
  esac
}
run_odm() { :; }
"""
        r = self._correr(tmp_path, ["RUN_THERMAL"], extra=extra)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        orden = re.findall(r"orden:(\S+)", r.stdout)
        assert orden == ["sdk-convert", "denoise-thermal", "prepare-thermal-native"]

    def test_presupuesto_de_concurrencia_no_se_le_pasa_a_rgb_ni_a_termico(self, tmp_path):
        """PREP_SPLIT es para multiespectral/banda D — prepare-rgb no tiene
        hilos propios, y sdk-convert usa su propio perfil liviano
        (safe_concurrency(0.33) adentro del script, no este presupuesto)."""
        extra = r"""
make() {
  case "$1" in
    prepare-rgb) echo "rgb:MAX_CONCURRENCY=${MAX_CONCURRENCY:-sin-fijar}" ;;
    prepare-multispectral) echo "ms:MAX_CONCURRENCY=${MAX_CONCURRENCY:-sin-fijar}" ;;
    sdk-convert) echo "th:MAX_CONCURRENCY=${MAX_CONCURRENCY:-sin-fijar}" ;;
    *) : ;;
  esac
}
run_odm() { :; }
"""
        r = self._correr(tmp_path, ["RUN_RGB", "RUN_THERMAL", "RUN_MULTISPECTRAL"], slots="3", extra=extra)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        assert "rgb:MAX_CONCURRENCY=sin-fijar" in r.stdout
        assert "ms:MAX_CONCURRENCY=4" in r.stdout
        assert "th:MAX_CONCURRENCY=sin-fijar" in r.stdout

    def test_una_preparacion_que_falla_no_llega_a_reconstruir(self, tmp_path):
        """La preparación fallida corta SU PROPIA cadena de sensor (set -e
        en el subshell, antes de llegar a run_odm) — pero con etapas
        independientes ya no corta el resto de la corrida (antes: exit 1
        apenas terminaba el `wait` de todos los sensores).

        El bloque de despacho (_bloque_despacho) YA NO espera a ningún
        sensor de forma eager (ver el `wait` lazy en _wait_sensor/_dep_ok,
        que vive más abajo en el análisis cruzado, fuera de este bloque) —
        así que el fallo real de RGB queda ahí, sin descubrir todavía, hasta
        que algo pregunte por él. Eso se prueba en test_analisis_cruzado.py;
        acá solo importa que el subshell de RGB no llegue a run_odm y que el
        bloque de despacho en sí no aborte."""
        extra = r"""
make() { [[ "$1" == "prepare-rgb" ]] && exit 1; :; }
run_odm() { echo "NO-DEBERIA-CORRER" >> traza.txt; }
"""
        r = self._correr(tmp_path, ["RUN_RGB"], extra=extra)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        assert not (tmp_path / "traza.txt").exists() or "NO-DEBERIA-CORRER" not in (tmp_path / "traza.txt").read_text()

    def test_solo_preparan_los_sensores_presentes(self, tmp_path):
        extra = r"""
make() { echo "make:$1"; }
run_odm() { :; }
"""
        r = self._correr(tmp_path, ["RUN_MULTISPECTRAL"], extra=extra)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        assert "make:prepare-rgb" not in r.stdout
        assert "make:sdk-convert" not in r.stdout
        assert "make:prepare-multispectral" in r.stdout


class TestSemaforoDeReconstruccion:
    def _correr(self, tmp_path, orden, slots, dormir="0.3"):
        guion = (
            STUBS_COMUNES
            + f"""
cd "{tmp_path}"
mkdir -p outputs/logs scripts
RUN_RGB=0; RUN_THERMAL=0; RUN_MULTISPECTRAL=0; DO_DBAND=0
{chr(10).join(f"{v}=1" for v in orden)}
make() {{ [[ "$1" == prepare-* ]] && return 0; echo "make $*" >> makes.txt; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    printf '%s\n4 4 4 4\n8 8 8 8\n' {slots}
    return 0
  fi
  if [[ "$1" == scripts/export_* ]]; then return 0; fi
  command python3 "$@"
}}
run_odm() {{
  echo "INICIO $1 $(date +%s%N)" >> traza.txt
  sleep {dormir}
  echo "FIN $1 $(date +%s%N)" >> traza.txt
}}
"""
            + _bloque_despacho()
            + '\necho "SALIDA=$?"\n'
        )
        return subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=30, cwd=str(tmp_path))

    def _intervalos(self, tmp_path):
        eventos = {}
        for linea in (tmp_path / "traza.txt").read_text().splitlines():
            tipo, label, t = linea.split()
            eventos.setdefault(label, {})[tipo] = int(t)
        return eventos

    def test_con_un_slot_no_se_solapan(self, tmp_path):
        r = self._correr(tmp_path, ["RUN_MULTISPECTRAL", "DO_DBAND"], slots=1)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        ev = self._intervalos(tmp_path)
        assert set(ev) == {"multispectral", "dband"}
        assert (
            ev["dband"]["INICIO"] >= ev["multispectral"]["FIN"] or ev["multispectral"]["INICIO"] >= ev["dband"]["FIN"]
        ), ev

    def test_con_dos_slots_si_se_solapan(self, tmp_path):
        r = self._correr(tmp_path, ["RUN_MULTISPECTRAL", "DO_DBAND"], slots=2)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        ev = self._intervalos(tmp_path)
        a, b = ev["multispectral"], ev["dband"]
        assert a["INICIO"] < b["FIN"] and b["INICIO"] < a["FIN"], f"con 2 slots tenían que solaparse: {ev}"

    def test_escena_grande_fuerza_slots_1_en_entrypoint(self, tmp_path):
        """Si algún sensor activo supera RAPTOR_LARGE_SCENE_PHOTOS, entrypoint.sh
        fuerza slots=1 incluso si hardware.py devolviera 2."""
        guion = (
            STUBS_COMUNES
            + f"""
cd "{tmp_path}"
mkdir -p outputs/logs scripts
RUN_RGB=1; RUN_THERMAL=1; RUN_MULTISPECTRAL=0; DO_DBAND=0
RGB_COUNT=1200; TH_COUNT=400
RAPTOR_LARGE_SCENE_PHOTOS=1000
make() {{ return 0; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then
    echo "HW_ARGS:$*" >> hw_calls.txt
    printf '2\\n4 4\\n8 8\\n'
    return 0
  fi
  if [[ "$1" == scripts/export_* || "$1" == scripts/notify_* ]]; then return 0; fi
  command python3 "$@"
}}
run_odm() {{
  echo "INICIO $1 $(date +%s%N)" >> traza.txt
  sleep 0.25
  echo "FIN $1 $(date +%s%N)" >> traza.txt
}}
"""
            + _bloque_despacho()
            + '\n_wait_sensor rgb; _wait_sensor thermal; echo "SALIDA=$?"\n'
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=30, cwd=str(tmp_path))
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        assert "--max-paralelo 1" in (tmp_path / "hw_calls.txt").read_text(encoding="utf-8")
        assert "escena grande > 1000 fotos" in r.stdout
        ev = self._intervalos(tmp_path)
        assert ev["thermal"]["INICIO"] >= ev["rgb"]["FIN"] or ev["rgb"]["INICIO"] >= ev["thermal"]["FIN"], ev

    def test_lanza_el_recorte_y_la_exportacion_de_cada_sensor_al_terminar(self, tmp_path):
        r = self._correr(tmp_path, ["RUN_MULTISPECTRAL", "DO_DBAND"], slots=2)
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        makes = (tmp_path / "makes.txt").read_text()
        assert "trim-edges-multispectral" in makes
        assert "compute-indices" in makes
        assert "trim-edges-dband" in makes

    def test_un_fallo_no_arranca_lo_pendiente_pero_ya_no_corta_toda_la_corrida(self, tmp_path):
        """run_odm() reintenta hasta _ODM_REINTENTOS (2) veces antes de dar
        el sensor por perdido — reportado en vivo, dos misiones reales
        distintas vieron a ODM/OpenSfM abortar con un "No such file or
        directory" transitorio sobre un archivo que sí existía (workers de
        joblib/loky bajo I/O concurrente pesado, código de la imagen base,
        no de este repo). El stub de acá SIEMPRE falla (exit 7), así que
        agota los dos intentos antes de dar el sensor por perdido.

        Con etapas independientes, ese fallo YA NO corta el resto de la
        corrida (antes: exit 1 apenas terminaba el `wait` de todos los
        sensores) — pero el semáforo + FALLOFLAG (sin cambios) siguen
        evitando que lo que estaba en cola detrás arranque a reconstruir:
        dband nunca llega a llamar run_odm.

        El bloque de despacho en sí ya no espera de forma eager a ningún
        sensor (ver _wait_sensor/_dep_ok, más abajo en el análisis cruzado,
        fuera de este bloque) — así que acá no hay ningún mensaje de "falló
        la reconstrucción" que buscar: ese descubrimiento/reporte pasa
        recién cuando algo pregunta por el sensor, probado en
        test_analisis_cruzado.py."""
        guion = (
            STUBS_COMUNES
            + f"""
cd "{tmp_path}"
mkdir -p outputs/logs scripts
RUN_RGB=0; RUN_THERMAL=0; RUN_MULTISPECTRAL=1; DO_DBAND=1
make() {{ [[ "$1" == prepare-* ]] && return 0; echo "make $*" >> makes.txt; }}
python3() {{
  if [[ "$1" == "scripts/hardware.py" ]]; then printf '1\n4 4\n8 8\n'; return 0; fi
  if [[ "$1" == scripts/export_* ]]; then return 0; fi
  command python3 "$@"
}}
run_odm() {{ echo "CORRIO $1" >> traza2.txt; exit 7; }}
"""
            + _bloque_despacho()
            + '\necho "SALIDA=$?"\n'
        )
        r = subprocess.run(["bash", "-c", guion], capture_output=True, text=True, timeout=30, cwd=str(tmp_path))
        assert "SALIDA=0" in r.stdout, r.stdout + r.stderr
        assert "reintentando" in r.stdout, r.stdout
        # El semáforo de UN cupo decide cuál de los dos sensores (multiespectral,
        # banda D) lo agarra primero — no el orden en ODM_ORDEN, que no es una
        # garantía de scheduling real. Cualquiera de los dos puede ganar la
        # carrera y fallar primero (2 intentos, por los reintentos); lo que
        # importa es que el OTRO quede bloqueado por FALLOFLAG con CERO intentos,
        # sea cual sea el que ganó.
        traza2 = (tmp_path / "traza2.txt").read_text() if (tmp_path / "traza2.txt").exists() else ""
        corrio_ms = traza2.count("CORRIO multispectral")
        corrio_dband = traza2.count("CORRIO dband")
        assert (corrio_ms, corrio_dband) in [(2, 0), (0, 2)], (
            f"exactamente un sensor tenía que intentar reconstruir (2 veces, "
            f"por los reintentos) y el otro cero, bloqueado por FALLOFLAG: "
            f"multispectral={corrio_ms} dband={corrio_dband}\n{traza2}"
        )
        corridas = (tmp_path / "traza2.txt").read_text().splitlines()
        assert len(corridas) == 2, corridas


class TestMemAvailableCgroup:
    """mem_available_mb() debe respetar cuotas cgroup Docker (--memory /
    RAPTOR_DOCKER_MEMORY) tanto en cgroup v2 como fallback cgroup v1."""

    def test_mem_available_mb_respeta_cgroup_v2_menor_que_proc_meminfo(self, tmp_path, monkeypatch):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemTotal:       131072000 kB\nMemAvailable:   65536000 kB\n", encoding="utf-8")
        cg_root = tmp_path / "cgroup_v2"
        cg_root.mkdir()
        # 16 GiB max - 2 GiB current = 14 GiB = 14336 MiB (< 64000 MiB de /proc/meminfo)
        (cg_root / "memory.max").write_text(str(16 * 1024**3) + "\n", encoding="utf-8")
        (cg_root / "memory.current").write_text(str(2 * 1024**3) + "\n", encoding="utf-8")

        monkeypatch.setattr(hardware, "_PROC_MEMINFO", str(meminfo))
        monkeypatch.setattr(hardware, "_CGROUP_ROOT", str(cg_root))

        assert hardware.mem_available_mb() == 14336

        # Si el límite cgroup v2 es mayor que /proc/meminfo, gana /proc/meminfo
        (cg_root / "memory.max").write_text(str(128 * 1024**3) + "\n", encoding="utf-8")
        assert hardware.mem_available_mb() == 64000

        # Si memory.max es "max" (sin cuota), conserva comportamiento /proc/meminfo
        (cg_root / "memory.max").write_text("max\n", encoding="utf-8")
        assert hardware.mem_available_mb() == 64000

        # Si current >= max, se acota a 0 (nunca negativo ni None)
        (cg_root / "memory.max").write_text(str(4 * 1024**3) + "\n", encoding="utf-8")
        (cg_root / "memory.current").write_text(str(5 * 1024**3) + "\n", encoding="utf-8")
        assert hardware.mem_available_mb() == 0

    def test_mem_available_mb_fallback_cgroup_v1_e_ignora_limite_no_acotado(self, tmp_path, monkeypatch):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemAvailable:   65536000 kB\n", encoding="utf-8")
        cg_root = tmp_path / "cgroup_v1"
        (cg_root / "memory").mkdir(parents=True)
        # 8 GiB limit - 1 GiB usage = 7168 MiB
        (cg_root / "memory" / "memory.limit_in_bytes").write_text(str(8 * 1024**3) + "\n", encoding="utf-8")
        (cg_root / "memory" / "memory.usage_in_bytes").write_text(str(1 * 1024**3) + "\n", encoding="utf-8")

        monkeypatch.setattr(hardware, "_PROC_MEMINFO", str(meminfo))
        monkeypatch.setattr(hardware, "_CGROUP_ROOT", str(cg_root))

        assert hardware.mem_available_mb() == 7168

        # Límite enorme no acotado (>= 1 << 60) se ignora y devuelve /proc/meminfo
        (cg_root / "memory" / "memory.limit_in_bytes").write_text(str(1 << 62) + "\n", encoding="utf-8")
        assert hardware.mem_available_mb() == 64000
