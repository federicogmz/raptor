"""Activación de misión (symlinks) + invocación del pipeline real
(docker/entrypoint.sh) como subprocess, reusando toda la lógica ya
validada — este módulo no reimplementa nada del pipeline, solo lo orquesta.
Lo usa webapp/main.py.
"""

import asyncio
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Optional

from core.config import apply_config_tool_env
from core.platform_utils import (
    _posix_descendant_pids,
    is_windows,
    kill_process_tree,
    popen_new_group_kwargs,
    runtime_mode,
)

_DEFAULT_APP_DIR = "/app" if Path("/app/geovisor").is_dir() else str(Path(__file__).resolve().parent.parent)
APP_DIR = Path(os.environ.get("RAPTOR_APP_DIR", _DEFAULT_APP_DIR))
LINKED_DIRS = ["processing", "outputs", "preprocessing", "data"]
MISSION_SUBDIRS = ("raw", "processing", "outputs", "preprocessing", "data", "tiles")
TILES_LINK = APP_DIR / "geovisor" / "tiles"

_LINE_SPLIT = re.compile(r"[\r\n]")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def _replace_with_symlink(link: Path, target: Path):
    """Deja `link` como symlink a `target`, reemplazando lo que hubiera.

    Si `link` es un punto de montaje no se puede borrar (EBUSY) y tampoco
    habría que intentarlo: es una carpeta del host que el usuario montó a
    propósito — el modo CLI documenta `-v /ruta/de/salida:/app/outputs`. En
    ese caso se usa el montaje TAL CUAL y se enlaza al revés: el directorio
    de la misión pasa a apuntar al montaje, así el pipeline escribe donde el
    usuario pidió y la misión ve lo mismo. Antes esto reventaba con un
    OSError [Errno 16] sin explicar nada.
    """
    if not target.is_symlink():
        target.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        link.unlink()
    elif link.is_dir():
        try:
            shutil.rmtree(link)
        except OSError:
            if target.is_dir() and not any(target.iterdir()):
                target.rmdir()
            if not target.exists() and not target.is_symlink():
                target.symlink_to(link)
            return
    elif link.exists():
        link.unlink()
    link.symlink_to(target)


def activate_mission(mission_dir: Path):
    """Prepara la misión para ejecución.

    - En modo `native`: solo crea los subdirectorios aislados de la misión
      (`raw`, `processing`, `outputs`, `preprocessing`, `data`, `tiles`) sin
      mutar symlinks globales ni borrar directorios en `APP_DIR` (M2, R5).
    - En modo `docker`: redirige `/app/{processing,outputs,preprocessing,data}`
      y `/app/geovisor/tiles` a `mission_dir/*` vía symlinks (comportamiento
      histórico intacto).
    """
    mission_path = Path(mission_dir)
    if runtime_mode() == "native":
        for sub in MISSION_SUBDIRS:
            (mission_path / sub).mkdir(parents=True, exist_ok=True)
        return

    for d in LINKED_DIRS:
        _replace_with_symlink(APP_DIR / d, mission_path / d)
    _replace_with_symlink(TILES_LINK, mission_path / "tiles")


def deactivate_mission(mission_dir: Optional[Path] = None):
    """Quita los symlinks de `activate_mission()` en modo Docker.

    En modo `native` es un no-op seguro porque no se crean symlinks globales
    en `APP_DIR`.
    """
    if runtime_mode() == "native":
        return

    for link in [APP_DIR / d for d in LINKED_DIRS] + [TILES_LINK]:
        if link.is_symlink():
            link.unlink()


VALID_MODES = ("2.5d", "3d", "thermal-convert")
STAGE_ORDER = [
    "preprocessing",
    "thermal_ortho",
    "rgb_odm",
    "hotspots",
    "tiles",
    "pipeline",
]


def normalize_mode(mode: str) -> str:
    """Normaliza cualquier modo legado a los tres modos válidos de RAPTOR: '2.5d', '3d', o 'thermal-convert'."""
    m = (mode or "").strip().lower()
    if m in ("2.5d", "zenith"):
        return "2.5d"
    if m == "thermal-convert":
        return "thermal-convert"
    if m in ("3d", "rgb", "rgb+thermal", "thermal", "none"):
        return "3d"
    return m


class PipelineRun:
    """Corre docker/entrypoint.sh como subprocess, exponiendo eventos de
    progreso estructurados (ver PROGRESS_FILE en scripts/progress.py)
    y el log crudo (para mostrar si falla)."""

    def __init__(
        self,
        *,
        mode,
        source_dir,
        ms_source_dir=None,
        skip_odm=False,
        port=8080,
        progress_file,
        export=None,
        preset=None,
        quality=None,
        dband=False,
        terreno=None,
        subsample=0,
        mission_name=None,
        thermal_params: Optional[dict] = None,
        gcp_file: Optional[str] = None,
        gcp_vertical_datum: str = "unspecified",
        gcp_on_insufficient: str = "ask",
        mission_dir: Optional[Path | str] = None,
    ):
        self.mode = normalize_mode(mode)
        self.source_dir = str(source_dir)
        self.ms_source_dir = str(ms_source_dir) if ms_source_dir else None
        self.skip_odm = skip_odm
        # `preset` es la forma actual (vistazo/rapido/estandar/alta/maxima);
        # `quality` (0-100) es la anterior y se sigue aceptando — el mapeo lo
        # hace scripts/hardware.py, que es donde vive la tabla.
        self.preset = str(preset if preset is not None else (quality if quality is not None else "cartografico"))
        self.port = port
        self.progress_file = str(progress_file)
        if mission_dir is not None:
            self.mission_dir = Path(mission_dir)
        else:
            src_p = Path(self.source_dir)
            if src_p.parent.name == "raw":
                self.mission_dir = src_p.parent.parent
            elif self.progress_file and self.progress_file not in ("/dev/null", "NUL", "nul"):
                self.mission_dir = Path(self.progress_file).resolve().parent
            else:
                self.mission_dir = src_p
        # export: dict con las EXPORT_* que entiende docker/entrypoint.sh
        # (ver scripts/export_products.py). None/vacío = no se exporta nada.
        self.export = export or {}
        # Banda D del M3M (mosaico visible rápido, opt-in) — ver DBAND en
        # docker/entrypoint.sh. Solo tiene efecto si además hay ms_source_dir
        # con archivos *_D.JPG; entrypoint.sh lo ignora silenciosamente si no.
        self.dband = bool(dband)
        # "plano" (default) o "escarpado" — ver TERRENOS en scripts/hardware.py.
        # "escarpado" fuerza sfm_algorithm=incremental incluso en vistazo/
        # rápido: en terreno plano/aéreo estándar reconstruir por homografías
        # (planar) es válido y rápido, pero en relieve fuerte puede descartar
        # la mayoría de las fotos en silencio — confirmado en vivo.
        self.terreno = str(terreno) if terreno else "plano"
        # Modo urgencia: procesar 1 de cada N fotos (ver SUB_SAMPLE en
        # docker/entrypoint.sh y scripts/subsample_photos.py). Solo tiene
        # sentido con reconstrucción (reuse_odm=False); el entrypoint lo
        # ignora con SKIP_ODM=1.
        self.subsample = int(subsample) if subsample else 0
        # Nombre de la misión para el payload de alerta/informe (opcional).
        self.mission_name = mission_name
        self.thermal_params = thermal_params
        self.gcp_file = str(gcp_file) if gcp_file else None
        self.gcp_vertical_datum = str(gcp_vertical_datum) if gcp_vertical_datum else "unspecified"
        self.gcp_on_insufficient = str(gcp_on_insufficient) if gcp_on_insufficient else "ask"
        self.returncode = None
        self.raw_lines = []
        self._proc = None

    def _env(self):
        env = os.environ.copy()
        env.update(
            {
                "MODE": self.mode,
                "SOURCE_DIR": self.source_dir,
                "SKIP_ODM": "1" if self.skip_odm else "0",
                "PRESET": self.preset,
                "TERRENO": self.terreno,
                "DBAND": "1" if self.dband else "0",
                "SUB_SAMPLE": str(self.subsample),
                "SERVE": "0",
                "PORT": str(self.port),
                "PROGRESS_FILE": self.progress_file,
            }
        )
        if self.mission_name:
            env["RAPTOR_MISSION"] = self.mission_name
        if self.ms_source_dir:
            env["MS_SOURCE_DIR"] = self.ms_source_dir
        else:
            env.pop("MS_SOURCE_DIR", None)
        # Se limpian SIEMPRE las EXPORT_* heredadas del proceso padre antes de
        # aplicar las de esta corrida: si no, una misión configurada sin
        # exportación heredaría el destino de otra corrida y escribiría ahí.
        for k in (
            "EXPORT_DIR",
            "EXPORT_PRODUCTS",
            "EXPORT_RASTER_FORMAT",
            "EXPORT_VECTOR_FORMAT",
            "EXPORT_EPSG",
            "EXPORT_VERTICAL_DATUM",
        ):
            env.pop(k, None)
        env.update({k: str(v) for k, v in self.export.items() if v})

        # Limpiar y aplicar parámetros radiométricos térmicos validados
        for k in ("THERMAL_EMISSIVITY", "THERMAL_HUMIDITY", "THERMAL_DISTANCE", "THERMAL_REFLECTION"):
            env.pop(k, None)
        if self.thermal_params:
            for p_key in ("emissivity", "humidity", "distance", "reflection"):
                if p_key in self.thermal_params and self.thermal_params[p_key] is not None:
                    env[f"THERMAL_{p_key.upper()}"] = str(self.thermal_params[p_key])

        for k in ("GCP_FILE", "GCP_VERTICAL_DATUM", "GCP_ON_INSUFFICIENT"):
            env.pop(k, None)
        if self.gcp_file:
            env["GCP_FILE"] = str(self.gcp_file)
            env["GCP_VERTICAL_DATUM"] = self.gcp_vertical_datum
            env["GCP_ON_INSUFFICIENT"] = self.gcp_on_insufficient

        if runtime_mode() == "native":
            env["PYTHONUTF8"] = "1"
            env["RAPTOR_RUNTIME"] = "native"
            env["RAPTOR_APP_DIR"] = str(APP_DIR)
            env["RAPTOR_TILES_DIR"] = str(self.mission_dir / "tiles")
        apply_config_tool_env(env)
        env.pop("RAPTOR_SESSION_TOKEN", None)
        return env

    async def start(self):
        pf = Path(self.progress_file)
        if str(pf) not in ("/dev/null", "NUL", "nul"):
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_text("", encoding="utf-8")

        env = self._env()
        if runtime_mode() == "native":
            self._proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "core.pipeline",
                "run",
                "--mission-dir",
                str(self.mission_dir),
                cwd=str(APP_DIR),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **popen_new_group_kwargs(),
            )
            return

        entrypoint = APP_DIR / "docker" / "entrypoint.sh"
        self._proc = await asyncio.create_subprocess_exec(
            str(entrypoint),
            "run",
            cwd=str(APP_DIR),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    async def read_output(self):
        """Generador async: yieldea cada línea de stdout a medida que llega
        (para el log de la pantalla de progreso).

        NO usa readline() a propósito. Las barras de progreso
        (scripts/progress.py) se redibujan en el lugar con `\\r` y SIN
        newline, y stderr viene mezclado en stdout — así que una etapa larga
        produce UNA sola "línea" de cientos de KB. asyncio.StreamReader
        .readline() aborta a los 64 KiB con
        `ValueError: Separator is not found, and chunk exceed the limit`,
        lo que MATA la tarea que consume la salida: el pipeline sigue
        corriendo y termina bien, pero la UI no se entera y queda colgada
        para siempre en la última etapa que alcanzó a mostrar.

        Se lee por chunks y se corta por `\\r` Y por `\\n`, así cada redibujo
        de la barra es su propia línea — sin límite de tamaño que reventar y
        con un log legible en vez de un chorizo con códigos ANSI.
        """
        assert self._proc is not None
        assert self._proc.stdout is not None
        buf = ""
        while True:
            chunk = await self._proc.stdout.read(8192)
            if not chunk:
                break
            buf += chunk.decode(errors="replace")
            parts = _LINE_SPLIT.split(buf)
            buf = parts.pop()  # el último trozo puede estar incompleto
            for raw in parts:
                text = _ANSI.sub("", raw).rstrip()
                if not text:
                    continue
                self.raw_lines.append(text)
                yield text
        tail = _ANSI.sub("", buf).rstrip()
        if tail:
            self.raw_lines.append(tail)
            yield tail
        self.returncode = await self._proc.wait()

    async def wait(self):
        """Espera al proceso y cachea su código de salida. Idempotente — se
        llama también desde el `finally` del consumidor, para que un fallo
        leyendo la salida no deje la corrida sin resultado conocido."""
        if self._proc is None:
            return None
        if self.returncode is None:
            self.returncode = await self._proc.wait()
        return self.returncode

    def kill(self):
        """Mata el pipeline COMPLETO (proceso raíz y todo su árbol de hijos)."""
        if not self._proc or self._proc.returncode is not None:
            return
        try:
            kill_process_tree(self._proc.pid)
        except Exception:
            pass
        try:
            self._proc.kill()
        except ProcessLookupError:
            pass


def _descendant_pids(pid):
    """Todos los PIDs descendientes de `pid`, recursivo, vía /proc en Linux."""
    if is_windows():
        return []
    return _posix_descendant_pids(int(pid))


def parse_progress_events(path: str, since_pos: int):
    """Lee líneas nuevas de PROGRESS_FILE desde since_pos. Devuelve
    (nueva_posición, lista_de_eventos) — evento = dict con al menos 'event'."""
    events = []
    try:
        with open(path, "r") as f:
            f.seek(since_pos)
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) >= 3 and "T" in parts[0] and (parts[0].endswith("Z") or "+00:00" in parts[0]):
                    ev_type = parts[1]
                    stage_name = parts[2]
                    detail = parts[3] if len(parts) > 3 else ""
                    ev = {
                        "timestamp": parts[0],
                        "event": ev_type,
                        "stage": stage_name,
                        "detail": detail,
                    }
                    if stage_name in STAGE_ORDER:
                        idx = STAGE_ORDER.index(stage_name)
                        work_stages = [s for s in STAGE_ORDER if s != "pipeline"]
                        total_work = len(work_stages)
                        if stage_name == "pipeline":
                            ev["pct"] = 100 if ev_type == "done" else 5
                        else:
                            w_idx = work_stages.index(stage_name)
                            if ev_type == "done":
                                ev["pct"] = int(round(((w_idx + 1) / total_work) * 100))
                            else:
                                ev["pct"] = max(5, int(round((w_idx / total_work) * 100)))
                        ev["stage_n"] = idx + 1
                        ev["total"] = len(STAGE_ORDER)
                    for kv in parts[4:]:
                        if "=" in kv:
                            k, v = kv.split("=", 1)
                            ev[k] = v
                else:
                    ev = {"event": parts[0]}
                    for kv in parts[1:]:
                        if "=" in kv:
                            k, v = kv.split("=", 1)
                            ev[k] = v
                events.append(ev)
            since_pos = f.tell()
    except FileNotFoundError:
        pass
    return since_pos, events
