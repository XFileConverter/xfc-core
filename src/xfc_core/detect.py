"""Format detection: magic bytes first, then the file extension. See DESIGN.md §5.2."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import DetectionError
from .formats import Catalog, Format


@dataclass(frozen=True)
class Detection:
    """A detected format: its id, how it was found (``magic``, ``extension`` or ``hint``) and every
    plausible candidate, best first.
    """

    format: str
    method: str  # "magic" | "extension" | "hint"
    candidates: tuple[str, ...] = ()  # every plausible format, best first

    def __str__(self) -> str:
        return f"{self.format} (by {self.method})"


def _extensions(name: str) -> list[str]:
    """Candidate extensions of a file name, longest first: a.tar.gz → ["tar.gz", "gz"]."""
    parts = name.lower().split(".")[1:]
    return [".".join(parts[i:]) for i in range(len(parts))]


def detect(path: Path, catalog: Catalog, hint: str | None = None) -> Detection:
    """Detect the format of the file at ``path``. ``hint`` (e.g. from ``--from``) wins."""
    path = Path(path)
    try:
        # opened even with a hint: a missing or unreadable input is reported here, clearly
        with path.open("rb") as f:
            if hint is not None:
                return _from_hint(hint, catalog)
            head = f.read(max(catalog.head_size, 1))  # 1: tell an empty file from no magic
    except OSError as e:
        raise DetectionError(f"can't read {path}: {e.strerror or e}") from None
    return detect_bytes(head, path.name, catalog)


def _from_hint(hint: str, catalog: Catalog) -> Detection:
    fmt = catalog.find(hint)
    if fmt.internal:
        raise DetectionError(f"{fmt.id} is an internal format; files are never in it")
    return Detection(fmt.id, "hint", (fmt.id,))


def detect_bytes(head: bytes, name: str | None, catalog: Catalog) -> Detection:
    """Detect from the first bytes of a file and (optionally) its name."""
    exts = _extensions(name) if name else []

    def ext_rank(f: Format) -> int:
        # 0 = the longest extension matched, larger = weaker, len(exts) = no match
        return next((i for i, e in enumerate(exts) if e in f.extensions), len(exts))

    # 1. magic
    scored: list[tuple[int, Format]] = []
    for f in catalog.formats.values():
        if f.internal or not f.magic:
            continue
        best = max((s.fixed for s in f.magic if s.matches(head)), default=0)
        if best:
            scored.append((best, f))
    if scored:
        # most fixed bytes; then the extension; then the more general format (a docx that
        # declares only the zip signature must not capture every .zip); then id
        scored.sort(key=lambda t: (-t[0], ext_rank(t[1]), catalog.depth(t[1].id), t[1].id))
        ids = tuple(f.id for _, f in scored)
        return Detection(ids[0], "magic", ids)

    # 2. extension
    found: list[Format] = []
    for e in exts:
        found.extend(f for f in catalog.by_extension(e) if not f.internal and f not in found)
    if found:
        # a format that declares magic didn't match it, so prefer those without magic
        found.sort(key=lambda f: (ext_rank(f), bool(f.magic), f.id))
        ids = tuple(f.id for f in found)
        return Detection(ids[0], "extension", ids)

    what = f"{name!r}" if name else "the input"
    if not head:
        raise DetectionError(f"can't detect the format of {what}: it is empty")
    raise DetectionError(
        f"can't detect the format of {what}: no installed module recognizes it "
        "(pass the format explicitly if you know it)"
    )
