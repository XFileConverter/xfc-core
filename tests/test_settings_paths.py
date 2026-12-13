"""Secret references, migrating another module's settings in its own process, and the import
paths of shared (format/library) modules' environments."""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path

import pytest
from fake import make_root
from helpers import install, manifest_data

from xfc_core import boot, config, secrets
from xfc_core.context import ModuleContext
from xfc_core.errors import ConfigError
from xfc_core.manifest import load_manifest
from xfc_core.modules import ModuleSet
from xfc_core.root import Root
from xfc_core.schema import Schema
from xfc_core.state import Snapshot

TOKEN = {"type": "str", "default": "", "label": "Token", "secret": True}


@pytest.fixture
def root(tmp_path: Path) -> Root:
    r = Root(tmp_path / "root")
    r.config_dir.mkdir(parents=True)
    return r


def test_resolve_references(root: Root, monkeypatch: pytest.MonkeyPatch) -> None:
    assert secrets.resolve("plain value", root) == "plain value"
    monkeypatch.setenv("XFC_TEST_TOKEN", "from-env")
    assert secrets.resolve("env:XFC_TEST_TOKEN", root) == "from-env"
    (root.path / "token.txt").write_text("from-file\nsecond line\n")
    assert secrets.resolve("file:token.txt", root) == "from-file"
    root.secrets_file.write_text('[tokens]\napi = "from-store"\n')
    os.chmod(root.secrets_file, 0o600)
    assert secrets.resolve("secret:api", root) == "from-store"
    monkeypatch.delenv("XFC_TEST_TOKEN")
    for ref in ("env:XFC_TEST_TOKEN", "file:missing.txt", "secret:nope"):
        with pytest.raises(ConfigError):
            secrets.resolve(ref, root)
    assert secrets.is_reference("secret:x") and not secrets.is_reference("hunter2")


def test_context_secret_and_redact(root: Root, monkeypatch: pytest.MonkeyPatch) -> None:
    data = manifest_data("conv.demo", config={"schema-version": 1, "fields": {"token": TOKEN}})
    module_dir = install(root, data)
    manifest = load_manifest(module_dir)
    ctx = ModuleContext(root, manifest)
    assert ctx.secret("token") is None
    with pytest.raises(ConfigError, match="no setting"):
        ctx.secret("other")
    config.set_value(root, manifest, "token", "env:XFC_TEST_TOKEN")
    monkeypatch.setenv("XFC_TEST_TOKEN", "s3cret")
    assert ModuleContext(root, manifest).secret("token") == "s3cret"
    schema = Schema.from_specs({"token": TOKEN})
    assert schema.redact({"token": "env:XFC_TEST_TOKEN"}) == {"token": "env:XFC_TEST_TOKEN"}
    assert schema.redact({"token": "s3cret"}) == {"token": "***"}


HOOK = """
def migrate_config(old, from_version):
    assert from_version == 1
    return {"quality": old.pop("level") * 10}
"""


def test_migrate_in_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Root(tmp_path / "root")
    fields = {"quality": {"type": "int", "default": 90, "label": "Quality"}}
    data = manifest_data("conv.mig", config={"schema-version": 2, "fields": fields})
    module_dir = install(root, data, files={"__init__.py": HOOK})
    manifest = load_manifest(module_dir)
    root.config_dir.mkdir(parents=True)
    root.config_file("conv.mig").write_text("schema-version = 1\nlevel = 5\n")
    monkeypatch.delenv("XFC_SNAPSHOT", raising=False)
    assert config.needs_migration(root, manifest)
    config.migrate_in_module(root, manifest, Path(sys.executable))
    stored = tomllib.loads(root.config_file("conv.mig").read_text())
    assert stored == {"schema-version": 2, "quality": 50}  # the hook ran, not the lenient path
    assert not config.needs_migration(root, manifest)
    config.migrate_in_module(root, manifest, Path(sys.executable))  # nothing to do

    root.config_file("conv.mig").write_text("schema-version = 1\nwrong = 1\n")
    with pytest.raises(ConfigError, match="migrating its settings failed"):
        config.migrate_in_module(root, manifest, Path(sys.executable))


def _site_packages(venv: Path) -> Path:
    if sys.platform == "win32":
        return venv / "Lib" / "site-packages"
    return venv / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"


def test_shared_module_venvs_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = make_root(tmp_path)
    shared_sp = _site_packages(root.module_dir("fmt.blob", "1.0.0") / ".venv")
    own_sp = _site_packages(root.module_dir("conv.fake", "1.0.0") / ".venv")
    for sp, text in ((shared_sp, "shared"), (own_sp, "own")):
        sp.mkdir(parents=True)
        (sp / "xfc_dep_both.py").write_text(f"WHO = {text!r}\n")
    (shared_sp / "xfc_dep_shared.py").write_text("WHO = 'shared'\n")
    modules = ModuleSet.load(Snapshot.from_installed(root))
    monkeypatch.setattr(sys, "path", list(sys.path))
    boot.setup_paths(modules.get("conv.fake"), modules)
    assert sys.path.index(str(own_sp)) < sys.path.index(str(shared_sp))
    for name in ("xfc_dep_both", "xfc_dep_shared"):
        sys.modules.pop(name, None)
    import xfc_dep_both  # type: ignore[import-not-found]
    import xfc_dep_shared  # type: ignore[import-not-found]

    assert xfc_dep_shared.WHO == "shared"
    assert xfc_dep_both.WHO == "own"  # the module's own environment wins


def test_migrate_hook_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, text in (
        ("xfc_hook_none", "X = 1\n"),
        ("xfc_hook_some", "def migrate_config(old, v):\n    return old\n"),
        ("xfc_hook_broken", "import no_such_dependency_xyz\n"),
    ):
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").write_text(text)
        sys.modules.pop(name, None)
    monkeypatch.syspath_prepend(str(tmp_path))
    assert boot._migrate_hook("xfc_hook_missing_xyz") is None  # no package: no hook
    assert boot._migrate_hook("xfc_hook_none") is None
    assert callable(boot._migrate_hook("xfc_hook_some"))
    with pytest.raises(ModuleNotFoundError, match="no_such_dependency_xyz"):
        boot._migrate_hook("xfc_hook_broken")  # a broken package is not "no hook"


def test_config_mode_fails_when_package_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Root(tmp_path / "root")
    fields = {"quality": {"type": "int", "default": 90, "label": "Quality"}}
    data = manifest_data("conv.mig", config={"schema-version": 2, "fields": fields})
    broken = HOOK + "\nimport no_such_dependency_xyz\n"
    manifest = load_manifest(install(root, data, files={"__init__.py": broken}))
    root.config_dir.mkdir(parents=True)
    old = "schema-version = 1\nlevel = 5\n"
    root.config_file("conv.mig").write_text(old)
    monkeypatch.delenv("XFC_SNAPSHOT", raising=False)
    with pytest.raises(ConfigError, match="no_such_dependency_xyz"):
        config.migrate_in_module(root, manifest, Path(sys.executable))
    assert root.config_file("conv.mig").read_text() == old  # not migrated without the hook


def test_set_value_refuses_unmigrated_settings(root: Root) -> None:
    fields = {"quality": {"type": "int", "default": 90, "label": "Quality"}}
    data = manifest_data("conv.mig", config={"schema-version": 2, "fields": fields})
    manifest = load_manifest(install(root, data))
    old = "schema-version = 1\nlevel = 5\n"
    root.config_file("conv.mig").write_text(old)
    with pytest.raises(ConfigError, match="older config schema"):
        config.set_value(root, manifest, "quality", "80")
    with pytest.raises(ConfigError, match="older config schema"):
        config.reset_value(root, manifest)
    assert root.config_file("conv.mig").read_text() == old
    root.config_file("conv.mig").write_text("schema-version = 2\n")
    assert config.set_value(root, manifest, "quality", "80") == 80


def test_path_settings_are_stored_relative_to_the_root(
    root: Root, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fields = {
        "out": {"type": "path", "default": "", "label": "Output"},
        "cache": {"type": "path", "default": "cache/x", "label": "Cache"},
    }
    data = manifest_data("conv.paths", config={"schema-version": 1, "fields": fields})
    manifest = load_manifest(install(root, data))
    assert config.load_config(root, manifest) == {"out": "", "cache": str(root.path / "cache/x")}

    inside = root.path / "data" / "out"
    assert config.set_value(root, manifest, "out", str(inside)) == str(inside)
    stored = tomllib.loads(root.config_file("conv.paths").read_text())
    assert stored == {"schema-version": 1, "out": "data/out"}  # the default isn't written
    assert config.load_config(root, manifest)["out"] == str(inside)

    outside = tmp_path / "elsewhere"
    config.set_value(root, manifest, "out", str(outside))
    assert tomllib.loads(root.config_file("conv.paths").read_text())["out"] == str(outside)
    assert config.load_config(root, manifest)["out"] == str(outside)

    monkeypatch.chdir(root.path / "config")  # typed relative to the working directory
    config.set_value(root, manifest, "out", "../data/rel")
    assert tomllib.loads(root.config_file("conv.paths").read_text())["out"] == "data/rel"

    monkeypatch.chdir(tmp_path)  # Windows can't rename the working directory
    moved = Root(tmp_path / "moved")  # a portable root, moved
    root.path.rename(moved.path)
    assert config.load_config(moved, manifest)["out"] == str(moved.path / "data/rel")
