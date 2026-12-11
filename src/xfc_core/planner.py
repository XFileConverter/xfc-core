"""The conversion graph and route planning. See DESIGN.md §5.3.

Nodes are format ids; every ``from × to`` pair of a declared conversion is an edge weighted by
its ``cost``. Internal formats (``xfc/…``) may only appear between hops. A file also counts as
each of its ancestors ("is-a"), so a geo+json file can use a JSON converter at no extra cost.
"""

from __future__ import annotations

import heapq
import itertools
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from .errors import NoRouteError
from .formats import Catalog
from .manifest import Manifest
from .schema import Schema

MAX_HOPS = 8


@dataclass(frozen=True)
class Edge:
    """One declared conversion ``source → target`` of a module (from a ``[[tool.xfc.conversions]]``
    entry, by index), with its cost and option schema.
    """

    module: str
    version: str
    conversion: int  # index of the [[tool.xfc.conversions]] entry
    source: str
    target: str
    cost: float
    options: Schema = field(default_factory=Schema, compare=False, hash=False)

    def __str__(self) -> str:
        return f"{self.source} → {self.target} [{self.module}]"


Step = Edge
"""A step of a route is the edge it uses."""


@dataclass(frozen=True)
class Run:
    """Consecutive steps served by the same module: one worker request (fused)."""

    module: str
    version: str
    steps: tuple[Step, ...]

    @property
    def source(self) -> str:
        return self.steps[0].source

    @property
    def target(self) -> str:
        return self.steps[-1].target


@dataclass(frozen=True)
class Route:
    """A planned conversion: the steps from the detected ``source`` to ``target`` and their total
    cost. ``runs`` groups consecutive steps of one module (they run fused in one worker).
    """

    source: str  # the format of the input file (as detected)
    target: str  # the format asked for
    steps: tuple[Step, ...]
    cost: float

    @property
    def runs(self) -> list[Run]:
        out: list[Run] = []
        for (module, version), group in itertools.groupby(
            self.steps, key=lambda s: (s.module, s.version)
        ):
            out.append(Run(module, version, tuple(group)))
        return out

    @property
    def modules(self) -> list[str]:
        return list(dict.fromkeys(s.module for s in self.steps))

    def __str__(self) -> str:
        if not self.steps:
            return self.source
        parts = [self.steps[0].source]
        for run in self.runs:
            hops = " → ".join(s.target for s in run.steps)
            parts.append(f"→ {hops} [{run.module}]")
        return " ".join(parts)


class Graph:
    """The conversion graph of the installed converters; ``plan()`` finds the cheapest route
    (internal formats only as intermediate steps).
    """

    def __init__(self, catalog: Catalog, edges: Iterable[Edge] = ()) -> None:
        self.catalog = catalog
        self.edges: list[Edge] = []
        self._out: dict[str, list[Edge]] = defaultdict(list)
        self._in: dict[str, list[Edge]] = defaultdict(list)
        for e in edges:
            self.add(e)

    @classmethod
    def build(cls, manifests: Iterable[Manifest], catalog: Catalog) -> Graph:
        """A graph with one edge per declared source/target pair of the converter manifests."""
        g = cls(catalog)
        for m in sorted(manifests, key=lambda m: m.id):
            for c in m.conversions:
                for src in c.sources:
                    for dst in c.targets:
                        g.add(
                            Edge(
                                m.id,
                                str(m.version),
                                c.index,
                                catalog.resolve(src, strict=False) or src,
                                catalog.resolve(dst, strict=False) or dst,
                                c.cost,
                                c.options,
                            )
                        )
        return g

    def add(self, e: Edge) -> None:
        """Add an edge."""
        self.edges.append(e)
        self._out[e.source].append(e)
        self._in[e.target].append(e)

    def _internal(self, fid: str) -> bool:
        f = self.catalog.formats.get(fid)
        return f.internal if f else fid.startswith("xfc/")

    def _starts(self, source: str) -> list[tuple[str, int]]:
        """The source and its ancestors, with their distance (is-a edges cost nothing)."""
        return [(source, 0)] + [(a, i + 1) for i, a in enumerate(self.catalog.ancestors(source))]

    @staticmethod
    def _usable(e: Edge, exclude: set[str], disabled: Mapping[str, set[tuple[str, str]]]) -> bool:
        return e.module not in exclude and (e.source, e.target) not in disabled.get(e.module, ())

    # ---- planning -----------------------------------------------------------------------

    def plan(
        self,
        source: str,
        target: str,
        *,
        exclude: Iterable[str] = (),
        via: Iterable[str] = (),
        disabled: Mapping[str, Iterable[tuple[str, str]]] | None = None,
        max_hops: int = MAX_HOPS,
    ) -> Route:
        """Cheapest route from ``source`` to ``target`` (or a descendant of it).

        Ties go to fewer module switches (more fusion), then fewer hops, then a more specific
        starting point. ``exclude`` drops modules, ``via`` requires each listed module to be
        used, ``disabled`` drops single (from, to) pairs of a module (failed probes).
        """
        cat = self.catalog
        source = cat.resolve(source)  # type: ignore[assignment]
        target = cat.resolve(target)  # type: ignore[assignment]
        for fid, role in ((source, "source"), (target, "target")):
            if self._internal(fid):
                raise NoRouteError(
                    source, target, reason=f"{fid} is an internal format; it can't be the {role}"
                )
        excluded = set(exclude)
        required = frozenset(via)
        off = _pairs(disabled)

        if source == target or cat.is_a(source, target):
            # a re-encode: a declared self-conversion, else a round trip (png → raster → png)
            try:
                return self._same_format(source, target, excluded, required, off)
            except NoRouteError:
                pass

        tie = itertools.count()
        # state: (format, last module, required modules used so far)
        # priority: (cost, module switches, hops, start depth, tie)
        heap: list = []
        for fmt, depth in self._starts(source):
            heapq.heappush(heap, (0.0, 0, 0, depth, next(tie), fmt, None, frozenset(), ()))
        settled: set = set()
        while heap:
            cost, switches, hops, depth, _, fmt, last, used, path = heapq.heappop(heap)
            state = (fmt, last, used)
            if state in settled:
                continue
            settled.add(state)
            if path and used == required and cat.is_a(fmt, target):
                return Route(source, target, path, cost)
            if hops >= max_hops:
                continue
            for e in self._out.get(fmt, ()):
                if e.source == e.target or not self._usable(e, excluded, off):
                    continue
                if self._internal(e.target) and hops + 1 >= max_hops:
                    continue  # would end on an internal format
                nxt_used = used | ({e.module} & required)
                nxt = (e.target, e.module, nxt_used)
                if nxt in settled:
                    continue
                sw = switches + (1 if last is not None and last != e.module else 0)
                heapq.heappush(
                    heap,
                    (
                        cost + e.cost,
                        sw,
                        hops + 1,
                        depth,
                        next(tie),
                        e.target,
                        e.module,
                        nxt_used,
                        (*path, e),
                    ),
                )
        if source == target or cat.is_a(source, target):
            raise NoRouteError(
                source,
                target,
                reason=f"the input already is {target}, and no module can re-encode it",
            )
        raise NoRouteError(
            source,
            target,
            reachable=frozenset(self.reachable(source, exclude=excluded, disabled=off)),
            can_reach_target=frozenset(self.can_reach(target, exclude=excluded, disabled=off)),
        )

    def _same_format(
        self,
        source: str,
        target: str,
        excluded: set[str],
        required: frozenset[str],
        off: Mapping[str, set[tuple[str, str]]],
    ) -> Route:
        """``png → png``: a re-encode, using a declared self-conversion of the target."""
        loops = [
            e
            for e in self._out.get(target, ())
            if e.target == target
            and self._usable(e, excluded, off)
            and (not required or required <= {e.module})
        ]
        if not loops:
            raise NoRouteError(
                source,
                target,
                reason=f"the input already is {target}, and no module can re-encode it",
            )
        best = min(loops, key=lambda e: (e.cost, e.module))
        return Route(source, target, (best,), best.cost)

    # ---- exploration --------------------------------------------------------------------

    def reachable(
        self,
        source: str,
        *,
        exclude: Iterable[str] = (),
        disabled: Mapping[str, Iterable[tuple[str, str]]] | None = None,
    ) -> set[str]:
        """Non-internal formats a file of ``source`` can be converted to."""
        excluded, off = set(exclude), _pairs(disabled)
        seen = {f for f, _ in self._starts(source)}
        todo = list(seen)
        while todo:
            fmt = todo.pop()
            for e in self._out.get(fmt, ()):
                if e.target not in seen and self._usable(e, excluded, off):
                    seen.add(e.target)
                    todo.append(e.target)
        seen.discard(source)
        return {f for f in seen if not self._internal(f)}

    def can_reach(
        self,
        target: str,
        *,
        exclude: Iterable[str] = (),
        disabled: Mapping[str, Iterable[tuple[str, str]]] | None = None,
    ) -> set[str]:
        """Non-internal formats that can be converted to ``target`` (or a descendant)."""
        excluded, off = set(exclude), _pairs(disabled)
        ends = {f for f in self.catalog.formats if self.catalog.is_a(f, target)} | {target}
        seen = set(ends)
        todo = list(seen)
        while todo:
            fmt = todo.pop()
            for e in self._in.get(fmt, ()):
                if e.source not in seen and self._usable(e, excluded, off):
                    seen.add(e.source)
                    todo.append(e.source)
        # descendants of a format that can reach the target can too (is-a)
        for f in list(self.catalog.formats):
            if any(a in seen for a in self.catalog.ancestors(f)):
                seen.add(f)
        seen.discard(target)
        return {f for f in seen if not self._internal(f)}


def _pairs(
    disabled: Mapping[str, Iterable[tuple[str, str]]] | None,
) -> dict[str, set[tuple[str, str]]]:
    return {m: {tuple(p) for p in pairs} for m, pairs in (disabled or {}).items()}  # type: ignore[misc]
