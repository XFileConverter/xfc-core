from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fake import BLOB, A, B, make_root
from helpers import install, manifest_data

from xfc_core import PROTOCOL_VERSION, __version__, boot, host
from xfc_core import protocol as P
from xfc_core.converter import Progress
from xfc_core.errors import Cancelled, ConversionError, ProtocolError, WorkerCrashed
from xfc_core.host import WorkerHandle, WorkerPool
from xfc_core.modules import ModuleSet
from xfc_core.root import Root
from xfc_core.state import Snapshot


@pytest.fixture
def env(tmp_path: Path):  # type: ignore[no-untyped-def]
    root, snap = make_root(tmp_path)
    modules = ModuleSet.load(Snapshot.read(root, snap))
    pool = WorkerPool(root, snap)
    yield root, modules, pool, tmp_path
    pool.close()


def request(tmp_path: Path, steps: list[dict], inp: dict, name: str = "r") -> dict:
    job = tmp_path / "jobs" / name
    return {
        "steps": steps,
        "input": inp,
        "output_dir": str(job / "out"),
        "workdir": str(job / "work"),
        "object_dir": str(job / "objects"),
        "transport": "file",
    }


def step(src: str, dst: str, conversion: int, output: Path | None, **options: str) -> dict:
    return {
        "source": src,
        "target": dst,
        "conversion": conversion,
        "options": options,
        "output": str(output) if output else None,
    }


def a_file(tmp_path: Path, text: str = "AA hello") -> Path:
    p = tmp_path / "in.a"
    p.write_text(text)
    return p


def test_protocol_roundtrip() -> None:
    msg = {"type": "x", "text": "zażółć \n"}
    assert P.decode(P.encode(msg)) == msg
    with pytest.raises(ProtocolError):
        P.decode(b"not json\n")
    with pytest.raises(ProtocolError):
        P.decode(b'{"no": "type"}\n')
    buf = io.BytesIO()
    ch = P.Channel(io.BytesIO(P.encode(msg)), buf)
    ch.send({"type": "y"})
    assert ch.recv() == msg and ch.recv() is None
    assert buf.getvalue() == b'{"type":"y"}\n'


def test_protocol_carries_undecodable_names() -> None:
    name = os.fsdecode(b"\xff-na\xc5\xbcwa.png") if os.name == "posix" else "\udcff.png"
    msg = {"type": "run", "path": f"/tmp/{name}"}
    line = P.encode(msg)
    assert line.isascii() and P.decode(line) == msg
    with pytest.raises(ProtocolError, match="can't encode a 'run' message"):
        P.encode({"type": "run", "path": Path("x")})


def test_unencodable_request_is_a_clear_error(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    with pytest.raises(ProtocolError, match="can't encode"):
        w.run({"steps": [], "input": {"path": Path("x")}})
    assert w.alive  # the worker is untouched and still usable
    assert w.probe().ok


def test_progress_throttle_and_cancel() -> None:
    seen: list = []
    ev = threading.Event()
    p = Progress(lambda f, m: seen.append(f), ev, min_interval=60)
    p.update(0.1)
    p.update(0.2)  # throttled
    p.update(5)  # final, clamped to 1.0, never throttled
    assert seen == [0.1, 1.0]
    p.check()
    ev.set()
    assert p.cancelled
    with pytest.raises(Cancelled):
        p.check()


def test_handshake_and_probe(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, _ = env
    w = pool.get(modules.get("conv.fake"))
    assert w.info["protocol"] == PROTOCOL_VERSION
    assert w.info["module"] == "conv.fake" and w.info["core"] == __version__
    a = w.probe()
    assert a.ok and a.disabled == ((A, "text/x-c"),)
    assert pool.get(modules.get("conv.fake")) is w  # reused


def test_probe_unavailable(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, _ = env
    root.config_dir.mkdir()
    root.config_file("conv.fake").write_text("broken = true\n")
    a = pool.get(modules.get("conv.fake")).probe()
    assert not a.ok and a.reason == "broken on purpose"


def test_fused_run(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    out = tmp / "out.b"
    progress: list = []
    req = request(tmp, [step(A, BLOB, 1, None), step(BLOB, B, 2, out)], {"path": str(a_file(tmp))})
    res = pool.get(modules.get("conv.fake")).run(req, lambda s, f, m: progress.append((s, f, m)))
    assert res["outputs"] == [str(out)] and out.read_text() == "BB:AA HELLO"
    assert (1, 1.0, "done") in progress


def test_object_across_runs_file_transport(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    res = w.run(request(tmp, [step(A, BLOB, 1, None)], {"path": str(a_file(tmp, "AA x"))}))
    desc = res["object"]
    assert desc["transport"] == "file" and desc["format"] == BLOB and desc["meta"] == {"length": 4}
    out = tmp / "o.b"
    res2 = w.run(request(tmp, [step(BLOB, B, 2, out)], {"object": desc}, "r2"))
    assert out.read_text() == "BB:AA X" and res2["warnings"] == []


def test_warnings_and_multi_output(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    res = w.run(request(tmp, [step(A, B, 0, tmp / "w.b")], {"path": str(a_file(tmp, "warn"))}))
    assert res["warnings"] == ["fake warning"]
    res = w.run(
        request(tmp, [step(A, B, 0, tmp / "m.b", mode="multi")], {"path": str(a_file(tmp))})
    )
    assert len(res["outputs"]) == 2 and res["warnings"] == ["two pages"]


def test_conversion_error(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    with pytest.raises(ConversionError) as e:
        w.run(request(tmp, [step(A, B, 0, tmp / "x.b", mode="fail")], {"path": str(a_file(tmp))}))
    assert e.value.type_name == "ValueError" and "failed on purpose" in e.value.traceback
    with pytest.raises(ConversionError, match="invalid options"):
        w.run(request(tmp, [step(A, B, 0, tmp / "x.b", mode="nope")], {"path": str(a_file(tmp))}))
    assert w.alive  # errors don't kill the worker


def test_stray_output_does_not_break_protocol(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    out = tmp / "p.b"
    w.run(request(tmp, [step(A, B, 0, out, mode="print")], {"path": str(a_file(tmp))}))
    assert out.read_text() == "BB:AA HELLO"
    w.stop()
    assert "stray output" in w.stderr_tail and "native stray output" in w.stderr_tail


def test_crash_and_replacement(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    mod = modules.get("conv.fake")
    w = pool.get(mod)
    with pytest.raises(WorkerCrashed) as e:
        w.run(request(tmp, [step(A, B, 0, tmp / "c.b", mode="crash")], {"path": str(a_file(tmp))}))
    assert e.value.exit_code == 3 and "about to crash" in e.value.stderr_tail
    w2 = pool.get(mod)
    assert w2 is not w and w2.probe().ok


def test_cancel(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    ev = threading.Event()
    seen: list = []

    def on_progress(s: int, f: float | None, m: str | None) -> None:
        seen.append(f)
        if len(seen) == 3:
            ev.set()

    req = request(tmp, [step(A, B, 0, tmp / "s.b", mode="slow")], {"path": str(a_file(tmp))})
    with pytest.raises(Cancelled):
        w.run(req, on_progress, ev)
    assert w.alive  # cooperative cancel keeps the worker
    assert w.probe().ok


def test_cancel_before_start(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = pool.get(modules.get("conv.fake"))
    ev = threading.Event()
    ev.set()
    req = request(tmp, [step(A, B, 0, tmp / "s.b", mode="slow")], {"path": str(a_file(tmp))})
    with pytest.raises(Cancelled):
        w.run(req, None, ev)


def test_cancel_ignored_kills(env, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    monkeypatch.setattr(host, "CANCEL_GRACE", 0.5)
    w = pool.get(modules.get("conv.fake"))
    ev = threading.Event()
    timer = threading.Timer(0.3, ev.set)
    timer.start()
    req = request(tmp, [step(A, B, 0, tmp / "h.b", mode="hang")], {"path": str(a_file(tmp))})
    with pytest.raises(Cancelled):
        w.run(req, None, ev)
    assert not w.alive


def test_worker_refuses_non_converter(env) -> None:  # type: ignore[no-untyped-def]
    root, modules, pool, tmp = env
    w = WorkerHandle(modules.get("fmt.blob"), root, pool.snapshot_file)
    with pytest.raises(WorkerCrashed, match="not a converter"):
        w.start()


def test_broken_converter_entry(tmp_path: Path) -> None:
    root, _ = make_root(tmp_path)
    d = install(
        root, manifest_data("conv.bad"), files={"plugin.py": "raise ImportError('no lib')\n"}
    )
    assert d.is_dir()
    snap = Snapshot.from_installed(root).write(root.state_dir / "s.json")
    modules = ModuleSet.load(Snapshot.read(root, snap))
    w = WorkerHandle(modules.get("conv.bad"), root, snap)
    w.start()
    try:
        a = w.probe()
        assert not a.ok and "no lib" in (a.reason or "")
    finally:
        w.stop()


def test_start_timeout_kills_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = make_root(tmp_path)
    install(
        root,
        manifest_data("conv.slow"),
        files={"__init__.py": "import time\ntime.sleep(60)\n", "plugin.py": ""},
    )
    snap = Snapshot.from_installed(root).write(root.state_dir / "s.json")
    modules = ModuleSet.load(Snapshot.read(root, snap))
    monkeypatch.setattr(host, "START_TIMEOUT", 0.5)
    w = WorkerHandle(modules.get("conv.slow"), root, snap)
    with pytest.raises(WorkerCrashed, match="timed out"):
        w.start()
    assert w.proc is not None and w.proc.poll() is not None  # not left running
    w.stop()


ENTRY_CODE = """
import json, os, sys
from pathlib import Path

def run(argv):
    Path(os.environ["XFC_ROOT"], "entry-out.json").write_text(json.dumps({
        "argv": argv, "sys_argv": sys.argv,
        "core_first": sys.path[0].endswith("src"),
    }))
    return 7
"""


def test_boot_entry(tmp_path: Path) -> None:
    root = Root(tmp_path / "root")
    root.path.mkdir()
    install(
        root,
        manifest_data(
            "entry.demo",
            extra={"entrypoint": {"launcher": "xfc-demo", "target": "xfc_demo.main:run"}},
        ),
        files={"main.py": ENTRY_CODE},
    )
    cmd = boot.command(root.runtime_python(), "entry", "entry.demo@1.0.0", ["a", "--b"])
    env = {**os.environ, "XFC_ROOT": str(root.path)}
    env.pop("XFC_SNAPSHOT", None)
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 7, proc.stderr
    import json

    out = json.loads((root.path / "entry-out.json").read_text())
    assert out["argv"] == ["a", "--b"] and out["sys_argv"] == ["xfc-demo", "a", "--b"]
    assert (root.logs_dir / "entry.demo.log").exists()


def test_boot_errors(tmp_path: Path) -> None:
    root = Root(tmp_path / "root")
    root.path.mkdir()
    install(root, manifest_data("conv.x"))
    env = {**os.environ, "XFC_ROOT": str(root.path)}
    env.pop("XFC_SNAPSHOT", None)
    py = root.runtime_python()

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        cmd = [str(py), "-I", "-c", boot.SHIM, str(boot.core_src()), *args]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)

    assert "conv.x@1.0.0" in run("entry", "conv.x@2.0.0").stderr
    assert "not an entry point" in run("entry", "conv.x@1.0.0").stderr
    assert "not installed" in run("worker", "conv.none@1.0.0").stderr
    assert "usage" in run("bogus").stderr
    env.pop("XFC_ROOT")
    assert "XFC_ROOT" in run("entry", "conv.x@1.0.0").stderr


def test_command_shape() -> None:
    cmd = boot.command("py", "worker", "conv.a@1.0.0")
    assert (
        cmd[:3] == ["py", "-I", "-c"]
        and cmd[4] == str(boot.core_src())
        and cmd[5:] == ["worker", "conv.a@1.0.0"]
    )
    with pytest.raises(ValueError):
        boot.command("py", "bad", "x@1")
    assert sys.version_info >= (3, 13)
