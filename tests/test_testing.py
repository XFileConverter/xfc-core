from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from fake import BLOB_CODE, FAKE_CODE, make_root
from helpers import install, manifest_data

from xfc_core import tomlw
from xfc_core.manifest import load_manifest
from xfc_core.root import Root
from xfc_core.testing import find_module_dir, find_requirements

pytest_plugins = ["pytester"]


def workspace(tmp_path: Path, with_blob: bool = True) -> Path:
    """Sibling checkouts like the dev workspace: xfc-conv-fake (+ xfc-format-blob)."""
    root, _ = make_root(tmp_path / "source-root")  # reuse the fake manifests
    ws = tmp_path / "ws"
    scratch = Root(tmp_path / "scratch")
    scratch.path.mkdir()
    for module_id, files in (
        ("conv.fake", {"plugin.py": FAKE_CODE}),
        ("fmt.blob", {"__init__.py": BLOB_CODE}),
    ):
        if module_id == "fmt.blob" and not with_blob:
            continue
        rec_dir = root.module_dir(module_id, "1.0.0")
        data = tomllib.loads((rec_dir / "pyproject.toml").read_text())
        repo = data["project"]["name"]
        install(scratch, data, files=files, link=ws / repo)
    samples = ws / "xfc-conv-fake" / "tests" / "samples"
    samples.mkdir(parents=True)
    (samples / "hello.a").write_text("AA hi")
    (samples / "unknown.zzz").write_text("?")
    return ws


def test_find_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = workspace(tmp_path)
    mod = ws / "xfc-conv-fake"
    monkeypatch.chdir(mod / "tests")
    assert find_module_dir() == mod
    found, missing = find_requirements(load_manifest(mod), mod)
    assert found == {"fmt.blob": (ws / "xfc-format-blob").resolve()} and missing == []
    found, missing = find_requirements(load_manifest(mod), tmp_path / "elsewhere" / "x")
    assert missing == ["fmt.blob"]
    monkeypatch.setenv("XFC_MODULE_DIRS", str(ws))
    found, missing = find_requirements(load_manifest(mod), tmp_path / "elsewhere" / "x")
    assert found == {"fmt.blob": (ws / "xfc-format-blob").resolve()} and missing == []


def test_conformance_suite(tmp_path: Path, pytester: pytest.Pytester) -> None:
    ws = workspace(tmp_path)
    pytester.makepyfile(
        test_conformance=f"""
from xfc_core.testing import conformance_tests
globals().update(conformance_tests(module_dir={str(ws / "xfc-conv-fake")!r}))
"""
    )
    result = pytester.runpytest_inprocess("-v", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=4, skipped=1)
    out = result.stdout.str()
    assert "hello.a: text/x-a > text/x-b" in out
    assert "hello.a: text/x-a > xfc/blob > text/x-b" in out
    assert "SKIPPED" in out  # text/x-a > text/x-c is disabled by the probe


def test_conformance_missing_requirement(tmp_path: Path, pytester: pytest.Pytester) -> None:
    ws = workspace(tmp_path, with_blob=False)
    pytester.makepyfile(
        test_conformance=f"""
from xfc_core.testing import conformance_tests
globals().update(conformance_tests(module_dir={str(ws / "xfc-conv-fake")!r}))
"""
    )
    result = pytester.runpytest_inprocess("-rs", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=1, skipped=4)  # probe + 3 conversion cases
    assert "fmt.blob" in result.stdout.str()


def test_format_conformance(tmp_path: Path, pytester: pytest.Pytester) -> None:
    ws = workspace(tmp_path)
    blob = ws / "xfc-format-blob"
    pytester.makepyfile(
        test_format=f"""
import sys
sys.path.insert(0, {str(blob / "src")!r})
from xfc_format_blob import Blob
from xfc_core.testing import format_conformance_tests
tests = format_conformance_tests(lambda: [Blob(""), Blob("zażółć")], module_dir={str(blob)!r})
globals().update(tests)
"""
    )
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=3)


def test_conformance_objects_and_decoder_only(tmp_path: Path, pytester: pytest.Pytester) -> None:
    ws = workspace(tmp_path)
    pytester.makepyfile(
        test_conformance=f"""
from xfc_core.testing import conformance_tests

def blobs():
    from xfc_format_blob import Blob  # importable inside the test: from the requirement's src

    return [Blob("one"), Blob("two")]

globals().update(
    conformance_tests(module_dir={str(ws / "xfc-conv-fake")!r}, objects={{"xfc/blob": blobs}})
)
"""
    )
    result = pytester.runpytest_inprocess("-v", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=5, skipped=1)
    assert "objects: xfc/blob > text/x-b" in result.stdout.str()


def test_conversion_cases_decoder_only(tmp_path: Path) -> None:
    from fake import make_root

    from xfc_core.modules import ModuleSet
    from xfc_core.state import Snapshot
    from xfc_core.testing import conversion_cases

    root, _ = make_root(tmp_path)
    modules = ModuleSet.load(Snapshot.from_installed(root))
    samples = tmp_path / "samples"
    samples.mkdir()
    (samples / "x.c").write_text("hello")
    cases = conversion_cases(modules.get("conv.other").manifest, modules.catalog, samples)
    assert [c.id for c in cases] == ["x.c: text/x-c > xfc/blob"]


def test_find_requirements_includes_the_manager(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    dirs = {}
    entry = {"entrypoint": {"launcher": "t", "target": "xfc_tool.main:run"}}
    for module_id, req, extra in (
        ("xfc.manager", {}, {}),
        ("entry.tool", {"xfc.manager": ">=0.1"}, entry),
    ):
        data = manifest_data(module_id, requires=req, extra=extra)
        dirs[module_id] = d = ws / data["project"]["name"]
        d.mkdir(parents=True)
        (d / "pyproject.toml").write_text(tomlw.dumps(data))
    mod = dirs["entry.tool"]
    found, missing = find_requirements(load_manifest(mod), mod)
    assert found == {"xfc.manager": dirs["xfc.manager"].resolve()} and missing == []
