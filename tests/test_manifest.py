from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from helpers import manifest_data

from xfc_core import manifest
from xfc_core.errors import ManifestError
from xfc_core.manifest import Manifest, Signature

CONVERTER = """
[project]
name = "xfc-conv-demo"
version = "1.2.0"
description = "Demo converter"
requires-python = ">=3.13"
dependencies = []

[tool.xfc]
schema = 1
id = "conv.demo"
kind = "converter"
platforms = ["linux", "macos", "windows"]

[tool.xfc.requires]
"xfc.core" = ">=0.1,<1"
"fmt.raster" = ">=1,<2"

[tool.xfc.converter]
entry = "xfc_conv_demo.plugin:DemoConverter"

[[tool.xfc.formats]]
id = "image/png"
extensions = ["png"]
magic = [{ offset = 0, hex = "89504e470d0a1a0a" }]
label = "PNG image"

[[tool.xfc.formats]]
id = "image/webp"
extensions = ["webp"]
magic = [{ offset = 0, hex = "52494646 ???????? 57454250" }]
label = "WebP image"

[[tool.xfc.conversions]]
from = ["image/png"]
to = ["xfc/raster"]
cost = 1

[[tool.xfc.conversions]]
from = ["xfc/raster"]
to = ["image/webp"]
cost = 2
[tool.xfc.conversions.options]
quality = { type = "int", default = 80, min = 1, max = 100, label = "Quality" }

[tool.xfc.config]
schema-version = 1
[tool.xfc.config.fields]
quality = { type = "int", default = 90, label = "Quality" }
mode = { type = "enum", choices = ["fast", "best"], default = "best", label = "Mode" }
"""

FORMAT = """
[project]
name = "xfc-format-raster"
version = "1.0.0"
description = "Raster"
requires-python = ">=3.13"

[tool.xfc]
schema = 1
id = "fmt.raster"
kind = "format"
platforms = ["linux"]
requires = { "xfc.core" = ">=0.1" }

[[tool.xfc.formats]]
id = "xfc/raster"
internal = true
version = 1
api = "xfc_format_raster:Raster"
"""


def make_module(tmp_path: Path, pyproject: str, package: str = "xfc_conv_demo") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text(pyproject)
    pkg = tmp_path / "src" / package
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    return tmp_path


def errors(problems: list[manifest.Problem]) -> list[str]:
    return [f"{p.where}: {p.message}" for p in problems if p.level == "error"]


def test_valid_converter(tmp_path: Path) -> None:
    root = make_module(tmp_path, CONVERTER)
    problems = manifest.validate(root, repo_name="xfc-conv-demo")
    assert errors(problems) == []
    assert not [p for p in problems if p.level == "warning"]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ('id = "conv.demo"', 'id = "convert.demo"', "tool.xfc.id"),
        ('version = "1.2.0"', 'version = "1.2"', "project.version"),
        ('name = "xfc-conv-demo"', 'name = "demo"', "project.name"),
        ('"xfc.core" = ">=0.1,<1"', '"xfc.core" = "latest"', "tool.xfc.requires.xfc.core"),
        ('id = "image/png"', 'id = "PNG"', "tool.xfc.formats[0].id"),
        ('id = "image/png"', 'id = "xfc/png"', "tool.xfc.formats[0].id"),
        ('hex = "89504e470d0a1a0a"', 'hex = "89504"', "tool.xfc.formats[0].magic[0].hex"),
        ('hex = "89504e470d0a1a0a"', 'hex = "????"', "tool.xfc.formats[0].magic[0].hex"),
        ('hex = "89504e470d0a1a0a"', 'hex = "89?0"', "tool.xfc.formats[0].magic[0].hex"),
        ('to = ["xfc/raster"]', "to = []", "tool.xfc.conversions[0].to"),
        (
            'entry = "xfc_conv_demo.plugin:DemoConverter"',
            'entry = "other.plugin:X"',
            "tool.xfc.converter.entry",
        ),
        ('default = "best"', 'default = "medium"', "tool.xfc.config.fields.mode.default"),
        ("default = 90,", 'default = "90",', "tool.xfc.config.fields.quality.default"),
        ("dependencies = []", 'dependencies = ["xfc-core"]', "project.dependencies[0]"),
        # D3: options are inline tables, never object references
        (
            "cost = 1\n",
            'cost = 1\noptions = "xfc_conv_demo.options:SCHEMA"\n',
            "tool.xfc.conversions[0].options",
        ),
        (
            "default = 80, min = 1",
            "default = 0, min = 1",
            "tool.xfc.conversions[1].options.quality.default",
        ),
        (
            'quality = { type = "int", default = 80',
            'Quality = { type = "int", default = 80',
            "tool.xfc.conversions[1].options.Quality",
        ),
        # internal formats used by a converter need the owning format module in requires
        ('"fmt.raster" = ">=1,<2"\n', "", "tool.xfc.conversions[0].to"),
        # D4: only internal formats carry an api class
        (
            'label = "PNG image"',
            'label = "PNG image"\napi = "xfc_conv_demo:X"',
            "tool.xfc.formats[0].api",
        ),
        (
            'label = "PNG image"',
            'label = "PNG image"\nparent = "image/png"',
            "tool.xfc.formats[0].parent",
        ),
    ],
)
def test_invalid_converter(tmp_path: Path, old: str, new: str, expected: str) -> None:
    assert old in CONVERTER
    root = make_module(tmp_path, CONVERTER.replace(old, new, 1))
    errs = errors(manifest.validate(root))
    assert any(e.startswith(expected) for e in errs), errs


def test_repo_name_mismatch(tmp_path: Path) -> None:
    root = make_module(tmp_path, CONVERTER)
    errs = errors(manifest.validate(root, repo_name="xfc-conv-other"))
    assert any("belongs in repo" in e for e in errs)


def test_missing_package(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(CONVERTER)
    assert any(e.startswith("src") for e in errors(manifest.validate(tmp_path)))


def test_format_module(tmp_path: Path) -> None:
    root = make_module(tmp_path, FORMAT, package="xfc_format_raster")
    assert errors(manifest.validate(root)) == []
    root2 = make_module(
        tmp_path / "b",
        FORMAT.replace('id = "xfc/raster"', 'id = "xfc/image"'),
        package="xfc_format_raster",
    )
    assert any("must define its internal format" in e for e in errors(manifest.validate(root2)))
    root3 = make_module(
        tmp_path / "c",
        FORMAT.replace("version = 1\n", 'version = 1\nextensions = ["r"]\n'),
        package="xfc_format_raster",
    )
    assert any("extensions" in e for e in errors(manifest.validate(root3)))
    root4 = make_module(
        tmp_path / "d",
        FORMAT.replace('api = "xfc_format_raster:Raster"\n', ""),
        package="xfc_format_raster",
    )
    problems = manifest.validate(root4)
    assert not errors(problems)
    assert any(p.where.endswith(".api") for p in problems)


def test_core_must_be_stdlib_only(tmp_path: Path) -> None:
    text = """
[project]
name = "xfc-core"
version = "0.1.0"
description = "Core"
requires-python = ">=3.13"
dependencies = ["requests"]

[tool.xfc]
schema = 1
id = "xfc.core"
kind = "core"
platforms = ["linux", "macos", "windows"]
"""
    root = make_module(tmp_path, text, package="xfc_core")
    assert any(e.startswith("project.dependencies") for e in errors(manifest.validate(root)))


def test_this_repo_is_valid() -> None:
    root = Path(__file__).resolve().parent.parent
    assert errors(manifest.validate(root, repo_name="xfc-core")) == []


def test_typed_manifest(tmp_path: Path) -> None:
    m = manifest.load_manifest(make_module(tmp_path, CONVERTER))
    assert m.id == "conv.demo" and m.kind == "converter" and m.package == "xfc_conv_demo"
    assert str(m.version) == "1.2.0" and m.ref == "conv.demo@1.2.0"
    assert m.requires["xfc.core"].contains("0.5.0")
    assert m.converter_entry == "xfc_conv_demo.plugin:DemoConverter"
    png, webp = m.formats
    assert png.extensions == ("png",) and png.magic[0].fixed == 8
    assert webp.magic[0].fixed == 8 and webp.magic[0].end == 12
    c0, c1 = m.conversions
    assert c0.sources == ("image/png",) and c0.targets == ("xfc/raster",) and c0.cost == 1.0
    assert not c0.options
    assert c1.index == 1 and c1.options.defaults() == {"quality": 80}
    assert m.config is not None and m.config.schema_version == 1
    assert m.config.fields.defaults() == {"quality": 90, "mode": "best"}


def test_from_dict_raises(tmp_path: Path) -> None:
    data = tomllib.loads(CONVERTER.replace('kind = "converter"', 'kind = "plugin"'))
    with pytest.raises(ManifestError) as e:
        Manifest.from_dict(data)
    assert e.value.problems
    with pytest.raises(ManifestError):
        manifest.load_manifest(tmp_path / "nope")


@pytest.mark.parametrize(
    ("data", "where"),
    [
        ({"project": {"name": "x"}, "tool": "xfc"}, "tool"),
        ({"project": {"name": "x"}, "tool": {"xfc": []}}, "tool.xfc"),
        ({"project": {"name": "x", "dynamic": "version"}, "tool": {"xfc": {}}}, "project.dynamic"),
    ],
)
def test_badly_shaped_tables(data: dict, where: str) -> None:
    assert where in {p.where for p in manifest.validate_data(data) if p.level == "error"}
    with pytest.raises(ManifestError):
        Manifest.from_dict(data)


def test_load_manifest_wraps_unexpected_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text('tool = "xfc"\n[project]\nname = "x"\n')
    with pytest.raises(ManifestError, match="tool"):
        manifest.load_manifest(tmp_path)
    (tmp_path / "pyproject.toml").write_text(CONVERTER)

    def boom(data: object) -> None:
        raise KeyError("hex")

    monkeypatch.setattr(manifest, "_build", boom)
    with pytest.raises(ManifestError, match="KeyError"):
        manifest.load_manifest(tmp_path)


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("conv-pillow", False),
        ("format-raster", False),
        ("lib-util", False),
        ("manager", False),
        ("cli", True),
        ("converter", True),
        ("library", True),
    ],
)
def test_entry_point_names_that_clash(name: str, ok: bool) -> None:
    package = "xfc_" + name.replace("-", "_")
    entry = {"entrypoint": {"launcher": "x", "target": f"{package}.main:run"}}
    problems = manifest.validate_data(manifest_data(f"entry.{name}", extra=entry))
    errors = [p for p in problems if p.level == "error" and p.where == "tool.xfc.id"]
    assert not errors if ok else errors, problems


def test_from_json() -> None:
    data = tomllib.loads(CONVERTER)
    normalized = {
        "schema": 1,
        "id": "conv.demo",
        "kind": "converter",
        "name": "xfc-conv-demo",
        "version": "1.2.0",
        "description": "Demo converter",
        "requires_python": ">=3.13",
        "dependencies": [],
        "xfc": data["tool"]["xfc"],
    }
    m = Manifest.from_json(json.loads(json.dumps(normalized)))
    assert m.ref == "conv.demo@1.2.0" and len(m.conversions) == 2


def test_signature() -> None:
    sig = Signature.parse(0, "52494646 ???????? 57454250")
    assert sig.matches(b"RIFF\x10\x00\x00\x00WEBPVP8 ")
    assert not sig.matches(b"RIFF\x10\x00\x00\x00WAVEfmt ")
    assert not sig.matches(b"RIFF")  # too short
    assert str(sig) == "52494646????????57454250@0"
    off = Signature.parse(4, "66747970")  # "ftyp" at 4
    assert off.matches(b"\x00\x00\x00\x18ftypheic") and off.end == 8
    with pytest.raises(ValueError):
        Signature.parse(0, "zz")


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = make_module(tmp_path, CONVERTER)
    assert manifest.main(["validate", str(root), "--repo", "xfc-conv-demo"]) == 0
    assert "0 error(s)" in capsys.readouterr().out
    assert manifest.main(["validate", str(root), "--repo", "xfc-conv-x"]) == 1
    capsys.readouterr()
    assert manifest.main(["validate", str(root), "--repo", "xfc-conv-x", "--json"]) == 1
    problems = json.loads(capsys.readouterr().out)
    assert problems[0]["level"] == "error" and problems[0]["where"] == "tool.xfc.id"
