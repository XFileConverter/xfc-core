"""Per-module config: ``<root>/config/<module-id>.toml``, validated against the module's
``[tool.xfc.config]`` schema. Stored outside the version dirs, so it survives updates.

The file holds ``schema-version`` plus the values the user set. When a module raises its
``schema-version``, its optional hook ``migrate_config(old: dict, from_version: int) -> dict``
(a function in the module's top-level package) converts the stored values the first time the new
version loads them. Other programs that read a module's settings first let the module migrate
them in its own process (``migrate_in_module``).

``path`` settings inside the root are stored relative to it, so a moved root keeps them; loaded
settings hold absolute paths (DESIGN.md §4).
"""

from __future__ import annotations

import logging
import os
import subprocess
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import tomlw
from .errors import ConfigError, SchemaError
from .manifest import Manifest
from .root import Root, atomic_write
from .schema import Schema

log = logging.getLogger("xfc.core")

MigrateHook = Callable[[dict[str, Any], int], dict[str, Any]]
VERSION_KEY = "schema-version"


def _schema(manifest: Manifest) -> tuple[Schema, int]:
    if manifest.config is None:
        return Schema(), 1
    return manifest.config.fields, manifest.config.schema_version


def read_stored(root: Root, module_id: str) -> tuple[dict[str, Any], int | None]:
    """The raw stored values and their schema version (None if there is no file)."""
    path = root.config_file(module_id)
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}, None
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"can't read {path}: {e}") from None
    version = data.pop(VERSION_KEY, 1)
    if not isinstance(version, int) or isinstance(version, bool):
        raise ConfigError(f"{path}: {VERSION_KEY} must be an integer")
    return data, version


def load_config(
    root: Root, manifest: Manifest, migrate: MigrateHook | None = None
) -> dict[str, Any]:
    """Validated config with defaults filled in.

    Migrates (and saves) values stored by an older schema version. Without a hook, values that
    no longer validate are dropped with a warning. Unknown keys are always dropped.
    """
    schema, current = _schema(manifest)
    stored, version = read_stored(root, manifest.id)
    path = root.config_file(manifest.id)
    if version is not None and version > current:
        raise ConfigError(
            f"{path} was written by a newer version of {manifest.id} "
            f"(config schema {version}, this version knows {current})"
        )
    if version is not None and version < current:
        if migrate is not None:
            try:
                stored = dict(migrate(dict(stored), version))
            except Exception as e:
                raise ConfigError(
                    f"{manifest.id}: config migration from {version} failed: {e}"
                ) from e
        values = _validate_lenient(schema, stored, manifest.id)
        save_config(root, manifest, values)
        log.info("config of %s migrated from schema %s to %s", manifest.id, version, current)
        return _load_paths(root, schema, values)
    try:
        return _load_paths(root, schema, schema.validate(stored, allow_unknown=True))
    except SchemaError as e:
        raise ConfigError(f"{path}: {e}") from None


def needs_migration(root: Root, manifest: Manifest) -> bool:
    """True when the stored settings were written by an older config schema version."""
    _, current = _schema(manifest)
    _, version = read_stored(root, manifest.id)
    return version is not None and version < current


def migrate_in_module(root: Root, manifest: Manifest, python: Path | None = None) -> None:
    """Migrate the stored settings of another module with that module's own
    ``migrate_config`` hook, by starting it in core's ``config`` boot mode.

    A program that shows or changes the settings of other modules (``xfc config``) calls this
    before ``load_config``: it can't import their hooks itself, and migrating without the hook
    would drop the values the hook would have converted. The module must be in the snapshot of
    the calling process (``XFC_SNAPSHOT``, else the installed state). Does nothing when the
    settings are current. Raises ``ConfigError`` if the migration fails.
    """
    if not needs_migration(root, manifest):
        return
    from . import boot

    cmd = boot.command(python or root.runtime_python(), "config", manifest.ref)
    env = {**os.environ, "XFC_ROOT": str(root.path)}
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise ConfigError(
            f"{manifest.id}: migrating its settings failed"
            + (f": {detail[-1]}" if detail else f" (exit {proc.returncode})")
        )


def _validate_lenient(schema: Schema, values: Mapping[str, Any], module_id: str) -> dict[str, Any]:
    out = schema.defaults()
    for key, value in values.items():
        f = schema.fields.get(key)
        if f is None:
            log.warning("config of %s: dropped unknown setting %r", module_id, key)
        elif problem := f.check(value):
            log.warning("config of %s: dropped %s (%s)", module_id, key, problem)
        else:
            out[key] = f.coerce(value)
    return out


def _path_fields(schema: Schema) -> list[str]:
    return [name for name, f in schema.fields.items() if f.type == "path"]


def _store_path(root: Root, value: str) -> str:
    """How a ``path`` setting is stored: relative to the root when it is inside it (so the root
    stays portable), else as given. Relative values already mean "relative to the root"."""
    p = Path(value)
    if not value or not p.is_absolute():
        return value
    if not p.resolve().is_relative_to(root.path):
        return value
    return root.relative(p)


def _load_paths(root: Root, schema: Schema, values: dict[str, Any]) -> dict[str, Any]:
    """Stored ``path`` settings as absolute paths (relative ones are relative to the root)."""
    for name in _path_fields(schema):
        if values.get(name):
            values[name] = str(root.resolve(values[name]))
    return values


def save_config(root: Root, manifest: Manifest, values: Mapping[str, Any]) -> None:
    """Validate and store ``values``. Only values that differ from the default are written, so
    a changed default in a later version applies to everyone who never touched the setting.
    ``path`` values inside the root are stored relative to it."""
    schema, current = _schema(manifest)
    try:
        full = schema.validate(values)
    except SchemaError as e:
        raise ConfigError(f"{manifest.id}: {e}") from None
    for name in _path_fields(schema):
        full[name] = _store_path(root, full[name])
    defaults = schema.defaults()
    changed = {k: v for k, v in full.items() if v != defaults[k]}
    atomic_write(root.config_file(manifest.id), tomlw.dumps({VERSION_KEY: current, **changed}))


def _load_current(root: Root, manifest: Manifest) -> dict[str, Any]:
    """``load_config`` for programs that can't import the module's ``migrate_config`` hook:
    refuses settings that still need migrating, instead of migrating them without the hook
    (which would drop the values the hook would have converted)."""
    if needs_migration(root, manifest):
        raise ConfigError(
            f"the settings of {manifest.id} were stored by an older config schema; "
            "migrate them in the module first (xfc_core.config.migrate_in_module)"
        )
    return load_config(root, manifest)


def set_value(root: Root, manifest: Manifest, key: str, text: str) -> Any:
    """``xfc config set <module> <key> <text>``: parse, validate, store. Returns the value.
    A relative ``path`` is taken relative to the current working directory (the one the user
    typed it in); it is stored relative to the root when it is inside it."""
    schema, _ = _schema(manifest)
    try:
        value = schema.parse(key, text)
    except SchemaError as e:
        raise ConfigError(f"{manifest.id}: {e}") from None
    if schema.fields[key].type == "path" and value:
        value = str(Path(value).absolute())
    values = _load_current(root, manifest)
    values[key] = value
    save_config(root, manifest, values)
    return value


def reset_value(root: Root, manifest: Manifest, key: str | None = None) -> None:
    """Back to the default: one key, or all of them."""
    schema, _ = _schema(manifest)
    if key is not None and key not in schema:
        raise ConfigError(f"{manifest.id}: unknown setting {key!r}")
    values = _load_current(root, manifest)
    if key is None:
        values = schema.defaults()
    else:
        values[key] = schema.fields[key].default
    save_config(root, manifest, values)
