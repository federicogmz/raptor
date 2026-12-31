"""Pruebas unitarias de plataforma nativa, configuración O2, saneamiento Win32,
source_filter (st_ino=0), generate_tiles (O5), trim_low_overlap_edges y odm_staging.

Diseñadas para correr rápido tanto en Linux/Docker (con GDAL) como en
`windows-latest` sin GDAL (usando `pytest.importorskip("osgeo")` únicamente en
las pruebas que ejercitan GDAL real).
"""

from __future__ import annotations

import ast
import gc
import importlib
import importlib.util
import ntpath
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import types
import weakref

import numpy as np
import pytest

from core import config as cfg_mod
from core import platform_utils as pu
from core import scan as core_scan
from scripts import odm_staging, source_filter

REPO_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_DIR / "scripts"


class _FakeWinPath(PureWindowsPath):
    """Subclase de `PureWindowsPath` con `.resolve()` determinista para probar
    semántica de unidades Windows (`D:\\`, `E:\\`) incluso ejecutando en Linux."""

    def resolve(self, strict: bool = False):  # noqa: ARG002
        return _FakeWinPath(ntpath.normpath(str(self)))


# ───────────────────────────────────────────────────────────────────────────
# 1. core/platform_utils.py
# ───────────────────────────────────────────────────────────────────────────


class TestPlatformUtils:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            (r"\\server\share\vuelo", True),
            ("//server/share/vuelo", True),
            (r"\\?\UNC\server\share\vuelo", True),
            ("//?/unc/server/share", True),
            (r"  \\nas01\datos  ", True),
            (r"C:\Raptor\runs", False),
            ("/home/user/runs", False),
            ("relative/path", False),
            ("", False),
        ],
    )
    def test_is_unc_path(self, raw, expected):
        assert pu.is_unc_path(raw) is expected

    def test_is_within_root_local_and_unc(self, tmp_path):
        root = tmp_path / "root"
        child = root / "sub" / "file.tif"
        sibling = tmp_path / "root_other"
        child.parent.mkdir(parents=True)
        sibling.mkdir()

        assert pu.is_within_root(child, root) is True
        assert pu.is_within_root(root, root) is True
        assert pu.is_within_root(sibling, root) is False
        assert pu.is_within_root(root / ".." / "root_other", root) is False
        assert pu.is_within_root(r"\\server\share\a", root) is False
        assert pu.is_within_root(child, r"\\server\share") is False

    def test_is_within_root_windows_drive_root_and_cross_drive(self, monkeypatch):
        if not pu.is_windows():
            monkeypatch.setattr(pu, "Path", _FakeWinPath)

        assert pu.is_within_root(r"D:\raptor\mision1", r"D:\\") is True
        assert pu.is_within_root(r"D:\raptor\mision1", r"D:\raptor") is True
        assert pu.is_within_root(r"D:\raptor_otro\m1", r"D:\raptor") is False
        assert pu.is_within_root(r"E:\raptor\mision1", r"D:\\") is False
        assert pu.is_within_root(r"E:\raptor\mision1", r"D:\raptor") is False
        assert pu.is_within_root(r"D:\raptor\..\escape", r"D:\raptor") is False

    def test_native_subprocess_env(self, tmp_path):
        base = {"CUSTOM_VAR": "ok", "TEMP": "/old"}
        cache = tmp_path / "raptor_cache"
        env = pu.native_subprocess_env(base_env=base, cache_dir=cache)

        assert env["PYTHONUTF8"] == "1"
        assert env["CUSTOM_VAR"] == "ok"
        for key in ("TEMP", "TMP", "TMPDIR", "CPL_TMPDIR"):
            assert env[key] == str(cache)
        # No muta base_env original
        assert base["TEMP"] == "/old"
        assert "PYTHONUTF8" not in base

    def test_resolve_dji_irp_linux_and_windows_modes(self, tmp_path, monkeypatch):
        monkeypatch.delenv("RAPTOR_DJI_SDK_DIR", raising=False)
        app_dir = tmp_path / "app"
        app_dir.mkdir()

        # Sin SDK instalado
        assert pu.resolve_dji_irp(app_dir) == (None, {})

        # Modo POSIX con custom_sdk_dir
        monkeypatch.setattr(pu, "is_windows", lambda: False)
        sdk_lin = tmp_path / "sdk_linux"
        bin_lin = sdk_lin / "utility" / "bin" / "linux" / "release_x64" / "dji_irp"
        lib_lin = sdk_lin / "tsdk-core" / "lib" / "linux" / "release_x64"
        bin_lin.parent.mkdir(parents=True)
        lib_lin.mkdir(parents=True)
        bin_lin.write_text("#!/bin/sh\n", encoding="utf-8")

        found, env = pu.resolve_dji_irp(app_dir, custom_sdk_dir=sdk_lin)
        assert found == bin_lin
        assert str(lib_lin) in env["LD_LIBRARY_PATH"].split(":")

        # Ignora ruta UNC en custom_sdk_dir
        found_unc, _ = pu.resolve_dji_irp(app_dir, custom_sdk_dir=r"\\server\share\sdk")
        assert found_unc is None

        # Modo Windows simulado: antepone directorio de DLLs a PATH
        monkeypatch.setattr(pu, "is_windows", lambda: True)
        sdk_win = tmp_path / "sdk_win"
        bin_win = sdk_win / "utility" / "bin" / "windows" / "release_x64" / "dji_irp.exe"
        lib_win = sdk_win / "tsdk-core" / "lib" / "windows" / "release_x64"
        bin_win.parent.mkdir(parents=True)
        lib_win.mkdir(parents=True)
        bin_win.write_bytes(b"MZ")

        found_w, env_w = pu.resolve_dji_irp(app_dir, custom_sdk_dir=sdk_win)
        assert found_w == bin_win
        assert env_w["PATH"].split(";")[0] == str(lib_win)

    def test_resolve_zenith_bin_precedence(self, tmp_path, monkeypatch):
        exe = "zenith.exe" if pu.is_windows() else "zenith"
        app_dir = tmp_path / "app"
        app_dir.mkdir()
        monkeypatch.delenv("ZENITH_BIN", raising=False)
        monkeypatch.setattr(shutil, "which", lambda _name: None)

        assert pu.resolve_zenith_bin(app_dir) is None

        # 3. target/release fallback
        rel_bin = tmp_path / "zenith" / "target" / "release" / exe
        rel_bin.parent.mkdir(parents=True)
        rel_bin.write_text("z", encoding="utf-8")
        assert pu.resolve_zenith_bin(app_dir) == rel_bin

        # 2. sidecar en app_dir/bin/ tiene prioridad sobre target/release
        sidecar = app_dir / "bin" / exe
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text("s", encoding="utf-8")
        assert pu.resolve_zenith_bin(app_dir) == sidecar

        # 1. ZENITH_BIN tiene la máxima prioridad (y rechaza UNC)
        env_bin = tmp_path / "custom" / exe
        env_bin.parent.mkdir(parents=True)
        env_bin.write_text("e", encoding="utf-8")
        monkeypatch.setenv("ZENITH_BIN", str(env_bin))
        assert pu.resolve_zenith_bin(app_dir) == env_bin

        monkeypatch.setenv("ZENITH_BIN", r"\\server\share\zenith.exe")
        assert pu.resolve_zenith_bin(app_dir) == sidecar

    def test_find_egm96_grid(self, tmp_path, monkeypatch):
        explicit = tmp_path / "custom_egm96.tif"
        explicit.write_bytes(b"grid")
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        gtx = proj_dir / "egm96_15.gtx"
        gtx.write_bytes(b"gtx")

        monkeypatch.setenv("RAPTOR_EGM96_GRID", str(explicit))
        assert pu.find_egm96_grid() == str(explicit)

        monkeypatch.delenv("RAPTOR_EGM96_GRID", raising=False)
        monkeypatch.setenv("PROJ_DATA", str(proj_dir))
        monkeypatch.delenv("PROJ_LIB", raising=False)
        assert pu.find_egm96_grid() == str(gtx)

    def test_safe_chmod(self, tmp_path, monkeypatch):
        f = tmp_path / "data.txt"
        f.write_text("ok", encoding="utf-8")

        # En Windows es no-op (no llama a os.chmod)
        called = []
        monkeypatch.setattr(pu, "is_windows", lambda: True)
        monkeypatch.setattr(os, "chmod", lambda p, m: called.append((p, m)))
        pu.safe_chmod(f, 0o600)
        assert called == []

        # En POSIX sí llama a os.chmod
        monkeypatch.setattr(pu, "is_windows", lambda: False)
        pu.safe_chmod(f, 0o644)
        assert len(called) == 1
        assert called[0][1] == 0o644

    def test_kill_process_tree_posix_and_windows_dispatch(self, monkeypatch):
        # PID inválido es no-op seguro
        pu.kill_process_tree(0)
        pu.kill_process_tree(-1)

        # Rama Windows (simulada) invoca taskkill /PID <pid> /T /F
        recorded = []
        monkeypatch.setattr(pu, "is_windows", lambda: True)
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: recorded.append(cmd))
        pu.kill_process_tree(43210)
        assert recorded == [["taskkill", "/PID", "43210", "/T", "/F"]]

    @pytest.mark.skipif(sys.platform == "win32", reason="Prueba de árbol de procesos POSIX")
    def test_kill_process_tree_real_posix_process(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **pu.popen_new_group_kwargs(),
        )
        try:
            assert proc.poll() is None
            pu.kill_process_tree(proc.pid)
            rc = proc.wait(timeout=5)
            assert rc != 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


# ───────────────────────────────────────────────────────────────────────────
# 2. core/config.py (guardado atómico y validaciones O2)
# ───────────────────────────────────────────────────────────────────────────


def _make_fake_odm(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "run.py").write_text("# odm stub\n", encoding="utf-8")
    (root / "opendm").mkdir(exist_ok=True)
    (root / "stages").mkdir(exist_ok=True)
    return root


def _make_fake_dji_sdk(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "dji_irp").write_text("stub", encoding="utf-8")
    (root / "libdirp.so").write_text("stub", encoding="utf-8")
    (root / "dji_irp.exe").write_bytes(b"MZ")
    (root / "libdirp.dll").write_bytes(b"MZ")
    return root


class TestConfigO2:
    def test_atomic_save_and_load_roundtrip(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "cfg" / "config.json"
        monkeypatch.setenv("RAPTOR_CONFIG_FILE", str(cfg_file))

        runs = tmp_path / "data" / "runs"
        cache = tmp_path / "data" / "cache"
        export = tmp_path / "data" / "export"
        imp = tmp_path / "data" / "imports"
        odm = _make_fake_odm(tmp_path / "tools" / "odm")
        sdk = _make_fake_dji_sdk(tmp_path / "tools" / "sdk")

        cfg = cfg_mod.RaptorConfig(
            runs_dir=str(runs),
            cache_dir=str(cache),
            export_dir=str(export),
            import_roots=[str(imp)],
            odm_native_path=str(odm),
            dji_sdk_dir=str(sdk),
        )
        saved = cfg_mod.save_config(cfg, app_dir=tmp_path / "app")
        assert saved == cfg_file
        assert cfg_file.is_file()
        # Sin archivos temporales residuales tras os.replace
        assert not list(cfg_file.parent.glob(".raptor_cfg_*.tmp"))

        loaded = cfg_mod.load_config()
        assert loaded.runs_dir == str(runs)
        assert loaded.cache_dir == str(cache)
        assert loaded.export_dir == str(export)
        assert loaded.import_roots == [str(imp)]
        assert loaded.odm_native_path == str(odm)
        assert loaded.dji_sdk_dir == str(sdk)

    @pytest.mark.parametrize(
        "field_name,bad_val",
        [
            ("runs_dir", r"\\nas\raptor\runs"),
            ("cache_dir", "//nas/raptor/cache"),
            ("export_dir", r"\\?\UNC\nas\export"),
            ("odm_native_path", r"\\nas\odm"),
            ("dji_sdk_dir", r"\\nas\sdk"),
        ],
    )
    def test_rejects_unc_paths(self, tmp_path, field_name, bad_val):
        cfg = cfg_mod.RaptorConfig(
            runs_dir=str(tmp_path / "runs"),
            cache_dir=str(tmp_path / "cache"),
        )
        setattr(cfg, field_name, bad_val)
        with pytest.raises(ValueError, match="UNC"):
            cfg_mod.validate_config(cfg, app_dir=tmp_path / "app")

    def test_rejects_unc_in_import_roots(self, tmp_path):
        cfg = cfg_mod.RaptorConfig(
            runs_dir=str(tmp_path / "runs"),
            cache_dir=str(tmp_path / "cache"),
            import_roots=[r"\\server\share\flights"],
        )
        with pytest.raises(ValueError, match="UNC"):
            cfg_mod.validate_config(cfg, app_dir=tmp_path / "app")

    def test_rejects_forbidden_data_dirs(self, tmp_path):
        app_dir = tmp_path / "app_dir"
        app_dir.mkdir()
        home = Path.home().resolve()

        forbidden = [
            "/",
            r"D:\\",
            "C:/",
            str(home),
            str(home / "Documents"),
            str(home / "Desktop"),
            str(app_dir),
            r"C:\Windows",
            r"C:\Program Files\Raptor",
            r"C:\ProgramData\Raptor",
        ]
        if not pu.is_windows():
            forbidden.extend(["/etc/raptor", "/usr/local/raptor", "/var/raptor"])

        for bad in forbidden:
            cfg = cfg_mod.RaptorConfig(runs_dir=bad, cache_dir=str(tmp_path / "cache"))
            with pytest.raises(ValueError):
                cfg_mod.validate_config(cfg, app_dir=app_dir)

    @pytest.mark.parametrize("container_field", ["runs_dir", "cache_dir", "export_dir", "import_roots"])
    def test_rejects_odm_and_sdk_inside_data_or_import_roots(self, tmp_path, container_field):
        app_dir = tmp_path / "app"
        app_dir.mkdir()
        base = tmp_path / "base"
        base.mkdir()
        odm_inside = _make_fake_odm(base / "odm_inside")
        sdk_inside = _make_fake_dji_sdk(base / "sdk_inside")

        def _make_cfg(**extra):
            kwargs = {
                "runs_dir": str(tmp_path / "runs"),
                "cache_dir": str(tmp_path / "cache"),
                "export_dir": str(tmp_path / "export"),
                "import_roots": [str(tmp_path / "imports")],
            }
            if container_field == "import_roots":
                kwargs["import_roots"] = [str(base)]
            else:
                kwargs[container_field] = str(base)
            kwargs.update(extra)
            return cfg_mod.RaptorConfig(**kwargs)

        with pytest.raises(ValueError, match="odm_native_path"):
            cfg_mod.validate_config(_make_cfg(odm_native_path=str(odm_inside)), app_dir=app_dir)

        with pytest.raises(ValueError, match="dji_sdk_dir"):
            cfg_mod.validate_config(_make_cfg(dji_sdk_dir=str(sdk_inside)), app_dir=app_dir)


# ───────────────────────────────────────────────────────────────────────────
# 3. core/scan.py (nombres reservados Win32)
# ───────────────────────────────────────────────────────────────────────────


class TestScanWin32Names:
    @pytest.mark.parametrize("reserved", ["con", "CON", "nul", "aux", "prn", "com1", "COM9", "lpt1", "LPT9"])
    def test_reserved_win32_names_sanitized(self, reserved):
        out = core_scan.sanitize_mission_name(reserved)
        assert out == f"mision_{reserved.lower()}"

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("incendio_barbosa", "incendio_barbosa"),
            ("Vuelo Norte-01", "vuelo_norte-01"),
            ("console", "console"),
            ("auxiliar_2026", "auxiliar_2026"),
            ("   ", "mision"),
        ],
    )
    def test_normal_names_preserved(self, raw, expected):
        assert core_scan.sanitize_mission_name(raw) == expected


# ───────────────────────────────────────────────────────────────────────────
# 4. scripts/source_filter.py (st_ino == 0 no poda subcarpetas)
# ───────────────────────────────────────────────────────────────────────────


class TestSourceFilterInodeZero:
    def test_st_ino_zero_does_not_prune_subdirs(self, tmp_path, monkeypatch):
        root = tmp_path / "sd_card"
        d1 = root / "100MEDIA"
        d2 = root / "101MEDIA"
        excluded = root / "videos"
        for d in (d1, d2, excluded):
            d.mkdir(parents=True)
        (d1 / "DJI_0001_V.JPG").write_bytes(b"a")
        (d2 / "DJI_0002_V.JPG").write_bytes(b"b")
        (excluded / "DJI_0003_V.JPG").write_bytes(b"c")

        real_stat = os.stat

        def _stat_ino_zero(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            return types.SimpleNamespace(st_dev=st.st_dev, st_ino=0, st_mode=st.st_mode)

        monkeypatch.setattr(source_filter.os, "stat", _stat_ino_zero)

        files = source_filter.iter_source_files(root)
        basenames = {os.path.basename(p) for p in files}
        assert "DJI_0001_V.JPG" in basenames
        assert "DJI_0002_V.JPG" in basenames
        assert "DJI_0003_V.JPG" not in basenames


# ───────────────────────────────────────────────────────────────────────────
# 5. scripts/generate_tiles.py (O5)
# ───────────────────────────────────────────────────────────────────────────


def _import_generate_tiles_isolated(tmp_path, monkeypatch, *, tiles_dir: Path | None = None):
    """Importa `scripts/generate_tiles.py` en `tmp_path` limpio; inyecta stub `osgeo`
    solo si GDAL no está instalado (p.ej. `windows-latest`), sin tocar nada cuando sí está."""
    monkeypatch.chdir(tmp_path)
    if tiles_dir is not None:
        monkeypatch.setenv("RAPTOR_TILES_DIR", str(tiles_dir))
    else:
        monkeypatch.delenv("RAPTOR_TILES_DIR", raising=False)

    try:
        has_osgeo = importlib.util.find_spec("osgeo") is not None
    except (ImportError, ModuleNotFoundError):
        has_osgeo = False
    if not has_osgeo:
        fake_gdal = types.SimpleNamespace(UseExceptions=lambda: None, GDT_Byte=1, GCI_AlphaBand=6)
        fake_osr = types.SimpleNamespace()
        fake_osgeo = types.ModuleType("osgeo")
        fake_osgeo.gdal = fake_gdal
        fake_osgeo.osr = fake_osr
        monkeypatch.setitem(sys.modules, "osgeo", fake_osgeo)
        monkeypatch.setitem(sys.modules, "osgeo.gdal", fake_gdal)
        monkeypatch.setitem(sys.modules, "osgeo.osr", fake_osr)

    if str(SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    monkeypatch.delitem(sys.modules, "generate_tiles", raising=False)
    import generate_tiles as gt_mod

    return gt_mod


class TestGenerateTilesO5:
    def test_resolve_gdal2tiles_precedence_and_fallback(self, tmp_path, monkeypatch):
        custom_tiles = tmp_path / "custom_tiles"
        # Asegura que el import inicial pase aunque no haya gdal2tiles en PATH en Windows
        orig_which = shutil.which
        orig_find_spec = importlib.util.find_spec
        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gdal2tiles.py" if name == "gdal2tiles.py" else None)

        gt = _import_generate_tiles_isolated(tmp_path, monkeypatch, tiles_dir=custom_tiles)
        assert gt.TILES_DIR == str(custom_tiles)
        assert custom_tiles.is_dir()

        # 1. shutil.which("gdal2tiles.py") tiene prioridad sobre -m osgeo_utils.gdal2tiles
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name: object() if name == "osgeo_utils.gdal2tiles" else orig_find_spec(name),
        )
        monkeypatch.setattr(
            shutil, "which", lambda name: r"C:\env\Scripts\gdal2tiles.py" if name == "gdal2tiles.py" else None
        )
        monkeypatch.setattr(gt.sys, "platform", "win32")
        assert gt._resolve_gdal2tiles_cmd() == [sys.executable, r"C:\env\Scripts\gdal2tiles.py"]

        monkeypatch.setattr(gt.sys, "platform", "linux")
        assert gt._resolve_gdal2tiles_cmd() == ["gdal2tiles.py"]

        # 2. Fallback a -m osgeo_utils.gdal2tiles cuando falta gdal2tiles.py y gdal2tiles
        monkeypatch.setattr(shutil, "which", lambda _name: None)
        assert gt._resolve_gdal2tiles_cmd() == [sys.executable, "-m", "osgeo_utils.gdal2tiles"]

        # 3. Ninguno disponible -> None
        monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
        assert gt._resolve_gdal2tiles_cmd() is None
        monkeypatch.setattr(shutil, "which", orig_which)

    def test_make_hillshade_closes_ds_before_create_static(self):
        """Guardia portable (corre incluso sin GDAL) de `ds = None` antes de `drv.Create`."""
        src = (SCRIPTS_DIR / "generate_tiles.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "make_hillshade")
        ds_none_line = None
        create_line = None
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "ds" for t in node.targets)
                and isinstance(node.value, ast.Constant)
                and node.value.value is None
            ):
                ds_none_line = node.lineno
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "Create":
                create_line = node.lineno
        assert ds_none_line is not None and create_line is not None
        assert ds_none_line < create_line

    def test_make_hillshade_closes_ds_before_create_with_gdal(self, tmp_path, monkeypatch):
        osgeo = pytest.importorskip("osgeo")
        from osgeo import gdal, osr

        _ = osgeo
        gt = _import_generate_tiles_isolated(tmp_path, monkeypatch, tiles_dir=tmp_path / "tiles_hs")

        def _make_tif(path: Path) -> None:
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(32618)
            ds = gdal.GetDriverByName("GTiff").Create(str(path), 8, 8, 1, gdal.GDT_Float32)
            ds.SetGeoTransform((466000.0, 0.2, 0.0, 708900.0, 0.0, -0.2))
            ds.SetProjection(srs.ExportToWkt())
            ds.GetRasterBand(1).WriteArray(np.full((8, 8), 100.0, dtype=np.float32))
            ds = None

        src_dsm = tmp_path / "dsm.tif"
        dst_hs = tmp_path / "hs.tif"
        _make_tif(src_dsm)

        # Stub de gdaldem hillshade que escribe dst_hs
        def _fake_gdaldem(cmd, check=True):
            assert cmd[0] == "gdaldem"
            _make_tif(Path(cmd[3]))

        monkeypatch.setattr(gt.subprocess, "run", _fake_gdaldem)

        opened_refs: list[weakref.ReferenceType] = []
        closed_before_create: list[bool] = []
        real_open = gdal.Open
        real_get_drv = gdal.GetDriverByName

        class _TrackedBand:
            def __init__(self, b):
                self._b = b

            def ReadAsArray(self, *a, **kw):
                return self._b.ReadAsArray(*a, **kw)

        class _TrackedDS:
            def __init__(self, ds):
                self._ds = ds
                self.RasterXSize = ds.RasterXSize
                self.RasterYSize = ds.RasterYSize

            def GetRasterBand(self, idx):
                tb = _TrackedBand(self._ds.GetRasterBand(idx))
                opened_refs.append(weakref.ref(tb))
                return tb

            def GetGeoTransform(self):
                return self._ds.GetGeoTransform()

            def GetProjection(self):
                return self._ds.GetProjection()

        def _tracked_open(p, *a, **kw):
            td = _TrackedDS(real_open(p, *a, **kw))
            opened_refs.append(weakref.ref(td))
            return td

        class _TrackedDrv:
            def __init__(self, drv):
                self._drv = drv

            def Create(self, *a, **kw):
                if opened_refs:
                    gc.collect()
                    closed_before_create.append(all(ref() is None for ref in opened_refs))
                return self._drv.Create(*a, **kw)

        monkeypatch.setattr(gt.gdal, "Open", _tracked_open)
        monkeypatch.setattr(gt.gdal, "GetDriverByName", lambda name: _TrackedDrv(real_get_drv(name)))

        gt.make_hillshade(str(src_dsm), str(dst_hs))
        assert len(opened_refs) == 2
        assert closed_before_create == [True], "ds/band seguían vivos al llamar a drv.Create(dst_hs, ...)"
        assert dst_hs.is_file()


# ───────────────────────────────────────────────────────────────────────────
# 6. scripts/trim_low_overlap_edges.py (liberación de bandas antes de os.replace)
# ───────────────────────────────────────────────────────────────────────────


class TestTrimLowOverlapBandRelease:
    def test_band_refs_cleared_before_os_replace_static(self):
        """Verificación portable de limpieza de referencias antes de `os.replace`."""
        src = (SCRIPTS_DIR / "trim_low_overlap_edges.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        for fname, expected_cleared in (
            ("trim_rgb", {"out_alpha", "out_rgb", "band_rgb", "out", "ds"}),
            ("trim_multispectral", {"out_bands", "alpha_band", "in_bands", "in_alpha_band", "out", "ds"}),
            ("trim_dsm", {"o"}),
        ):
            fn = funcs[fname]
            replace_line = None
            create_line = None
            cleared_lines: dict[str, list[int]] = {}
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "replace":
                        replace_line = node.lineno
                    elif node.func.attr == "Create":
                        create_line = node.lineno
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value is None:
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            cleared_lines.setdefault(t.id, []).append(node.lineno)
            assert replace_line is not None and create_line is not None, fname
            for var in expected_cleared:
                assert var in cleared_lines, f"{fname} no limpia {var} = None"
                assert any(create_line < ln < replace_line for ln in cleared_lines[var]), (
                    f"{fname} debe limpiar {var} = None entre drv.Create ({create_line}) y os.replace ({replace_line})"
                )

    def test_trim_releases_gdal_datasets_and_bands_before_os_replace(self, tmp_path, monkeypatch):
        pytest.importorskip("osgeo")
        pytest.importorskip("scipy")
        from osgeo import gdal, osr
        import scripts.trim_low_overlap_edges as trim_mod

        monkeypatch.chdir(tmp_path)
        (tmp_path / "outputs").mkdir()
        (tmp_path / "processing" / "rgb_odm" / "odm_orthophoto").mkdir(parents=True)
        (tmp_path / "processing" / "multispectral_odm" / "odm_orthophoto").mkdir(parents=True)

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32618)
        gt = (466000.0, 0.2, 0.0, 708900.0, 0.0, -0.2)

        # RGB 4 bandas Byte
        rgb_src = tmp_path / "processing/rgb_odm/odm_orthophoto/odm_orthophoto.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(rgb_src), 8, 8, 4, gdal.GDT_Byte)
        ds.SetGeoTransform(gt)
        ds.SetProjection(srs.ExportToWkt())
        for b in range(1, 5):
            ds.GetRasterBand(b).WriteArray(np.full((8, 8), 255 if b == 4 else 120, dtype=np.uint8))
        ds = None

        # MS 4 bandas + alpha Float32
        ms_src = tmp_path / "processing/multispectral_odm/odm_orthophoto/odm_orthophoto.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(ms_src), 8, 8, 5, gdal.GDT_Float32)
        ds.SetGeoTransform(gt)
        ds.SetProjection(srs.ExportToWkt())
        for b, name in enumerate(["Green", "Red", "RedEdge", "NIR"], start=1):
            band = ds.GetRasterBand(b)
            band.SetDescription(name)
            band.WriteArray(np.full((8, 8), 0.4, dtype=np.float32))
        ab = ds.GetRasterBand(5)
        ab.SetColorInterpretation(gdal.GCI_AlphaBand)
        ab.WriteArray(np.full((8, 8), 255.0, dtype=np.float32))
        ds = None

        # DSM 1 banda Float32
        dsm_path = tmp_path / "outputs/dsm.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(dsm_path), 8, 8, 1, gdal.GDT_Float32)
        ds.SetGeoTransform(gt)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((8, 8), 1500.0, dtype=np.float32))
        ds = None

        monkeypatch.setattr(trim_mod, "RGB_ODM_SRC", str(rgb_src))
        monkeypatch.setattr(trim_mod, "RGB_PATH", str(tmp_path / "outputs/rgb_orthomosaic.tif"))
        monkeypatch.setattr(trim_mod, "RGB_RECON", str(tmp_path / "missing_rgb_recon.json"))
        monkeypatch.setattr(trim_mod, "MS_ODM_SRC", str(ms_src))
        monkeypatch.setattr(trim_mod, "MS_PATH", str(tmp_path / "outputs/multispectral_orthomosaic.tif"))
        monkeypatch.setattr(trim_mod, "MS_RECON", str(tmp_path / "missing_ms_recon.json"))
        monkeypatch.setattr(trim_mod, "DSM_PATH", str(dsm_path))

        live_refs: list[weakref.ReferenceType] = []
        replace_checks: list[bool] = []
        real_open = gdal.Open
        real_get_drv = gdal.GetDriverByName
        real_replace = os.replace

        class _TrackBand:
            def __init__(self, b):
                self._b = b

            def __getattr__(self, name):
                return getattr(self._b, name)

        class _TrackDS:
            def __init__(self, d):
                self._d = d

            def GetRasterBand(self, i):
                tb = _TrackBand(self._d.GetRasterBand(i))
                live_refs.append(weakref.ref(tb))
                return tb

            def __getattr__(self, name):
                return getattr(self._d, name)

        class _TrackDrv:
            def __init__(self, drv):
                self._drv = drv

            def Create(self, *a, **kw):
                td = _TrackDS(self._drv.Create(*a, **kw))
                live_refs.append(weakref.ref(td))
                return td

        def _wrapped_open(*a, **kw):
            td = _TrackDS(real_open(*a, **kw))
            live_refs.append(weakref.ref(td))
            return td

        def _wrapped_replace(src_p, dst_p):
            gc.collect()
            replace_checks.append(all(r() is None for r in live_refs))
            live_refs.clear()
            return real_replace(src_p, dst_p)

        monkeypatch.setattr(trim_mod.gdal, "Open", _wrapped_open)
        monkeypatch.setattr(trim_mod.gdal, "GetDriverByName", lambda n: _TrackDrv(real_get_drv(n)))
        monkeypatch.setattr(trim_mod.os, "replace", _wrapped_replace)

        trim_mod.trim_rgb()
        trim_mod.trim_multispectral()
        trim_mod.trim_dsm()

        assert replace_checks == [True, True, True]


# ───────────────────────────────────────────────────────────────────────────
# 7. scripts/odm_staging.py (copia real + -charset filename=UTF8)
# ───────────────────────────────────────────────────────────────────────────


class TestOdmStagingCopyAndCharset:
    def test_copiar_y_limpiar_exif_copies_without_mutating_original_and_passes_utf8(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "data_rgb"
        proj_dir = tmp_path / "processing" / "rgb_odm"
        images_dir = proj_dir / "images"
        src_dir.mkdir(parents=True)

        orig_bytes = b"\xff\xd8\xff\xe0ORIGINAL_MAKERNOTE_BYTES\xff\xd9"
        fname = "DJI_0001_ñ_V.JPG"
        src_file = src_dir / fname
        src_file.write_bytes(orig_bytes)

        exiftool_calls = []

        def _fake_exiftool(cmd, input=None, **_kw):  # noqa: A002
            exiftool_calls.append((list(cmd), input))
            # Simula exiftool -overwrite_original reescribiendo el archivo temporal
            for p_str in (input or "").splitlines():
                p = Path(p_str.strip())
                assert p.is_file()
                p.write_bytes(b"\xff\xd8\xff\xe0CLEANED_EXIF_BYTES\xff\xd9")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(odm_staging.subprocess, "run", _fake_exiftool)

        res = odm_staging.copiar_y_limpiar_exif(str(src_dir), str(images_dir), [fname], nprocs=1)
        assert res == [fname]
        assert len(exiftool_calls) == 1

        cmd, _stdin = exiftool_calls[0]
        assert "-charset" in cmd
        idx = cmd.index("-charset")
        assert cmd[idx + 1] == "filename=UTF8"

        dst_file = images_dir / fname
        assert dst_file.is_file()
        # Copia real (distinto inode / nunca samefile) y original intacto
        assert not os.path.samefile(src_file, dst_file)
        if not pu.is_windows():
            assert os.stat(src_file).st_ino != os.stat(dst_file).st_ino
        assert src_file.read_bytes() == orig_bytes
        assert dst_file.read_bytes() == b"\xff\xd8\xff\xe0CLEANED_EXIF_BYTES\xff\xd9"
        assert (proj_dir / ".exif_limpio_v1.json").is_file()

        # Segunda ejecución reutiliza el manifiesto sin volver a invocar exiftool
        odm_staging.copiar_y_limpiar_exif(str(src_dir), str(images_dir), [fname], nprocs=1)
        assert len(exiftool_calls) == 1
