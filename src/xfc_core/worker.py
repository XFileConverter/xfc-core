"""Worker side of the protocol. Runs inside ``python -I -c <shim> <core> worker <id>@<ver>``.

A worker serves one converter module. It answers ``probe`` and executes ``run`` requests one at
a time; a reader thread handles ``cancel`` and ``shutdown`` while a run is busy. See
DESIGN.md §8.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

from . import PROTOCOL_VERSION, __version__
from . import protocol as P
from .context import ModuleContext
from .converter import Availability, Converter, Job, Progress, Result
from .errors import Cancelled, SchemaError
from .manifest import Manifest
from .objref import import_object
from .transport import get_transport


def take_over_stdout() -> tuple[Any, Any]:
    """Move the protocol onto a duplicate of stdout and point fd 1 / ``sys.stdout`` at stderr,
    so stray prints (Python or native) can't corrupt the stream. Returns (reader, writer)."""
    sys.stdout.flush()
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return sys.stdin.buffer, os.fdopen(proto_fd, "wb", buffering=0)


class Worker:
    def __init__(
        self,
        ctx: ModuleContext,
        manifest: Manifest,
        channel: P.Channel,
        format_api: dict[str, str],
    ) -> None:
        self.ctx = ctx
        self.manifest = manifest
        self.channel = channel
        self.format_api = format_api  # internal format id -> "pkg.mod:Class"
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.cancel = threading.Event()
        self.current: str | None = None
        self.cancelled: set[str] = set()  # ids cancelled, possibly before their run started
        self._converter: Converter | None = None
        self._load_error: str | None = None

    # ---- lifecycle ----------------------------------------------------------------------

    def serve(self) -> int:
        self.channel.send(
            {
                "type": P.READY,
                "protocol": PROTOCOL_VERSION,
                "module": self.manifest.id,
                "version": str(self.manifest.version),
                "core": __version__,
                "pid": os.getpid(),
            }
        )
        threading.Thread(target=self._read, name="xfc-worker-reader", daemon=True).start()
        while True:
            msg = self.inbox.get()
            if msg is None or msg["type"] == P.SHUTDOWN:
                return 0
            if msg["type"] == P.PROBE:
                self._probe(msg)
            elif msg["type"] == P.RUN:
                self._run(msg)
            else:
                self.ctx.log.warning("ignored protocol message %r", msg["type"])

    def _read(self) -> None:
        try:
            while True:
                msg = self.channel.recv()
                if msg is None:
                    break
                if msg["type"] == P.CANCEL:
                    self.cancelled.add(msg.get("id"))
                    if msg.get("id") == self.current:
                        self.cancel.set()
                    continue
                if msg["type"] == P.SHUTDOWN:
                    self.cancel.set()
                self.inbox.put(msg)
        except Exception:  # noqa: BLE001 - a broken channel ends the worker
            traceback.print_exc()
        self.cancel.set()
        self.inbox.put(None)

    # ---- converter ----------------------------------------------------------------------

    def converter(self) -> Converter:
        if self._converter is None:
            if self._load_error is not None:
                raise RuntimeError(self._load_error)
            try:
                cls = import_object(self.manifest.converter_entry or "")
                self._converter = cls(self.ctx)
            except Exception as e:
                self._load_error = (
                    f"can't load {self.manifest.converter_entry}: {type(e).__name__}: {e}"
                )
                traceback.print_exc()
                raise RuntimeError(self._load_error) from e
        return self._converter

    def _probe(self, msg: dict[str, Any]) -> None:
        try:
            a = self.converter().probe()
            if not isinstance(a, Availability):
                raise TypeError(f"probe() returned {type(a).__name__}, not Availability")
        except Exception as e:  # noqa: BLE001 - reported, not raised
            a = Availability(
                False, f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e)
            )
        self.channel.send(
            {
                "type": P.AVAILABILITY,
                "id": msg.get("id"),
                "ok": a.ok,
                "reason": a.reason,
                "disabled": [list(p) for p in a.disabled],
            }
        )

    def _run(self, msg: dict[str, Any]) -> None:
        job_id = msg.get("id")
        self.current = job_id
        self.cancel.clear()
        if job_id in self.cancelled:  # checked after setting current: see _read
            self.cancel.set()
        try:
            reply = self._execute(msg)
            self.channel.send({"type": P.RESULT, "id": job_id, **reply})
        except Cancelled:
            self.channel.send(
                {"type": P.ERROR, "id": job_id, "error": "Cancelled", "message": "cancelled"}
            )
        except Exception as e:  # noqa: BLE001 - reported to the host
            self.channel.send(
                {
                    "type": P.ERROR,
                    "id": job_id,
                    "error": type(e).__name__,
                    "message": str(e),
                    "traceback": traceback.format_exc(),
                }
            )
        finally:
            self.current = None
            self.cancelled.discard(job_id)

    def _load_class(self, fmt: str) -> type:
        ref = self.format_api.get(fmt)
        if not ref:
            raise TypeError(f"internal format {fmt} has no api class; it can't cross modules")
        return import_object(ref)

    def _execute(self, msg: dict[str, Any]) -> dict[str, Any]:
        converter = self.converter()
        steps = msg["steps"]
        if not steps:
            raise ValueError("run without steps")
        inp = msg["input"]
        current: Any
        if "path" in inp:
            current = Path(inp["path"])
        else:
            desc = inp["object"]
            current = get_transport(desc["transport"]).load(desc, self._load_class(desc["format"]))
        workdir = Path(msg["workdir"])
        output_dir = Path(msg["output_dir"])
        workdir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []
        result = Result()
        for i, step in enumerate(steps):
            decl = self.manifest.conversions[step["conversion"]]
            try:
                options = decl.options.validate(step.get("options") or {})
            except SchemaError as e:
                raise ValueError(
                    f"invalid options for {step['source']} → {step['target']}: {e}"
                ) from None
            output = Path(step["output"]) if step.get("output") else None
            job = Job(
                id=f"{msg['id']}.{i}",
                source=step["source"],
                target=step["target"],
                input=current,
                output=output,
                output_dir=output_dir,
                workdir=workdir,
                options=options,
                conversion=step["conversion"],
            )
            progress = Progress(self._emitter(msg["id"], i), self.cancel)
            progress.check()
            result = converter.convert(job, progress)
            if not isinstance(result, Result):
                raise TypeError(f"convert() returned {type(result).__name__}, not Result")
            warnings.extend(result.warnings)
            if output is None:
                if result.object is None:
                    raise ValueError(
                        f"{step['target']} is internal: convert() must return Result(object=…)"
                    )
                current = result.object
            else:
                outputs = result.outputs or [output]
                missing = [str(p) for p in outputs if not Path(p).is_file()]
                if missing:
                    raise FileNotFoundError(
                        f"convert() reported outputs that don't exist: {missing}"
                    )
                if len(outputs) > 1 and i < len(steps) - 1:
                    raise ValueError("only the last step of a route may produce several files")
                # absolute: relative paths mean the worker's working directory, not the host's
                result.outputs = [Path(p).absolute() for p in outputs]
                current = result.outputs[0]

        last = steps[-1]
        reply: dict[str, Any] = {"warnings": warnings}
        if last.get("output"):
            reply["outputs"] = [str(p) for p in result.outputs]
        else:
            transport = get_transport(msg.get("transport") or "file")
            reply["object"] = transport.dump(current, last["target"], Path(msg["object_dir"]))
        return reply

    def _emitter(self, job_id: str, step: int):  # type: ignore[no-untyped-def]
        def emit(fraction: float | None, message: str | None) -> None:
            self.channel.send(
                {
                    "type": P.PROGRESS,
                    "id": job_id,
                    "step": step,
                    "fraction": fraction,
                    "message": message,
                }
            )

        return emit


def serve(ctx: ModuleContext, manifest: Manifest, format_api: dict[str, str]) -> int:
    reader, writer = take_over_stdout()
    return Worker(ctx, manifest, P.Channel(reader, writer), format_api).serve()
