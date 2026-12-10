"""Per-module config: ``<root>/config/<module-id>.toml``, validated against the module's
``[tool.xfc.config]`` schema. Stored outside the version dirs, so it survives updates.

The file holds ``schema-version`` plus the values the user set. When a module raises its
``schema-version``, its optional hook ``migrate_config(old: dict, from_version: int) -> dict``
(a function in the module's top-level package) converts the stored values the first time the new
version loads them.
"""

from __future__ import annotations

import logging
import tomllib
from collections.abc import Callable, Mapping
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
        return values
    try:
        return schema.validate(stored, allow_unknown=True)
    except SchemaError as e:
        raise ConfigError(f"{path}: {e}") from None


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


def save_config(root: Root, manifest: Manifest, values: Mapping[str, Any]) -> None:
    """Validate and store ``values``. Only values that differ from the default are written, so
    a changed default in a later version applies to everyone who never touched the setting."""
    schema, current = _schema(manifest)
    try:
        full = schema.validate(values)
    except SchemaError as e:
        raise ConfigError(f"{manifest.id}: {e}") from None
    defaults = schema.defaults()
    changed = {k: v for k, v in full.items() if v != defaults[k]}
    atomic_write(root.config_file(manifest.id), tomlw.dumps({VERSION_KEY: current, **changed}))


def set_value(root: Root, manifest: Manifest, key: str, text: str) -> Any:
    """``xfc config set <module> <key> <text>``: parse, validate, store. Returns the value."""
    schema, _ = _schema(manifest)
    try:
        value = schema.parse(key, text)
    except SchemaError as e:
        raise ConfigError(f"{manifest.id}: {e}") from None
    values = load_config(root, manifest)
    values[key] = value
    save_config(root, manifest, values)
    return value


def reset_value(root: Root, manifest: Manifest, key: str | None = None) -> None:
    """Back to the default: one key, or all of them."""
    schema, _ = _schema(manifest)
    if key is not None and key not in schema:
        raise ConfigError(f"{manifest.id}: unknown setting {key!r}")
    values = load_config(root, manifest)
    if key is None:
        values = schema.defaults()
    else:
        values[key] = schema.fields[key].default
    save_config(root, manifest, values)
