"""Pruebas de aislamiento O1 (zenith_runner), O2 (settings/upload), O3 (CSRF/token),
O4 (manifiesto externo de fuentes) y M2/M3/S4 (sin symlinks en APP_DIR, rutas
dinámicas del geovisor, borrado 409 + limpieza .borrando_* y /api/system/health).

Corren en Linux/Docker y en `windows-latest` sin requerir GDAL.
"""

from __future__ import annotations

import asyncio
import errno
import importlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import socket
import time
import types

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image
import pytest

from core import runner as core_runner
from core import scan as core_scan
from core import sources as core_sources
from core import zenith_runner

REPO_DIR = Path(__file__).resolve().parent.parent


def _write_radiometric_float32_tif(path: Path) -> None:
    """Crea un GeoTIFF/TIFF Float32 monocanal 4x4 sin sufijo `_T` detectable por
    `core.thermal_sensors.is_thermal_image` (sin requerir GDAL)."""
    arr = np.full((4, 4), 35.5, dtype=np.float32)
    Image.fromarray(arr).save(path, format="TIFF")


def _make_fake_odm_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "run.py").write_text("# odm stub\n", encoding="utf-8")
    (root / "opendm").mkdir(exist_ok=True)
    (root / "stages").mkdir(exist_ok=True)
    return root


def _make_fake_sdk_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "dji_irp").write_text("stub", encoding="utf-8")
    (root / "libdirp.so").write_text("stub", encoding="utf-8")
    (root / "dji_irp.exe").write_bytes(b"MZ")
    (root / "libdirp.dll").write_bytes(b"MZ")
    return root


@pytest.fixture
def native_webapp(tmp_path, monkeypatch):
    """Carga `webapp.main` en modo nativo aislado sobre `tmp_path`."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    import_dir = tmp_path / "imports"
    import_dir.mkdir()
    cfg_file = tmp_path / "cfg" / "config.json"

    token = "test-native-session-token-0123456789abcdef"
    monkeypatch.setenv("RAPTOR_RUNTIME", "native")
    monkeypatch.setenv("RAPTOR_SESSION_TOKEN", token)
    monkeypatch.setenv("RAPTOR_RUNS_ROOT", str(runs_root))
    monkeypatch.setenv("RAPTOR_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("EXPORT_HOST_DIR", str(export_dir))
    monkeypatch.setenv("EXPORT_MOUNT", str(export_dir))
    monkeypatch.setenv("IMPORT_HOST_DIR", str(import_dir))
    monkeypatch.setenv("IMPORT_MOUNT", str(import_dir))
    monkeypatch.delenv("RAPTOR_TESTING", raising=False)

    importlib.reload(core_scan)
    from webapp import main as M

    importlib.reload(M)
    M._state = None
    M._active_mission = None
    M._THERMAL_HEADER_CACHE.clear()

    client = TestClient(M.app, base_url="http://127.0.0.1:8080")
    yield (
        client,
        M,
        {
            "runs": runs_root,
            "cache": cache_dir,
            "export": export_dir,
            "imports": import_dir,
            "token": token,
            "cfg_file": cfg_file,
        },
    )
    M._state = None
    M._active_mission = None


# ───────────────────────────────────────────────────────────────────────────
# O1: core/zenith_runner.py (Docker vs Nativo, --output relativo, 2 misiones)
# ───────────────────────────────────────────────────────────────────────────


class TestZenithRunnerO1:
    def _run_stubbed_zenith(self, monkeypatch, fake_base: Path, mission_dir: Path, runtime: str):
        monkeypatch.setenv("RAPTOR_RUNTIME", runtime)
        monkeypatch.delenv("RAPTOR_TILES_DIR", raising=False)
        monkeypatch.setattr(zenith_runner, "_BASE_DIR", fake_base)

        src = mission_dir / "raw" / "rgb_thermal"
        src.mkdir(parents=True, exist_ok=True)
        (src / "DJI_0001_V.JPG").write_bytes(b"\xff\xd8\xff\xd9")

        fake_zenith = fake_base / ("zenith.exe" if os.name == "nt" else "zenith")
        fake_zenith.write_text("stub", encoding="utf-8")
        monkeypatch.setattr(zenith_runner, "resolve_zenith_bin", lambda _app: fake_zenith)

        post_calls = []

        def _fake_stream(cmd, log_path, progress_file, channel_stage, step_total=100, timeout=900):
            # Escribe el ortomosaico RGB esperado
            out_idx = cmd.index("--output") + 1
            raw_out = Path(cmd[out_idx])
            raw_out.with_suffix(".tif").write_bytes(b"TIF")
            man_idx = cmd.index("--manifest") + 1
            Path(cmd[man_idx]).write_text(json.dumps({"gsd_m": 0.05, "images_count": 1}), encoding="utf-8")
            return 0

        def _fake_subproc_run(cmd, cwd=None, env=None, **_kw):
            cmd_str = " ".join(str(c) for c in cmd)
            if "--help" in cmd_str:
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            post_calls.append({"cmd": list(cmd), "cwd": cwd, "env": dict(env or {})})
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        monkeypatch.setattr(zenith_runner, "_run_zenith_streaming", _fake_stream)
        monkeypatch.setattr(zenith_runner.subprocess, "run", _fake_subproc_run)

        monkeypatch.chdir(mission_dir)
        summary = zenith_runner.run_zenith_25d(source_dir=src, output_dir=Path("outputs"))
        return summary, post_calls

    def test_docker_mode_keeps_base_dir_cwd_and_geovisor_tiles(self, tmp_path, monkeypatch):
        fake_base = tmp_path / "app"
        for sc in ("export_flight_path.py", "generate_tiles.py", "export_cog.py"):
            p = fake_base / "scripts" / sc
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# stub\n", encoding="utf-8")
        # Centinela legado en _BASE_DIR que Docker sincroniza hacia la misión
        (fake_base / "outputs").mkdir(parents=True)
        (fake_base / "outputs" / "situation.json").write_text('{"from":"docker_base"}', encoding="utf-8")
        (fake_base / "geovisor" / "tiles").mkdir(parents=True)
        (fake_base / "geovisor" / "tiles" / "bounds.json").write_text('{"from":"docker_tiles"}', encoding="utf-8")

        mission = tmp_path / "m_docker"
        (mission / "tiles").mkdir(parents=True)
        summary, post_calls = self._run_stubbed_zenith(monkeypatch, fake_base, mission, "docker")

        assert summary["ok"] is True
        tiles_call = next(c for c in post_calls if "generate_tiles.py" in " ".join(c["cmd"]))
        assert Path(tiles_call["cwd"]).resolve() == fake_base.resolve()
        assert "RAPTOR_TILES_DIR" not in tiles_call["env"]
        # En Docker se mantiene la copia legado desde _BASE_DIR
        assert (mission / "outputs" / "situation.json").is_file()
        assert (mission / "tiles" / "bounds.json").is_file()

    def test_native_mode_isolates_two_missions_without_base_dir_cross_copy(self, tmp_path, monkeypatch):
        fake_base = tmp_path / "app"
        for sc in ("export_flight_path.py", "generate_tiles.py", "export_cog.py"):
            p = fake_base / "scripts" / sc
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# stub\n", encoding="utf-8")
        # Centinelas en _BASE_DIR que JAMÁS deben copiarse en modo nativo
        (fake_base / "outputs").mkdir(parents=True)
        (fake_base / "outputs" / "situation.json").write_text('{"leak":true}', encoding="utf-8")
        (fake_base / "geovisor" / "tiles").mkdir(parents=True)
        (fake_base / "geovisor" / "tiles" / "leak_tile.txt").write_text("leak", encoding="utf-8")

        m_a = tmp_path / "mision_a"
        m_b = tmp_path / "mision_b"

        sum_a, calls_a = self._run_stubbed_zenith(monkeypatch, fake_base, m_a, "native")
        sum_b, calls_b = self._run_stubbed_zenith(monkeypatch, fake_base, m_b, "native")

        assert sum_a["ok"] is True and sum_b["ok"] is True

        for mission, calls in ((m_a, calls_a), (m_b, calls_b)):
            tiles_call = next(c for c in calls if "generate_tiles.py" in " ".join(c["cmd"]))
            assert Path(tiles_call["cwd"]).resolve() == mission.resolve()
            assert Path(tiles_call["env"]["RAPTOR_TILES_DIR"]).resolve() == (mission / "tiles").resolve()
            # Cero copia cruzada desde _BASE_DIR
            assert not (mission / "outputs" / "situation.json").exists()
            assert not (mission / "tiles" / "leak_tile.txt").exists()


# ───────────────────────────────────────────────────────────────────────────
# O2: PUT /api/system/settings y POST /api/upload
# ───────────────────────────────────────────────────────────────────────────


class TestSettingsAndUploadO2:
    def test_put_settings_403_outside_native_mode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RAPTOR_RUNTIME", "docker")
        monkeypatch.setenv("RAPTOR_RUNS_ROOT", str(tmp_path / "runs"))
        importlib.reload(core_scan)
        from webapp import main as M

        importlib.reload(M)
        c = TestClient(M.app)
        r = c.put("/api/system/settings", json={"runs_dir": str(tmp_path / "runs2")})
        assert r.status_code == 403

    def test_put_settings_native_validations(self, native_webapp, tmp_path):
        client, _M, env = native_webapp
        hdrs = {"X-Raptor-Token": env["token"]}

        # Rechaza zenith_bin (nunca mutable por HTTP)
        r = client.put("/api/system/settings", headers=hdrs, json={"zenith_bin": "/tmp/evil"})
        assert r.status_code == 400
        assert "zenith_bin" in r.json()["detail"]

        # Rechaza UNC
        r = client.put("/api/system/settings", headers=hdrs, json={"runs_dir": r"\\server\share\runs"})
        assert r.status_code == 400

        # Rechaza odm_native_path y dji_sdk_dir dentro de runs_dir/cache_dir/export_dir/import_roots
        for key, parent in (
            ("runs_dir", env["runs"]),
            ("cache_dir", env["cache"]),
            ("export_dir", env["export"]),
            ("import_roots", env["imports"]),
        ):
            odm_bad = _make_fake_odm_dir(parent / f"odm_in_{key}")
            sdk_bad = _make_fake_sdk_dir(parent / f"sdk_in_{key}")
            base_payload = {
                "runs_dir": str(env["runs"]),
                "cache_dir": str(env["cache"]),
                "export_dir": str(env["export"]),
                "import_roots": [str(env["imports"])],
            }
            r1 = client.put(
                "/api/system/settings", headers=hdrs, json={**base_payload, "odm_native_path": str(odm_bad)}
            )
            assert r1.status_code == 400, f"Debió rechazar odm_native_path dentro de {key}"

            r2 = client.put("/api/system/settings", headers=hdrs, json={**base_payload, "dji_sdk_dir": str(sdk_bad)})
            assert r2.status_code == 400, f"Debió rechazar dji_sdk_dir dentro de {key}"

        # Acepta rutas válidas fuera de data/import roots
        odm_ok = _make_fake_odm_dir(tmp_path / "tools" / "odm")
        sdk_ok = _make_fake_sdk_dir(tmp_path / "tools" / "sdk")
        r_ok = client.put(
            "/api/system/settings",
            headers=hdrs,
            json={
                "runs_dir": str(env["runs"]),
                "cache_dir": str(env["cache"]),
                "export_dir": str(env["export"]),
                "import_roots": [str(env["imports"])],
                "odm_native_path": str(odm_ok),
                "dji_sdk_dir": str(sdk_ok),
            },
        )
        assert r_ok.status_code == 200
        assert env["cfg_file"].is_file()

    @pytest.mark.parametrize(
        "filename",
        [
            ".linked_folders.json",
            ".hidden.jpg",
            "payload.exe",
            "lib.dll",
            "evil.so",
            "run.bat",
            "script.sh",
            "exploit.py",
        ],
    )
    def test_upload_rejects_dotfiles_and_executables(self, native_webapp, filename):
        client, _M, env = native_webapp
        r = client.post(
            "/api/upload",
            headers={"X-Raptor-Token": env["token"]},
            data={"mission": "m_sec", "kind": "rgb_thermal"},
            files={"file": (filename, b"data", "application/octet-stream")},
        )
        assert r.status_code == 400

    def test_upload_accepts_allowed_photo(self, native_webapp):
        client, _M, env = native_webapp
        r = client.post(
            "/api/upload",
            headers={"X-Raptor-Token": env["token"]},
            data={"mission": "m_sec", "kind": "rgb_thermal"},
            files={"file": ("DJI_0001_V.JPG", b"\xff\xd8\xff\xd9", "image/jpeg")},
        )
        assert r.status_code == 200
        assert r.json()["file"] == "DJI_0001_V.JPG"


# ───────────────────────────────────────────────────────────────────────────
# O3: Token meta, NativeSecurityMiddleware y app.js estático
# ───────────────────────────────────────────────────────────────────────────


class TestNativeSecurityO3:
    def test_meta_raptor_token_injected_in_landing_and_geovisor(self, native_webapp):
        client, _M, env = native_webapp
        expected_meta = f'<meta name="raptor-token" content="{env["token"]}">'

        for route in ("/", "/geovisor/", "/geovisor/index.html"):
            r = client.get(route)
            assert r.status_code == 200, route
            assert expected_meta in r.text, f"Falta meta raptor-token en {route}"

    def test_middleware_rejects_non_loopback_host_cross_site_and_external_origin(self, native_webapp):
        client, _M, env = native_webapp
        tok = env["token"]

        # Host no-loopback rechazado incluso en GET
        r_host = client.get("/api/missions", headers={"Host": "evil.example.com"})
        assert r_host.status_code == 403

        r_lan = client.get("/api/missions", headers={"Host": "192.168.1.50:8080"})
        assert r_lan.status_code == 403

        # Sec-Fetch-Site: cross-site rechazado
        r_sfs = client.put(
            "/api/system/settings",
            headers={"X-Raptor-Token": tok, "Sec-Fetch-Site": "cross-site"},
            json={},
        )
        assert r_sfs.status_code == 403

        # Origin externo rechazado
        r_orig = client.put(
            "/api/system/settings",
            headers={"X-Raptor-Token": tok, "Origin": "https://attacker.example"},
            json={},
        )
        assert r_orig.status_code == 403

        # Origin null rechazado
        r_null = client.put(
            "/api/system/settings",
            headers={"X-Raptor-Token": tok, "Origin": "null"},
            json={},
        )
        assert r_null.status_code == 403

    def test_middleware_rejects_mutations_without_token_on_all_critical_endpoints(self, native_webapp):
        client, _M, _env = native_webapp

        cases = [
            ("POST", "/api/missions/m1/activate", {}),
            ("POST", "/api/missions/m1/cancel", {}),
            ("POST", "/api/missions/m1/save-area", {"json": {"type": "FeatureCollection", "features": []}}),
            ("POST", "/api/missions/m1/start", {"data": {"mode": "2.5d"}}),
            ("PUT", "/api/system/settings", {"json": {}}),
        ]
        for method, url, kwargs in cases:
            r_missing = client.request(method, url, **kwargs)
            assert r_missing.status_code == 403, f"{method} {url} sin token debió devolver 403"
            r_wrong = client.request(method, url, headers={"X-Raptor-Token": "wrong-token"}, **kwargs)
            assert r_wrong.status_code == 403, f"{method} {url} con token inválido debió devolver 403"

    def test_geovisor_app_js_sends_raptor_token_on_three_mutating_endpoints(self):
        js = (REPO_DIR / "geovisor" / "app.js").read_text(encoding="utf-8")
        assert 'meta[name="raptor-token"]' in js
        for endpoint in ("/activate", "/cancel", "/save-area"):
            matches = [m.start() for m in re.finditer(re.escape(endpoint), js)]
            assert matches, f"No se encontró {endpoint} en geovisor/app.js"
            assert any("X-Raptor-Token" in js[max(0, pos - 350) : pos + 350] for pos in matches), (
                f"Falta header X-Raptor-Token cerca de {endpoint} en geovisor/app.js"
            )


# ───────────────────────────────────────────────────────────────────────────
# O4: core/sources.py (manifiesto externo, térmicas sin _T, multi-unidad, no borra destino)
# ───────────────────────────────────────────────────────────────────────────


class TestSourcesManifestO4:
    def test_manifest_location_pairs_thermal_without_t_and_cross_drive_virtual_paths(self, native_webapp):
        _client, M, env = native_webapp
        mission_dir = env["runs"] / "m_o4"
        mission_dir.mkdir(parents=True)

        ext_dir = env["imports"] / "vuelo_flir"
        ext_dir.mkdir(parents=True)
        rad_tif = ext_dir / "IMG_0001.TIF"  # SIN sufijo _T
        rgb_jpg = ext_dir / "IMG_0002_V.JPG"
        _write_radiometric_float32_tif(rad_tif)
        rgb_jpg.write_bytes(b"\xff\xd8\xff\xd9")

        entry = core_sources.add_linked_folder(
            mission_dir,
            "rgb_thermal",
            "vuelo_flir",
            ext_dir,
            allowed_roots=[env["imports"]],
        )
        mpath = core_sources.manifest_path(mission_dir, "rgb_thermal")
        assert mpath == mission_dir / "raw" / "linked_rgb_thermal.json"
        assert mpath.is_file()
        # Nunca dentro de raw/rgb_thermal/
        assert not (mission_dir / "raw" / "rgb_thermal" / "linked_rgb_thermal.json").exists()

        pairs = core_sources.iter_source_files(
            mission_dir / "raw" / "rgb_thermal",
            mission_dir=mission_dir,
            kind="rgb_thermal",
            allowed_roots=[env["imports"]],
        )
        assert len(pairs) == 2
        assert all(isinstance(v, str) and isinstance(p, Path) for v, p in pairs)
        assert any(v == f"{entry['name']}/IMG_0001.TIF" and p.resolve() == rad_tif.resolve() for v, p in pairs)

        counts = M.classify_files(pairs)
        assert counts["thermal"] == 1
        assert counts["rgb"] == 1

        # Rutas virtuales entre unidades distintas (D: vs E:) no crashean ni llaman relpath cross-drive
        p_d = PureWindowsPath(r"D:\vuelo_a\DJI_0001_V.JPG")
        p_e = PureWindowsPath(r"E:\vuelo_b\DJI_0001_V.JPG")
        mapping = core_sources.disambiguate_virtual_paths(
            [("vuelo_a/DJI_0001_V.JPG", p_d), ("vuelo_b/DJI_0001_V.JPG", p_e)]
        )
        assert mapping[p_d] == "vuelo_a__DJI_0001_V.JPG"
        assert mapping[p_e] == "vuelo_b__DJI_0001_V.JPG"

    def test_import_remove_clear_uploads_and_delete_mission_never_touch_linked_target(self, native_webapp, monkeypatch):
        client, _M, env = native_webapp
        monkeypatch.setenv("RAPTOR_LINK_MANIFEST", "1")
        hdrs = {"X-Raptor-Token": env["token"]}

        ext_dir = env["imports"] / "carpeta_preciosa"
        ext_dir.mkdir(parents=True)
        precious = ext_dir / "DJI_0001_V.JPG"
        precious.write_bytes(b"NO_TOCAR_ORIGINAL")

        # 1. import-local + import-remove
        r_imp = client.post(
            "/api/missions/m_del/import-local",
            headers=hdrs,
            data={"kind": "rgb_thermal", "host_path": str(ext_dir)},
        )
        assert r_imp.status_code == 200
        entry_name = r_imp.json()["entry"]
        assert (env["runs"] / "m_del" / "raw" / "linked_rgb_thermal.json").is_file()

        r_rem = client.post(
            "/api/missions/m_del/import-remove",
            headers=hdrs,
            data={"kind": "rgb_thermal", "name": entry_name},
        )
        assert r_rem.status_code == 200
        assert precious.read_bytes() == b"NO_TOCAR_ORIGINAL"

        # 2. import-local + clear-uploads
        r_imp2 = client.post(
            "/api/missions/m_del/import-local",
            headers=hdrs,
            data={"kind": "rgb_thermal", "host_path": str(ext_dir)},
        )
        assert r_imp2.status_code == 200
        r_clr = client.post(
            "/api/missions/m_del/clear-uploads",
            headers=hdrs,
            data={"kind": "rgb_thermal"},
        )
        assert r_clr.status_code == 200
        assert precious.read_bytes() == b"NO_TOCAR_ORIGINAL"

        # 3. import-local + DELETE /api/missions/{mission}
        r_imp3 = client.post(
            "/api/missions/m_del/import-local",
            headers=hdrs,
            data={"kind": "rgb_thermal", "host_path": str(ext_dir)},
        )
        assert r_imp3.status_code == 200
        r_del = client.delete("/api/missions/m_del", headers=hdrs)
        assert r_del.status_code == 200
        # Dar margen al hilo en segundo plano de rmtree
        deadline = time.time() + 3.0
        while list(env["runs"].glob(".borrando_m_del_*")) and time.time() < deadline:
            time.sleep(0.05)
        assert precious.is_file()
        assert precious.read_bytes() == b"NO_TOCAR_ORIGINAL"


# ───────────────────────────────────────────────────────────────────────────
# M2/M3/S4: sin symlinks en APP_DIR, geovisor aislado, traversal, 409, health
# ───────────────────────────────────────────────────────────────────────────


class TestIsolationAndLifecycleM2M3S4:
    def test_activate_mission_native_creates_no_symlinks_in_app_dir(self, native_webapp, tmp_path, monkeypatch):
        client, M, env = native_webapp
        fake_app = tmp_path / "fake_app"
        (fake_app / "geovisor").mkdir(parents=True)
        monkeypatch.setattr(core_runner, "APP_DIR", fake_app)
        monkeypatch.setattr(core_runner, "TILES_LINK", fake_app / "geovisor" / "tiles")
        monkeypatch.setattr(M, "APP_DIR", fake_app)

        m_dir = env["runs"] / "m_nosym"
        (m_dir / "tiles").mkdir(parents=True)
        (m_dir / "tiles" / "bounds.json").write_text('{"center":[6.2,-75.5]}', encoding="utf-8")

        r = client.post("/api/missions/m_nosym/activate", headers={"X-Raptor-Token": env["token"]})
        assert r.status_code == 200

        for sub in ("processing", "outputs", "preprocessing", "data"):
            assert not (fake_app / sub).is_symlink()
            assert not (fake_app / sub).exists()
        assert not (fake_app / "geovisor" / "tiles").is_symlink()

    def test_geovisor_outputs_and_tiles_isolation_traversal_and_fallback(self, native_webapp, tmp_path, monkeypatch):
        client, M, env = native_webapp
        hdrs = {"X-Raptor-Token": env["token"]}

        fake_geo = tmp_path / "geovisor_dir"
        (fake_geo / "tiles").mkdir(parents=True)
        (fake_geo / "tiles" / "fallback.txt").write_text("from_geovisor_fallback", encoding="utf-8")
        monkeypatch.setattr(M, "GEOVISOR_DIR", fake_geo)

        for name, tag in (("m_alpha", "ALPHA"), ("m_beta", "BETA")):
            md = env["runs"] / name
            (md / "outputs").mkdir(parents=True)
            (md / "tiles").mkdir(parents=True)
            (md / "raw").mkdir(parents=True)
            (md / "outputs" / "situation.json").write_text(json.dumps({"tag": tag}), encoding="utf-8")
            (md / "tiles" / "bounds.json").write_text(json.dumps({"tag": tag}), encoding="utf-8")
            (md / "raw" / "secret.txt").write_text(f"SECRET_{tag}", encoding="utf-8")

        # Activar m_alpha
        assert client.post("/api/missions/m_alpha/activate", headers=hdrs).status_code == 200
        assert client.get("/geovisor/outputs/situation.json").json()["tag"] == "ALPHA"
        assert client.get("/geovisor/tiles/bounds.json").json()["tag"] == "ALPHA"
        # Fallback a GEOVISOR_DIR/tiles cuando no existe en la misión
        r_fb = client.get("/geovisor/tiles/fallback.txt")
        assert r_fb.status_code == 200
        assert r_fb.text == "from_geovisor_fallback"

        # Cambiar a m_beta aísla completamente outputs y tiles
        assert client.post("/api/missions/m_beta/activate", headers=hdrs).status_code == 200
        assert client.get("/geovisor/outputs/situation.json").json()["tag"] == "BETA"
        assert client.get("/geovisor/tiles/bounds.json").json()["tag"] == "BETA"

        # Bloquea path traversal en outputs y tiles
        for bad_path in (
            "/geovisor/outputs/../raw/secret.txt",
            "/geovisor/outputs/%2e%2e/raw/secret.txt",
            "/geovisor/outputs/sub/../../raw/secret.txt",
            "/geovisor/tiles/../raw/secret.txt",
            "/geovisor/tiles/%2e%2e/raw/secret.txt",
        ):
            r = client.get(bad_path)
            assert r.status_code in (403, 404), f"Traversal no bloqueado en {bad_path}: {r.status_code}"
            assert "SECRET_" not in r.text

    def test_delete_mission_409_on_permission_error_and_startup_cleans_borrando(self, native_webapp, monkeypatch):
        client, M, env = native_webapp
        hdrs = {"X-Raptor-Token": env["token"]}

        m_dir = env["runs"] / "m_locked"
        (m_dir / "outputs").mkdir(parents=True)

        real_rename = Path.rename

        def _fail_rename(self, target):
            if self == m_dir:
                raise PermissionError("WinError 32: file in use")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", _fail_rename)
        r = client.delete("/api/missions/m_locked", headers=hdrs)
        assert r.status_code == 409
        assert m_dir.is_dir()

        # Startup lifespan limpia carpetas .borrando_* huérfanas
        stale = env["runs"] / ".borrando_vieja_12345"
        (stale / "sub").mkdir(parents=True)
        (stale / "sub" / "a.txt").write_text("x", encoding="utf-8")

        with TestClient(M.app, base_url="http://127.0.0.1:8080") as started_client:
            assert started_client.get("/api/system/health").status_code == 200
            deadline = time.time() + 3.0
            while stale.exists() and time.time() < deadline:
                time.sleep(0.05)
        assert not stale.exists()

    def test_system_health_validates_raptor_token(self, native_webapp):
        client, _M, env = native_webapp

        r_no_tok = client.get("/api/system/health")
        assert r_no_tok.status_code == 200
        assert r_no_tok.json()["ok"] is True
        assert r_no_tok.json()["runtime"] == "native"
        assert r_no_tok.json()["token_valid"] is False

        r_ok = client.get("/api/system/health", headers={"X-Raptor-Token": env["token"]})
        assert r_ok.status_code == 200
        assert r_ok.json()["token_valid"] is True

        r_bad = client.get("/api/system/health", headers={"X-Raptor-Token": "invalid"})
        assert r_bad.status_code == 403


class TestAuditFixesS1S2AndExportToken:
    def test_stage_flat_readonly_order_link_symlink_disk_check_copy(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        img = src_dir / "DJI_0001_V.JPG"
        img.write_bytes(b"A" * 4096)
        pairs = [("DJI_0001_V.JPG", img)]

        # 1. Cuando os.link falla con EXDEV, intenta os.symlink antes que shutil.copy2
        dst_sym = tmp_path / "stage_sym"
        calls: list[str] = []

        def _fail_link(_s, _d):
            calls.append("link")
            raise OSError(errno.EXDEV, "Cross-device link")

        real_symlink = os.symlink

        def _track_symlink(s, d):
            calls.append("symlink")
            real_symlink(s, d)

        monkeypatch.setattr(os, "link", _fail_link)
        monkeypatch.setattr(os, "symlink", _track_symlink)
        monkeypatch.setattr(
            shutil, "copy2", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("No debió llamar copy2"))
        )

        staged = zenith_runner._stage_flat_readonly(pairs, dst_sym)
        assert calls == ["link", "symlink"]
        assert len(staged) == 1 and staged[0].is_symlink()

        # 2. Cuando os.link y os.symlink fallan, comprueba disco (R5) antes de shutil.copy2
        dst_low = tmp_path / "stage_low_disk"
        monkeypatch.setattr(os, "symlink", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no symlink perm")))
        monkeypatch.setattr(zenith_runner, "check_free_disk_bytes", lambda _p: 128)
        with pytest.raises(OSError, match="Espacio insuficiente"):
            zenith_runner._stage_flat_readonly(pairs, dst_low)

        # 3. Con disco suficiente hace fallback seguro a shutil.copy2
        dst_copy = tmp_path / "stage_copy"
        copied: list[tuple[Path, Path]] = []
        disk_checked: list[Path] = []

        def _ok_disk(p):
            disk_checked.append(Path(p))
            return 10 * 1024 * 1024

        def _track_copy2(s, d):
            copied.append((Path(s), Path(d)))
            Path(d).write_bytes(Path(s).read_bytes())

        monkeypatch.setattr(zenith_runner, "check_free_disk_bytes", _ok_disk)
        monkeypatch.setattr(shutil, "copy2", _track_copy2)

        staged2 = zenith_runner._stage_flat_readonly(pairs, dst_copy)
        assert len(disk_checked) == 1
        assert len(copied) == 1
        assert len(staged2) == 1 and staged2[0].is_file() and not staged2[0].is_symlink()

    def test_export_mission_strips_session_token(self, native_webapp, monkeypatch):
        client, M, env = native_webapp
        mdir = env["runs"] / "m_exp"
        (mdir / "outputs").mkdir(parents=True)
        (mdir / "outputs" / "rgb_orthomosaic.tif").write_bytes(b"TIF")

        captured_env: dict[str, str] = {}

        class _DummyProc:
            returncode = 0

            async def communicate(self):
                return b"ok\n", b""

        async def _fake_exec(*_args, **kw):
            captured_env.update(kw.get("env") or {})
            return _DummyProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        r = client.post(
            "/api/missions/m_exp/export",
            headers={"X-Raptor-Token": env["token"]},
            data={
                "export_dir": str(env["export"]),
                "export_products": "rgb",
                "export_raster_format": "cog",
                "export_vector_format": "geojson",
                "export_epsg": "9377",
                "export_vertical_datum": "ellipsoidal",
            },
        )
        assert r.status_code == 200
        assert "RAPTOR_SESSION_TOKEN" not in captured_env

    def test_serve_webapp_uses_exclusive_addruse_on_windows(self, native_webapp, monkeypatch):
        _client, M, _env = native_webapp
        sock_opts: list[tuple[int, int, int]] = []

        class _FakeSocket:
            def setsockopt(self, level, optname, value):
                sock_opts.append((level, optname, value))

            def bind(self, _addr):
                pass

            def listen(self, _backlog):
                pass

            def set_inheritable(self, _flag):
                pass

            def getsockname(self):
                return ("127.0.0.1", 55123)

            def close(self):
                pass

        class _FakeServer:
            def __init__(self, _cfg):
                self.started = False
                self.should_exit = False

            async def serve(self, sockets=None):
                return None

        import uvicorn

        monkeypatch.setattr(M.socket, "socket", lambda *_a, **_kw: _FakeSocket())
        monkeypatch.setattr(M.socket, "SO_EXCLUSIVEADDRUSE", 99999, raising=False)
        monkeypatch.setattr(M, "is_windows", lambda: True)
        monkeypatch.setattr(M.asyncio, "run", lambda coro: coro.close())
        monkeypatch.setattr(uvicorn, "Server", _FakeServer)
        monkeypatch.setattr(uvicorn, "Config", lambda *a, **kw: object())

        M.serve_webapp(host="127.0.0.1", port=0)
        assert (socket.SOL_SOCKET, 99999, 1) in sock_opts
        assert (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1) not in sock_opts
