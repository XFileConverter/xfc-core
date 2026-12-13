from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from helpers import install, manifest_data

from xfc_core import boot
from xfc_core.instances import ENV_LAUNCHER, live_instances, others_running, register
from xfc_core.lock import FileLock, LockBusy, is_locked
from xfc_core.modules import ModuleSet
from xfc_core.root import Root
from xfc_core.state import Snapshot

CORE_SRC = str(boot.core_src())


@pytest.fixture
def root(tmp_path: Path) -> Root:
    r = Root(tmp_path / "root")
    r.path.mkdir()
    return r


# The base interpreter, not a venv's: on Windows a venv's python.exe is a launcher that runs the
# real interpreter as a child process, so its pid (and kill()) would miss the process under test.
PYTHON = getattr(sys, "_base_executable", sys.executable)


def _holder(script: str, *args: str) -> subprocess.Popen[str]:
    """A child process that runs ``script``, prints its pid and waits for stdin to close."""
    code = f"import os, sys; sys.path.insert(0, {CORE_SRC!r})\n" + textwrap.dedent(script)
    code += "\nprint(os.getpid(), flush=True)\nsys.stdin.read()\n"
    proc = subprocess.Popen(
        [PYTHON, "-I", "-c", code, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    proc.child_pid = int(proc.stdout.readline())  # type: ignore[attr-defined]
    return proc


def _stop(proc: subprocess.Popen[str], kill: bool = False) -> None:
    if kill:
        proc.kill()
    else:
        assert proc.stdin is not None
        proc.stdin.close()
    proc.wait(timeout=30)


# ---- lock ---------------------------------------------------------------------------------


def test_lock_in_process(tmp_path: Path) -> None:
    path = tmp_path / "a.lock"
    assert not is_locked(path)  # missing file
    with FileLock(path) as lock:
        assert lock.locked and is_locked(path)
        with pytest.raises(LockBusy):
            FileLock(path).acquire()
        with pytest.raises(LockBusy):
            FileLock(path).acquire(timeout=0.2)
    assert not is_locked(path)
    lock.release()  # releasing twice is harmless


def test_lock_across_processes_and_crash(tmp_path: Path) -> None:
    path = tmp_path / "b.lock"
    script = """
    from xfc_core.lock import FileLock
    lock = FileLock(sys.argv[1]).acquire()
    """
    proc = _holder(script, str(path))
    try:
        assert is_locked(path)
        with pytest.raises(LockBusy):
            FileLock(path).acquire()
    finally:
        _stop(proc, kill=True)  # the OS releases the lock of a killed process
    assert not is_locked(path)
    FileLock(path).acquire().release()


def test_lock_does_not_block_reading(tmp_path: Path) -> None:
    path = tmp_path / "c.lock"
    path.write_text("content")
    with FileLock(path):
        assert path.read_text() == "content"


# ---- instances ----------------------------------------------------------------------------


def test_register_and_close(root: Root) -> None:
    install(root, manifest_data("conv.x", version="1.2.0"))
    inst = register(root, Snapshot.from_installed(root), "entry.cli")
    found = live_instances(root)
    assert len(found) == 1
    info = found[0]
    assert info.pid == os.getpid() and info.module == "entry.cli"
    assert info.uses("conv.x", "1.2.0") and not info.uses("conv.x", "1.0.0")
    exe = Path(os.path.abspath(sys.executable))
    assert info.python == Path(os.path.realpath(exe.parent)) / exe.name
    assert info.uses_path(exe.parent)
    assert not info.uses_path(root.path)
    assert others_running(root) == []  # the caller itself doesn't count
    inst.close()
    inst.close()
    assert live_instances(root) == []
    assert list(root.instances_dir.iterdir()) == []


def test_root_through_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = Root(tmp_path / "real")
    runtime = real.runtime_dir / "3.13.1"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin" / "python3").symlink_to(sys.executable)
    (tmp_path / "link").symlink_to(real.path)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "link/runtime/3.13.1/bin/python3"))
    inst = register(Root(tmp_path / "link"), Snapshot.from_installed(real), "entry.cli")
    try:
        data = json.loads(inst.json_file.read_text())
        assert data["python"] == "runtime/3.13.1/bin/python3"  # stored relative to the root
        (info,) = live_instances(real)
        assert info.python == runtime / "bin" / "python3"
        assert info.uses_path(runtime)
        assert info.uses_path(tmp_path / "link" / "runtime" / "3.13.1")
        assert not info.uses_path(real.runtime_dir / "3.12.0")
    finally:
        inst.close()


LAUNCHER_HOLDER = """
from xfc_core.instances import register
from xfc_core.root import Root
from xfc_core.state import Snapshot
r = Root(sys.argv[1])
inst = register(r, Snapshot.from_installed(r), "launcher")
"""


def test_own_launcher_is_not_another_instance(root: Root, monkeypatch: pytest.MonkeyPatch) -> None:
    install(root, manifest_data("conv.x"))
    monkeypatch.delenv(ENV_LAUNCHER, raising=False)
    proc = _holder(LAUNCHER_HOLDER, str(root.path))
    try:
        (launcher,) = others_running(root)
        assert launcher.module == "launcher" and launcher.parent is None
        assert launcher.token.startswith(f"{proc.child_pid}-")  # type: ignore[attr-defined]
        # this process plays the entry point the launcher started
        monkeypatch.setenv(ENV_LAUNCHER, launcher.token)
        inst = register(root, Snapshot.from_installed(root), "entry.cli")
        try:
            assert others_running(root) == []
            mine = [i for i in live_instances(root) if i.pid == os.getpid()]
            assert [i.parent for i in mine] == [launcher.token]
            assert mine[0].token == inst.token
        finally:
            inst.close()
        # a launcher token that isn't ours: the launcher counts again
        monkeypatch.setenv(ENV_LAUNCHER, "1-other")
        assert [i.token for i in others_running(root)] == [launcher.token]
    finally:
        _stop(proc)


def test_other_process_alive_then_dead(root: Root) -> None:
    install(root, manifest_data("conv.x"))
    script = """
    from xfc_core.instances import register
    from xfc_core.root import Root
    from xfc_core.state import Snapshot
    r = Root(sys.argv[1])
    inst = register(r, Snapshot.from_installed(r), "entry.demo")
    """
    proc = _holder(script, str(root.path))
    try:
        others = others_running(root)
        assert [i.pid for i in others] == [proc.child_pid]  # type: ignore[attr-defined]
        assert others[0].versions == {"conv.x": "1.0.0"}
    finally:
        _stop(proc, kill=True)  # no chance to clean up: files stay, but the lock is gone
    assert len(list(root.instances_dir.glob("*.json"))) == 1
    assert others_running(root) == []
    assert list(root.instances_dir.iterdir()) == []  # dead instance cleaned up


def test_clean_exit_removes_files(root: Root) -> None:
    install(root, manifest_data("conv.x"))
    script = """
    from xfc_core.instances import register
    from xfc_core.root import Root
    from xfc_core.state import Snapshot
    r = Root(sys.argv[1])
    inst = register(r, Snapshot.from_installed(r), "entry.demo")
    """
    proc = _holder(script, str(root.path))
    _stop(proc)
    assert list(root.instances_dir.iterdir()) == []


def test_json_without_lock_is_dead(root: Root) -> None:
    root.instances_dir.mkdir(parents=True)
    (root.instances_dir / "123-abcd.instance.json").write_text("{}")
    assert live_instances(root, cleanup=False) == []
    assert (root.instances_dir / "123-abcd.instance.json").exists()
    assert live_instances(root) == []
    assert list(root.instances_dir.iterdir()) == []


def test_unreadable_live_instance_is_reported(root: Root) -> None:
    root.instances_dir.mkdir(parents=True)
    (root.instances_dir / "1-x.instance.json").write_text("not json")
    with FileLock(root.instances_dir / "1-x.instance.lock"):
        found = live_instances(root)
    assert len(found) == 1 and found[0].versions == {}


# ---- runtime pointer ----------------------------------------------------------------------


def _fake_runtime(root: Root, version: str) -> Path:
    d = root.runtime_dir_for(version)
    exe = d / ("python.exe" if sys.platform == "win32" else "bin/python3")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    return exe


def test_runtime_newest_by_version(root: Root) -> None:
    _fake_runtime(root, "3.13.9")
    newest = _fake_runtime(root, "3.13.10")  # text order would pick 3.13.9
    assert root.runtime_python() == newest


def test_runtime_pointer(root: Root) -> None:
    pointed = _fake_runtime(root, "3.13.9")
    _fake_runtime(root, "3.13.10")
    root.state_dir.mkdir()
    root.installed_file.write_text(
        json.dumps({"schema": 1, "runtime": {"python": "3.13.9"}, "modules": {}})
    )
    assert root.runtime_python() == pointed
    root.installed_file.write_text(
        json.dumps({"schema": 1, "runtime": {"python": "3.14.0"}, "modules": {}})
    )
    with pytest.raises(Exception, match="3.14.0"):
        root.runtime_python()


def test_new_paths(root: Root) -> None:
    assert root.sources_file == root.path / "config/sources.toml"
    assert root.secrets_file == root.path / "config/secrets.toml"
    assert root.downloads_dir == root.path / "cache/downloads"
    assert root.uv_cache_dir == root.path / "cache/uv"
    assert root.index_cache_dir == root.path / "state/index-cache"
    assert root.manager_lock == root.path / "state/manager.lock"
    assert root.config_backup_dir == root.path / "state/config-backup"
    assert root.launch_file == root.path / "state/launch.ptr"
    assert root.restart_dir == root.path / "state/restart"


# ---- manager on the path (M1) -------------------------------------------------------------


def test_manager_is_a_shared_requirement(root: Root) -> None:
    install(root, manifest_data("xfc.manager", version="0.1.0"))
    install(root, manifest_data("lib.util", requires={"xfc.manager": ">=0.1"}))
    entry = {"entrypoint": {"launcher": "xfc-cli", "target": "xfc_cli.main:run"}}
    install(
        root,
        manifest_data(
            "entry.cli", requires={"xfc.manager": ">=0.1,<1", "lib.util": ">=1"}, extra=entry
        ),
    )
    modules = ModuleSet.load(Snapshot.from_installed(root))
    assert not modules.problems
    assert [m.id for m in modules.shared_requirements("entry.cli")] == ["lib.util", "xfc.manager"]
    assert [m.id for m in modules.shared_requirements("lib.util")] == ["xfc.manager"]


# ---- boot: check mode and instance registration -------------------------------------------


def _env(root: Root) -> dict[str, str]:
    env = {**os.environ, "XFC_ROOT": str(root.path)}
    env.pop("XFC_SNAPSHOT", None)
    return env


def test_boot_check(root: Root) -> None:
    good = manifest_data(
        "entry.good", extra={"entrypoint": {"launcher": "g", "target": "xfc_good.main:run"}}
    )
    install(root, good, files={"main.py": "def run(argv):\n    return 0\n"})
    bad = manifest_data(
        "entry.bad", extra={"entrypoint": {"launcher": "b", "target": "xfc_bad.main:run"}}
    )
    install(root, bad, files={"main.py": "import no_such_module_xyz\n"})
    py = root.runtime_python()
    ok = subprocess.run(
        boot.command(py, "check", "entry.good@1.0.0"),
        env=_env(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ok.returncode == 0, ok.stderr
    fail = subprocess.run(
        boot.command(py, "check", "entry.bad@1.0.0"),
        env=_env(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert fail.returncode == 1 and "no_such_module_xyz" in fail.stderr
    assert not (root.logs_dir / "entry.good.log").exists()


ENTRY_SEES_ITSELF = """
import json, os
from pathlib import Path

def run(argv):
    from xfc_core.instances import live_instances
    from xfc_core.root import Root
    found = live_instances(Root(os.environ["XFC_ROOT"]))
    Path(os.environ["XFC_ROOT"], "seen.json").write_text(
        json.dumps([[i.pid, i.module, i.versions] for i in found]))
    return 0
"""


def test_entry_registers_instance(root: Root) -> None:
    data = manifest_data(
        "entry.demo", extra={"entrypoint": {"launcher": "d", "target": "xfc_demo.main:run"}}
    )
    install(root, data, files={"main.py": ENTRY_SEES_ITSELF})
    proc = subprocess.run(
        boot.command(root.runtime_python(), "entry", "entry.demo@1.0.0"),
        env=_env(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    seen = json.loads((root.path / "seen.json").read_text())
    assert len(seen) == 1 and seen[0][1] == "entry.demo"
    assert seen[0][2] == {"entry.demo": "1.0.0"}
    assert list(root.instances_dir.iterdir()) == []  # removed at exit


CRASHY = """
import sys
from xfc_core.errors import XfcError

def run(argv):
    what = argv[0]
    if what == "raise":
        raise RuntimeError("boom")
    if what == "xfc":
        raise XfcError("an ordinary error")
    if what == "exit":
        sys.exit(3)
    return int(what)
"""


@pytest.mark.parametrize(
    ("arg", "code", "text"),
    [
        ("raise", 70, "RuntimeError: boom"),
        ("xfc", 1, "an ordinary error"),
        ("exit", 3, ""),
        ("0", 0, ""),
        ("4", 4, ""),
    ],
)
def test_entry_exit_codes(root: Root, arg: str, code: int, text: str) -> None:
    data = manifest_data(
        "entry.crashy", extra={"entrypoint": {"launcher": "c", "target": "xfc_crashy.main:run"}}
    )
    install(root, data, files={"main.py": CRASHY})
    proc = subprocess.run(
        boot.command(root.runtime_python(), "entry", "entry.crashy@1.0.0", [arg]),
        env=_env(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == code, proc.stderr
    assert text in proc.stderr
    if code == boot.EXIT_CRASH:
        assert "Traceback" in proc.stderr
        assert "RuntimeError: boom" in (root.logs_dir / "entry.crashy.log").read_text()
    assert list(root.instances_dir.iterdir()) == []


def test_entry_import_failure_is_a_crash(root: Root) -> None:
    data = manifest_data(
        "entry.broken", extra={"entrypoint": {"launcher": "b", "target": "xfc_broken.main:run"}}
    )
    install(root, data, files={"main.py": "import no_such_module_xyz\n"})
    proc = subprocess.run(
        boot.command(root.runtime_python(), "entry", "entry.broken@1.0.0"),
        env=_env(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == boot.EXIT_CRASH
    assert "no_such_module_xyz" in proc.stderr


def test_entry_broken_package_is_a_crash(root: Root) -> None:
    data = manifest_data(
        "entry.badinit", extra={"entrypoint": {"launcher": "b", "target": "xfc_badinit.main:run"}}
    )
    install(
        root,
        data,
        files={"__init__.py": "raise RuntimeError('broken init')\n", "main.py": CRASHY},
    )
    proc = subprocess.run(
        boot.command(root.runtime_python(), "entry", "entry.badinit@1.0.0", ["0"]),
        env=_env(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == boot.EXIT_CRASH, proc.stderr
    assert "RuntimeError: broken init" in proc.stderr
    assert "broken init" in (root.logs_dir / "entry.badinit.log").read_text()
    assert list(root.instances_dir.iterdir()) == []
