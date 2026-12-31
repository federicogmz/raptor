"""Tests del guard fail-closed de `zenith` en Dockerfile y `./raptor build`."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

import pytest

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO / "Dockerfile"
RAPTOR_CLI = REPO / "raptor"


def _parse_dockerfile_instructions(text: str) -> list[tuple[str, str]]:
    """Extrae instrucciones (KEYWORD, cuerpo) uniendo continuaciones con `\\`."""
    instructions: list[tuple[str, str]] = []
    buf = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if raw_line.rstrip().endswith("\\"):
            buf += raw_line.rstrip()[:-1] + "\n"
            continue
        buf += raw_line
        match = re.match(r"^\s*([A-Z]+)\s+(.*)$", buf, re.DOTALL)
        if match:
            instructions.append((match.group(1), match.group(2).strip()))
        buf = ""
    return instructions


def _extract_zenith_run_snippets() -> tuple[str, str]:
    """Localiza los dos bloques RUN de instalación y verificación de zenith en Dockerfile."""
    instructions = _parse_dockerfile_instructions(DOCKERFILE.read_text(encoding="utf-8"))
    install_cmd = None
    verify_cmd = None
    for kw, body in instructions:
        if kw != "RUN":
            continue
        if "/app/.zenith-bin" in body and "/usr/local/bin/zenith" in body:
            install_cmd = body
        elif "--help" in body and "/usr/local/bin/zenith" in body:
            verify_cmd = body
    assert install_cmd is not None, "No se encontró el RUN de instalación de zenith en Dockerfile"
    assert verify_cmd is not None, "No se encontró el RUN de verificación de zenith en Dockerfile"
    return install_cmd, verify_cmd


def _run_dockerfile_snippet(
    snippet: str,
    app_dir: Path,
    bin_dir: Path,
    allow_no_zenith: str = "0",
) -> subprocess.CompletedProcess[str]:
    rewritten = snippet.replace("/app/", f"{app_dir}/").replace("/usr/local/bin/zenith", str(bin_dir / "zenith"))
    env = os.environ.copy()
    env["ALLOW_NO_ZENITH"] = allow_no_zenith
    return subprocess.run(
        ["/bin/sh", "-c", rewritten],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _make_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _build_clean_path(tmp_path: Path, mock_bin: Path, extra_dirs: list[Path] | None = None) -> str:
    dirs: list[str] = [str(mock_bin)]
    for d in extra_dirs or []:
        dirs.append(str(d))
    base_sys = ["/usr/bin", "/bin"]
    candidate_path = ":".join(dirs + base_sys)
    if shutil.which("zenith", path=":".join(base_sys)) is None:
        return candidate_path
    # Si el host tuviera /usr/bin/zenith, aislar utilidades básicas sin zenith.
    sys_shim = tmp_path / "clean_sysbin"
    sys_shim.mkdir(parents=True, exist_ok=True)
    for tool in (
        "bash",
        "sh",
        "dirname",
        "mktemp",
        "cp",
        "mv",
        "rm",
        "chmod",
        "realpath",
        "id",
        "uname",
        "cat",
        "mkdir",
        "sleep",
        "printf",
    ):
        found = shutil.which(tool, path=":".join(base_sys))
        if found and not (sys_shim / tool).exists():
            (sys_shim / tool).symlink_to(found)
    return ":".join(dirs + [str(sys_shim)])


def _setup_raptor_sandbox(tmp_path: Path, docker_script: str, extra_path_dirs: list[Path] | None = None):
    repo_dir = tmp_path / "raptor_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    raptor_copy = repo_dir / "raptor"
    shutil.copy2(RAPTOR_CLI, raptor_copy)
    raptor_copy.chmod(raptor_copy.stat().st_mode | stat.S_IXUSR)

    mock_bin = tmp_path / "mock_bin"
    _make_executable(mock_bin / "docker", docker_script)

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)

    env = {
        "PATH": _build_clean_path(tmp_path, mock_bin, extra_path_dirs),
        "HOME": str(fake_home),
        "RAPTOR_SG_REEXEC": "1",
    }
    return repo_dir, raptor_copy, fake_home, env


class TestSyntaxAndDockerfileStructure:
    def test_raptor_bash_syntax(self):
        res = subprocess.run(["bash", "-n", str(RAPTOR_CLI)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"bash -n raptor falló:\n{res.stderr}"

    def test_dockerfile_declares_allow_no_zenith_and_no_silent_fallback(self):
        content = DOCKERFILE.read_text(encoding="utf-8")
        instructions = _parse_dockerfile_instructions(content)
        args = [body for kw, body in instructions if kw == "ARG"]
        assert "ALLOW_NO_ZENITH=0" in args

        install_cmd, verify_cmd = _extract_zenith_run_snippets()
        assert "|| true" not in install_cmd
        assert "|| true" not in verify_cmd
        assert "[ -s /app/.zenith-bin ]" in install_cmd
        assert (
            "[ -s /usr/local/bin/zenith ] && [ -x /usr/local/bin/zenith ] && /usr/local/bin/zenith --help >/dev/null"
            in verify_cmd
        )


class TestDockerfileZenithGuard:
    def test_fails_when_binary_missing_and_allow_no_zenith_zero(self, tmp_path: Path):
        install_cmd, _ = _extract_zenith_run_snippets()
        app_dir = tmp_path / "app"
        bin_dir = tmp_path / "bin"
        app_dir.mkdir()
        bin_dir.mkdir()

        res = _run_dockerfile_snippet(install_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res.returncode != 0
        assert "./raptor build" in res.stderr
        assert "ZENITH_BIN=" in res.stderr
        assert ".zenith-bin" in res.stderr

    def test_passes_with_executable_zenith_bin_and_help(self, tmp_path: Path):
        install_cmd, verify_cmd = _extract_zenith_run_snippets()
        app_dir = tmp_path / "app"
        bin_dir = tmp_path / "bin"
        app_dir.mkdir()
        bin_dir.mkdir()
        _make_executable(app_dir / ".zenith-bin", "#!/bin/sh\nexit 0\n")

        res_install = _run_dockerfile_snippet(install_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_install.returncode == 0, res_install.stderr
        assert (bin_dir / "zenith").is_file()
        assert not (app_dir / ".zenith-bin").exists()

        res_verify = _run_dockerfile_snippet(verify_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_verify.returncode == 0, res_verify.stderr

    def test_fails_when_binary_fails_help_or_is_not_executable(self, tmp_path: Path):
        install_cmd, verify_cmd = _extract_zenith_run_snippets()
        app_dir = tmp_path / "app"
        bin_dir = tmp_path / "bin"
        app_dir.mkdir()
        bin_dir.mkdir()

        # Caso 1: binario ejecutable pero `--help` falla (ej. glibc incompatible)
        _make_executable(app_dir / ".zenith-bin", "#!/bin/sh\necho 'GLIBC_2.39 not found' >&2\nexit 127\n")
        res_install = _run_dockerfile_snippet(install_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_install.returncode == 0, res_install.stderr

        res_verify = _run_dockerfile_snippet(verify_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_verify.returncode != 0

        # Caso 2: archivo sin permiso de ejecución
        zenith_path = bin_dir / "zenith"
        zenith_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        zenith_path.chmod(0o644)
        res_verify_nonexec = _run_dockerfile_snippet(verify_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_verify_nonexec.returncode != 0

    def test_rejects_zero_byte_executable_zenith_in_install_and_verify(self, tmp_path: Path):
        """Rechaza archivos de 0 bytes con +x (evita falso positivo ENOEXEC de dash)."""
        install_cmd, verify_cmd = _extract_zenith_run_snippets()
        app_dir = tmp_path / "app"
        bin_dir = tmp_path / "bin"
        app_dir.mkdir()
        bin_dir.mkdir()

        # Caso 1: .zenith-bin vacío y ejecutable debe ser rechazado por install RUN
        _make_executable(app_dir / ".zenith-bin", "")
        res_install = _run_dockerfile_snippet(install_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_install.returncode != 0
        assert not (bin_dir / "zenith").exists()

        # Caso 2: target/release/zenith vacío y ejecutable también debe fallar
        (app_dir / ".zenith-bin").unlink()
        _make_executable(app_dir / "zenith" / "target" / "release" / "zenith", "")
        res_install_target = _run_dockerfile_snippet(install_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_install_target.returncode != 0
        assert not (bin_dir / "zenith").exists()

        # Caso 3: /usr/local/bin/zenith de 0 bytes con +x debe fallar en verify RUN
        _make_executable(bin_dir / "zenith", "")
        res_verify = _run_dockerfile_snippet(verify_cmd, app_dir, bin_dir, allow_no_zenith="0")
        assert res_verify.returncode != 0

        res_verify_optout = _run_dockerfile_snippet(verify_cmd, app_dir, bin_dir, allow_no_zenith="1")
        assert res_verify_optout.returncode != 0

    def test_passes_with_warning_when_allow_no_zenith_one(self, tmp_path: Path):
        install_cmd, verify_cmd = _extract_zenith_run_snippets()
        app_dir = tmp_path / "app"
        bin_dir = tmp_path / "bin"
        app_dir.mkdir()
        bin_dir.mkdir()

        res_install = _run_dockerfile_snippet(install_cmd, app_dir, bin_dir, allow_no_zenith="1")
        assert res_install.returncode == 0, res_install.stderr
        assert "WARNING" in res_install.stderr

        res_verify = _run_dockerfile_snippet(verify_cmd, app_dir, bin_dir, allow_no_zenith="1")
        assert res_verify.returncode == 0, res_verify.stderr
        assert "WARNING" in res_verify.stderr


class TestRaptorCmdBuild:
    def test_fails_when_zenith_bin_points_to_missing_dir_or_empty_path(self, tmp_path: Path):
        build_marker = tmp_path / "docker_build_called"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  build) touch "{build_marker}"; exit 0 ;;
  *) exit 1 ;;
esac
"""
        _, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)

        env_missing = dict(env, ZENITH_BIN=str(tmp_path / "does_not_exist"))
        res = subprocess.run([str(raptor_copy), "build"], env=env_missing, capture_output=True, text=True, check=False)
        assert res.returncode != 0
        assert "ZENITH_BIN" in res.stderr
        assert not build_marker.exists()

        zenith_dir = tmp_path / "zenith_dir"
        zenith_dir.mkdir()
        env_dir = dict(env, ZENITH_BIN=str(zenith_dir))
        res_dir = subprocess.run([str(raptor_copy), "build"], env=env_dir, capture_output=True, text=True, check=False)
        assert res_dir.returncode != 0
        assert "ZENITH_BIN" in res_dir.stderr
        assert not build_marker.exists()

        empty_file = tmp_path / "empty_zenith"
        empty_file.write_bytes(b"")
        env_empty = dict(env, ZENITH_BIN=str(empty_file))
        res_empty = subprocess.run(
            [str(raptor_copy), "build"], env=env_empty, capture_output=True, text=True, check=False
        )
        assert res_empty.returncode != 0
        assert "ZENITH_BIN" in res_empty.stderr
        assert not build_marker.exists()

    def test_fails_closed_when_zenith_missing_everywhere(self, tmp_path: Path):
        build_marker = tmp_path / "docker_build_called"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  image) exit 1 ;;
  build) touch "{build_marker}"; exit 0 ;;
  *) exit 1 ;;
esac
"""
        repo_dir, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 1
        assert "../zenith" in res.stderr
        assert "./install.sh" in res.stderr
        assert "ZENITH_BIN=" in res.stderr
        assert "ALLOW_NO_ZENITH=1" in res.stderr
        assert not build_marker.exists()
        assert not (repo_dir / ".zenith-bin").exists()

    @pytest.mark.parametrize("source", ["home_local_bin", "path"])
    def test_finds_zenith_in_home_or_path_stages_and_cleans_up(self, tmp_path: Path, source: str):
        captured_bin = tmp_path / "captured_zenith_during_build"
        captured_args = tmp_path / "docker_build_args.txt"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  build)
    shift
    printf '%s\\n' "$@" > "{captured_args}"
    ctx=""
    for a in "$@"; do
      [[ -d "$a" ]] && ctx="$a"
    done
    if [[ -f "$ctx/.zenith-bin" && -x "$ctx/.zenith-bin" ]]; then
      cp "$ctx/.zenith-bin" "{captured_bin}"
    fi
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        extra_dirs: list[Path] = []
        path_bin_dir = tmp_path / "extra_path_bin"
        if source == "path":
            extra_dirs.append(path_bin_dir)

        repo_dir, raptor_copy, fake_home, env = _setup_raptor_sandbox(tmp_path, docker_script, extra_dirs)
        marker_body = f"#!/bin/sh\n# marker-{source}\nexit 0\n"
        if source == "home_local_bin":
            _make_executable(fake_home / ".local" / "bin" / "zenith", marker_body)
        else:
            _make_executable(path_bin_dir / "zenith", marker_body)

        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        assert captured_bin.is_file(), ".zenith-bin no estuvo presente durante docker build"
        assert captured_bin.read_text(encoding="utf-8") == marker_body
        assert "ALLOW_NO_ZENITH=1" not in captured_args.read_text(encoding="utf-8")
        assert not (repo_dir / ".zenith-bin").exists(), ".zenith-bin debe limpiarse al finalizar"
        assert not list(repo_dir.glob(".zenith-bin.tmp.*"))

    def test_cleans_up_staged_zenith_when_docker_build_fails(self, tmp_path: Path):
        docker_script = """#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  build) exit 42 ;;
  *) exit 1 ;;
esac
"""
        repo_dir, raptor_copy, fake_home, env = _setup_raptor_sandbox(tmp_path, docker_script)
        _make_executable(fake_home / ".local" / "bin" / "zenith", "#!/bin/sh\nexit 0\n")

        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 42
        assert not (repo_dir / ".zenith-bin").exists()
        assert not list(repo_dir.glob(".zenith-bin.tmp.*"))

    def test_rescues_zenith_from_raptor_latest_and_removes_temp_container(self, tmp_path: Path):
        rescued_payload = "#!/bin/sh\n# rescued-from-raptor-latest\nexit 0\n"
        payload_file = tmp_path / "image_zenith_payload"
        payload_file.write_text(rescued_payload, encoding="utf-8")
        captured_bin = tmp_path / "captured_rescued_bin"
        docker_log = tmp_path / "docker_calls.log"

        docker_script = f"""#!/usr/bin/env bash
echo "$*" >> "{docker_log}"
case "$1" in
  info) exit 0 ;;
  image)
    if [[ "$2" == "inspect" && "$3" == "raptor:latest" ]]; then
      exit 0
    fi
    exit 1
    ;;
  create)
    if [[ "$2" == "raptor:latest" ]]; then
      echo "mock-cid-rescue-01"
      exit 0
    fi
    exit 1
    ;;
  cp)
    if [[ "$2" == "mock-cid-rescue-01:/usr/local/bin/zenith" ]]; then
      cp "{payload_file}" "$3"
      exit 0
    fi
    exit 1
    ;;
  rm)
    exit 0
    ;;
  build)
    shift
    ctx=""
    for a in "$@"; do
      [[ -d "$a" ]] && ctx="$a"
    done
    if [[ -f "$ctx/.zenith-bin" && -x "$ctx/.zenith-bin" ]]; then
      cp "$ctx/.zenith-bin" "{captured_bin}"
    fi
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        repo_dir, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        assert captured_bin.is_file()
        assert captured_bin.read_text(encoding="utf-8") == rescued_payload
        calls = docker_log.read_text(encoding="utf-8")
        assert "image inspect raptor:latest" in calls
        assert "create raptor:latest" in calls
        assert "cp mock-cid-rescue-01:/usr/local/bin/zenith" in calls
        assert "rm -f mock-cid-rescue-01" in calls
        assert not (repo_dir / ".zenith-bin").exists()
        assert not list(repo_dir.glob(".zenith-bin.tmp.*"))

    def test_allow_no_zenith_opt_out_passes_build_arg(self, tmp_path: Path):
        captured_args = tmp_path / "docker_build_args.txt"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  image) exit 1 ;;
  build)
    shift
    printf '%s\\n' "$@" > "{captured_args}"
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        repo_dir, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        env["ALLOW_NO_ZENITH"] = "1"
        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        args_lines = captured_args.read_text(encoding="utf-8").splitlines()
        assert "--build-arg" in args_lines
        assert "ALLOW_NO_ZENITH=1" in args_lines
        assert not (repo_dir / ".zenith-bin").exists()

    def test_preserves_preexisting_zenith_bin(self, tmp_path: Path):
        captured_bin = tmp_path / "captured_preexisting"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  build)
    shift
    ctx=""
    for a in "$@"; do
      [[ -d "$a" ]] && ctx="$a"
    done
    cp "$ctx/.zenith-bin" "{captured_bin}"
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        repo_dir, raptor_copy, fake_home, env = _setup_raptor_sandbox(tmp_path, docker_script)
        preexisting_body = "#!/bin/sh\n# user-provided-zenith\nexit 0\n"
        _make_executable(repo_dir / ".zenith-bin", preexisting_body)
        _make_executable(fake_home / ".local" / "bin" / "zenith", "#!/bin/sh\n# home-zenith\nexit 0\n")

        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        assert captured_bin.read_text(encoding="utf-8") == preexisting_body
        assert (repo_dir / ".zenith-bin").is_file()
        assert (repo_dir / ".zenith-bin").read_text(encoding="utf-8") == preexisting_body

    def test_search_order_prefers_musl_parent_over_later_candidates(self, tmp_path: Path):
        captured_bin = tmp_path / "captured_priority"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  build)
    shift
    ctx=""
    for a in "$@"; do
      [[ -d "$a" ]] && ctx="$a"
    done
    cp "$ctx/.zenith-bin" "{captured_bin}"
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        path_bin_dir = tmp_path / "extra_path_bin"
        repo_dir, raptor_copy, fake_home, env = _setup_raptor_sandbox(tmp_path, docker_script, [path_bin_dir])
        musl_parent = tmp_path / "zenith" / "target" / "x86_64-unknown-linux-musl" / "release" / "zenith"
        gnu_parent = tmp_path / "zenith" / "target" / "release" / "zenith"
        _make_executable(musl_parent, "#!/bin/sh\n# musl-parent\nexit 0\n")
        _make_executable(gnu_parent, "#!/bin/sh\n# gnu-parent\nexit 0\n")
        _make_executable(fake_home / ".local" / "bin" / "zenith", "#!/bin/sh\n# home-bin\nexit 0\n")
        _make_executable(path_bin_dir / "zenith", "#!/bin/sh\n# path-bin\nexit 0\n")

        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        assert captured_bin.read_text(encoding="utf-8") == "#!/bin/sh\n# musl-parent\nexit 0\n"
        assert not (repo_dir / ".zenith-bin").exists()

    def test_allow_no_zenith_skips_host_auto_staging_and_rescue(self, tmp_path: Path):
        captured_args = tmp_path / "docker_build_args.txt"
        staged_marker = tmp_path / "staged_during_build"
        docker_log = tmp_path / "docker_calls.log"
        docker_script = f"""#!/usr/bin/env bash
echo "$*" >> "{docker_log}"
case "$1" in
  info) exit 0 ;;
  image) exit 0 ;;
  build)
    shift
    printf '%s\\n' "$@" > "{captured_args}"
    ctx=""
    for a in "$@"; do
      [[ -d "$a" ]] && ctx="$a"
    done
    [[ -e "$ctx/.zenith-bin" ]] && touch "{staged_marker}"
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        repo_dir, raptor_copy, fake_home, env = _setup_raptor_sandbox(tmp_path, docker_script)
        _make_executable(fake_home / ".local" / "bin" / "zenith", "#!/bin/sh\n# incompatible-glibc\nexit 0\n")
        env["ALLOW_NO_ZENITH"] = "1"

        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        args_lines = captured_args.read_text(encoding="utf-8").splitlines()
        assert "--build-arg" in args_lines
        assert "ALLOW_NO_ZENITH=1" in args_lines
        assert not staged_marker.exists(), "ALLOW_NO_ZENITH=1 sin ZENITH_BIN no debe auto-stagear zenith del host"
        assert not (repo_dir / ".zenith-bin").exists()
        calls = docker_log.read_text(encoding="utf-8")
        assert "create " not in calls
        assert "cp " not in calls

    def test_ignores_zero_byte_zenith_on_path(self, tmp_path: Path):
        build_marker = tmp_path / "docker_build_called"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  image) exit 1 ;;
  build) touch "{build_marker}"; exit 0 ;;
  *) exit 1 ;;
esac
"""
        path_bin_dir = tmp_path / "extra_path_bin"
        _, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script, [path_bin_dir])
        _make_executable(path_bin_dir / "zenith", "")

        res = subprocess.run([str(raptor_copy), "build"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 1
        assert not build_marker.exists()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignora chmod 000 en la comprobación -r")
    def test_fails_when_zenith_bin_is_not_readable(self, tmp_path: Path):
        build_marker = tmp_path / "docker_build_called"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  build) touch "{build_marker}"; exit 0 ;;
  *) exit 1 ;;
esac
"""
        _, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        unreadable = tmp_path / "unreadable_zenith"
        unreadable.write_bytes(b"#!/bin/sh\nexit 0\n")
        unreadable.chmod(0o000)
        try:
            env_unreadable = dict(env, ZENITH_BIN=str(unreadable))
            res = subprocess.run(
                [str(raptor_copy), "build"], env=env_unreadable, capture_output=True, text=True, check=False
            )
        finally:
            unreadable.chmod(0o644)

        assert res.returncode != 0
        assert "ZENITH_BIN" in res.stderr
        assert "lectura" in res.stderr.lower()
        assert not build_marker.exists()


class TestRaptorEnvForwarding:
    def test_run_forwards_large_scene_env_vars(self, tmp_path: Path):
        captured_args = tmp_path / "docker_run_args.txt"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  run)
    shift
    last=""
    for a in "$@"; do last="$a"; done
    if [[ "$last" == "run" ]]; then
      printf '%s\\n' "$@" > "{captured_args}"
    fi
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        _, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        input_dir = tmp_path / "photos"
        runs_dir = tmp_path / "runs"
        input_dir.mkdir()
        env.update(
            {
                "RAPTOR_TEXTURING_CONCURRENCY": "2",
                "RAPTOR_LARGE_SCENE_PHOTOS": "1200",
                "RAPTOR_SKIP_3DMODEL_LARGE_SCENE": "0",
            }
        )

        res = subprocess.run(
            [str(raptor_copy), "run", "--input", str(input_dir), "--runs", str(runs_dir), "--no-gpu"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        args_lines = captured_args.read_text(encoding="utf-8").splitlines()
        assert "RAPTOR_TEXTURING_CONCURRENCY=2" in args_lines
        assert "RAPTOR_LARGE_SCENE_PHOTOS=1200" in args_lines
        assert "RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0" in args_lines

    def test_webapp_forwards_large_scene_env_vars(self, tmp_path: Path):
        captured_args = tmp_path / "docker_webapp_args.txt"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  ps) exit 0 ;;
  run)
    shift
    printf '%s\\n' "$@" > "{captured_args}"
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        _, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        runs_dir = tmp_path / "runs"
        env.update(
            {
                "RAPTOR_TEXTURING_CONCURRENCY": "1",
                "RAPTOR_LARGE_SCENE_PHOTOS": "900",
                "RAPTOR_SKIP_3DMODEL_LARGE_SCENE": "0",
            }
        )

        res = subprocess.run(
            [str(raptor_copy), "webapp", "--runs", str(runs_dir), "--no-gpu", "--fg"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        args_lines = captured_args.read_text(encoding="utf-8").splitlines()
        assert "RAPTOR_TEXTURING_CONCURRENCY=1" in args_lines
        assert "RAPTOR_LARGE_SCENE_PHOTOS=900" in args_lines
        assert "RAPTOR_SKIP_3DMODEL_LARGE_SCENE=0" in args_lines

    def test_run_and_webapp_forward_b1_env_vars_and_optional_docker_limits(self, tmp_path: Path):
        captured_run = tmp_path / "docker_run_b1.txt"
        captured_web = tmp_path / "docker_web_b1.txt"
        docker_script = f"""#!/usr/bin/env bash
case "$1" in
  info) exit 0 ;;
  ps) exit 0 ;;
  run)
    shift
    last=""
    for a in "$@"; do last="$a"; done
    if [[ "$last" == "run" ]]; then
      printf '%s\\n' "$@" > "{captured_run}"
    elif [[ "$last" == "webapp" ]]; then
      printf '%s\\n' "$@" > "{captured_web}"
    fi
    exit 0
    ;;
  *) exit 1 ;;
esac
"""
        _, raptor_copy, _, env = _setup_raptor_sandbox(tmp_path, docker_script)
        input_dir = tmp_path / "photos"
        runs_dir = tmp_path / "runs"
        input_dir.mkdir()
        b1_env = dict(
            env,
            RAPTOR_BUILD_3DMODEL="1",
            RAPTOR_FEATURE_TYPE="sift",
            RAPTOR_THERMAL_FEATURE_TYPE="dspsift",
            RAPTOR_ODM_SPLIT="500",
            RAPTOR_ODM_SPLIT_OVERLAP="150",
            RAPTOR_ODM_SPLIT_ALLOW_GCP="1",
            RAPTOR_MERGE_SKIP_BLENDING="1",
            RAPTOR_DOCKER_CPUS="12",
            RAPTOR_DOCKER_MEMORY="48g",
        )

        res_run = subprocess.run(
            [str(raptor_copy), "run", "--input", str(input_dir), "--runs", str(runs_dir), "--no-gpu"],
            env=b1_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_run.returncode == 0, res_run.stderr
        run_lines = captured_run.read_text(encoding="utf-8").splitlines()

        res_web = subprocess.run(
            [str(raptor_copy), "webapp", "--runs", str(runs_dir), "--no-gpu", "--fg"],
            env=b1_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_web.returncode == 0, res_web.stderr
        web_lines = captured_web.read_text(encoding="utf-8").splitlines()

        for lines in (run_lines, web_lines):
            assert "--cpus" in lines and "12" in lines
            assert "--memory" in lines and "48g" in lines
            assert "RAPTOR_BUILD_3DMODEL=1" in lines
            assert "RAPTOR_FEATURE_TYPE=sift" in lines
            assert "RAPTOR_THERMAL_FEATURE_TYPE=dspsift" in lines
            assert "RAPTOR_ODM_SPLIT=500" in lines
            assert "RAPTOR_ODM_SPLIT_OVERLAP=150" in lines
            assert "RAPTOR_ODM_SPLIT_ALLOW_GCP=1" in lines
            assert "RAPTOR_MERGE_SKIP_BLENDING=1" in lines

        # Sin límites definidos, no agrega --cpus ni --memory
        res_plain = subprocess.run(
            [str(raptor_copy), "run", "--input", str(input_dir), "--runs", str(runs_dir), "--no-gpu"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_plain.returncode == 0, res_plain.stderr
        plain_lines = captured_run.read_text(encoding="utf-8").splitlines()
        assert "--cpus" not in plain_lines
        assert "--memory" not in plain_lines
