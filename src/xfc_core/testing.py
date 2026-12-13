"""Conformance suite for converter and format modules (DESIGN.md §10).

In a converter repo, ``tests/test_conformance.py``::

    from xfc_core.testing import conformance_tests

    globals().update(conformance_tests())

This generates pytest tests that check the manifest, start the module in a real worker inside a
temporary root, probe it, and run every declared conversion for which ``tests/samples/`` holds a
file of the source format. Conversions into an internal format are chained with this module's
own conversions out of it (decode → encode); a module that only decodes is checked on the object
it returns. Outputs must exist, be non-empty and match the target's signature.

Conversions *from* an internal format (encoders) need input objects: pass a factory per format,
called inside the test once the required format modules are importable::

    def rasters():
        from xfc_format_raster import Raster

        return [Raster.single(2, 2, "RGB", bytes(12))]

    globals().update(conformance_tests(objects={"xfc/raster": rasters}))

Format and library modules the module requires are taken from ``modules={id: path}``, from the
directories in ``XFC_MODULE_DIRS`` (CI clones them there), or from sibling checkouts
(``../xfc-format-raster``). If one can't be found, the worker tests are skipped.

In a format repo::

    from xfc_core.testing import format_conformance_tests

    globals().update(format_conformance_tests(lambda: [Raster(...), ...]))

pytest is imported only when these functions are called; core itself stays stdlib-only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .detect import detect
from .engine import Engine, check_outputs
from .errors import DetectionError, ManifestError
from .formats import Catalog
from .manifest import Manifest, expected_names, kind_of_id, load_manifest, validate
from .modules import SHARED_KINDS
from .root import Root
from .state import INSTALLED_SCHEMA, Snapshot
from .transport import FileTransport

SHARED = SHARED_KINDS  # the modules whose src (and venv) a module imports at runtime
ENV_MODULE_DIRS = "XFC_MODULE_DIRS"
"""Directories (os.pathsep-separated) holding checkouts of required modules, e.g. in CI."""


def find_module_dir(start: Path | None = None) -> Path:
    """The nearest directory (from ``start`` or the cwd upwards) with an XFC pyproject.toml."""
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        p = d / "pyproject.toml"
        if p.is_file() and "[tool.xfc]" in p.read_text(encoding="utf-8"):
            return d
    raise ManifestError(
        f"no XFileConverter module (pyproject.toml with [tool.xfc]) at or above {here}"
    )


def find_requirements(
    manifest: Manifest, module_dir: Path, explicit: Mapping[str, Path] | None = None
) -> tuple[dict[str, Path], list[str]]:
    """Checkouts of the format/library modules ``manifest`` needs, transitively.

    Returns ({module id: dir}, [missing module ids]).
    """
    found: dict[str, Path] = {}
    missing: list[str] = []
    todo = [manifest]
    while todo:
        m = todo.pop()
        for req_id in m.requires:
            kind = kind_of_id(req_id)
            if kind not in SHARED or req_id in found or req_id in missing:
                continue
            repo, _ = expected_names(kind, req_id)  # type: ignore[misc]
            candidates = [Path(explicit[req_id])] if explicit and req_id in explicit else []
            for d in os.environ.get(ENV_MODULE_DIRS, "").split(os.pathsep):
                if d:
                    candidates.append(Path(d) / repo)
            candidates.append(module_dir.parent / repo)
            d = next((c for c in candidates if (c / "pyproject.toml").is_file()), None)
            if d is None:
                missing.append(req_id)
                continue
            found[req_id] = d.resolve()
            todo.append(load_manifest(d))
    return found, missing


@dataclass(frozen=True)
class Case:
    """One conformance conversion: a sample file (or, with ``sample=None``, the objects of the
    ``objects`` factory for the first step's internal source format) along ``steps``."""

    sample: Path | None
    steps: tuple[tuple[str, str, int], ...]  # (source, target, conversion index)

    @property
    def id(self) -> str:
        chain = " > ".join([self.steps[0][0], *(t for _, t, _ in self.steps)])
        return f"{self.sample.name if self.sample else 'objects'}: {chain}"


def conversion_cases(
    manifest: Manifest,
    catalog: Catalog,
    samples_dir: Path,
    object_formats: Iterable[str] = (),
) -> list[Case]:
    """Every declared edge with a sample of its source format; edges into an internal format are
    completed with this module's edges out of it (or end in the object, if there are none).
    Edges out of an internal format in ``object_formats`` get one case each, fed by objects."""
    samples: dict[str, list[Path]] = {}
    if samples_dir.is_dir():
        for p in sorted(samples_dir.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                try:
                    samples.setdefault(detect(p, catalog).format, []).append(p)
                except DetectionError:
                    pass
    edges = [
        (catalog.resolve(s, strict=False) or s, catalog.resolve(t, strict=False) or t, c.index)
        for c in manifest.conversions
        for s in c.sources
        for t in c.targets
    ]

    def internal(fid: str) -> bool:
        f = catalog.formats.get(fid)
        return bool(f and f.internal)

    with_objects = set(object_formats)
    cases: list[Case] = []
    for src, dst, idx in edges:
        if internal(src):
            if src in with_objects and not internal(dst):
                cases.append(Case(None, ((src, dst, idx),)))
            continue
        for sample in samples.get(src, []):
            if not internal(dst):
                cases.append(Case(sample, ((src, dst, idx),)))
                continue
            outs = [(s, t, i) for s, t, i in edges if s == dst and not internal(t)]
            for out in outs:
                cases.append(Case(sample, ((src, dst, idx), out)))
            if not outs:  # a decoder only: check the object it returns
                cases.append(Case(sample, ((src, dst, idx),)))
    return cases


def make_test_root(path: Path, module_dir: Path, requirements: Mapping[str, Path]) -> Root:
    """A root where the module under test and its requirements are linked checkouts."""
    root = Root(path)
    modules = {}
    for d in (module_dir, *requirements.values()):
        m = load_manifest(d)
        modules[m.id] = {
            "active": {"version": str(m.version), "source": "path", "path": root.relative(d)}
        }
    root.state_dir.mkdir(parents=True, exist_ok=True)
    root.installed_file.write_text(json.dumps({"schema": INSTALLED_SCHEMA, "modules": modules}))
    return root


def conformance_tests(
    samples: str | Path = "tests/samples",
    module_dir: str | Path | None = None,
    modules: Mapping[str, str | Path] | None = None,
    objects: Mapping[str, Callable[[], Iterable[Any]]] | None = None,
) -> dict[str, Any]:
    """Generate the conformance tests for a converter module. See the module docstring.

    ``samples``: folder of sample files (relative to the module). ``module_dir``: the module
    checkout (default: found from the working directory). ``modules``: checkouts of required
    format/library modules ``{id: path}``. ``objects``: ``{internal format id: factory}`` giving
    input objects for conversions out of that format.
    """
    import pytest

    mdir = Path(module_dir).resolve() if module_dir else find_module_dir()
    samples_dir = Path(samples) if Path(samples).is_absolute() else mdir / samples
    manifest = load_manifest(mdir)
    explicit = {k: Path(v) for k, v in (modules or {}).items()}
    requirements, missing = find_requirements(manifest, mdir, explicit)
    catalog = Catalog.build([manifest, *(load_manifest(d) for d in requirements.values())])
    factories = dict(objects or {})
    cases = conversion_cases(manifest, catalog, samples_dir, factories)

    @pytest.fixture(scope="module")
    def xfc_engine(tmp_path_factory: Any) -> Iterable[Engine]:
        if missing:
            pytest.skip(
                f"required module checkouts not found: {', '.join(missing)} "
                "(clone them next to this repo or pass modules={id: path})"
            )
        root = make_test_root(tmp_path_factory.mktemp("xfc-root"), mdir, requirements)
        engine = Engine(root, Snapshot.from_installed(root))
        yield engine
        engine.close()

    def test_xfc_manifest() -> None:
        errors = [str(p) for p in validate(mdir) if p.level == "error"]
        assert not errors, "manifest errors:\n" + "\n".join(errors)

    def test_xfc_probe(xfc_engine: Engine) -> None:
        a = xfc_engine.probe(manifest.id)
        if not a.ok:
            pytest.skip(f"{manifest.id} is unavailable here: {a.reason}")

    @pytest.mark.parametrize("case", cases or [None], ids=[c.id for c in cases] or ["no samples"])
    def test_xfc_conversion(xfc_engine: Engine, case: Case | None, tmp_path: Path) -> None:
        if case is None:
            pytest.skip(f"no sample in {samples_dir} matches a declared conversion")
        inputs: list[dict[str, Any]]
        if case.sample is not None:
            inputs = [{"path": str(case.sample)}]
        else:
            src = case.steps[0][0]
            produced = _call_factory(factories[src], requirements)
            assert produced, f"the objects factory for {src} returned nothing"
            inputs = [
                {"object": FileTransport().dump(obj, src, tmp_path / f"in{n}")}
                for n, obj in enumerate(produced)
            ]
        a = xfc_engine.probe(manifest.id)
        if not a.ok:
            pytest.skip(f"{manifest.id} is unavailable here: {a.reason}")
        if any((s, t) in a.disabled for s, t, _ in case.steps):
            pytest.skip("disabled by the module's probe")
        steps = []
        for n, (src, dst, idx) in enumerate(case.steps):
            fmt = catalog.formats.get(dst)
            out = None
            if not (fmt and fmt.internal):
                ext = fmt.extensions[0] if fmt and fmt.extensions else "out"
                out = tmp_path / f"step{n}.{ext}"
            steps.append(
                {
                    "source": src,
                    "target": dst,
                    "conversion": idx,
                    "options": {},
                    "output": str(out) if out else None,
                }
            )
        worker = xfc_engine.pool.get(xfc_engine.modules.get(manifest.id))
        final = case.steps[-1][1]
        for n, inp in enumerate(inputs):
            for step in steps:
                if step["output"]:
                    out = Path(step["output"])
                    step["output"] = str(out.with_name(f"{out.stem.split('-')[0]}-{n}{out.suffix}"))
            result = worker.run(
                {
                    "steps": steps,
                    "input": inp,
                    "output_dir": str(tmp_path / f"extra{n}"),
                    "workdir": str(tmp_path / f"work{n}"),
                    "object_dir": str(tmp_path / f"object{n}"),
                    "transport": "file",
                }
            )
            if "object" in result:
                desc = result["object"]
                assert desc["format"] == final
                for buf in desc["buffers"]:
                    assert Path(buf["path"]).stat().st_size == buf["size"]
            else:
                check_outputs(xfc_engine.catalog, [Path(p) for p in result["outputs"]], final)

    return {
        "xfc_engine": xfc_engine,
        "test_xfc_manifest": test_xfc_manifest,
        "test_xfc_probe": test_xfc_probe,
        "test_xfc_conversion": test_xfc_conversion,
    }


def _call_factory(
    factory: Callable[[], Iterable[Any]], requirements: Mapping[str, Path]
) -> list[Any]:
    """Call an objects factory with the required modules' ``src`` on ``sys.path`` (so it can
    import their API classes even when they aren't installed in the test environment)."""
    import sys

    added = [str(d / "src") for d in requirements.values() if str(d / "src") not in sys.path]
    sys.path[:0] = added
    try:
        return list(factory())
    finally:
        for p in added:
            if p in sys.path:
                sys.path.remove(p)


def _dump_bytes(obj: Any) -> tuple[Any, dict[str, bytes]]:
    from .transport import dump_object

    meta, buffers = dump_object(obj)
    return json.loads(json.dumps(meta)), {
        k: bytes(memoryview(v).cast("B")) for k, v in buffers.items()
    }


def format_conformance_tests(
    factory: Callable[[], Iterable[Any]], module_dir: str | Path | None = None
) -> dict[str, Any]:
    """Generate tests for a format module: valid manifest, and every object from ``factory``
    survives the transports unchanged (dump → load → dump gives the same meta and buffers)."""
    import pytest

    mdir = Path(module_dir).resolve() if module_dir else find_module_dir()
    manifest = load_manifest(mdir)

    def test_xfc_manifest() -> None:
        errors = [str(p) for p in validate(mdir) if p.level == "error"]
        assert not errors, "manifest errors:\n" + "\n".join(errors)

    def test_xfc_api_declared() -> None:
        own = [f for f in manifest.formats if f.internal]
        assert own and all(f.api for f in own), "internal formats need api = 'pkg.mod:Class'"

    @pytest.mark.parametrize("transport", [FileTransport()], ids=lambda t: t.name)
    def test_xfc_transport_roundtrip(transport: Any, tmp_path: Path) -> None:
        objects = list(factory())
        assert objects, "the factory returned no objects"
        for n, obj in enumerate(objects):
            desc = transport.dump(obj, "xfc/test", tmp_path / str(n))
            json.dumps(desc)  # descriptors must be JSON
            back = transport.load(desc, type(obj))
            assert type(back) is type(obj)
            assert _dump_bytes(back) == _dump_bytes(obj), f"object {n} changed in transit"

    return {
        "test_xfc_manifest": test_xfc_manifest,
        "test_xfc_api_declared": test_xfc_api_declared,
        "test_xfc_transport_roundtrip": test_xfc_transport_roundtrip,
    }
