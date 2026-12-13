"""Process entry for every XFileConverter process (DESIGN.md §7.3, decision D1).

Processes are started as::

    <python> -I -c "<SHIM>" <core src> worker conv.pillow@1.4.0
    <python> -I -c "<SHIM>" <core src> entry  entry.cli@1.0.0 -- <args>
    <python> -I -c "<SHIM>" <core src> check  conv.pillow@1.4.0
    <python> -I -c "<SHIM>" <core src> config conv.pillow@1.4.0

``check`` sets up the paths and imports the module's code objects (converter class, entry
target, internal-format APIs, package), then exits 0; the manager uses it to probe a staged
version that isn't a converter. ``config`` loads the module's settings with its own
``migrate_config`` hook, which migrates and saves settings stored by an older schema version;
programs that show or change other modules' settings (``xfc config``) run it first, because only
the module's own process can import its hook (``xfc_core.config.migrate_in_module``).
An ``entry`` process registers itself as a running instance (``xfc_core.instances``) for its
whole life.

An ``entry`` process exits with ``EXIT_CRASH`` (70) when its target can't be imported or raises
an exception that isn't an ``XfcError``; the traceback goes to stderr and to the module's log.
The root launcher uses that code to offer a rollback right after an update
(xfc-manager's DESIGN-launcher.md, L7). ``XfcError`` stays an ordinary error (exit 1).

``-I`` keeps the environment and user site-packages out. The shim puts the given core on
``sys.path`` and calls ``main()``, which reads ``XFC_ROOT`` and ``XFC_SNAPSHOT``, sets up the
module's import paths (its ``src``, the ``src`` of the format and library modules it requires,
and its venv's site-packages), then runs a worker or the entry point.
"""

from __future__ import annotations

import logging
import os
import site
import sys
from pathlib import Path

SHIM = "import sys;sys.path.insert(0,sys.argv.pop(1));from xfc_core.boot import main;main()"
MODES = ("worker", "entry", "check", "config")
EXIT_CRASH = 70  # EX_SOFTWARE: the entry point crashed (not an ordinary error)


def core_src() -> Path:
    """The ``src`` directory of the running core (what a host passes to its workers)."""
    return Path(__file__).resolve().parent.parent


def command(python: Path | str, mode: str, ref: str, args: list[str] | None = None) -> list[str]:
    """The command line that starts ``ref`` (``id@version``) in ``mode`` with this core."""
    if mode not in MODES:
        raise ValueError(f"unknown boot mode {mode!r}")
    cmd = [str(python), "-I", "-c", SHIM, str(core_src()), mode, ref]
    if args:
        cmd += ["--", *args]
    return cmd


def setup_paths(module, modules) -> None:  # type: ignore[no-untyped-def]
    """Import paths for ``module``: its src, its shared requirements' src, its venv, then the
    venvs of its shared requirements (format and library modules with Python dependencies of
    their own). Where two venvs hold the same package, the module's own version wins."""
    shared = modules.shared_requirements(module.id)
    paths = [module.src_dir] + [m.src_dir for m in shared]
    for p in reversed(paths):
        if str(p) not in sys.path:
            sys.path.insert(1, str(p))  # after core (index 0): a module can't shadow core
    for m in (module, *shared):
        sp = m.site_packages()
        if sp is not None and str(sp) not in sys.path:
            site.addsitedir(str(sp))  # appends, and processes .pth files


def _setup_logging(mode: str, root, module_id: str) -> None:  # type: ignore[no-untyped-def]
    level = os.environ.get("XFC_LOG_LEVEL", "INFO").upper()
    handlers: list[logging.Handler]
    if mode in ("worker", "check", "config"):
        # stderr is collected by the host and forwarded to its log
        handlers = [logging.StreamHandler(sys.stderr)]
        fmt = "%(levelname)s %(name)s: %(message)s"
    else:
        root.logs_dir.mkdir(parents=True, exist_ok=True)
        handlers = [logging.FileHandler(root.logs_dir / f"{module_id}.log", encoding="utf-8")]
        fmt = "%(asctime)s %(process)d %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)


def _migrate_hook(package: str):  # type: ignore[no-untyped-def]
    """The package's ``migrate_config`` hook, or None when it has none.

    Only a package that doesn't exist at all counts as "no hook". Any other import failure (a
    broken ``__init__``, a missing dependency of it) propagates: settings loaded without the
    hook would be migrated leniently and lose the values the hook would have converted."""
    import importlib

    try:
        mod = importlib.import_module(package)
    except ModuleNotFoundError as e:
        if e.name != package:
            raise
        return None
    return getattr(mod, "migrate_config", None)


def main(argv: list[str] | None = None) -> None:
    from .context import ModuleContext
    from .errors import XfcError
    from .modules import ModuleSet
    from .objref import import_object
    from .root import Root
    from .state import Snapshot

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] not in MODES:
        sys.exit("usage: boot (worker|entry|check) <module-id>@<version> [-- args]")
    mode, ref, rest = args[0], args[1], args[2:]
    if rest and rest[0] == "--":
        rest = rest[1:]
    module_id, _, version = ref.partition("@")

    try:
        root = Root.from_env()
        snapshot = Snapshot.from_env(root)
        record = snapshot.get(module_id)
        if version and record.version != version:
            raise XfcError(f"{ref} requested, but the snapshot has {module_id}@{record.version}")
        modules = ModuleSet.load(snapshot)
        module = modules.get(module_id)
        setup_paths(module, modules)
        _setup_logging(mode, root, module_id)
        manifest = module.manifest

        if mode == "worker":
            from .worker import serve

            if manifest.kind != "converter":
                raise XfcError(f"{module_id} is a {manifest.kind} module, not a converter")
            ctx = ModuleContext(root, manifest, _migrate_hook(manifest.package))
            format_api = {f.id: f.api for f in modules.catalog if f.internal and f.api}
            sys.exit(serve(ctx, manifest, format_api))

        if mode == "check":
            sys.exit(check(manifest, modules))

        if mode == "config":
            from .config import load_config

            load_config(root, manifest, _migrate_hook(manifest.package))
            sys.exit(0)

        if manifest.entrypoint is None:
            raise XfcError(f"{module_id} is not an entry point")
        from .instances import register

        instance = register(root, snapshot, module_id)  # noqa: F841 - held until exit
        sys.argv = [manifest.entrypoint.launcher, *rest]
        try:
            # imports the package too: a failure in its __init__ is a crash of the entry point
            target = import_object(manifest.entrypoint.target)
            code = target(rest)
        except (XfcError, SystemExit, KeyboardInterrupt):
            raise
        except BaseException:  # noqa: BLE001 - any other failure of the entry point is a crash
            _report_crash(manifest.ref)
            code = EXIT_CRASH
        sys.exit(code)
    except XfcError as e:
        sys.exit(f"xfc: {e}")


def _report_crash(ref: str) -> None:
    import traceback

    logging.getLogger("xfc.core").critical("%s crashed", ref, exc_info=True)
    print(f"xfc: {ref} crashed:", file=sys.stderr)
    traceback.print_exc()


def check(manifest, modules) -> int:  # type: ignore[no-untyped-def]
    """Import everything a module declares. Prints what failed and returns 1, else 0."""
    import importlib

    from .objref import import_object

    refs = []
    if manifest.converter_entry:
        refs.append(manifest.converter_entry)
    if manifest.entrypoint is not None:
        refs.append(manifest.entrypoint.target)
    refs += [f.api for f in manifest.formats if f.internal and f.api]
    failures = []
    try:
        importlib.import_module(manifest.package)
    except Exception as e:  # noqa: BLE001 - report any import failure
        failures.append(f"{manifest.package}: {type(e).__name__}: {e}")
    for ref in refs:
        try:
            import_object(ref)
        except Exception as e:  # noqa: BLE001
            failures.append(f"{ref}: {type(e).__name__}: {e}")
    for line in failures:
        print(f"xfc check {manifest.ref}: {line}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":  # pragma: no cover - always started through the shim
    main()
