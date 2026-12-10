"""Module versions and version specifiers.

XFC module versions are ``MAJOR.MINOR.PATCH`` with an optional pre-release suffix ``aN``, ``bN``
or ``rcN`` (the PEP 440 spelling of SemVer). Specifiers are comma-separated clauses with the
operators ``== != <= >= < > ~=``; ``==`` and ``!=`` also accept a ``.*`` prefix match.

This is deliberately much smaller than PEP 440: Python packages are resolved by uv, never here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

from .errors import VersionError

VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:(a|b|rc)(0|[1-9]\d*))?$")
_CLAUSE_RE = re.compile(r"^\s*(==|!=|<=|>=|<|>|~=)\s*(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(\.\*)?\s*$")
_PRE_ORDER = {"a": 0, "b": 1, "rc": 2}


@total_ordering
@dataclass(frozen=True)
class Version:
    """A parsed module version. Ordering: ``1.0.0a1 < 1.0.0b1 < 1.0.0rc1 < 1.0.0``."""

    major: int
    minor: int
    patch: int
    pre: tuple[str, int] | None = None

    @classmethod
    def parse(cls, text: str) -> Version:
        m = VERSION_RE.match(text.strip()) if isinstance(text, str) else None
        if not m:
            raise VersionError(f"{text!r} is not a version like 1.2.3 or 1.2.3rc1")
        pre = (m.group(4), int(m.group(5))) if m.group(4) else None
        return cls(int(m.group(1)), int(m.group(2)), int(m.group(3)), pre)

    @property
    def release(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    @property
    def is_prerelease(self) -> bool:
        return self.pre is not None

    def _key(self) -> tuple:
        # a final release sorts after all of its pre-releases
        pre = (_PRE_ORDER[self.pre[0]], self.pre[1]) if self.pre else (3, 0)
        return (*self.release, *pre)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() < other._key()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return base + (f"{self.pre[0]}{self.pre[1]}" if self.pre else "")


def _pad(parts: tuple[int, ...], n: int = 3) -> tuple[int, ...]:
    return parts + (0,) * (n - len(parts)) if len(parts) < n else parts


@dataclass(frozen=True)
class _Clause:
    op: str
    release: tuple[int, ...]  # as written (1, 2) for "1.2"
    pre: tuple[str, int] | None
    wildcard: bool

    def version(self) -> Version:
        r = _pad(self.release)
        return Version(r[0], r[1], r[2], self.pre)

    def matches(self, v: Version) -> bool:
        if self.wildcard:  # ==1.2.* / !=1.2.*
            hit = v.release[: len(self.release)] == self.release
            return hit if self.op == "==" else not hit
        bound = self.version()
        match self.op:
            case "==":
                return v == bound
            case "!=":
                return v != bound
            case "<=":
                return v <= bound
            case ">=":
                return v >= bound
            case "<":
                # "<2" excludes 2.0.0a1 (PEP 440: pre-releases of the bound are excluded)
                if v < bound and bound.pre is None and v.release == bound.release:
                    return False
                return v < bound
            case ">":
                return v > bound
            case "~=":
                # ~=1.2 → >=1.2,<2 ; ~=1.2.3 → >=1.2.3,<1.3
                if v < bound:
                    return False
                prefix = self.release[:-1]
                return v.release[: len(prefix)] == prefix
        raise AssertionError(self.op)  # pragma: no cover

    def __str__(self) -> str:
        text = ".".join(map(str, self.release))
        if self.pre:
            text += f"{self.pre[0]}{self.pre[1]}"
        return f"{self.op}{text}{'.*' if self.wildcard else ''}"


class SpecifierSet:
    """A set of version clauses that must all match, e.g. ``">=1.2,<2"``.

    An empty string matches every version.
    """

    def __init__(self, text: str = "") -> None:
        self._text = text
        self._clauses: list[_Clause] = []
        if not isinstance(text, str):
            raise VersionError(f"version specifier must be a string, got {type(text).__name__}")
        if not text.strip():
            return
        for part in text.split(","):
            m = _CLAUSE_RE.match(part)
            if not m:
                raise VersionError(f'invalid version specifier {text!r} (e.g. ">=1.2,<2")')
            op, release_text, pre_kind, pre_num, wildcard = m.groups()
            release = tuple(int(x) for x in release_text.split("."))
            if len(release) > 3:
                raise VersionError(f"{part.strip()!r}: at most MAJOR.MINOR.PATCH")
            if wildcard and (op not in ("==", "!=") or pre_kind):
                raise VersionError(f"{part.strip()!r}: '.*' only works with == and !=")
            if op == "~=" and len(release) < 2:
                raise VersionError(f"{part.strip()!r}: ~= needs at least MAJOR.MINOR")
            pre = (pre_kind, int(pre_num)) if pre_kind else None
            self._clauses.append(_Clause(op, release, pre, bool(wildcard)))

    def contains(self, version: Version | str, prereleases: bool = False) -> bool:
        """True if ``version`` satisfies every clause.

        Like PEP 440, a pre-release only matches when ``prereleases`` is true or a clause itself
        names a pre-release.
        """
        v = Version.parse(version) if isinstance(version, str) else version
        if v.is_prerelease and not prereleases and not any(c.pre for c in self._clauses):
            return False
        return all(c.matches(v) for c in self._clauses)

    def __contains__(self, version: Version | str) -> bool:
        return self.contains(version)

    def __str__(self) -> str:
        return ",".join(map(str, self._clauses))

    def __repr__(self) -> str:
        return f"SpecifierSet({str(self)!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, SpecifierSet) and str(self) == str(other)

    def __hash__(self) -> int:
        return hash(str(self))
