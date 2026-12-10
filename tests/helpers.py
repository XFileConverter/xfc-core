"""Builders for manifests used across the tests."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

from xfc_core import tomlw
from xfc_core.manifest import Manifest, expected_names, kind_of_id
from xfc_core.root import Root


def make_manifest(module_id: str, **kw: Any) -> Manifest:
    return Manifest.from_dict(manifest_data(module_id, **kw))


def manifest_data(
    module_id: str,
    *,
    version: str = "1.0.0",
    formats: list[dict[str, Any]] | None = None,
    conversions: list[dict[str, Any]] | None = None,
    requires: dict[str, str] | None = None,
    config: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    kind = kind_of_id(module_id)
    assert kind, module_id
    repo, package = expected_names(kind, module_id)  # type: ignore[misc]
    reqs = {"xfc.core": ">=0"} if kind != "core" else {}
    for conv in conversions or []:
        for fid in (*conv["from"], *conv["to"]):
            if fid.startswith("xfc/"):
                reqs["fmt." + fid[4:]] = ">=1"
    reqs.update(requires or {})
    xfc: dict[str, Any] = {
        "schema": 1,
        "id": module_id,
        "kind": kind,
        "platforms": ["linux", "macos", "windows"],
        "requires": reqs,
        "formats": formats or [],
        "conversions": conversions or [],
    }
    if kind == "converter":
        xfc["converter"] = {"entry": f"{package}.plugin:Plugin"}
    if config is not None:
        xfc["config"] = config
    xfc.update(extra or {})
    data = {
        "project": {
            "name": repo,
            "version": version,
            "description": "test module",
            "requires-python": ">=3.13",
        },
        "tool": {"xfc": xfc},
    }
    return data


def install(
    root: Root,
    data: dict[str, Any],
    *,
    files: dict[str, str] | None = None,
    link: Path | None = None,
) -> Path:
    """Write a module into ``root`` (or, with ``link``, into that directory as a linked
    checkout) and register it as active in installed.json. ``files`` are written relative to
    the package dir. Returns the module dir."""
    module_id = data["tool"]["xfc"]["id"]
    version = data["project"]["version"]
    package = data["project"]["name"].replace("-", "_")
    directory = link if link is not None else root.module_dir(module_id, version)
    pkg = directory / "src" / package
    pkg.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(tomlw.dumps(data))
    (pkg / "__init__.py").write_text("")
    for name, text in (files or {}).items():
        target = pkg / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text))
    installed = root.installed_file
    state: dict[str, Any] = {"schema": 1, "modules": {}}
    if installed.exists():
        state = json.loads(installed.read_text())
    active: dict[str, Any] = {"version": version, "source": "registry:test"}
    if link is not None:
        active = {"version": version, "source": "path", "path": root.relative(link)}
    state["modules"][module_id] = {"active": active, "staged": None}
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_text(json.dumps(state))
    return directory


def fmt(fid: str, *exts: str, magic: str | list[str] | None = None, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"id": fid, **kw}
    if exts:
        d["extensions"] = list(exts)
    if magic is not None:
        sigs = [magic] if isinstance(magic, str) else magic
        d["magic"] = [{"offset": 0, "hex": s} if isinstance(s, str) else s for s in sigs]
    return d


def internal(fid: str, **kw: Any) -> dict[str, Any]:
    return {"id": fid, "internal": True, "version": 1, **kw}


def conv(src: list[str] | str, dst: list[str] | str, cost: float = 1, **kw: Any) -> dict[str, Any]:
    return {
        "from": [src] if isinstance(src, str) else src,
        "to": [dst] if isinstance(dst, str) else dst,
        "cost": cost,
        **kw,
    }
