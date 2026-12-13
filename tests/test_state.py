from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest
from helpers import conv, fmt, install, internal, manifest_data

from xfc_core import config, tomlw
from xfc_core.context import ModuleContext
from xfc_core.errors import ConfigError, StateError
from xfc_core.manifest import Manifest, load_manifest
from xfc_core.modules import ModuleSet
from xfc_core.root import Root, atomic_write
from xfc_core.state import Snapshot, load_installed

CONFIG = {
    "schema-version": 2,
    "fields": {
        "quality": {"type": "int", "default": 90, "min": 1, "max": 100, "label": "Q"},
        "mode": {"type": "enum", "default": "best", "choices": ["fast", "best"], "label": "M"},
    },
}


@pytest.fixture
def root(tmp_path: Path) -> Root:
    r = Root(tmp_path / "root")
    r.path.mkdir()
    return r


def test_layout(root: Root) -> None:
    assert root.module_dir("conv.pillow", "1.4.0") == root.path / "modules/conv/pillow/1.4.0"
    assert root.module_dir("xfc.core", "0.1.0") == root.path / "modules/xfc/core/0.1.0"
    assert root.config_file("conv.pillow") == root.path / "config/conv.pillow.toml"
    with pytest.raises(StateError):
        root.module_dir("nodot", "1.0.0")


def test_relative_paths(root: Root, tmp_path: Path) -> None:
    inside = root.path / "a" / "b"
    assert root.relative(inside) == "a/b"
    assert root.relative(tmp_path / "repo") == "../repo"
    assert root.resolve("../repo") == (tmp_path / "repo").resolve()
    assert root.resolve(str(tmp_path)) == tmp_path


def test_from_env(root: Root, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XFC_ROOT", raising=False)
    with pytest.raises(StateError, match="XFC_ROOT"):
        Root.from_env()
    monkeypatch.setenv("XFC_ROOT", str(root.path))
    assert Root.from_env() == root


def test_runtime_python(root: Root) -> None:
    assert root.runtime_python() == Path(getattr(sys, "_base_executable", sys.executable))
    exe = root.runtime_dir / "python-3.13.1" / "bin" / "python3"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert root.runtime_python() == exe


def test_atomic_write(tmp_path: Path) -> None:
    p = tmp_path / "d" / "f.txt"
    atomic_write(p, "one")
    atomic_write(p, b"two")
    assert p.read_text() == "two"
    assert [x.name for x in p.parent.iterdir()] == ["f.txt"]


def test_tomlw_manifest_roundtrip() -> None:
    data = manifest_data(
        "conv.demo",
        formats=[fmt("image/png", "png", magic="89504e47")],
        conversions=[conv("image/png", "xfc/raster", options={"q": {"type": "int", "default": 1}})],
        config=CONFIG,
    )
    assert tomllib.loads(tomlw.dumps(data)) == data


def test_installed_and_snapshot(root: Root, tmp_path: Path) -> None:
    assert load_installed(root) == {}
    install(root, manifest_data("fmt.raster", formats=[internal("xfc/raster")]))
    repo = tmp_path / "xfc-conv-demo"
    install(root, manifest_data("conv.demo", version="0.2.0"), link=repo)
    mods = load_installed(root)
    assert mods["fmt.raster"].dir == root.module_dir("fmt.raster", "1.0.0")
    assert mods["conv.demo"].dir == repo and mods["conv.demo"].is_link
    snap = Snapshot.from_installed(root)
    assert snap.to_json()["modules"]["conv.demo"]["dir"] == "../xfc-conv-demo"
    path = snap.write(root.state_dir / "snap.json")
    assert Snapshot.read(root, path).modules == snap.modules
    with pytest.raises(StateError):
        snap.get("conv.none")


def test_installed_errors(root: Root) -> None:
    root.state_dir.mkdir()
    root.installed_file.write_text("{nope")
    with pytest.raises(StateError):
        load_installed(root)
    root.installed_file.write_text(json.dumps({"schema": 99}))
    with pytest.raises(StateError, match="schema"):
        load_installed(root)
    bad = {"schema": 1, "modules": {"conv.x": {"active": {"version": "1.0"}}}}
    root.installed_file.write_text(json.dumps(bad))
    with pytest.raises(StateError, match="conv.x"):
        load_installed(root)


def test_module_set(root: Root, tmp_path: Path) -> None:
    install(root, manifest_data("fmt.raster", formats=[internal("xfc/raster")]))
    install(
        root,
        manifest_data(
            "conv.demo",
            formats=[fmt("image/png", "png")],
            conversions=[conv("image/png", "xfc/raster")],
            requires={"fmt.raster": ">=1,<2"},
        ),
    )
    broken = install(root, manifest_data("conv.broken"))
    (broken / "pyproject.toml").write_text("not toml [")
    odd = install(root, manifest_data("conv.odd"))
    (odd / "pyproject.toml").write_text('tool = "xfc"\n[project]\ndynamic = "version"\n')
    ms = ModuleSet.load(Snapshot.from_installed(root))
    assert set(ms.modules) == {"fmt.raster", "conv.demo"}
    assert "conv.broken" in ms.problems and "conv.odd" in ms.problems
    with pytest.raises(StateError, match="broken"):
        ms.get("conv.broken")
    assert [m.id for m in ms.shared_requirements("conv.demo")] == ["fmt.raster"]
    assert "image/png" in ms.catalog
    assert ms.graph.reachable("image/png") == set()  # only an internal target
    assert [e.module for e in ms.graph.edges] == ["conv.demo"]
    assert ms.get("conv.demo").site_packages() is None


def test_requirement_not_satisfied(root: Root) -> None:
    install(root, manifest_data("fmt.raster", formats=[internal("xfc/raster")]))
    install(root, manifest_data("conv.demo", requires={"fmt.raster": ">=2"}))
    ms = ModuleSet.load(Snapshot.from_installed(root))
    with pytest.raises(StateError, match="requires fmt.raster"):
        ms.shared_requirements("conv.demo")


def test_version_mismatch_skipped(root: Root) -> None:
    d = install(root, manifest_data("conv.demo"))
    text = (d / "pyproject.toml").read_text().replace('version = "1.0.0"', 'version = "1.1.0"')
    (d / "pyproject.toml").write_text(text)
    ms = ModuleSet.load(Snapshot.from_installed(root))
    assert "expected conv.demo@1.0.0" in ms.problems["conv.demo"]


def test_site_packages(root: Root) -> None:
    d = install(root, manifest_data("conv.demo"))
    ms = ModuleSet.load(Snapshot.from_installed(root))
    mod = ms.get("conv.demo")
    other = d / ".venv" / "lib" / "python3.0" / "site-packages"
    other.mkdir(parents=True)
    with pytest.raises(StateError, match="python3.0"):
        mod.site_packages()
    mine = (
        d / ".venv" / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"
    )
    mine.mkdir(parents=True)
    assert mod.site_packages() == mine


def _manifest(root: Root, version: str = "1.0.0", cfg: dict = CONFIG) -> Manifest:
    d = install(root, manifest_data("conv.demo", version=version, config=cfg))
    return load_manifest(d)


def test_config_defaults_set_reset(root: Root) -> None:
    m = _manifest(root)
    assert config.load_config(root, m) == {"quality": 90, "mode": "best"}
    assert config.set_value(root, m, "quality", "50") == 50
    stored = tomllib.loads(root.config_file("conv.demo").read_text())
    assert stored == {"schema-version": 2, "quality": 50}  # defaults aren't written
    assert config.load_config(root, m)["quality"] == 50
    with pytest.raises(ConfigError):
        config.set_value(root, m, "quality", "500")
    with pytest.raises(ConfigError):
        config.set_value(root, m, "nope", "1")
    config.reset_value(root, m, "quality")
    assert config.load_config(root, m)["quality"] == 90
    config.set_value(root, m, "mode", "fast")
    config.reset_value(root, m)
    assert config.load_config(root, m) == {"quality": 90, "mode": "best"}


def test_config_invalid_file(root: Root) -> None:
    m = _manifest(root)
    root.config_dir.mkdir()
    root.config_file("conv.demo").write_text('schema-version = 2\nquality = "high"\n')
    with pytest.raises(ConfigError, match="quality"):
        config.load_config(root, m)
    root.config_file("conv.demo").write_text("schema-version = 3\n")
    with pytest.raises(ConfigError, match="newer"):
        config.load_config(root, m)
    root.config_file("conv.demo").write_text("= broken")
    with pytest.raises(ConfigError):
        config.load_config(root, m)


def test_config_migration(root: Root) -> None:
    m = _manifest(root)
    root.config_dir.mkdir()
    root.config_file("conv.demo").write_text('schema-version = 1\nlevel = 5\nmode = "slow"\n')

    def migrate(old: dict, from_version: int) -> dict:
        assert from_version == 1
        return {"quality": old.pop("level") * 10, **old}

    values = config.load_config(root, m, migrate)
    assert values == {"quality": 50, "mode": "best"}  # "slow" no longer valid → dropped
    assert tomllib.loads(root.config_file("conv.demo").read_text())["schema-version"] == 2

    root.config_file("conv.demo").write_text("schema-version = 1\nlevel = 5\n")
    assert config.load_config(root, m) == {"quality": 90, "mode": "best"}  # no hook

    root.config_file("conv.demo").write_text("schema-version = 1\n")

    def failing(old: dict, v: int) -> dict:
        raise RuntimeError("boom")

    with pytest.raises(ConfigError, match="boom"):
        config.load_config(root, m, failing)


def test_context(root: Root) -> None:
    m = _manifest(root)
    ctx = ModuleContext(root, m)
    assert ctx.module_id == "conv.demo" and ctx.version == "1.0.0"
    assert ctx.config["quality"] == 90
    with pytest.raises(TypeError):
        ctx.config["quality"] = 1  # type: ignore[index]
    assert ctx.data_dir.is_dir() and ctx.data_dir == root.path / "data" / "conv.demo"
    assert ctx.cache_dir.is_dir()
    assert ctx.log.name == "xfc.conv.demo"


def test_module_without_config(root: Root) -> None:
    d = install(root, manifest_data("conv.plain"))
    m = load_manifest(d)
    assert config.load_config(root, m) == {}
