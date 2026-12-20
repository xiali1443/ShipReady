"""Launcher cache decisions without network or machine-specific dependencies."""
from pathlib import Path

import pytest

from scripts import launch


def test_frontend_cache_reuse_and_invalidation(tmp_path, monkeypatch):
    root = tmp_path / "ShipReady 工作 台"
    frontend = root / "frontend"
    dist = frontend / "dist"
    marker = root / ".shipready_deps" / "workbench-build.json"
    marker.parent.mkdir(parents=True)
    for name in ("package.json", "package-lock.json", "index.html", "tsconfig.json", "vite.config.ts", "src/main.ts"):
        target = frontend / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(name, encoding="utf-8")

    monkeypatch.setattr(launch, "ROOT", root)
    monkeypatch.setattr(launch, "FRONTEND", frontend)
    monkeypatch.setattr(launch, "DIST", dist)
    monkeypatch.setattr(launch, "BUILD_CACHE", marker)
    monkeypatch.setattr(launch.shutil, "which", lambda command: command)
    monkeypatch.setattr(launch.subprocess, "check_output", lambda *a, **kw: "22.12.0\n")
    actions = []

    def run(command, _phase, *, cwd, **_):
        assert cwd == frontend
        actions.append(command[1])
        if command[1] == "ci":
            for source in ("vite/bin/vite.js", "vue-tsc/bin/vue-tsc.js"):
                tool = frontend / "node_modules" / source
                tool.parent.mkdir(parents=True, exist_ok=True)
                tool.write_text("", encoding="utf-8")
        else:
            assert command[1:] == ["run", "build"]
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("verified output", encoding="utf-8")
            (dist / "asset.js").write_text("generated asset", encoding="utf-8")

    monkeypatch.setattr(launch, "_run", run)
    launch._prepare_frontend(False)
    assert actions == ["ci", "run"]

    with monkeypatch.context() as cached_env:
        def do_not_find(tool: str) -> str:
            pytest.fail(f"Cached workbench unexpectedly invoked {tool}.")
        cached_env.setattr(launch.shutil, "which", do_not_find)
        launch._prepare_frontend(False)
    assert actions == ["ci", "run"]

    # Rebuild on a real source change or an altered generated asset, without reinstalling unchanged npm deps.
    (frontend / "src" / "main.ts").write_text("changed source", encoding="utf-8")
    launch._prepare_frontend(False)
    (dist / "asset.js").write_text("edited outside launcher", encoding="utf-8")
    launch._prepare_frontend(False)
    assert actions == ["ci", "run", "run", "run"]

    (frontend / "package-lock.json").write_text("changed lock", encoding="utf-8")
    launch._prepare_frontend(False)
    assert actions == ["ci", "run", "run", "run", "ci", "run"]
    assert marker.is_file() and not (dist / marker.name).exists()


@pytest.mark.parametrize("raw", ["", "0", "-1", "99999", "127.0.0.1:7860", " 123", "123 "])
def test_reject_invalid_listening_port(raw: str):
    with pytest.raises(launch.StartupError, match="1 to 65535"):
        launch._port(raw)


def test_bootstrap_config_reads_only_public_launcher_options(tmp_path, monkeypatch):
    env_path = tmp_path / "本地 .env"
    env_path.write_text(
        'SHIPREADY_PORT=7890\nSHIPREADY_API_KEY=dummy-value-not-used\nPLAYWRIGHT_BROWSERS_PATH="cached 台"\n',
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(launch, "DOTENV", Path(env_path))
    for key in launch.CONFIG_NAMES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SHIPREADY_PORT", "8920")
    monkeypatch.setenv("SHIPREADY_API_KEY", "dummy-value-not-used")
    assert launch._local_config() == {"SHIPREADY_PORT": "8920", "PLAYWRIGHT_BROWSERS_PATH": "cached 台"}
    assert "SHIPREADY_API_KEY" not in launch._safe_install_env()
