"""Module manifests (schema 1): validation and typed loading.

A module's manifest is its ``pyproject.toml``: standard ``[project]`` metadata plus the
``[tool.xfc]`` table. Released modules also carry ``xfc-manifest.json``, the normalized form
built by the release workflow, which ``Manifest.from_json`` reads.

This module owns the manifest rules (DESIGN.md D6). Reference: xfc-docs/conventions.md.

Command line (used by CI)::

    python -m xfc_core.manifest validate [MODULE_DIR] [--repo REPO_NAME]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ManifestError, SchemaError, VersionError
from .schema import FIELD_KEYS, Schema
from .schema import TYPES as FIELD_TYPES
from .versions import VERSION_RE, SpecifierSet, Version

SCHEMA = 1

KINDS = ("core", "manager", "entrypoint", "converter", "format", "library")
PLATFORMS = ("linux", "macos", "windows")

# kind -> (id prefix, repo prefix). core and manager have fixed ids.
_NAMING = {
    "entrypoint": ("entry.", "xfc-"),
    "converter": ("conv.", "xfc-conv-"),
    "format": ("fmt.", "xfc-format-"),
    "library": ("lib.", "xfc-lib-"),
}
_FIXED = {"core": ("xfc.core", "xfc-core"), "manager": ("xfc.manager", "xfc-manager")}
# Entry point repos are xfc-<name>: names with another kind's repo prefix would clash with it
# (entry.conv-pillow → xfc-conv-pillow).
RESERVED_ENTRY_PREFIXES = tuple(
    repo.removeprefix("xfc-") for kind, (_, repo) in _NAMING.items() if kind != "entrypoint"
)

# Entry point names that would collide with infrastructure repos (xfc-<name>).
RESERVED_ENTRY_NAMES = frozenset(
    {
        "core",
        "manager",
        "dev",
        "docs",
        "registry",
        "module-template",
        "launcher-stub",
        "distribution",
        "conv",
        "format",
        "lib",
    }
)

NAME_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
MIME_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$")
INTERNAL_RE = re.compile(r"^xfc/[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
EXT_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]*$")
MAGIC_RE = re.compile(r"^(?:[0-9a-fA-F]{2}|\?\?)+$")
OBJREF_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_XFC_KEYS = {
    "schema",
    "id",
    "kind",
    "platforms",
    "requires",
    "converter",
    "entrypoint",
    "formats",
    "conversions",
    "config",
}
_FORMAT_KEYS = {
    "id",
    "internal",
    "version",
    "label",
    "category",
    "extensions",
    "magic",
    "aliases",
    "parent",
    "streaming",
    "features",
    "api",
}
_CONVERSION_KEYS = {"from", "to", "cost", "options", "streaming", "preserves"}


# --------------------------------------------------------------------------------------------
# Typed manifest
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Signature:
    """One magic-byte alternative: ``hex`` at ``offset``, where ``??`` matches any byte."""

    offset: int
    data: bytes  # pattern; wildcard positions hold 0
    mask: bytes  # 0xff = must match, 0x00 = wildcard

    @classmethod
    def parse(cls, offset: int, hex_text: str) -> Signature:
        """From the manifest's ``offset`` and ``hex`` (whitespace allowed; ``??`` = any byte)."""
        text = "".join(hex_text.split())
        if not MAGIC_RE.match(text):
            raise ValueError(f"invalid magic hex {hex_text!r}")
        pairs = [text[i : i + 2] for i in range(0, len(text), 2)]
        data = bytes(0 if p == "??" else int(p, 16) for p in pairs)
        mask = bytes(0 if p == "??" else 0xFF for p in pairs)
        return cls(offset, data, mask)

    @property
    def end(self) -> int:
        return self.offset + len(self.data)

    @property
    def fixed(self) -> int:
        """Number of bytes that must match (specificity)."""
        return sum(1 for m in self.mask if m)

    def matches(self, head: bytes) -> bool:
        """True if the first bytes of a file match this signature."""
        chunk = head[self.offset : self.end]
        if len(chunk) < len(self.data):
            return False
        return all((b & m) == (d & m) for b, m, d in zip(chunk, self.mask, self.data, strict=True))

    def __str__(self) -> str:
        hex_text = "".join(
            "??" if not m else f"{d:02x}" for d, m in zip(self.data, self.mask, strict=True)
        )
        return f"{hex_text}@{self.offset}"


@dataclass(frozen=True)
class FormatDecl:
    """One ``[[tool.xfc.formats]]`` entry as declared by a module."""

    id: str
    label: str = ""
    category: str = ""
    extensions: tuple[str, ...] = ()
    magic: tuple[Signature, ...] = ()
    aliases: tuple[str, ...] = ()
    parent: str | None = None
    internal: bool = False
    version: int | None = None
    streaming: bool = False
    features: tuple[str, ...] = ()
    api: str | None = None


@dataclass(frozen=True)
class ConversionDecl:
    """One ``[[tool.xfc.conversions]]`` entry; ``index`` is its position (``Job.conversion``)."""

    index: int
    sources: tuple[str, ...]
    targets: tuple[str, ...]
    cost: float = 1.0
    options: Schema = field(default_factory=Schema)
    streaming: bool = False
    preserves: tuple[str, ...] = ()


@dataclass(frozen=True)
class EntrypointDecl:
    """``[tool.xfc.entrypoint]``: launcher name, target ``package.module:function``, windowed."""

    launcher: str
    target: str
    windowed: bool = False


@dataclass(frozen=True)
class ConfigDecl:
    """``[tool.xfc.config]``: the settings' schema version and fields."""

    schema_version: int
    fields: Schema


@dataclass(frozen=True)
class Manifest:
    """A module's validated manifest: ``[project]`` metadata plus ``[tool.xfc]``. Load it with
    ``load_manifest(module_dir)``; ``ref`` is ``id@version``, ``package`` the import name.
    """

    id: str
    kind: str
    name: str
    version: Version
    description: str = ""
    requires_python: str = ""
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()
    requires: Mapping[str, SpecifierSet] = field(default_factory=dict)
    formats: tuple[FormatDecl, ...] = ()
    conversions: tuple[ConversionDecl, ...] = ()
    converter_entry: str | None = None
    entrypoint: EntrypointDecl | None = None
    config: ConfigDecl | None = None

    @property
    def package(self) -> str:
        return self.name.replace("-", "_")

    @property
    def ref(self) -> str:
        """``id@version``, as used on worker command lines."""
        return f"{self.id}@{self.version}"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Manifest:
        """Build from a parsed ``pyproject.toml``. Raises ``ManifestError`` if it is invalid."""
        problems = [p for p in validate_data(data) if p.level == "error"]
        if problems:
            xfc = _table(_table(data.get("tool")).get("xfc"))
            ident = xfc.get("id", "?")
            raise ManifestError(f"invalid manifest for {ident}", problems)
        return _build(data)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Manifest:
        """Build from a normalized ``xfc-manifest.json`` (release asset / registry index)."""
        project = {
            "name": data["name"],
            "version": data["version"],
            "description": data.get("description", ""),
            "requires-python": data.get("requires_python", ""),
            "dependencies": data.get("dependencies", []),
        }
        return cls.from_dict({"project": project, "tool": {"xfc": data["xfc"]}})


def load_pyproject(module_dir: Path) -> dict[str, Any]:
    """The parsed ``pyproject.toml`` of a module directory (not validated)."""
    with (Path(module_dir) / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)


def load_manifest(module_dir: Path) -> Manifest:
    """Load the manifest of a module directory (dev checkout or installed version dir)."""
    path = Path(module_dir) / "pyproject.toml"
    try:
        data = load_pyproject(module_dir)
    except FileNotFoundError:
        raise ManifestError(f"{path} not found") from None
    except tomllib.TOMLDecodeError as e:
        raise ManifestError(f"{path}: invalid TOML: {e}") from None
    except OSError as e:
        raise ManifestError(f"can't read {path}: {e}") from None
    try:
        return Manifest.from_dict(data)
    except ManifestError:
        raise
    except Exception as e:  # noqa: BLE001 - a shape validation missed; still one bad module
        raise ManifestError(f"{path}: invalid manifest ({type(e).__name__}: {e})") from e


def _table(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _build(data: Mapping[str, Any]) -> Manifest:
    project, xfc = data["project"], data["tool"]["xfc"]
    formats = tuple(
        FormatDecl(
            id=f["id"],
            label=f.get("label", ""),
            category=f.get("category", ""),
            extensions=tuple(f.get("extensions", ())),
            magic=tuple(Signature.parse(s.get("offset", 0), s["hex"]) for s in f.get("magic", ())),
            aliases=tuple(f.get("aliases", ())),
            parent=f.get("parent"),
            internal=f.get("internal", False),
            version=f.get("version"),
            streaming=f.get("streaming", False),
            features=tuple(f.get("features", ())),
            api=f.get("api"),
        )
        for f in xfc.get("formats", ())
    )
    conversions = tuple(
        ConversionDecl(
            index=i,
            sources=tuple(c["from"]),
            targets=tuple(c["to"]),
            cost=float(c.get("cost", 1)),
            options=Schema.from_specs(c.get("options")),
            streaming=c.get("streaming", False),
            preserves=tuple(c.get("preserves", ())),
        )
        for i, c in enumerate(xfc.get("conversions", ()))
    )
    ep = xfc.get("entrypoint")
    cfg = xfc.get("config")
    return Manifest(
        id=xfc["id"],
        kind=xfc["kind"],
        name=project["name"],
        version=Version.parse(project["version"]),
        description=project.get("description", ""),
        requires_python=project.get("requires-python", ""),
        dependencies=tuple(project.get("dependencies", ())),
        platforms=tuple(xfc.get("platforms", ())),
        requires={k: SpecifierSet(v) for k, v in xfc.get("requires", {}).items()},
        formats=formats,
        conversions=conversions,
        converter_entry=xfc.get("converter", {}).get("entry"),
        entrypoint=EntrypointDecl(ep["launcher"], ep["target"], ep.get("windowed", False))
        if ep
        else None,
        config=ConfigDecl(cfg["schema-version"], Schema.from_specs(cfg.get("fields")))
        if cfg
        else None,
    )


# --------------------------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    """A validation finding: ``level`` (error or warning), ``where`` (dotted location in
    pyproject.toml) and ``message``.
    """

    level: str  # "error" | "warning"
    where: str  # dotted location in pyproject.toml
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.where}: {self.message}"


def is_prerelease(version: str) -> bool:
    """True for ``a``/``b``/``rc`` versions (published on the beta channel)."""
    m = VERSION_RE.match(version)
    return bool(m and m.group(4))


def expected_names(kind: str, module_id: str) -> tuple[str, str] | None:
    """Return (repo name, python package) implied by kind + id, or None if the id is invalid."""
    if kind in _FIXED:
        fixed_id, repo = _FIXED[kind]
        return (repo, repo.replace("-", "_")) if module_id == fixed_id else None
    if kind not in _NAMING:
        return None
    id_prefix, repo_prefix = _NAMING[kind]
    if not module_id.startswith(id_prefix):
        return None
    name = module_id[len(id_prefix) :]
    if not NAME_RE.match(name):
        return None
    repo = repo_prefix + name
    return repo, repo.replace("-", "_")


def kind_of_id(module_id: str) -> str | None:
    """The module kind implied by an id (``conv.x`` → converter), or None."""
    return next((k for k in KINDS if expected_names(k, module_id)), None)


def format_module_id(internal_format: str) -> str:
    """The format module that owns an internal format: ``xfc/raster`` → ``fmt.raster``."""
    return "fmt." + internal_format.removeprefix("xfc/")


class _Checker:
    def __init__(self) -> None:
        self.problems: list[Problem] = []

    def error(self, where: str, message: str) -> None:
        self.problems.append(Problem("error", where, message))

    def warn(self, where: str, message: str) -> None:
        self.problems.append(Problem("warning", where, message))

    def typed(self, value: Any, typ: type | tuple[type, ...], where: str) -> bool:
        # bool is a subclass of int; never accept it where a number is expected
        ok = isinstance(value, typ) and not (isinstance(value, bool) and typ is not bool)
        if not ok:
            name = typ.__name__ if isinstance(typ, type) else "/".join(t.__name__ for t in typ)
            self.error(where, f"expected {name}, got {type(value).__name__}")
        return ok

    def str_list(self, value: Any, where: str, pattern: re.Pattern[str] | None = None) -> list[str]:
        if not self.typed(value, list, where):
            return []
        out = []
        for i, item in enumerate(value):
            if not self.typed(item, str, f"{where}[{i}]"):
                continue
            if pattern and not pattern.match(item):
                self.error(f"{where}[{i}]", f"invalid value {item!r}")
            out.append(item)
        return out

    def unknown_keys(self, table: Mapping[str, Any], allowed: set[str], where: str) -> None:
        for key in sorted(table.keys() - allowed):
            self.warn(f"{where}.{key}", "unknown key (typo?)")


def validate(root: Path, repo_name: str | None = None) -> list[Problem]:
    """Validate the module at ``root``. ``repo_name`` (e.g. "xfc-conv-pillow") enables the
    repo-name consistency check, and the package directory is checked on disk."""
    try:
        data = load_pyproject(root)
    except FileNotFoundError:
        return [Problem("error", "pyproject.toml", "file not found")]
    except tomllib.TOMLDecodeError as e:
        return [Problem("error", "pyproject.toml", f"invalid TOML: {e}")]
    return validate_data(data, root=Path(root), repo_name=repo_name)


def validate_data(
    data: Mapping[str, Any], root: Path | None = None, repo_name: str | None = None
) -> list[Problem]:
    """Validate a parsed pyproject. With ``root``, also check the package exists on disk."""
    c = _Checker()
    project = data.get("project")
    tool = data.get("tool")
    if not isinstance(project, dict):
        c.error("project", "missing [project] table")
        return c.problems
    if tool is not None and not isinstance(tool, dict):
        c.error("tool", f"expected a table, got {type(tool).__name__}")
        return c.problems
    xfc = (tool or {}).get("xfc")
    if not isinstance(xfc, dict):
        c.error("tool.xfc", "missing [tool.xfc] table")
        return c.problems

    _check_project(c, project)
    kind, package = _check_identity(c, xfc, project, root, repo_name)
    c.unknown_keys(xfc, _XFC_KEYS, "tool.xfc")

    if "platforms" in xfc:
        for p in c.str_list(xfc["platforms"], "tool.xfc.platforms"):
            if p not in PLATFORMS:
                c.error(
                    "tool.xfc.platforms", f"unknown platform {p!r} (use {', '.join(PLATFORMS)})"
                )
    else:
        c.error("tool.xfc.platforms", "missing (list of linux/macos/windows)")

    requires = xfc.get("requires", {})
    _check_requires(c, requires, kind)

    if kind in ("core", "manager") and project.get("dependencies"):
        c.error(
            "project.dependencies", f"must be empty: {kind} runs on the bare runtime (stdlib only)"
        )

    _check_kind_tables(c, xfc, kind, package)
    format_ids = _check_formats(c, xfc.get("formats", []), kind, xfc.get("id", ""), package)
    _check_conversions(
        c,
        xfc.get("conversions", []),
        kind,
        format_ids,
        requires if isinstance(requires, dict) else {},
    )
    _check_config(c, xfc.get("config"))
    return c.problems


def _check_project(c: _Checker, project: dict[str, Any]) -> None:
    version = project.get("version")
    dynamic = project.get("dynamic", [])
    if c.typed(dynamic, list, "project.dynamic") and "version" in dynamic:
        c.error("project.version", "must be static (the release tag is checked against it)")
    elif not isinstance(version, str) or not VERSION_RE.match(version):
        c.error("project.version", f"{version!r} is not MAJOR.MINOR.PATCH[a|b|rcN]")
    rp = project.get("requires-python")
    if not isinstance(rp, str):
        c.error("project.requires-python", "missing")
    if not project.get("description"):
        c.warn("project.description", "empty; it is shown in the registry")
    deps = project.get("dependencies", [])
    if c.typed(deps, list, "project.dependencies"):
        for i, d in enumerate(deps):
            if isinstance(d, str) and re.match(r"^\s*xfc[-_]", d, re.I):
                c.error(
                    f"project.dependencies[{i}]",
                    "XFC modules are not pip dependencies; use [tool.xfc.requires]",
                )


def _check_identity(
    c: _Checker,
    xfc: dict[str, Any],
    project: dict[str, Any],
    root: Path | None,
    repo_name: str | None,
) -> tuple[str, str]:
    if xfc.get("schema") != SCHEMA:
        c.error("tool.xfc.schema", f"must be {SCHEMA}")
    kind = xfc.get("kind")
    if kind not in KINDS:
        c.error("tool.xfc.kind", f"must be one of {', '.join(KINDS)}")
        kind = ""
    module_id = xfc.get("id")
    if not isinstance(module_id, str):
        c.error("tool.xfc.id", "missing")
        return kind, ""
    names = expected_names(kind, module_id) if kind else None
    if names is None:
        if kind:
            hint = _FIXED[kind][0] if kind in _FIXED else _NAMING[kind][0] + "<name>"
            c.error(
                "tool.xfc.id",
                f"{module_id!r} is not a valid id for kind {kind!r} (expected {hint})",
            )
        return kind, ""
    repo, package = names
    if kind == "entrypoint":
        name = module_id.removeprefix("entry.")
        if name in RESERVED_ENTRY_NAMES:
            c.error("tool.xfc.id", f"{module_id!r} collides with an infrastructure repo name")
        elif clash := next((p for p in RESERVED_ENTRY_PREFIXES if name.startswith(p)), None):
            c.error(
                "tool.xfc.id",
                f"{module_id!r}: entry point names can't start with {clash!r} "
                f"(its repo {repo!r} would look like another kind's)",
            )
    if project.get("name") != repo:
        c.error("project.name", f"must be {repo!r} for id {module_id!r}")
    if repo_name and repo_name != repo:
        c.error("tool.xfc.id", f"id {module_id!r} belongs in repo {repo!r}, not {repo_name!r}")
    if root is not None and not (root / "src" / package / "__init__.py").is_file():
        c.error("src", f"src/{package}/__init__.py not found")
    return kind, package


def _check_requires(c: _Checker, requires: Any, kind: str) -> None:
    if not c.typed(requires, dict, "tool.xfc.requires"):
        return
    for mod_id, spec in requires.items():
        where = f"tool.xfc.requires.{mod_id}"
        if kind_of_id(mod_id) is None:
            c.error(where, "not a valid module id")
        if c.typed(spec, str, where):
            try:
                SpecifierSet(spec)
            except VersionError:
                c.error(where, f'invalid version specifier {spec!r} (e.g. ">=1.2,<2")')
    if kind not in ("core", "") and "xfc.core" not in requires:
        c.warn("tool.xfc.requires", "no constraint on xfc.core")


def _check_kind_tables(c: _Checker, xfc: dict[str, Any], kind: str, package: str) -> None:
    conv = xfc.get("converter")
    if kind == "converter":
        if not isinstance(conv, dict):
            c.error("tool.xfc.converter", "missing [tool.xfc.converter] table")
        else:
            c.unknown_keys(conv, {"entry"}, "tool.xfc.converter")
            _check_objref(c, conv.get("entry"), "tool.xfc.converter.entry", package, required=True)
    elif conv is not None:
        c.error("tool.xfc.converter", "only allowed for kind 'converter'")

    ep = xfc.get("entrypoint")
    if kind == "entrypoint":
        if not isinstance(ep, dict):
            c.error("tool.xfc.entrypoint", "missing [tool.xfc.entrypoint] table")
            return
        c.unknown_keys(ep, {"launcher", "target", "windowed"}, "tool.xfc.entrypoint")
        launcher = ep.get("launcher")
        if not isinstance(launcher, str) or not NAME_RE.match(launcher):
            c.error("tool.xfc.entrypoint.launcher", "must be a lowercase file name like 'xfc-cli'")
        _check_objref(c, ep.get("target"), "tool.xfc.entrypoint.target", package, required=True)
        if "windowed" in ep:
            c.typed(ep["windowed"], bool, "tool.xfc.entrypoint.windowed")
    elif ep is not None:
        c.error("tool.xfc.entrypoint", "only allowed for kind 'entrypoint'")


def _check_objref(c: _Checker, ref: Any, where: str, package: str, required: bool) -> None:
    if ref is None:
        if required:
            c.error(where, 'missing ("package.module:Attribute")')
        return
    if not isinstance(ref, str) or not OBJREF_RE.match(ref):
        c.error(where, f'{ref!r} is not "package.module:Attribute"')
    elif package and ref.split(".", 1)[0].split(":", 1)[0] != package:
        c.error(where, f"must point inside this module's package {package!r}")


def _check_formats(c: _Checker, formats: Any, kind: str, module_id: str, package: str) -> set[str]:
    ids: set[str] = set()
    if not c.typed(formats, list, "tool.xfc.formats"):
        return ids
    for i, fmt in enumerate(formats):
        where = f"tool.xfc.formats[{i}]"
        if not c.typed(fmt, dict, where):
            continue
        c.unknown_keys(fmt, _FORMAT_KEYS, where)
        fid = fmt.get("id")
        internal = fmt.get("internal", False)
        c.typed(internal, bool, f"{where}.internal")
        if not isinstance(fid, str):
            c.error(f"{where}.id", "missing")
            continue
        if fid in ids:
            c.error(f"{where}.id", f"{fid!r} declared twice")
        ids.add(fid)
        if internal is True:
            if not INTERNAL_RE.match(fid):
                c.error(f"{where}.id", "internal formats must be named 'xfc/<name>'")
            if kind != "format":
                c.error(where, "internal formats can only be defined by a 'format' module")
            version = fmt.get("version")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                c.error(f"{where}.version", "internal formats need an integer version >= 1")
            for key in ("extensions", "magic", "parent", "aliases"):
                if key in fmt:
                    c.error(f"{where}.{key}", "not allowed on internal formats")
            if "api" in fmt:
                _check_objref(c, fmt["api"], f"{where}.api", package, required=False)
            elif kind == "format":
                c.warn(f"{where}.api", "missing; the format can't cross module boundaries")
        else:
            if fid.startswith("xfc/"):
                c.error(f"{where}.id", "the 'xfc/' namespace is reserved for internal formats")
            elif not MIME_RE.match(fid):
                c.error(f"{where}.id", f"{fid!r} is not a lowercase MIME type")
            if "version" in fmt:
                c.error(f"{where}.version", "only internal formats are versioned")
            if "api" in fmt:
                c.error(f"{where}.api", "only internal formats have an api class")
        if "label" in fmt:
            c.typed(fmt["label"], str, f"{where}.label")
        if "category" in fmt:
            c.typed(fmt["category"], str, f"{where}.category")
        if "extensions" in fmt:
            c.str_list(fmt["extensions"], f"{where}.extensions", EXT_RE)
        if "aliases" in fmt:
            c.str_list(fmt["aliases"], f"{where}.aliases", MIME_RE)
        if "features" in fmt:
            c.str_list(fmt["features"], f"{where}.features", NAME_RE)
        if "parent" in fmt:
            parent = fmt["parent"]
            if not isinstance(parent, str) or not MIME_RE.match(parent):
                c.error(f"{where}.parent", "must be a MIME type")
            elif parent == fid:
                c.error(f"{where}.parent", "a format can't be its own parent")
        if "streaming" in fmt:
            c.typed(fmt["streaming"], bool, f"{where}.streaming")
        magic = fmt.get("magic", [])
        if "magic" in fmt and c.typed(magic, list, f"{where}.magic"):
            for j, sig in enumerate(magic):
                _check_signature(c, sig, f"{where}.magic[{j}]")
    if kind == "format":
        own = module_id.removeprefix("fmt.")
        if f"xfc/{own}" not in ids:
            c.error(
                "tool.xfc.formats", f"a format module must define its internal format 'xfc/{own}'"
            )
    return ids


def _check_signature(c: _Checker, sig: Any, where: str) -> None:
    if not c.typed(sig, dict, where):
        return
    c.unknown_keys(sig, {"offset", "hex"}, where)
    off = sig.get("offset", 0)
    if not isinstance(off, int) or isinstance(off, bool) or off < 0:
        c.error(f"{where}.offset", "must be a non-negative integer")
    hex_text = sig.get("hex")
    compact = "".join(hex_text.split()) if isinstance(hex_text, str) else ""
    if not MAGIC_RE.match(compact):
        c.error(f"{where}.hex", "must be hex byte pairs, '??' for any byte (spaces are ignored)")
    elif "??" in compact and compact.replace("??", "") == "":
        c.error(f"{where}.hex", "needs at least one fixed byte")


def _check_conversions(
    c: _Checker,
    conversions: Any,
    kind: str,
    local: set[str],
    requires: Mapping[str, Any],
) -> None:
    if not c.typed(conversions, list, "tool.xfc.conversions"):
        return
    if conversions and kind != "converter":
        c.error("tool.xfc.conversions", "only converter modules declare conversions")
    if kind == "converter" and not conversions:
        c.warn("tool.xfc.conversions", "converter declares no conversions yet")
    for i, conv in enumerate(conversions):
        where = f"tool.xfc.conversions[{i}]"
        if not c.typed(conv, dict, where):
            continue
        c.unknown_keys(conv, _CONVERSION_KEYS, where)
        for side in ("from", "to"):
            vals = conv.get(side)
            if not isinstance(vals, list) or not vals:
                c.error(f"{where}.{side}", "must be a non-empty list of format ids")
                continue
            for v in c.str_list(vals, f"{where}.{side}"):
                if INTERNAL_RE.match(v):
                    owner = format_module_id(v)
                    if owner not in requires:
                        c.error(
                            f"{where}.{side}",
                            f"{v!r} is an internal format: add {owner!r} to [tool.xfc.requires]",
                        )
                elif not MIME_RE.match(v):
                    c.error(f"{where}.{side}", f"{v!r} is not a format id")
        cost = conv.get("cost", 1)
        if not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost <= 0:
            c.error(f"{where}.cost", "must be a positive number")
        if "options" in conv:
            options = conv["options"]
            if isinstance(options, str):
                c.error(
                    f"{where}.options",
                    "must be an inline table of option fields, e.g. "
                    '[tool.xfc.conversions.options] quality = {type = "int", default = 90}',
                )
            else:
                _check_fields(c, options, f"{where}.options")
        if "streaming" in conv:
            c.typed(conv["streaming"], bool, f"{where}.streaming")
        if "preserves" in conv:
            c.str_list(conv["preserves"], f"{where}.preserves", NAME_RE)


def _check_config(c: _Checker, config: Any) -> None:
    if config is None:
        return
    if not c.typed(config, dict, "tool.xfc.config"):
        return
    c.unknown_keys(config, {"schema-version", "fields"}, "tool.xfc.config")
    sv = config.get("schema-version")
    if not isinstance(sv, int) or isinstance(sv, bool) or sv < 1:
        c.error("tool.xfc.config.schema-version", "must be an integer >= 1")
    _check_fields(c, config.get("fields", {}), "tool.xfc.config.fields")


def _check_fields(c: _Checker, fields: Any, where_base: str) -> None:
    """Field specs, shared by config fields and conversion options."""
    if not c.typed(fields, dict, where_base):
        return
    for key, spec in fields.items():
        where = f"{where_base}.{key}"
        if not FIELD_NAME_RE.match(key):
            c.error(where, "field names must be snake_case")
        if not c.typed(spec, dict, where):
            continue
        c.unknown_keys(spec, set(FIELD_KEYS), where)
        typ = spec.get("type")
        if typ not in FIELD_TYPES:
            c.error(f"{where}.type", f"must be one of {', '.join(FIELD_TYPES)}")
            continue
        if "label" not in spec:
            c.warn(f"{where}.label", "missing; shown to users")
        if typ == "enum" and not c.str_list(spec.get("choices"), f"{where}.choices"):
            c.error(f"{where}.choices", "enum fields need a non-empty list of choices")
            continue
        for bound in ("min", "max"):
            if bound in spec:
                if typ not in ("int", "float"):
                    c.error(f"{where}.{bound}", "only for int and float fields")
                else:
                    c.typed(spec[bound], (int, float), f"{where}.{bound}")
        if "default" not in spec:
            c.error(f"{where}.default", "missing")
            continue
        try:
            Schema.from_specs({key: spec})
        except SchemaError as e:
            c.error(f"{where}.default", e.problems.get(key, str(e)).removeprefix("default: "))
        except TypeError as e:  # e.g. a non-numeric min compared to the default
            c.error(where, str(e))


# --------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """``python -m xfc_core.manifest validate [PATH] [--repo NAME] [--json]`` (used by CI)."""
    parser = argparse.ArgumentParser(prog="python -m xfc_core.manifest")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("validate", help="validate a module's pyproject.toml")
    p.add_argument("path", nargs="?", default=".", type=Path)
    p.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "").rpartition("/")[2] or None,
        help="repo name to check the id against (default: from $GITHUB_REPOSITORY)",
    )
    p.add_argument("--json", action="store_true", help="print problems as JSON")
    args = parser.parse_args(argv)

    problems = validate(args.path, repo_name=args.repo)
    errors = sum(p.level == "error" for p in problems)
    if args.json:
        print(json.dumps([p.__dict__ for p in problems], indent=2))
        return 1 if errors else 0
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    for prob in problems:
        print(prob)
        if in_actions:
            print(f"::{prob.level} file=pyproject.toml,title={prob.where}::{prob.message}")
    print(f"{errors} error(s), {len(problems) - errors} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
