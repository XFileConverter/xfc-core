"""The modules of a snapshot: their manifests, directories and import paths."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from .errors import ManifestError, StateError
from .formats import Catalog
from .manifest import Manifest, load_manifest
from .planner import Graph
from .state import ModuleRecord, Snapshot

log = logging.getLogger("xfc.core")

# Kinds whose code is put on sys.path of the modules that require them (no venv of their own
# is used, see the architecture's §7b). Entry points that require the manager get it the same
# way (xfc-manager DESIGN.md, M1). Core is always first on the path anyway.
SHARED_KINDS = ("format", "library", "manager")


@dataclass(frozen=True)
class Module:
    record: ModuleRecord
    manifest: Manifest

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def version(self) -> str:
        return str(self.manifest.version)

    @property
    def ref(self) -> str:
        return self.manifest.ref

    @property
    def dir(self) -> Path:
        return self.record.dir

    @property
    def src_dir(self) -> Path:
        return self.dir / "src"

    @property
    def venv(self) -> Path:
        return self.dir / ".venv"

    def site_packages(self) -> Path | None:
        """The venv's site-packages, or None if the module has no venv (stdlib-only modules).

        Raises ``StateError`` if the venv was built for another Python version (compiled
        packages would not load).
        """
        if not self.venv.is_dir():
            return None
        win = self.venv / "Lib" / "site-packages"
        if win.is_dir():
            return win
        mine = self.venv / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}"
        if (mine / "site-packages").is_dir():
            return mine / "site-packages"
        others = sorted(p.name for p in (self.venv / "lib").glob("python*"))
        if others:
            raise StateError(
                f"{self.ref}: its environment was built for {', '.join(others)}, "
                f"not python{sys.version_info[0]}.{sys.version_info[1]}"
            )
        return None


@dataclass
class ModuleSet:
    """Every module of a snapshot whose manifest loads. Broken ones are listed in ``problems``
    and left out, so one bad module never stops the others."""

    snapshot: Snapshot
    modules: dict[str, Module] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, snapshot: Snapshot) -> ModuleSet:
        ms = cls(snapshot)
        for rec in sorted(snapshot.modules.values(), key=lambda r: r.id):
            try:
                manifest = load_manifest(rec.dir)
            except ManifestError as e:
                ms.problems[rec.id] = str(e)
                log.warning("module %s skipped: %s", rec.id, e)
                continue
            if manifest.id != rec.id or str(manifest.version) != rec.version:
                msg = f"{rec.dir} contains {manifest.ref}, expected {rec.id}@{rec.version}"
                ms.problems[rec.id] = msg
                log.warning("module %s skipped: %s", rec.id, msg)
                continue
            ms.modules[rec.id] = Module(rec, manifest)
        return ms

    def get(self, module_id: str) -> Module:
        try:
            return self.modules[module_id]
        except KeyError:
            problem = self.problems.get(module_id)
            raise StateError(
                f"module {module_id} is broken: {problem}"
                if problem
                else f"module {module_id} is not installed"
            ) from None

    def __contains__(self, module_id: object) -> bool:
        return module_id in self.modules

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.modules.values())

    @property
    def manifests(self) -> list[Manifest]:
        return [m.manifest for m in self.modules.values()]

    @cached_property
    def catalog(self) -> Catalog:
        return Catalog.build(self.manifests)

    @cached_property
    def graph(self) -> Graph:
        return Graph.build(
            [m.manifest for m in self.modules.values() if m.manifest.kind == "converter"],
            self.catalog,
        )

    def shared_requirements(self, module_id: str) -> list[Module]:
        """Format, library and manager modules ``module_id`` needs on its path, transitively, in a
        stable order. Missing or unsatisfied requirements raise ``StateError``."""
        out: list[Module] = []
        seen = {module_id}

        def visit(mid: str) -> None:
            for req_id, spec in sorted(self.get(mid).manifest.requires.items()):
                if req_id in seen or req_id == "xfc.core":
                    continue
                seen.add(req_id)
                req = self.get(req_id)
                if not spec.contains(req.manifest.version, prereleases=True):
                    raise StateError(f"{mid} requires {req_id} {spec}, but {req.ref} is installed")
                if req.manifest.kind in SHARED_KINDS:
                    out.append(req)
                    visit(req_id)

        visit(module_id)
        return out
