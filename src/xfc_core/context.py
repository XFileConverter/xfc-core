"""``ModuleContext``: what a module gets from core at runtime."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .config import MigrateHook, load_config
from .manifest import Manifest
from .root import Root


@dataclass
class ModuleContext:
    """What core gives a module at runtime: converters get it as ``self.ctx``.

    ``root`` is the installation, ``manifest`` the module's parsed manifest, ``migrate`` its
    ``migrate_config`` hook (if any). Settings, folders and the logger are created on first use.
    """

    root: Root
    manifest: Manifest
    migrate: MigrateHook | None = None

    @property
    def module_id(self) -> str:
        return self.manifest.id

    @property
    def version(self) -> str:
        return str(self.manifest.version)

    @cached_property
    def config(self) -> Mapping[str, Any]:
        """The module's validated config (read-only; defaults filled in)."""
        return MappingProxyType(load_config(self.root, self.manifest, self.migrate))

    def secret(self, key: str) -> str | None:
        """The value of the setting ``key`` with a secret reference (``secret:NAME``,
        ``env:NAME``, ``file:PATH``, ``keyring:NAME``) resolved; see ``xfc_core.secrets``.
        None when the setting is empty. Raises ``ConfigError`` if a reference can't be
        resolved or the module has no such setting."""
        from .errors import ConfigError
        from .secrets import resolve

        if key not in self.config:
            raise ConfigError(f"{self.module_id} has no setting {key!r}")
        value = self.config[key]
        if value in (None, ""):
            return None
        return resolve(str(value), self.root)

    @cached_property
    def data_dir(self) -> Path:
        """Persistent data that survives updates (created on first use)."""
        d = self.root.data_dir(self.module_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    @cached_property
    def cache_dir(self) -> Path:
        """Disposable data (created on first use)."""
        d = self.root.cache_dir(self.module_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    @cached_property
    def log(self) -> logging.Logger:
        return logging.getLogger(f"xfc.{self.module_id}")
