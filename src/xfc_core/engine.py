"""The conversion engine: detect → plan → run hops in workers → validate → move into place.

This is the API entry points use. See DESIGN.md §9::

    with Engine(Root.from_env()) as engine:
        report = engine.convert(Path("in.png"), "webp", Path("out.webp"))
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .converter import Availability
from .detect import Detection, detect
from .errors import (
    Cancelled,
    NoRouteError,
    OptionError,
    OutputError,
    SchemaError,
    UnavailableError,
    WorkerError,
)
from .formats import Catalog, Format
from .host import WorkerPool
from .modules import ModuleSet
from .planner import Graph, Route
from .proc import pid_alive
from .root import Root
from .state import Snapshot

log = logging.getLogger("xfc.core.engine")

_SNAPSHOT = ".snapshot.json"  # state/instances/<pid>-<token>.snapshot.json, one per engine
OWNERLESS_GRACE = 60.0  # seconds before a job dir without an owner file counts as stale


def _age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return OWNERLESS_GRACE


@dataclass(frozen=True)
class ProgressEvent:
    """Progress of a running conversion, passed to ``on_progress``: the step index, number of steps,
    the step's fraction and message, and the module doing it. ``overall`` is the fraction of the
    whole route.
    """

    step: int  # index in route.steps
    steps: int
    fraction: float | None  # of this step
    message: str | None
    module: str

    @property
    def overall(self) -> float | None:
        if self.fraction is None:
            return None
        return (self.step + self.fraction) / self.steps


@dataclass
class ConversionReport:
    """Result of ``Engine.convert()``: input, detection, target, the route used, the output files,
    warnings and duration.
    """

    input: Path
    detection: Detection
    target: str
    route: Route
    outputs: list[Path]
    warnings: list[str] = field(default_factory=list)
    seconds: float = 0.0


class Engine:
    """Converts files inside a root: detects formats, plans routes, runs them in worker processes
    and places the outputs.

    Entry points create one per session (``with Engine(root) as engine:``); it keeps workers alive
    between conversions. ``snapshot`` defaults to the process's snapshot (``XFC_SNAPSHOT``, else the
    installed state); ``python`` to the root's runtime.
    """

    def __init__(
        self, root: Root, snapshot: Snapshot | None = None, python: Path | None = None
    ) -> None:
        self.root = root
        self.snapshot = snapshot or Snapshot.from_env(root)
        self.modules = ModuleSet.load(self.snapshot)
        token = secrets.token_hex(4)
        self.snapshot_file = self.snapshot.write(
            root.instances_dir / f"{os.getpid()}-{token}{_SNAPSHOT}"
        )
        self.pool = WorkerPool(root, self.snapshot_file, python)
        self._probes: dict[str, Availability] = {}
        self._probe_lock = threading.Lock()
        self.cleanup_stale_jobs()

    def __enter__(self) -> Engine:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Stop the workers and remove this engine's snapshot file."""
        self.pool.close()
        self.snapshot_file.unlink(missing_ok=True)

    @property
    def catalog(self) -> Catalog:
        return self.modules.catalog

    @property
    def graph(self) -> Graph:
        return self.modules.graph

    # ---- jobs dir -----------------------------------------------------------------------

    def cleanup_stale_jobs(self) -> int:
        """Delete job dirs whose owner process is gone (after a crash), and the snapshot files
        of engines in processes that are gone. Returns how many job dirs were removed.

        A dir without a readable owner file is only removed once it is older than
        ``OWNERLESS_GRACE``: another process may be creating it right now."""
        self._cleanup_stale_snapshots()
        removed = 0
        if not self.root.jobs_dir.is_dir():
            return 0
        for d in self.root.jobs_dir.iterdir():
            try:
                pid = int((d / "owner").read_text().strip())
            except (OSError, ValueError):
                pid = 0
            if pid == os.getpid() or (pid and pid_alive(pid)):
                continue
            if not pid and _age(d) < OWNERLESS_GRACE:
                continue
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
        return removed

    def _cleanup_stale_snapshots(self) -> None:
        if not self.root.instances_dir.is_dir():
            return
        for f in self.root.instances_dir.glob("*" + _SNAPSHOT):
            try:
                pid = int(f.name.partition("-")[0])
            except ValueError:
                continue
            if pid != os.getpid() and not pid_alive(pid):
                f.unlink(missing_ok=True)

    def _new_job_dir(self) -> Path:
        job_id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)
        d = self.root.jobs_dir / job_id
        # created under a temporary name and renamed once it has its owner, so other
        # processes' cleanup never sees it without one
        tmp = self.root.jobs_dir / f".{job_id}.new"
        tmp.mkdir(parents=True)
        try:
            (tmp / "owner").write_text(str(os.getpid()))
            tmp.rename(d)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return d

    # ---- probing and planning -----------------------------------------------------------

    def probe(self, module_id: str) -> Availability:
        """Availability of a converter module, probed once per session."""
        with self._probe_lock:
            if module_id not in self._probes:
                module = self.modules.get(module_id)
                try:
                    a = self.pool.get(module).probe()
                except WorkerError as e:
                    a = Availability.unavailable(f"its worker failed: {e}")
                if not a.ok:
                    log.warning("%s is unavailable: %s", module.ref, a.reason)
                self._probes[module_id] = a
            return self._probes[module_id]

    def detect(self, path: Path, hint: str | None = None) -> Detection:
        """Detect the format of ``path``; ``hint`` (id, alias or extension) overrides detection."""
        return detect(path, self.catalog, hint)

    def plan(
        self,
        source: str,
        target: str,
        *,
        exclude: Iterable[str] = (),
        via: Iterable[str] = (),
        probe: bool = True,
    ) -> Route:
        """Plan a route; with ``probe``, replan around modules whose probe fails."""
        excluded = set(exclude)
        via = list(via)
        disabled: dict[str, tuple[tuple[str, str], ...]] = {}
        unavailable: dict[str, str] = {}
        while True:
            try:
                route = self.graph.plan(
                    source, target, exclude=excluded, via=via, disabled=disabled
                )
            except NoRouteError as e:
                if unavailable:
                    why = "; ".join(f"{m}: {r}" for m, r in unavailable.items())
                    raise UnavailableError(f"{e} (unavailable: {why})") from e
                raise
            if not probe:
                return route
            replan = False
            for module_id in route.modules:
                a = self.probe(module_id)
                if not a.ok:
                    excluded.add(module_id)
                    unavailable[module_id] = a.reason or "probe failed"
                    replan = True
                elif a.disabled and module_id not in disabled:
                    disabled[module_id] = a.disabled
                    used = {(s.source, s.target) for s in route.steps if s.module == module_id}
                    replan = replan or bool(used & set(a.disabled))
            if not replan:
                return route

    def split_options(self, route: Route, options: Mapping[str, str]) -> list[dict[str, Any]]:
        """Distribute ``key=value`` texts over the route's steps. ``key`` goes to every step
        whose option schema has it; ``<module-id>.key`` only to that module's steps."""
        per_step: list[dict[str, Any]] = [{} for _ in route.steps]
        for raw_key, text in options.items():
            module, _, key = raw_key.rpartition(".")
            if module and module not in route.modules:
                if module in self.modules:
                    raise OptionError(f"option {raw_key!r}: {module} is not used by this route")
                module, key = "", raw_key
            hits = [
                i
                for i, s in enumerate(route.steps)
                if key in s.options and (not module or s.module == module)
            ]
            if not hits:
                raise OptionError(f"no step of the route accepts option {raw_key!r}")
            for i in hits:
                try:
                    per_step[i][key] = route.steps[i].options.parse(key, text)
                except SchemaError as e:
                    raise OptionError(f"option {raw_key!r}: {e.problems.get(key, e)}") from None
        return per_step

    # ---- conversion ---------------------------------------------------------------------

    def _ext(self, fmt: Format) -> str:
        return fmt.extensions[0] if fmt.extensions else "out"

    def default_output(self, src: Path, target: str, directory: Path | None = None) -> Path:
        """``<directory or src's folder>/<src stem>.<target's first extension>``."""
        fmt = self.catalog.get(target)
        return (directory or src.parent) / f"{src.stem}.{self._ext(fmt)}"

    def convert(
        self,
        src: Path,
        target: str,
        dest: Path | None = None,
        *,
        source: str | None = None,
        options: Mapping[str, str] | None = None,
        overwrite: bool = False,
        exclude: Iterable[str] = (),
        via: Iterable[str] = (),
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> ConversionReport:
        """Convert the file ``src`` to ``target`` (a format id, alias or extension).

        ``dest`` is the output file; an existing directory (or None: next to ``src``) gets
        ``<stem>.<ext>``. Several outputs are named ``<stem>-<n>.<ext>``.
        """
        started = time.monotonic()
        # absolute paths: workers run in the root, not in the caller's working directory
        src = Path(src).absolute()
        if dest is not None:
            dest = Path(dest).absolute()
        detection = self.detect(src, source)
        target_fmt = self.catalog.find(target)
        if target_fmt.internal:
            raise NoRouteError(
                detection.format, target_fmt.id, reason=f"{target_fmt.id} is internal"
            )

        if dest is None or dest.is_dir():
            dest = self.default_output(src, target_fmt.id, dest)
        # a single output becomes dest, several become dest-1, dest-2, …; which one isn't known
        # before the run, so refuse early only when both clash (_place checks the real paths)
        if not overwrite and dest.exists() and _numbered(dest, 1).exists():
            raise OutputError(f"{dest} already exists (use overwrite to replace it)")
        if _same_file(dest, src):
            raise OutputError("the output would replace the input")

        route = self.plan(detection.format, target_fmt.id, exclude=exclude, via=via)
        step_options = self.split_options(route, options or {})

        job = self._new_job_dir()
        try:
            outputs, warnings = self._run_route(job, src, route, step_options, on_progress, cancel)
            check_outputs(self.catalog, outputs, route.steps[-1].target)
            placed = self._place(outputs, dest, overwrite, src)
        finally:
            shutil.rmtree(job, ignore_errors=True)
        return ConversionReport(
            src, detection, target_fmt.id, route, placed, warnings, time.monotonic() - started
        )

    def _run_route(
        self,
        job: Path,
        src: Path,
        route: Route,
        step_options: list[dict[str, Any]],
        on_progress: Callable[[ProgressEvent], None] | None,
        cancel: threading.Event | None,
    ) -> tuple[list[Path], list[str]]:
        current: dict[str, Any] = {"path": str(src)}
        warnings: list[str] = []
        outputs: list[Path] = []
        offset = 0
        total = len(route.steps)
        runs = route.runs
        for r, run in enumerate(runs):
            if cancel is not None and cancel.is_set():
                raise Cancelled("cancelled")
            run_dir = job / f"run{r}"
            steps = []
            for j, s in enumerate(run.steps):
                fmt = self.catalog.formats.get(s.target)
                out = None
                if fmt is None or not fmt.internal:
                    name = (
                        "output" if r == len(runs) - 1 and j == len(run.steps) - 1 else f"step{j}"
                    )
                    out = run_dir / f"{name}.{self._ext(fmt) if fmt else 'out'}"
                steps.append(
                    {
                        "source": s.source,
                        "target": s.target,
                        "conversion": s.conversion,
                        "options": step_options[offset + j],
                        "output": str(out) if out else None,
                    }
                )
            request = {
                "steps": steps,
                "input": current,
                "output_dir": str(run_dir / "extra"),
                "workdir": str(run_dir / "work"),
                "object_dir": str(run_dir / "object"),
                "transport": "file",
            }
            module = self.modules.get(run.module)

            def progress(
                step: int,
                fraction: float | None,
                message: str | None,
                _o: int = offset,
                _m: str = run.module,
            ) -> None:
                if on_progress is not None:
                    on_progress(ProgressEvent(_o + step, total, fraction, message, _m))

            worker = self.pool.get(module)
            try:
                result = worker.run(request, progress, cancel)
            except Cancelled:
                if not worker.alive:
                    self.pool.discard(module)
                raise
            except WorkerError:
                if not worker.alive:
                    self.pool.discard(module)
                raise
            warnings.extend(result.get("warnings") or [])
            if "object" in result:
                current = {"object": result["object"]}
            else:
                outputs = [Path(p) for p in result["outputs"]]
                current = {"path": str(outputs[0])}
            offset += len(run.steps)
        return outputs, warnings

    def _place(
        self, outputs: list[Path], dest: Path, overwrite: bool, src: Path | None = None
    ) -> list[Path]:
        if len(outputs) == 1:
            targets = [dest]
        else:
            targets = [_numbered(dest, i) for i in range(1, len(outputs) + 1)]
        if src is not None and any(_same_file(t, src) for t in targets):
            raise OutputError("the output would replace the input")
        clash = [t for t in targets if t.exists()]
        if clash and not overwrite:
            raise OutputError(f"{clash[0]} already exists (use overwrite to replace it)")
        dest.parent.mkdir(parents=True, exist_ok=True)
        placed = []
        for out, final in zip(outputs, targets, strict=True):
            tmp = final.with_name(f".{final.name}.xfc-{secrets.token_hex(4)}.tmp")
            try:
                shutil.move(out, tmp)  # a rename, or a copy across filesystems
                if overwrite:
                    os.replace(tmp, final)
                else:
                    _publish_new(tmp, final)
            finally:
                tmp.unlink(missing_ok=True)
            placed.append(final)
        return placed


def _numbered(dest: Path, n: int) -> Path:
    """``<stem>-<n><suffix>``: the name of the n-th of several outputs."""
    return dest.with_name(f"{dest.stem}-{n}{dest.suffix}")


def _same_file(a: Path, b: Path) -> bool:
    """True if ``a`` and ``b`` are the same file (also when only the case of the names differs
    on a case-insensitive filesystem, or through a hard link)."""
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them doesn't exist
        return a.resolve() == b.resolve()


def _publish_new(tmp: Path, final: Path) -> None:
    """Give ``tmp`` the name ``final`` unless ``final`` exists. Atomic where the filesystem has
    hard links (a link fails if the name is taken); elsewhere a check, then a rename. The caller
    removes ``tmp``."""
    try:
        os.link(tmp, final)
    except FileExistsError:
        raise OutputError(f"{final} already exists (use overwrite to replace it)") from None
    except OSError:  # no hard links on this filesystem
        if final.exists():
            raise OutputError(f"{final} already exists (use overwrite to replace it)") from None
        os.replace(tmp, final)


def check_outputs(catalog: Catalog, outputs: list[Path], target: str) -> None:
    """Outputs must exist, be non-empty and, when ``target`` (or a descendant) declares
    signatures, match one of them. Raises ``OutputError``."""
    if not outputs:
        raise OutputError("the conversion produced no output")
    sigs = [s for f in catalog.formats.values() if catalog.is_a(f.id, target) for s in f.magic]
    need = max((s.end for s in sigs), default=0)
    for p in outputs:
        if not p.is_file():
            raise OutputError(f"output {p.name} is missing")
        if p.stat().st_size == 0:
            raise OutputError(f"output {p.name} is empty")
        if sigs:
            with p.open("rb") as f:
                head = f.read(need)
            if not any(s.matches(head) for s in sigs):
                raise OutputError(f"output {p.name} is not {target} (its signature doesn't match)")
