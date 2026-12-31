"""Configuración persistente de RAPTOR con validación estricta de rutas (O2).

Persiste atómicamente (`tmp` + `os.replace`) en `%APPDATA%/Raptor/config.json`
(Windows) o `$XDG_CONFIG_HOME/raptor/config.json` (`~/.config/raptor/config.json`
en Linux), sobrescribible por `RAPTOR_CONFIG_FILE`.

Por diseño, `zenith_bin` NO forma parte de `RaptorConfig` y nunca puede mutarse
por configuración HTTP/JSON.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile

from core.platform_utils import is_unc_path, is_windows, is_within_root

_APP_DIR_DEFAULT = Path(__file__).resolve().parent.parent
_WIN_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/]*$")
_WIN_SYSTEM_DIR_RE = re.compile(
    r"^[A-Za-z]:[\\/](windows|program files|program files \(x86\)|programdata)([\\/]|$)",
    re.IGNORECASE,
)
_POSIX_SYSTEM_ROOTS = (
    Path("/etc"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/var"),
    Path("/lib"),
    Path("/lib64"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/boot"),
)

_ALLOWED_CONFIG_FIELDS = frozenset(
    {
        "runs_dir",
        "cache_dir",
        "export_dir",
        "import_roots",
        "odm_native_path",
        "dji_sdk_dir",
    }
)


@dataclass
class RaptorConfig:
    """Configuración persistente de rutas locales de RAPTOR."""

    runs_dir: str = ""
    cache_dir: str = ""
    export_dir: str = ""
    import_roots: list[str] = field(default_factory=list)
    odm_native_path: str = ""
    dji_sdk_dir: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def default_runs_dir() -> Path:
    """Directorio por defecto para corridas fuera de Docker."""
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Raptor" / "runs"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "raptor" / "runs"


def default_cache_dir() -> Path:
    """Directorio por defecto para cachés y temporales."""
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Raptor" / "cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "raptor"


def config_file_path() -> Path:
    """Ruta del archivo `config.json` activo (sobrescribible vía `RAPTOR_CONFIG_FILE`)."""
    override = os.environ.get("RAPTOR_CONFIG_FILE", "").strip()
    if override:
        return Path(override)
    if is_windows():
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "Raptor" / "config.json"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "raptor" / "config.json"


def _norm_compare(path: Path) -> str:
    return os.path.normcase(str(path))


def _is_forbidden_data_dir(raw: str, app_dir: Path) -> str | None:
    """Devuelve motivo de rechazo si `raw` apunta a raíz de disco, HOME, APP_DIR o sistema."""
    text = raw.strip()
    if not text:
        return None
    if is_unc_path(text):
        return f"Ruta UNC no permitida: {text!r}"
    if _WIN_DRIVE_ROOT_RE.match(text):
        return f"No se permite usar la raíz del disco: {text!r}"
    if _WIN_SYSTEM_DIR_RE.match(text):
        return f"No se permite usar un directorio del sistema Windows: {text!r}"

    try:
        resolved = Path(text).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        return f"Ruta inválida ({text!r}): {exc}"

    if resolved == resolved.parent:
        return f"No se permite usar la raíz del sistema de archivos: {text!r}"

    home = Path.home().resolve()
    forbidden_exact = {
        _norm_compare(home),
        _norm_compare((home / "Documents").resolve()),
        _norm_compare((home / "Desktop").resolve()),
        _norm_compare(app_dir.resolve()),
    }
    if _norm_compare(resolved) in forbidden_exact:
        return f"No se permite usar {text!r} directamente como carpeta de trabajo/datos."

    if not is_windows():
        for sys_root in _POSIX_SYSTEM_ROOTS:
            try:
                if resolved.is_relative_to(sys_root.resolve()):
                    return f"No se permite usar un directorio del sistema ({sys_root}): {text!r}"
            except (OSError, ValueError):
                continue

    return None


def _has_dji_sdk_files(sdk_dir: Path) -> bool:
    """Verifica que `sdk_dir` contenga `dji_irp(.exe)` y `libdirp.(dll|so)`."""
    pairs = [
        (sdk_dir / "dji_irp.exe", sdk_dir / "libdirp.dll"),
        (sdk_dir / "dji_irp", sdk_dir / "libdirp.so"),
        (
            sdk_dir / "utility" / "bin" / "windows" / "release_x64" / "dji_irp.exe",
            sdk_dir / "tsdk-core" / "lib" / "windows" / "release_x64" / "libdirp.dll",
        ),
        (
            sdk_dir / "utility" / "bin" / "windows" / "release_x64" / "dji_irp.exe",
            sdk_dir / "utility" / "bin" / "windows" / "release_x64" / "libdirp.dll",
        ),
        (
            sdk_dir / "utility" / "bin" / "linux" / "release_x64" / "dji_irp",
            sdk_dir / "tsdk-core" / "lib" / "linux" / "release_x64" / "libdirp.so",
        ),
        (
            sdk_dir / "utility" / "bin" / "linux" / "release_x64" / "dji_irp",
            sdk_dir / "utility" / "bin" / "linux" / "release_x64" / "libdirp.so",
        ),
        (sdk_dir / "windows" / "release_x64" / "dji_irp.exe", sdk_dir / "windows" / "release_x64" / "libdirp.dll"),
        (sdk_dir / "linux" / "release_x64" / "dji_irp", sdk_dir / "linux" / "release_x64" / "libdirp.so"),
    ]
    return any(b.is_file() and lib.is_file() for b, lib in pairs)


def validate_config(cfg: RaptorConfig, app_dir: str | Path | None = None) -> None:
    """Valida estrictamente todos los campos de `RaptorConfig`; lanza `ValueError` si falla."""
    eff_app_dir = Path(app_dir) if app_dir is not None else _APP_DIR_DEFAULT

    # 1. Rechazar rutas UNC en todos los campos
    for fname in ("runs_dir", "cache_dir", "export_dir", "odm_native_path", "dji_sdk_dir"):
        val = str(getattr(cfg, fname, "") or "").strip()
        if val and is_unc_path(val):
            raise ValueError(f"Campo '{fname}' no acepta rutas UNC: {val!r}")

    if not isinstance(cfg.import_roots, list):
        raise ValueError("Campo 'import_roots' debe ser una lista de rutas.")
    cleaned_imports: list[str] = []
    for raw_root in cfg.import_roots:
        r_str = str(raw_root or "").strip()
        if not r_str:
            continue
        if is_unc_path(r_str):
            raise ValueError(f"Campo 'import_roots' no acepta rutas UNC: {r_str!r}")
        cleaned_imports.append(r_str)

    # 2. Validar carpetas de datos (runs_dir, cache_dir, export_dir)
    for fname in ("runs_dir", "cache_dir", "export_dir"):
        val = str(getattr(cfg, fname, "") or "").strip()
        if not val:
            continue
        err = _is_forbidden_data_dir(val, eff_app_dir)
        if err:
            raise ValueError(f"Campo '{fname}' inválido: {err}")

    data_roots = [
        v
        for v in (
            cfg.runs_dir.strip(),
            cfg.cache_dir.strip(),
            cfg.export_dir.strip(),
            *cleaned_imports,
        )
        if v
    ]

    # 3. Validar odm_native_path
    odm_raw = str(cfg.odm_native_path or "").strip()
    if odm_raw:
        odm_p = Path(odm_raw)
        if not odm_p.is_dir():
            raise ValueError(f"Campo 'odm_native_path' no existe o no es un directorio: {odm_raw!r}")
        if not (odm_p / "run.py").is_file() or not (odm_p / "opendm").is_dir() or not (odm_p / "stages").is_dir():
            raise ValueError(
                f"Campo 'odm_native_path' ({odm_raw!r}) no parece una instalación válida de ODM "
                "(requiere run.py, opendm/ y stages/)."
            )
        for root in data_roots:
            if is_within_root(odm_p, root):
                raise ValueError(
                    f"Campo 'odm_native_path' ({odm_raw!r}) no puede residir dentro de una carpeta de datos/importación ({root!r})."
                )

    # 4. Validar dji_sdk_dir
    sdk_raw = str(cfg.dji_sdk_dir or "").strip()
    if sdk_raw:
        sdk_p = Path(sdk_raw)
        if not sdk_p.is_dir():
            raise ValueError(f"Campo 'dji_sdk_dir' no existe o no es un directorio: {sdk_raw!r}")
        if not _has_dji_sdk_files(sdk_p):
            raise ValueError(f"Campo 'dji_sdk_dir' ({sdk_raw!r}) no contiene dji_irp(.exe) junto con libdirp.(dll|so).")
        for root in data_roots:
            if is_within_root(sdk_p, root):
                raise ValueError(
                    f"Campo 'dji_sdk_dir' ({sdk_raw!r}) no puede residir dentro de una carpeta de datos/importación ({root!r})."
                )


def load_config(path: str | Path | None = None) -> RaptorConfig:
    """Carga `RaptorConfig` desde disco; completa `runs_dir`/`cache_dir` con defaults si faltan."""
    cfg_path = Path(path) if path is not None else config_file_path()
    defaults = RaptorConfig(
        runs_dir=str(default_runs_dir()),
        cache_dir=str(default_cache_dir()),
    )
    if not cfg_path.is_file():
        return defaults
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return defaults
    if not isinstance(raw, dict):
        return defaults

    filtered = {k: v for k, v in raw.items() if k in _ALLOWED_CONFIG_FIELDS}
    import_roots = filtered.get("import_roots")
    if not isinstance(import_roots, list):
        import_roots = []
    else:
        import_roots = [str(x).strip() for x in import_roots if str(x or "").strip()]

    return RaptorConfig(
        runs_dir=str(filtered.get("runs_dir") or "").strip() or defaults.runs_dir,
        cache_dir=str(filtered.get("cache_dir") or "").strip() or defaults.cache_dir,
        export_dir=str(filtered.get("export_dir") or "").strip(),
        import_roots=import_roots,
        odm_native_path=str(filtered.get("odm_native_path") or "").strip(),
        dji_sdk_dir=str(filtered.get("dji_sdk_dir") or "").strip(),
    )


def save_config(
    cfg: RaptorConfig,
    path: str | Path | None = None,
    *,
    validate: bool = True,
    app_dir: str | Path | None = None,
) -> Path:
    """Valida y guarda atómicamente `RaptorConfig` en JSON (`tmp` + `os.replace`)."""
    if validate:
        validate_config(cfg, app_dir=app_dir)

    cfg_path = Path(path) if path is not None else config_file_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = cfg.to_dict()

    fd, tmp_path = tempfile.mkstemp(prefix=".raptor_cfg_", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, cfg_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return cfg_path


def apply_config_tool_env(env: dict[str, str]) -> dict[str, str]:
    """Exporta `RAPTOR_DJI_SDK_DIR` y `RAPTOR_ODM_DIR` desde `config.json` si no están en `env`."""
    need_sdk = not str(env.get("RAPTOR_DJI_SDK_DIR", "") or "").strip()
    need_odm = not str(env.get("RAPTOR_ODM_DIR", "") or "").strip()
    if not need_sdk and not need_odm:
        return env
    try:
        cfg = load_config()
    except Exception:
        return env
    if need_sdk and cfg.dji_sdk_dir.strip():
        env["RAPTOR_DJI_SDK_DIR"] = cfg.dji_sdk_dir.strip()
    if need_odm and cfg.odm_native_path.strip():
        env["RAPTOR_ODM_DIR"] = cfg.odm_native_path.strip()
    return env
