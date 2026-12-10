"""Builders for manifests used across the tests."""

from __future__ import annotations

from typing import Any

from xfc_core.manifest import Manifest, expected_names, kind_of_id


def make_manifest(
    module_id: str,
    *,
    version: str = "1.0.0",
    formats: list[dict[str, Any]] | None = None,
    conversions: list[dict[str, Any]] | None = None,
    requires: dict[str, str] | None = None,
    config: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> Manifest:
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
    return Manifest.from_dict(data)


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
