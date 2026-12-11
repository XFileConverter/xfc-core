"""Import an object named ``"package.module:Attribute"`` (manifest references)."""

from __future__ import annotations

import importlib
from typing import Any


def import_object(ref: str) -> Any:
    """Import ``package.module:Attribute`` (dotted attributes allowed). ``ValueError`` for a
    malformed reference; import errors propagate.
    """
    module_name, _, attr = ref.partition(":")
    if not module_name or not attr:
        raise ValueError(f'{ref!r} is not "package.module:Attribute"')
    obj: Any = importlib.import_module(module_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj
