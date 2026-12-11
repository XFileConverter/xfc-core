"""The format catalog: every format declaration of the active modules, merged.

Formats are identified by MIME type (``image/png``) or, for internal formats, ``xfc/<name>``.
No central list exists: each module declares what it uses and the catalog merges the
declarations deterministically (modules in id order). See DESIGN.md §5.1.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

from .errors import UnknownFormatError
from .manifest import FormatDecl, Manifest, Signature

MAX_HEAD = 64 * 1024
"""Detection never reads more than this many bytes of a file."""


@dataclass(frozen=True)
class Format:
    """A format as the catalog knows it: the declarations of every module merged (extensions,
    signatures and aliases are combined; ``declared_by`` lists the modules).
    """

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
    declared_by: tuple[str, ...] = ()  # module ids, in merge order

    @property
    def display(self) -> str:
        return self.label or self.id


@dataclass(frozen=True)
class CatalogWarning:
    """A conflict found while merging format declarations (e.g. different labels or parents)."""

    format: str
    message: str

    def __str__(self) -> str:
        return f"{self.format}: {self.message}"


def _union(a: tuple, b: Iterable) -> tuple:
    return a + tuple(x for x in b if x not in a)


@dataclass
class Catalog:
    """All formats known in a set of modules, with alias resolution and lookup by extension. Built
    with ``Catalog.build(manifests)``.
    """

    formats: dict[str, Format] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)  # alias -> canonical id
    warnings: list[CatalogWarning] = field(default_factory=list)

    # ---- building -----------------------------------------------------------------------

    @classmethod
    def build(cls, manifests: Iterable[Manifest]) -> Catalog:
        """Merge the ``[[tool.xfc.formats]]`` declarations of ``manifests`` (conflicts become
        ``warnings``).
        """
        cat = cls()
        ordered = sorted(manifests, key=lambda m: m.id)
        for m in ordered:
            for decl in m.formats:
                cat._merge(m, decl)
        # formats only referenced by conversions get a bare entry
        for m in ordered:
            for conv in m.conversions:
                for fid in (*conv.sources, *conv.targets):
                    if fid not in cat.formats:
                        internal = fid.startswith("xfc/")
                        cat.formats[fid] = Format(fid, internal=internal, declared_by=())
        cat._resolve_aliases()
        cat._check_parents()
        return cat

    def _warn(self, fid: str, message: str) -> None:
        self.warnings.append(CatalogWarning(fid, message))

    def _merge(self, m: Manifest, d: FormatDecl) -> None:
        if d.internal and m.kind != "format":
            self._warn(
                d.id, f"{m.id} declares an internal format but is not a format module; ignored"
            )
            return
        old = self.formats.get(d.id)
        if old is None:
            self.formats[d.id] = Format(
                id=d.id,
                label=d.label,
                category=d.category,
                extensions=tuple(e.lower() for e in d.extensions),
                magic=d.magic,
                aliases=d.aliases,
                parent=d.parent,
                internal=d.internal,
                version=d.version,
                streaming=d.streaming,
                features=d.features,
                api=d.api,
                declared_by=(m.id,),
            )
            return
        if d.internal or old.internal:
            owner = old.declared_by[0] if old.declared_by else "?"
            self._warn(d.id, f"internal format already defined by {owner}; {m.id}'s ignored")
            return
        label = d.label if len(d.label) > len(old.label) else old.label
        category, parent = old.category, old.parent
        if d.category and old.category and d.category != old.category:
            self._warn(d.id, f"{m.id} says category {d.category!r}, kept {old.category!r}")
        category = category or d.category
        if d.parent and old.parent and d.parent != old.parent:
            self._warn(d.id, f"{m.id} says parent {d.parent!r}, kept {old.parent!r}")
        parent = parent or d.parent
        self.formats[d.id] = replace(
            old,
            label=label,
            category=category,
            parent=parent,
            extensions=_union(old.extensions, (e.lower() for e in d.extensions)),
            magic=_union(old.magic, d.magic),
            aliases=_union(old.aliases, d.aliases),
            features=_union(old.features, d.features),
            streaming=old.streaming or d.streaming,
            declared_by=(*old.declared_by, m.id),
        )

    def _resolve_aliases(self) -> None:
        for fmt in self.formats.values():
            for alias in fmt.aliases:
                if alias in self.formats:
                    self._warn(alias, f"is a format of its own; not used as an alias of {fmt.id}")
                elif alias in self.aliases and self.aliases[alias] != fmt.id:
                    self._warn(
                        alias, f"alias of both {self.aliases[alias]} and {fmt.id}; kept the first"
                    )
                else:
                    self.aliases[alias] = fmt.id

    def _check_parents(self) -> None:
        for fmt in list(self.formats.values()):
            if fmt.parent is None:
                continue
            parent = self.resolve(fmt.parent, strict=False)
            if parent is None:
                # an unknown parent still counts: create a bare entry for it
                self.formats[fmt.parent] = Format(fmt.parent)
                continue
            if parent != fmt.parent:
                self.formats[fmt.id] = replace(fmt, parent=parent)
        for fid in list(self.formats):
            seen = {fid}
            cur = self.formats[fid].parent
            while cur is not None:
                if cur in seen:
                    self._warn(fid, "parent chain has a cycle; parent link dropped")
                    self.formats[fid] = replace(self.formats[fid], parent=None)
                    break
                seen.add(cur)
                cur = self.formats[cur].parent if cur in self.formats else None

    # ---- lookups ------------------------------------------------------------------------

    def resolve(self, id_or_alias: str, strict: bool = True) -> str | None:
        """Canonical id for a format id or alias (case-insensitive)."""
        key = id_or_alias.strip().lower()
        if key in self.formats:
            return key
        if key in self.aliases:
            return self.aliases[key]
        if strict:
            raise UnknownFormatError(f"unknown format {id_or_alias!r}")
        return None

    def get(self, id_or_alias: str) -> Format:
        """The format for an id or alias; ``KeyError`` if unknown."""
        return self.formats[self.resolve(id_or_alias)]  # type: ignore[index]

    def find(self, text: str) -> Format:
        """Look up a format the way users type it: id, alias, or extension (``png``, ``.png``)."""
        fid = self.resolve(text, strict=False)
        if fid is not None:
            return self.formats[fid]
        found = [f for f in self.by_extension(text) if not f.internal]
        if len(found) == 1:
            return found[0]
        if found:
            ids = ", ".join(f.id for f in found)
            raise UnknownFormatError(f"{text!r} is ambiguous: {ids}; use a format id")
        raise UnknownFormatError(f"unknown format {text!r}")

    def __contains__(self, id_or_alias: object) -> bool:
        return isinstance(id_or_alias, str) and self.resolve(id_or_alias, strict=False) is not None

    def __iter__(self) -> Iterator[Format]:
        return iter(sorted(self.formats.values(), key=lambda f: f.id))

    def __len__(self) -> int:
        return len(self.formats)

    def by_extension(self, ext: str) -> list[Format]:
        """Formats that use the extension (with or without dot, any case), sorted by id."""
        e = ext.strip().lower().lstrip(".")
        return sorted((f for f in self.formats.values() if e in f.extensions), key=lambda f: f.id)

    def ancestors(self, fid: str) -> list[str]:
        """Parent chain of a format, nearest first (cycles were removed at build time)."""
        out = []
        cur = self.formats[fid].parent if fid in self.formats else None
        while cur is not None and cur not in out:
            out.append(cur)
            cur = self.formats[cur].parent if cur in self.formats else None
        return out

    def is_a(self, fid: str, other: str) -> bool:
        """True if ``fid`` is ``other`` or one of its descendants."""
        return fid == other or other in self.ancestors(fid)

    def depth(self, fid: str) -> int:
        """Number of ancestors (``parent`` chain): more specific formats are deeper."""
        return len(self.ancestors(fid))

    @property
    def head_size(self) -> int:
        """Bytes of a file detection needs to read."""
        ends = [s.end for f in self.formats.values() for s in f.magic]
        return min(max(ends, default=0), MAX_HEAD)
