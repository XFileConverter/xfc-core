"""Declarative typed fields, shared by per-job options and per-module config.

A field spec is a TOML table such as
``quality = {type = "int", default = 90, min = 1, max = 100, label = "Quality"}``.
Entry points render a ``Schema`` generically (CLI flags, forms) without knowing the module.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import SchemaError

TYPES = ("str", "path", "int", "float", "bool", "enum")
FIELD_KEYS = frozenset({"type", "default", "label", "help", "min", "max", "choices", "secret"})
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _type_ok(typ: str, value: Any) -> bool:
    if isinstance(value, bool):
        return typ == "bool"
    match typ:
        case "str" | "path" | "enum":
            return isinstance(value, str)
        case "int":
            return isinstance(value, int)
        case "float":
            return isinstance(value, (int, float))
        case "bool":
            return False
    return False


@dataclass(frozen=True)
class Field:
    """One option or setting field: ``type`` (str, path, int, float, bool, enum), ``default``,
    display ``label``/``help``, bounds, enum ``choices``, and ``secret`` (masked in display).
    """

    name: str
    type: str
    default: Any
    label: str = ""
    help: str = ""
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = ()
    secret: bool = False

    @classmethod
    def from_spec(cls, name: str, spec: Mapping[str, Any]) -> Field:
        """Build a field from its TOML table. Raises ``SchemaError`` on an invalid spec (the
        manifest validator reports the same problems with locations first)."""
        typ = spec.get("type")
        if typ not in TYPES:
            raise SchemaError({name: f"type must be one of {', '.join(TYPES)}"})
        if "default" not in spec:
            raise SchemaError({name: "missing default"})
        f = cls(
            name=name,
            type=typ,
            default=spec["default"],
            label=str(spec.get("label", "")),
            help=str(spec.get("help", "")),
            min=spec.get("min"),
            max=spec.get("max"),
            choices=tuple(spec.get("choices", ())),
            secret=bool(spec.get("secret", False)),
        )
        if typ == "enum" and not f.choices:
            raise SchemaError({name: "enum fields need choices"})
        problem = f.check(f.default)
        if problem:
            raise SchemaError({name: f"default: {problem}"})
        return f

    def check(self, value: Any) -> str | None:
        """Return a problem description, or None if ``value`` is valid."""
        if not _type_ok(self.type, value):
            return f"expected {self.type}, got {type(value).__name__}"
        if self.type == "enum" and value not in self.choices:
            return f"must be one of {', '.join(self.choices)}"
        if self.type in ("int", "float"):
            if not math.isfinite(value):
                return "must be a finite number"
            if self.min is not None and value < self.min:
                return f"must be >= {self.min}"
            if self.max is not None and value > self.max:
                return f"must be <= {self.max}"
        return None

    def coerce(self, value: Any) -> Any:
        """Normalize an already-typed value (ints for float fields become floats)."""
        if self.type == "float" and isinstance(value, int) and not isinstance(value, bool):
            return float(value)
        return value

    def parse(self, text: str) -> Any:
        """Parse a value typed by a user (``--opt quality=80``, ``xfc config set``)."""
        t = text.strip()
        try:
            match self.type:
                case "int":
                    value: Any = int(t)
                case "float":
                    value = float(t)
                case "bool":
                    if t.lower() in _TRUE:
                        value = True
                    elif t.lower() in _FALSE:
                        value = False
                    else:
                        raise ValueError
                case _:
                    value = text
        except ValueError:
            raise SchemaError({self.name: f"{text!r} is not a valid {self.type}"}) from None
        problem = self.check(value)
        if problem:
            raise SchemaError({self.name: problem})
        return self.coerce(value)

    def describe(self) -> dict[str, Any]:
        """The field as a JSON-compatible dict (for UIs and ``xfc routes``)."""
        out: dict[str, Any] = {"name": self.name, "type": self.type, "default": self.default}
        for key in ("label", "help", "min", "max"):
            if getattr(self, key) not in ("", None):
                out[key] = getattr(self, key)
        if self.choices:
            out["choices"] = list(self.choices)
        if self.secret:
            out["secret"] = True
        return out


@dataclass(frozen=True)
class Schema:
    """A set of fields: the options of a conversion or the settings of a module."""

    fields: Mapping[str, Field] = field(default_factory=dict)

    @classmethod
    def from_specs(cls, specs: Mapping[str, Mapping[str, Any]] | None) -> Schema:
        """Build from the manifest's field tables (``{name: {type, default, …}}``)."""
        return cls({name: Field.from_spec(name, spec) for name, spec in (specs or {}).items()})

    def __contains__(self, name: object) -> bool:
        return name in self.fields

    def __bool__(self) -> bool:
        return bool(self.fields)

    def defaults(self) -> dict[str, Any]:
        """``{name: default}`` of every field."""
        return {name: f.default for name, f in self.fields.items()}

    def validate(self, values: Mapping[str, Any], *, allow_unknown: bool = False) -> dict[str, Any]:
        """Check typed values, fill in defaults. Unknown keys are an error unless
        ``allow_unknown`` (then they are dropped)."""
        problems: dict[str, str] = {}
        out = self.defaults()
        for key, value in values.items():
            f = self.fields.get(key)
            if f is None:
                if not allow_unknown:
                    problems[key] = "unknown setting"
                continue
            problem = f.check(value)
            if problem:
                problems[key] = problem
            else:
                out[key] = f.coerce(value)
        if problems:
            raise SchemaError(problems)
        return out

    def parse(self, key: str, text: str) -> Any:
        """Parse the text a user typed for field ``key`` (``SchemaError`` if invalid or unknown)."""
        f = self.fields.get(key)
        if f is None:
            raise SchemaError({key: "unknown setting"})
        return f.parse(text)

    def describe(self) -> list[dict[str, Any]]:
        """Every field as ``Field.describe()``, in declaration order."""
        return [f.describe() for f in self.fields.values()]

    def redact(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """Copy of ``values`` with secret fields masked, for logs and display. References
        (``secret:NAME``, ``env:NAME``…) are shown: they aren't secret themselves."""
        from .secrets import is_reference

        return {
            k: (
                "***" if (f := self.fields.get(k)) and f.secret and v and not is_reference(v) else v
            )
            for k, v in values.items()
        }
