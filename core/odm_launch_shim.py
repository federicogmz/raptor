"""Shim de lanzamiento en memoria para ODM 3.6.2 nativo (R1).

Evita cualquier escritura sobre la instalación de ODM (`C:\\ODM`) aplicando en
memoria, mediante un `MetaPathFinder`/`Loader` de `importlib`, el parche
multiespectral de `docker/patch_odm_multispectral.py` al importar
`stages.run_opensfm`. Si las anclas no se reconocen y el proyecto contiene el
estado peligroso de reanudación (`added_shots_done.txt` presente sin
`undistorted/nominal_done.txt`), aborta con diagnóstico claro y código != 0.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
from pathlib import Path
import runpy
import sys
from typing import Sequence

ANCLA_INICIO = "            added_shots_file = octx.path('added_shots_done.txt')\n"
ANCLA_FIN = "            undistort_pipeline.append(align_to_primary_band)\n"
MARKER = "RAPTOR PATCH (upstream bug, PR pendiente en OpenDroneMap/ODM)"

BLOQUE_NUEVO = """            added_shots_file = octx.path('added_shots_done.txt')

            # RAPTOR PATCH (upstream bug, PR pendiente en OpenDroneMap/ODM):
            # alignment_info se calcula siempre; solo la duplicación de shots
            # permanece detrás del guard de resumibilidad.
            s2p, p2s = multispectral.compute_band_maps(reconstruction.multi_camera, primary_band_name)

            if not args.skip_band_alignment:
                alignment_info = multispectral.compute_alignment_matrices(reconstruction.multi_camera, primary_band_name, tree.dataset_raw, s2p, p2s, max_concurrency=args.max_concurrency)
            else:
                log.ODM_WARNING("Skipping band alignment")
                alignment_info = {}

            if not io.file_exists(added_shots_file) or self.rerun():
                log.ODM_INFO("Adding shots to reconstruction")

                octx.backup_reconstruction()
                octx.add_shots_to_reconstruction(p2s)
                octx.touch(added_shots_file)

            undistort_pipeline.append(align_to_primary_band)
"""


class UnpatchedOpenSfMResumeError(RuntimeError):
    """Error explícito cuando `stages.run_opensfm` no tiene anclas y el estado es peligroso."""


def patch_run_opensfm_source(source: str) -> tuple[str, str]:
    """Aplica el parche multiespectral en memoria. Devuelve `(source_final, estado)`."""
    normalized = source.replace("\r\n", "\n")
    if MARKER in normalized:
        return normalized, "already_patched"
    if ANCLA_INICIO in normalized and ANCLA_FIN in normalized:
        ini = normalized.index(ANCLA_INICIO)
        fin = normalized.index(ANCLA_FIN, ini) + len(ANCLA_FIN)
        return normalized[:ini] + BLOQUE_NUEVO + normalized[fin:], "patched_in_memory"
    return normalized, "unknown_anchors"


def extract_project_dir(odm_args: Sequence[str]) -> Path | None:
    """Extrae `<project_path>/<project_name>` de los argumentos CLI de ODM."""
    project_parent: str | None = None
    project_name: str | None = None
    i = 0
    args = list(odm_args)
    while i < len(args):
        tok = args[i]
        if tok == "--project-path" and i + 1 < len(args):
            project_parent = args[i + 1]
            i += 2
            continue
        if tok.startswith("--project-path="):
            project_parent = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("--name", "-n") and i + 1 < len(args):
            project_name = args[i + 1]
            i += 2
            continue
        if tok.startswith("--name="):
            project_name = tok.split("=", 1)[1]
            i += 1
            continue
        if not tok.startswith("-") and project_name is None:
            project_name = tok
        i += 1

    if project_parent and project_name:
        return Path(project_parent) / project_name
    return None


def has_dangerous_resume_pair(project_dir: Path | None) -> bool:
    """True si existe `added_shots_done.txt` sin `undistorted/nominal_done.txt`."""
    if project_dir is None:
        return False
    opensfm_dir = project_dir / "opensfm"
    added = (opensfm_dir / "added_shots_done.txt").is_file() or (project_dir / "added_shots_done.txt").is_file()
    nominal = (opensfm_dir / "undistorted" / "nominal_done.txt").is_file()
    return added and not nominal


class _PatchedOpenSfMLoader(importlib.machinery.SourceFileLoader):
    def __init__(self, fullname: str, path: str, project_dir: Path | None):
        super().__init__(fullname, path)
        self._project_dir = project_dir

    def get_code(self, fullname: str):
        raw = self.get_data(self.path).decode("utf-8", errors="replace")
        patched, status = patch_run_opensfm_source(raw)
        if status == "unknown_anchors" and has_dangerous_resume_pair(self._project_dir):
            raise UnpatchedOpenSfMResumeError(
                f"RAPTOR abortó ODM para evitar corrupción silenciosa: {self.path} no contiene "
                "las anclas del parche multiespectral y el proyecto tiene 'added_shots_done.txt' "
                "sin 'undistorted/nominal_done.txt'."
            )
        return compile(patched, self.path, "exec", dont_inherit=True)


class _OpenSfMPatchFinder(importlib.abc.MetaPathFinder):
    def __init__(self, run_opensfm_path: Path, project_dir: Path | None):
        self._target_path = run_opensfm_path
        self._project_dir = project_dir

    def find_spec(self, fullname: str, path=None, target=None):
        if fullname == "stages.run_opensfm" and self._target_path.is_file():
            loader = _PatchedOpenSfMLoader(fullname, str(self._target_path), self._project_dir)
            return importlib.machinery.ModuleSpec(fullname, loader, origin=str(self._target_path))
        return None


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("Uso: python core/odm_launch_shim.py <ruta_run.py> [args_odm...]", file=sys.stderr)
        return 2

    run_py = Path(args[0]).resolve()
    odm_args = args[1:]
    odm_root = run_py.parent
    project_dir = extract_project_dir(odm_args)

    finder = _OpenSfMPatchFinder(odm_root / "stages" / "run_opensfm.py", project_dir)
    sys.meta_path.insert(0, finder)
    sys.path.insert(0, str(odm_root))
    sys.argv = [str(run_py), *odm_args]

    try:
        runpy.run_path(str(run_py), run_name="__main__")
        return 0
    except UnpatchedOpenSfMResumeError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 3
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    finally:
        if finder in sys.meta_path:
            sys.meta_path.remove(finder)


if __name__ == "__main__":
    sys.exit(main())
