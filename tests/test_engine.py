from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest
from fake import BLOB, A, B, C, make_root

from xfc_core.engine import Engine, ProgressEvent
from xfc_core.errors import (
    Cancelled,
    ConversionError,
    NoRouteError,
    OptionError,
    OutputError,
    UnavailableError,
    WorkerCrashed,
)
from xfc_core.root import Root
from xfc_core.state import Snapshot


@pytest.fixture
def engine(tmp_path: Path):  # type: ignore[no-untyped-def]
    root, _ = make_root(tmp_path)
    with Engine(root, Snapshot.from_installed(root)) as e:
        yield e


@pytest.fixture
def src(tmp_path: Path) -> Path:
    p = tmp_path / "files" / "doc.a"
    p.parent.mkdir()
    p.write_text("AA hello")
    return p


def jobs(engine: Engine) -> list[Path]:
    d = engine.root.jobs_dir
    return list(d.iterdir()) if d.is_dir() else []


def test_convert_fused(engine: Engine, src: Path) -> None:
    report = engine.convert(src, "b")
    out = src.with_suffix(".b")
    assert report.outputs == [out] and out.read_text() == "BB:AA HELLO"
    assert [s.target for s in report.route.steps] == [BLOB, B]  # fused beats direct (cost 3)
    assert len(report.route.runs) == 1
    assert report.detection.format == A and report.detection.method == "magic"
    assert jobs(engine) == []


def test_relative_paths(engine: Engine, src: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # workers run in the root: relative paths must mean the caller's working directory
    monkeypatch.chdir(src.parent)
    report = engine.convert(Path(src.name), "text/x-b", Path("out-rel.b"))
    assert report.outputs == [src.parent / "out-rel.b"]
    assert (src.parent / "out-rel.b").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="file names must be valid Unicode here")
def test_file_name_not_valid_utf8(engine: Engine, tmp_path: Path) -> None:
    src = tmp_path / os.fsdecode(b"\xff-na\xc5\xbcwa.a")
    src.write_text("AA hello")
    report = engine.convert(src, B)
    out = tmp_path / os.fsdecode(b"\xff-na\xc5\xbcwa.b")
    assert report.outputs == [out] and out.read_text() == "BB:AA HELLO"
    assert os.fsencode(out.name) == b"\xff-na\xc5\xbcwa.b"


def test_convert_across_modules(engine: Engine, tmp_path: Path) -> None:
    c = tmp_path / "x.c"
    c.write_text("see")
    report = engine.convert(c, B, tmp_path / "result.b")
    assert report.route.modules == ["conv.other", "conv.fake"]
    assert (tmp_path / "result.b").read_text() == "BB:SEE+C"


def test_destinations(engine: Engine, src: Path, tmp_path: Path) -> None:
    outdir = tmp_path / "outdir"
    outdir.mkdir()
    assert engine.convert(src, B, outdir).outputs == [outdir / "doc.b"]
    with pytest.raises(OutputError, match="already exists"):
        engine.convert(src, B, outdir)
    engine.convert(src, B, outdir, overwrite=True)
    with pytest.raises(OutputError, match="replace the input"):
        engine.convert(src, A, src, overwrite=True)


def test_options(engine: Engine, src: Path, tmp_path: Path) -> None:
    with pytest.raises(ConversionError, match="failed on purpose"):
        engine.convert(src, B, tmp_path / "1.b", options={"mode": "fail"})
    with pytest.raises(ConversionError):
        engine.convert(src, B, tmp_path / "2.b", options={"conv.fake.mode": "fail"})
    with pytest.raises(OptionError, match="no step"):
        engine.convert(src, B, tmp_path / "3.b", options={"quality": "1"})
    with pytest.raises(OptionError, match="mode"):
        engine.convert(src, B, tmp_path / "4.b", options={"mode": "nope"})
    with pytest.raises(OptionError, match="not used"):
        engine.convert(src, B, tmp_path / "5.b", options={"conv.other.mode": "ok"})
    assert jobs(engine) == []


def test_split_options_per_step(engine: Engine) -> None:
    route = engine.plan(A, B)
    assert engine.split_options(route, {"mode": "slow"}) == [{"mode": "slow"}, {"mode": "slow"}]


def test_multi_output(engine: Engine, src: Path, tmp_path: Path) -> None:
    report = engine.convert(
        src, B, tmp_path / "pages.b", options={"mode": "multi"}, via=["conv.fake"]
    )
    assert [p.name for p in report.outputs] == ["pages-1.b", "pages-2.b"]
    assert report.warnings == ["two pages"]


def test_relative_outputs_of_a_converter(
    engine: Engine, src: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the worker runs in the root; the reported relative path must not mean the host's cwd
    monkeypatch.chdir(tmp_path)
    report = engine.convert(src, B, tmp_path / "rel.b", options={"mode": "relative"})
    assert report.outputs == [tmp_path / "rel.b"]
    assert (tmp_path / "rel.b").read_text() == "BB:AA HELLO"


def test_multi_output_with_existing_dest(engine: Engine, src: Path, tmp_path: Path) -> None:
    dest = tmp_path / "pages.b"
    dest.write_text("keep")
    opts = {"options": {"mode": "multi"}, "via": ["conv.fake"]}
    report = engine.convert(src, B, dest, **opts)  # type: ignore[arg-type]
    assert [p.name for p in report.outputs] == ["pages-1.b", "pages-2.b"]
    assert dest.read_text() == "keep"
    with pytest.raises(OutputError, match="already exists"):
        engine.convert(src, B, dest, **opts)  # type: ignore[arg-type]
    single = tmp_path / "single.b"
    single.write_text("keep")
    with pytest.raises(OutputError, match="single.b already exists"):
        engine.convert(src, B, single)
    assert single.read_text() == "keep" and jobs(engine) == []


def test_output_is_input_through_another_name(engine: Engine, src: Path) -> None:
    # a hard link stands in for a differently-cased name on a case-insensitive filesystem
    other = src.with_name("other.b")
    os.link(src, other)
    with pytest.raises(OutputError, match="replace the input"):
        engine.convert(src, B, other, overwrite=True)
    assert src.read_text() == "AA hello"


def test_no_overwrite_publish_is_atomic(
    engine: Engine, src: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "race.b"
    real_link = os.link

    def racing_link(a: object, b: object) -> None:
        dest.write_text("theirs")  # another process creates the output right now
        real_link(a, b)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "link", racing_link)
    with pytest.raises(OutputError, match="already exists"):
        engine.convert(src, B, dest)
    assert dest.read_text() == "theirs"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_no_overwrite_publish_without_hard_links(
    engine: Engine, src: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_link(a: object, b: object) -> None:
        raise PermissionError("hard links are not supported")

    monkeypatch.setattr(os, "link", no_link)
    dest = tmp_path / "nolink.b"
    assert engine.convert(src, B, dest).outputs == [dest]
    with pytest.raises(OutputError, match="already exists"):
        engine.convert(src, B, dest)


@pytest.mark.parametrize(("mode", "match"), [("empty", "empty"), ("wrong", "signature")])
def test_output_validation(
    engine: Engine, src: Path, tmp_path: Path, mode: str, match: str
) -> None:
    with pytest.raises(OutputError, match=match):
        engine.convert(src, B, tmp_path / "v.b", options={"mode": mode})
    assert not (tmp_path / "v.b").exists() and jobs(engine) == []


def test_progress(engine: Engine, src: Path, tmp_path: Path) -> None:
    events: list[ProgressEvent] = []
    engine.convert(src, B, tmp_path / "p.b", on_progress=events.append)
    last = events[-1]
    assert last.step == 1 and last.steps == 2 and last.overall == 1.0 and last.module == "conv.fake"


def test_cancel(engine: Engine, src: Path, tmp_path: Path) -> None:
    ev = threading.Event()

    def on_progress(e: ProgressEvent) -> None:
        if e.fraction and e.fraction > 0.05:
            ev.set()

    with pytest.raises(Cancelled):
        engine.convert(
            src, B, tmp_path / "c.b", options={"mode": "slow"}, on_progress=on_progress, cancel=ev
        )
    assert not (tmp_path / "c.b").exists() and jobs(engine) == []
    engine.convert(src, B, tmp_path / "after.b")  # the engine keeps working


def test_crash_recovery(engine: Engine, src: Path, tmp_path: Path) -> None:
    with pytest.raises(WorkerCrashed):
        engine.convert(src, B, tmp_path / "x.b", options={"mode": "crash"})
    assert jobs(engine) == []
    engine.convert(src, B, tmp_path / "y.b")


def test_unavailable_module(tmp_path: Path, src: Path) -> None:
    root, _ = make_root(tmp_path / "r")
    root.config_dir.mkdir()
    root.config_file("conv.fake").write_text("broken = true\n")
    with Engine(root, Snapshot.from_installed(root)) as e:
        with pytest.raises(UnavailableError, match="broken on purpose"):
            e.convert(src, B)
        assert not e.probe("conv.fake").ok


def test_probe_disabled_pairs(engine: Engine) -> None:
    assert engine.graph.plan(A, C).modules == ["conv.fake"]  # declared…
    with pytest.raises(NoRouteError):
        engine.plan(A, C)  # …but its probe disables it


def test_no_route_and_internal(engine: Engine, src: Path) -> None:
    with pytest.raises(NoRouteError):
        engine.convert(src, "c")  # disabled by probe → no route
    with pytest.raises(NoRouteError, match="internal"):
        engine.convert(src, BLOB)


def test_stale_jobs_and_snapshot_file(tmp_path: Path) -> None:
    root, _ = make_root(tmp_path)
    dead = root.jobs_dir / "dead"
    mine = root.jobs_dir / "mine"
    junk = root.jobs_dir / "junk"
    for d in (dead, mine, junk):
        d.mkdir(parents=True)
    (dead / "owner").write_text("999999999")
    (mine / "owner").write_text(str(os.getpid()))
    old = time.time() - 3600
    os.utime(junk, (old, old))
    young = root.jobs_dir / "young"  # another process is creating it right now
    young.mkdir()
    root.instances_dir.mkdir(parents=True, exist_ok=True)
    dead_snap = root.instances_dir / "999999999-abcd.snapshot.json"
    dead_snap.write_text("{}")
    live_snap = root.instances_dir / f"{os.getppid()}-abcd.snapshot.json"
    live_snap.write_text("{}")
    e = Engine(root, Snapshot.from_installed(root))
    assert not dead.exists() and not junk.exists() and mine.exists() and young.exists()
    assert not dead_snap.exists() and live_snap.exists()
    assert not [d for d in root.jobs_dir.iterdir() if d.name.startswith(".")]
    job = e._new_job_dir()
    assert (job / "owner").read_text() == str(os.getpid())
    snap = e.snapshot_file
    assert snap.is_file()
    e.close()
    assert not snap.exists()


def test_engine_uses_env_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, snap = make_root(tmp_path)
    monkeypatch.setenv("XFC_SNAPSHOT", str(snap))
    with Engine(Root(root.path)) as e:
        assert set(e.modules.modules) == {"fmt.blob", "conv.fake", "conv.other"}
