"""Host side of the worker protocol: start, probe, run, cancel and stop workers.

A ``WorkerHandle`` owns one worker process for one ``module@version``. A ``WorkerPool`` keeps
one handle per module alive for a session. See DESIGN.md §8.
"""

from __future__ import annotations

import collections
import logging
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import PROTOCOL_VERSION
from . import protocol as P
from .boot import command
from .converter import Availability
from .errors import Cancelled, ConversionError, ProtocolError, WorkerCrashed
from .modules import Module
from .root import ENV_ROOT, Root
from .state import ENV_SNAPSHOT

log = logging.getLogger("xfc.core.host")

START_TIMEOUT = 60.0
CANCEL_GRACE = 5.0
STOP_TIMEOUT = 5.0

ProgressCallback = Callable[[int, float | None, str | None], None]


class WorkerHandle:
    def __init__(
        self,
        module: Module,
        root: Root,
        snapshot_file: Path,
        python: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.module = module
        self.root = root
        self.snapshot_file = snapshot_file
        self.python = python or root.runtime_python()
        self.extra_env = env or {}
        self.proc: subprocess.Popen[bytes] | None = None
        self.info: dict[str, Any] = {}
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: collections.deque[str] = collections.deque(maxlen=50)
        self._channel: P.Channel | None = None
        self._seq = 0
        self._lock = threading.Lock()  # one request at a time

    # ---- process ------------------------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        env = {
            **os.environ,
            ENV_ROOT: str(self.root.path),
            ENV_SNAPSHOT: str(self.snapshot_file),
            "PYTHONUNBUFFERED": "1",
            **self.extra_env,
        }
        cmd = command(self.python, "worker", self.module.ref)
        log.debug("start worker %s: %s", self.module.ref, cmd)
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=self.root.path,
        )
        assert self.proc.stdin and self.proc.stdout and self.proc.stderr
        self._channel = P.Channel(self.proc.stdout, self.proc.stdin)
        threading.Thread(
            target=self._read_stdout, daemon=True, name=f"xfc-out-{self.module.id}"
        ).start()
        threading.Thread(
            target=self._read_stderr, daemon=True, name=f"xfc-err-{self.module.id}"
        ).start()
        try:
            msg = self._next(START_TIMEOUT)
            if msg is None:
                raise self._crashed()
            if msg.get("type") != P.READY:
                raise ProtocolError(f"worker for {self.module.ref} did not start: {msg!r}")
            if msg.get("protocol") != PROTOCOL_VERSION:
                raise ProtocolError(
                    f"worker for {self.module.ref} speaks protocol {msg.get('protocol')}, "
                    f"this host speaks {PROTOCOL_VERSION}"
                )
        except BaseException:
            self.kill()  # a worker that didn't start (or timed out starting) is not left behind
            raise
        self.info = msg

    def _read_stdout(self) -> None:
        assert self._channel is not None
        try:
            while True:
                msg = self._channel.recv()
                if msg is None:
                    break
                self._inbox.put(msg)
        except ProtocolError as e:
            self._stderr.append(f"[protocol error] {e}")
            log.error("%s: %s", self.module.ref, e)
        except (OSError, ValueError):
            pass
        self._inbox.put(None)

    def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        wlog = logging.getLogger(f"xfc.worker.{self.module.id}")
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            self._stderr.append(line)
            wlog.info("%s", line)

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    def _next(self, timeout: float | None) -> dict[str, Any] | None:
        """Next message; None means the worker is gone."""
        try:
            msg = self._inbox.get(timeout=timeout)
        except queue.Empty:
            raise WorkerCrashed(self.module.ref, None, "timed out waiting for the worker") from None
        if msg is None:
            self._inbox.put(None)  # stay "gone" for later readers
        return msg

    def _crashed(self) -> WorkerCrashed:
        code = None
        if self.proc is not None:
            try:
                code = self.proc.wait(timeout=STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.kill()
        return WorkerCrashed(self.module.ref, code, self.stderr_tail)

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def stop(self) -> None:
        """Ask the worker to exit; kill it if it doesn't."""
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                assert self._channel is not None
                self._channel.send({"type": P.SHUTDOWN})
                if self.proc.stdin:
                    self.proc.stdin.close()  # EOF also ends the worker's reader thread
                self.proc.wait(timeout=STOP_TIMEOUT)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                self.kill()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    # ---- requests -----------------------------------------------------------------------

    def _new_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}"

    def _send(self, msg: dict[str, Any]) -> None:
        if not self.alive or self._channel is None:
            raise self._crashed()
        data = P.encode(msg)  # ProtocolError if it can't be encoded: the worker is fine
        try:
            self._channel.write(data)
        except (OSError, ValueError):
            raise self._crashed() from None

    def probe(self, timeout: float = 60.0) -> Availability:
        with self._lock:
            req_id = self._new_id("p")
            self._send({"type": P.PROBE, "id": req_id})
            while True:
                msg = self._next(timeout)
                if msg is None:
                    raise self._crashed()
                if msg.get("type") == P.AVAILABILITY and msg.get("id") == req_id:
                    return Availability(
                        bool(msg.get("ok")),
                        msg.get("reason"),
                        tuple(tuple(p) for p in msg.get("disabled") or ()),  # type: ignore[misc]
                    )

    def run(
        self,
        request: dict[str, Any],
        on_progress: ProgressCallback | None = None,
        cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Send a ``run`` request (without ``type``/``id``) and wait for its result.

        Raises ``Cancelled`` (the worker is killed if it doesn't stop within the grace time),
        ``ConversionError`` or ``WorkerCrashed``.
        """
        with self._lock:
            req_id = self._new_id("r")
            self._send({**request, "type": P.RUN, "id": req_id})
            cancel_sent_at: float | None = None
            while True:
                if cancel is not None and cancel.is_set() and cancel_sent_at is None:
                    cancel_sent_at = time.monotonic()
                    try:
                        self._send({"type": P.CANCEL, "id": req_id})
                    except WorkerCrashed:
                        raise Cancelled("cancelled") from None
                if cancel_sent_at is not None and time.monotonic() - cancel_sent_at > CANCEL_GRACE:
                    log.warning("worker %s ignored cancel; killing it", self.module.ref)
                    self.kill()
                    raise Cancelled("cancelled")
                try:
                    msg = self._inbox.get(timeout=0.1)
                except queue.Empty:
                    continue
                if msg is None:
                    self._inbox.put(None)
                    if cancel_sent_at is not None:
                        raise Cancelled("cancelled")
                    raise self._crashed()
                if msg.get("id") != req_id:
                    continue
                kind = msg.get("type")
                if kind == P.PROGRESS:
                    if on_progress is not None:
                        on_progress(
                            int(msg.get("step", 0)), msg.get("fraction"), msg.get("message")
                        )
                elif kind == P.RESULT:
                    return msg
                elif kind == P.ERROR:
                    if msg.get("error") == "Cancelled":
                        raise Cancelled("cancelled")
                    raise ConversionError(
                        self.module.id,
                        str(msg.get("error")),
                        str(msg.get("message")),
                        str(msg.get("traceback") or ""),
                    )


class WorkerPool:
    """One live worker per module for a session; dead workers are replaced on next use."""

    def __init__(self, root: Root, snapshot_file: Path, python: Path | None = None) -> None:
        self.root = root
        self.snapshot_file = snapshot_file
        self.python = python
        self._workers: dict[str, WorkerHandle] = {}
        self._lock = threading.Lock()

    def get(self, module: Module) -> WorkerHandle:
        with self._lock:
            w = self._workers.get(module.ref)
            if w is None or not w.alive:
                if w is not None:
                    w.stop()
                w = WorkerHandle(module, self.root, self.snapshot_file, self.python)
                w.start()
                self._workers[module.ref] = w
            return w

    def discard(self, module: Module) -> None:
        with self._lock:
            w = self._workers.pop(module.ref, None)
        if w is not None:
            w.stop()

    def close(self) -> None:
        with self._lock:
            workers, self._workers = list(self._workers.values()), {}
        for w in workers:
            w.stop()
