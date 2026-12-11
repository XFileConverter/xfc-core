"""Secret values for settings declared with ``secret = true``.

Such a setting should hold a **reference** rather than the secret itself, so the module's config
file (``config/<module-id>.toml``) never contains it:

=====================  ============================================================
``secret:NAME``        ``[tokens] NAME`` in ``config/secrets.toml`` (mode 0600;
                       ``xfc modules secret set NAME`` writes it)
``env:NAME``           the environment variable ``NAME``
``file:PATH``          the first line of a file (relative paths: from the root)
``keyring:NAME``       the system keyring (service ``xfc``), if the optional
                       ``keyring`` package is importable
=====================  ============================================================

A module reads the resolved value with ``self.ctx.secret("api_token")``
(``ModuleContext.secret``). A literal value in a secret setting still works (it is returned
unchanged) but is stored in plain text; ``xfc config set`` warns about that. The manager resolves
its own ``github_token`` the same way.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import sys
import tomllib

from .errors import ConfigError
from .root import Root

log = logging.getLogger("xfc.core")

REF_RE = re.compile(r"^(env|file|keyring|secret):(.+)$")
"""A secret reference: ``kind:name``."""


def is_reference(value: object) -> bool:
    """True for a string like ``secret:NAME`` / ``env:NAME`` / ``file:PATH`` / ``keyring:NAME``."""
    return isinstance(value, str) and REF_RE.match(value) is not None


def read_secrets(root: Root) -> dict[str, str]:
    """The ``[tokens]`` table of ``config/secrets.toml`` ({} if there is no file). Warns when
    the file is readable by other users (POSIX)."""
    path = root.secrets_file
    try:
        if sys.platform != "win32":
            mode = path.stat().st_mode
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                log.warning("%s is readable by other users; run: chmod 600 %s", path, path)
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"can't read {path}: {e}") from None
    tokens = data.get("tokens", {})
    if not isinstance(tokens, dict) or not all(isinstance(v, str) for v in tokens.values()):
        raise ConfigError(f"{path}: [tokens] must map names to strings")
    return tokens


def resolve(value: str, root: Root) -> str:
    """The secret a reference points to; any other string is returned unchanged.

    Raises ``ConfigError`` when a reference can't be resolved (missing variable, file, keyring
    entry or token), so a misconfigured secret never silently becomes an empty value.
    """
    m = REF_RE.match(value)
    if not m:
        return value
    kind, name = m.groups()
    result: str | None
    if kind == "env":
        result = os.environ.get(name)
        if not result:
            raise ConfigError(f"{value}: the environment variable {name} is not set")
    elif kind == "file":
        path = root.resolve(name)
        try:
            lines = path.read_text(encoding="utf-8").strip().splitlines()
        except OSError as e:
            raise ConfigError(f"{value}: can't read {path}: {e}") from None
        result = lines[0].strip() if lines else ""
    elif kind == "keyring":
        try:
            import keyring  # type: ignore[import-not-found]
        except ImportError:
            raise ConfigError(f"{value}: the optional 'keyring' package is not available") from None
        result = keyring.get_password("xfc", name)
    else:
        result = read_secrets(root).get(name)
    if not result:
        raise ConfigError(f"{value} is empty or not found")
    return result
