# xfc-core design (phase 1)

Status: **accepted** (2026-12-10). All recommendations in §0 were accepted. The approved architecture is in
[xfc-docs/architecture.md](https://xfileconverter.github.io/xfc-docs/architecture/). This document
turns its core parts into a concrete package design. Section 0 lists the points that change or
extend the approved plan. Each one has a recommendation and needs your decision before
implementation starts.

Everything in core is **standard library only** and targets **Python 3.13+**.

---

## 0. Decisions needed

| # | Topic | Problem | Recommendation |
|---|---|---|---|
| D1 | How a process starts | The plan says `runtime/python -I -m xfc_core.boot …`. With `-I`, Python never adds the current directory or a script's directory to `sys.path`, and core isn't installed into the runtime. So `-m xfc_core.boot` can't find core. | Start every process as `python -I -c "<3-line shim>" <args>`. The shim puts the chosen core's `src` on `sys.path` and runs `xfc_core.boot`. The path is computed when the process starts and never stored, so the root stays relocatable. It also makes the "a worker uses the same core as its host" rule automatic. (§7) |
| D2 | Signature (`magic`) semantics | `magic = [{offset, hex}, …]` is ambiguous. The WebP example needs **all** parts to match ("RIFF" at 0 **and** "WEBP" at 8). TIFF needs **either** `II*\0` **or** `MM\0*`. The schema can express only one of the two. | `magic` is a list of **alternatives** (match any). Each alternative is one `{offset, hex}`, and `hex` may contain `??` for "any byte" (spaces are ignored). WebP becomes `{offset = 0, hex = "52494646 ???????? 57454250"}`. Update `.github/ci/manifest.py`, the template comments and conventions.md. |
| D3 | Where per-job option schemas live | `options = "pkg.mod:SCHEMA"` needs an import to read. That breaks principle 2 ("plan, search and render UIs without importing modules"). The CLI couldn't show `--help` for options, and the registry couldn't list them. | Make options an **inline table** in the manifest, using the same field spec as `[tool.xfc.config.fields]`: `[tool.xfc.conversions.options] quality = {type = "int", default = 90, min = 1, max = 100, label = "Quality"}`. Drop the object-reference form. It ends up in `xfc-manifest.json`, so the registry viewer can show options too. |
| D4 | How internal objects cross processes | Core has to turn a `Raster` (or any internal object) into *meta + buffers* and back, but it doesn't know the format module's class. | A format module points to its class in the format declaration: `api = "xfc_format_raster:Raster"`. The class implements `__xfc_dump__() -> (meta, buffers)` and `__xfc_load__(meta, buffers)` (§6.3). This adds one manifest key, `api`, which is allowed only on internal formats. |
| D5 | Phase-1 transport scope | Shared memory, named pipes and mmap are a lot of work, and the phase-1 acceptance test (PNG→WebP through `conv.pillow`) needs none of them. | Phase 1 implements **fused hops** (same module, objects passed in memory) and the **file transport**: the plan's fallback, with buffers written as files in the job dir. Both sit behind a `Transport` interface. Shared memory and pipes come later as drop-in transports, with no API change for converters. |
| D6 | Who owns the manifest rules | The CI script `.github/ci/manifest.py` and core would hold two copies of the same rules. | Core owns them in `xfc_core.manifest`, a port of the CI script plus typed dataclasses. After the first core release, the reusable workflow checks out xfc-core at a pinned tag and runs `python -m xfc_core.manifest validate`. The CI copy is then deleted. Until then, both copies get the same changes (D2–D4). |
| D7 | Version parsing | The plan says to vendor `packaging`. | Write our own ~150-line `xfc_core.versions`. Module versions are already limited to `X.Y.Z[a|b|rcN]`, and specifiers to the 7 operators the CI regex allows. Python packages are resolved by uv, never by us. |
| D8 | `API_VERSION` | The plan has core export `API_VERSION`. But modules already constrain `xfc.core` with a version range, so the two numbers would track the same thing. | No `API_VERSION`. Core exports `__version__` (SemVer of the module) and `PROTOCOL_VERSION` (worker protocol, checked in the handshake). |
| D9 | Phase 1 without a manager | Phase 1 has to run from a dev checkout, but the manager (which writes `state/installed.json`) is phase 2. | Core **reads** `installed.json` (read-only, schema defined in core so manager and core share it). An entry can have a `path` source: a linked repo checkout, whose `.venv` from `uv sync` is the package container. A new `xfcdev.py dev-root` command writes a dev root that links all local module repos. It's the same mechanism `xfc modules link` will use later. |

Smaller choices made without asking (say if you disagree):
- Multi-output conversions (e.g. PDF → one PNG per page) are allowed only on the **last** hop of a route. The engine names the files `<stem>-<n>.<ext>`.
- An "is-a" (`parent`) link is a free, zero-work edge in the graph (§5.2). No new manifest syntax.
- The host keeps one worker per `module@version` alive for a session (a batch of files reuses it). Each worker runs one job at a time.

---

## 1. Package layout

```
src/xfc_core/
├─ __init__.py        __version__, PROTOCOL_VERSION (kept light: boot imports it first)
├─ errors.py          XfcError hierarchy
├─ versions.py        Version, SpecifierSet (D7)
├─ manifest.py        load + validate manifests → Manifest dataclasses; `python -m xfc_core.manifest validate`
├─ schema.py          Field / Schema: declarative typed fields for options and config, parsing from CLI strings
├─ tomlw.py           minimal TOML writer (flat tables of scalars and lists), for config files
├─ formats.py         Format, Signature, Catalog (merge of all declarations)
├─ detect.py          detect(path, catalog) → Detection
├─ planner.py         Graph, Edge, Route, Step; Dijkstra; fusion grouping
├─ root.py            Root: every path in an install root; Root.from_env()
├─ state.py           installed.json reader, ModuleRecord, Snapshot (versions a process uses)
├─ modules.py         ModuleSet: active modules → manifests, dirs, site-packages; builds the Catalog
├─ config.py          load / validate / save config/<id>.toml; migrate hook
├─ context.py         ModuleContext
├─ converter.py       Converter, Job, Progress, Result, Availability   ← API the template imports
├─ boot.py            process entry: path setup, then run an entry point or a worker (§7)
├─ protocol.py        message types + JSON-lines framing (§8)
├─ worker.py          worker side of the protocol (runs inside boot)
├─ host.py            WorkerHandle / WorkerPool: spawn, handshake, probe, run, cancel
├─ transport.py       Transport interface; fused + file transports (D5)
├─ engine.py          Engine: detect → plan → run hops → validate → move into place
├─ objref.py         import "package.module:Attribute" references
├─ proc.py           pid_alive() (Windows-safe; os.kill(pid, 0) would kill there)
└─ testing.py        conformance suite (§10)
```

The public API is `xfc_core.converter` (for converters), `xfc_core.engine.Engine` (for entry
points), `xfc_core.testing` (for module tests) and the errors in `xfc_core.errors`. Everything else
may change in minor releases until 1.0.0.

---

## 2. Versions (`versions.py`)

- `Version.parse("1.4.0rc2")` accepts exactly the convention's grammar. It compares in this order:
  `1.4.0a1 < 1.4.0b1 < 1.4.0rc1 < 1.4.0`.
- `SpecifierSet(">=1.2,<2")` supports `== != <= >= < > ~=` and `==1.2.*`.
  `contains(version, prereleases=False)` works like PEP 440: a pre-release matches only if the
  specifier names one or `prereleases=True` is passed (beta channel).
- The manager's resolver (phase 2) uses the same classes.

## 3. Manifest (`manifest.py`)

- `load_manifest(module_dir) -> Manifest` reads `pyproject.toml`. That's the case for a dev
  checkout and for an installed version, because `module.zip` contains `pyproject.toml`.
  `Manifest.from_json()` reads the normalized `xfc-manifest.json` that the registry serves.
- `validate(module_dir, repo_name=None) -> list[Problem]` ports today's CI checks, changed for
  D2–D4.
- Typed result, all frozen dataclasses:

```python
Manifest(id, kind, version, name, requires: dict[str, SpecifierSet], platforms,
         formats: list[FormatDecl], conversions: list[ConversionDecl],
         converter_entry: str | None, entrypoint: EntrypointDecl | None,
         config: ConfigDecl | None, dependencies: list[str])
FormatDecl(id, label, category, extensions, magic: list[Signature], aliases, parent,
           internal, version, streaming, features, api)
ConversionDecl(index, sources, targets, cost, options: Schema, streaming, preserves)
```

## 4. Field schemas (`schema.py`): options and config

One mechanism for per-job options (D3) and per-module config:

```python
Field(name, type: "str"|"path"|"int"|"float"|"bool"|"enum", default, label, help,
      min, max, choices, secret)
Schema(fields: dict[str, Field])
  .defaults() -> dict
  .validate(values) -> dict          # fills defaults, checks types/ranges, rejects unknown keys
  .parse(key, text) -> value         # "80" → 80, "yes"/"true"/"1" → True; for `--opt k=v` and `xfc config set`
  .describe() -> list[dict]          # for help text and generic forms
```

`path` values are stored relative to the root when they are inside it (portability). Values with
`secret = true` are never logged or printed.

**Config files** (`config.py`): `config/<id>.toml` holds `schema-version` plus only the values that
differ from their defaults, so a changed default in a later version reaches everyone who never
touched the setting. When a module raises its config `schema-version`, its optional
`migrate_config(old: dict, from_version: int) -> dict`, a function in the module's top-level
package, converts the stored values the first time the new version loads its config (boot passes
the hook to `ModuleContext`). Without a hook, values that no longer validate are dropped with a
warning. A file written by a *newer* schema is refused.

## 5. Formats, detection, planning

### 5.1 Catalog (`formats.py`)

`Catalog.build(manifests)` merges the `[[tool.xfc.formats]]` declarations of every active module.
The rules are deterministic: modules are processed in id order.

| Field | Merge rule |
|---|---|
| extensions, magic, aliases, features | union, first-seen order |
| label | longest (the "richest"); a tie goes to the first module |
| category, parent | first declaration; a different value elsewhere gives a `CatalogWarning` |
| internal, version, api | only the owning `format` module may declare an internal format; anyone else → warning, ignored |

- Formats that are only *referenced* in conversions get a bare entry (id only).
- Aliases resolve to the canonical id. If an alias equals a real format id, the real id wins and
  you get a warning.
- `catalog.warnings` lists every conflict. The CLI shows them under `xfc formats --check`, and the
  registry CI shows them as today.

Lookups: `catalog.get(id_or_alias)`, `catalog.by_extension("jpg") -> list[Format]`,
`catalog.ancestors(id)` (the parent chain, guarded against cycles).

### 5.2 Detection (`detect.py`)

`detect(path, catalog, hint=None) -> Detection(format, method, candidates)`:

1. **Magic.** Read the first *N* bytes, where *N* is the furthest byte any signature looks at
   (capped at 64 KiB). Collect every format that has a matching alternative. Rank the matches:
   1. the most fixed (non-`??`) bytes;
   2. a format whose extension matches the file name (longest extension first: `tar.gz` before `gz`);
   3. the **more general** format (fewer ancestors). If a docx declares only the zip signature, a
      file with that signature and no `.docx` name stays `application/zip`, which every zip
      converter can read;
   4. format id.
2. **Extension**, if no signature matched. If several formats share the extension, prefer one that
   declares no magic. A format that declares magic, but whose magic didn't match, is a weak
   candidate.
3. **Parent chain.** Detection returns the most specific format. The planner then treats
   ancestors as "this file also *is a* …" (below), so a geo+json file can use any JSON converter.

Internal formats are never candidates. `method` is `"magic"`, `"extension"` or `"hint"` (the user
passed `--from`). `candidates` keeps the alternatives for error messages and `xfc detect`.

### 5.3 Planner (`planner.py`)

- **Nodes** are format ids. **Edges** are `(module, conversion index, from, to, cost)`, one per
  pair in each `from × to`. Self-loops (`png → png`) are dropped from routing. They stay usable
  for an explicit same-format "re-encode with options" request.
- **Is-a edges**: `X → parent(X)` with cost 0. The file passes through unchanged and no worker
  runs. They are used only in the *source* direction.
- **Target matching**: a route ends when it reaches the target or a descendant of the target.
- **Rules from the plan**: internal formats are never a source or a target; they appear only
  between hops.
- **Dijkstra**. The state also carries the module of the last hop, so ties go to the route with
  fewer module switches (more fusion). The route is limited to 8 hops.
- **Filtering**: edges of modules that are unavailable (probe failed), edges the probe marked as
  disabled (e.g. ffmpeg built without a codec), and modules the user excluded (`--without`).
  `--via conv.x` forces a module.
- **Output**:

```python
Route(steps: list[Step], cost)
Step(module, version, conversion_index, source, target, fused_with_next: bool)
```

  Consecutive steps of the same module are grouped into one **run** (one worker request).
- `plan()` raises `NoRouteError`, which carries the formats reachable from the source and those
  that can reach the target. The CLI uses this to say "no route; install X" with the registry
  catalog later.

Probing is lazy. The engine plans, probes the modules on the chosen route (results cached per
`module@version` for the session), and replans without a module whose probe failed.

## 6. Converter API (`converter.py`)

This is the API the template already imports: `from xfc_core.converter import Converter, Job, Progress, Result`.

```python
class Converter(ABC):
    def __init__(self, ctx: ModuleContext) -> None: self.ctx = ctx
    def probe(self) -> Availability:            # default: available
        return Availability()
    @abstractmethod
    def convert(self, job: Job, progress: Progress) -> Result: ...

@dataclass(frozen=True)
class Job:
    id: str
    source: str                       # format id of this step's input
    target: str                       # format id this step must produce
    input: Path | Any                 # path, or an internal-format object
    output: Path | None               # suggested output file; None when target is internal
    output_dir: Path                  # where extra outputs go (multi-output)
    workdir: Path                     # private scratch dir, deleted after the job
    options: Mapping[str, Any]        # validated against this conversion's option schema
    conversion: int                   # index of the [[tool.xfc.conversions]] entry used

@dataclass
class Result:
    outputs: list[Path] = field(default_factory=list)   # files written (default: [job.output])
    object: Any = None                                   # internal-format object, if target is internal
    warnings: list[str] = field(default_factory=list)

class Progress:
    def update(self, fraction: float | None = None, message: str | None = None) -> None
    def check(self) -> None           # raises Cancelled if the host asked to cancel
    @property
    def cancelled(self) -> bool

@dataclass(frozen=True)
class Availability:
    ok: bool = True
    reason: str | None = None
    disabled: tuple[tuple[str, str], ...] = ()   # (from, to) pairs this install can't do
```

- `Result.outputs` may be left empty when exactly `job.output` was written. The worker fills it in.
- A converter raises any exception to fail. The worker reports it as `ConversionError` with the
  traceback. `progress.update` is throttled to about 10 messages per second.

### 6.3 Internal-format objects (D4)

```python
class Raster:  # lives in xfc-format-raster
    def __xfc_dump__(self) -> tuple[dict, dict[str, bytes | memoryview]]: ...
    @classmethod
    def __xfc_load__(cls, meta: dict, buffers: dict[str, memoryview]) -> "Raster": ...
```

Core calls these methods only when a hop crosses modules. Fused hops pass the object itself.

## 7. Root, state, boot

### 7.1 `Root` (`root.py`)

`Root(path)` computes every path in the layout from the plan (§2 there): `modules/<kind>/<name>/<ver>`,
`config/<id>.toml`, `data/<id>/`, `cache/<id>/`, `cache/jobs/`, `state/…`, `logs/`.
`Root.from_env()` uses `XFC_ROOT` and fails clearly if it isn't set. Only the launcher (phase 3)
discovers the root from its own location.

`runtime_python()` returns `runtime/python-*/…` if present, otherwise (dev root)
`sys._base_executable`. This is the interpreter *without* any venv, so a worker never picks up the
host's packages.

### 7.2 `installed.json` (`state.py`), read-only in core

```json
{
  "schema": 1,
  "root": "/last/seen/root",
  "modules": {
    "conv.pillow": {
      "active":   {"version": "1.4.0", "source": "registry:official", "sha256": "…", "lock": "…"},
      "staged":   null,
      "previous": null,
      "pinned": false, "channel": "stable", "installed_at": "…"
    },
    "fmt.raster": {
      "active": {"version": "0.1.0", "source": "path", "path": "../xfc-format-raster"}
    }
  }
}
```

- A `path` source points to a repo checkout, relative to the root. Its code is `<path>/src` and its
  package container is `<path>/.venv`.
- Core reads only `active`. Phase 2 adds the manager's writer and the rest of the fields.
- A **`Snapshot`** maps module id → (version, dir) for one process. The host builds it once at
  start and passes it to its workers through `XFC_SNAPSHOT`, a JSON file in the job/instance
  state. So a worker always sees the same versions as its host, even if `installed.json` changes
  meanwhile.

### 7.3 `boot.py`

Command line (built by `host.py` and later by the launcher, never typed by hand):

```
<runtime python> -I -c "<shim>" entry  entry.cli@1.0.0  -- <user args>
<runtime python> -I -c "<shim>" worker conv.pillow@1.4.0
```

The shim (D1) is the only thing that knows core's location:

```python
import sys

sys.path.insert(0, sys.argv[1])
del sys.argv[1]
from xfc_core.boot import main

main()
```

Its first argument is core's `src` path. Then `main()`:

1. Reads `XFC_ROOT` and `XFC_SNAPSHOT`. Checks that the requested `id@version` matches the
   snapshot.
2. Computes the module's dir. Calls `site.addsitedir()` on its venv's site-packages (found with
   `sysconfig`'s `venv` scheme, so it works on Windows and POSIX). Puts its `src` on `sys.path`.
   Does the same for the `src` of every `fmt.*` / `lib.*` module it requires (no venv for those).
3. Sets up logging: an entry point logs to `logs/<id>.log`, a worker logs to stderr, which the
   host collects.
4. Builds the `ModuleContext`.
5. `entry`: imports `[tool.xfc.entrypoint].target` and runs `sys.exit(target(argv))`.
   `worker`: runs `worker.serve(ctx, manifest)` (§8).

## 8. Worker protocol (`protocol.py`, `worker.py`, `host.py`)

**Channel.** At start, the worker moves the protocol onto a duplicate of stdout
(`proto = os.fdopen(os.dup(1), "w")`), then points fd 1 and `sys.stdout` at stderr. Stray output
from libraries can't corrupt the stream. The host reads stderr in a thread and forwards it to the
log; the last 50 lines go into crash reports. Messages are one JSON object per line, UTF-8.

| Direction | Message | Fields |
|---|---|---|
| worker → host | `ready` | `protocol`, `module`, `version`, `core` |
| host → worker | `probe` | `id` |
| worker → host | `availability` | `id`, `ok`, `reason`, `disabled` |
| host → worker | `run` | `id`, `steps: [{source, target, conversion, options}]`, `input`, `output`, `output_dir`, `workdir`, `transport` |
| worker → host | `progress` | `id`, `step`, `fraction`, `message` |
| worker → host | `result` | `id`, `outputs`, `object` (transport descriptor, if the run ends on an internal format), `warnings` |
| worker → host | `error` | `id`, `type`, `message`, `traceback` |
| host → worker | `cancel` | `id` |
| host → worker | `shutdown` | |

- **Handshake.** The host refuses a worker whose `protocol` differs from its own.
- **A run covers all fused steps.** The worker executes them in order and passes each result
  object straight to the next step as `job.input`.
- **Cancel.** A reader thread in the worker sets the `Progress` flag, and `progress.check()`
  raises `Cancelled`. The host waits 5 s, then terminates the process, then deletes the job dir.
- **Crash.** EOF on the protocol pipe while a run is open raises `WorkerCrashed(exit_code,
  stderr_tail)`. The pool replaces the worker for the next job.

## 9. Engine (`engine.py`)

```python
engine = Engine(root, snapshot)          # builds ModuleSet + Catalog
report = engine.convert(src: Path, target: str, dest: Path, *, source: str | None = None,
                        options: dict[str, str] | None = None, overwrite=False,
                        on_progress=None, cancel: threading.Event | None = None)
engine.close()                           # shuts the worker pool down
```

1. Detect the source (or take `--from`). Resolve the target id or alias. Plan.
2. Split user options among the hops: `key=value` goes to every hop whose schema has `key`.
   `module.key=value` disambiguates. A key no hop knows is an error.
3. Create `cache/jobs/<job-id>/`, holding an `owner` file with the pid, `step-<n>/` dirs and
   `work/`.
4. Run each run in its module's worker. Between modules, an internal object goes through the
   transport (D5); a file goes through the job dir.
5. Validate the final outputs: they exist, they're non-empty, and when the target declares magic,
   detection agrees.
6. Move the outputs into place with `os.replace` from a temp name in the destination dir (copy
   first when crossing filesystems). Never overwrite unless `overwrite` is set.
7. Delete the job dir, whether the job succeeded, failed or was cancelled. At start, the engine
   also deletes job dirs whose owner pid is dead.

Reading from stdin and writing to stdout (`-`) are the CLI's job: it spools to a temp file and
calls the engine with paths.

## 10. Conformance suite (`xfc_core.testing`)

Used by every converter and format module in its tests (and so in the release workflow):

```python
# tests/test_conformance.py in a converter repo
from xfc_core.testing import conformance_tests

globals().update(conformance_tests(samples="tests/samples"))
```

It generates pytest tests (pytest is imported lazily; core itself stays stdlib-only):
- the manifest validates with no errors;
- the module starts in a real worker (handshake) and its probe works; if the probe says the module
  is unavailable here (e.g. a missing binary), the conversion tests are skipped with the reason;
- for each declared conversion edge with a sample file of its `from` format in `tests/samples/`,
  the edge runs through a real worker in a temp root that links the module under test. Edges into
  an internal format are chained with the module's own edges out of it (decode → encode). Outputs
  must exist, be non-empty and match the target's signature.

The format and library modules the converter requires must be checkouts too: they're taken from
`conformance_tests(modules={"fmt.raster": path})` or from sibling directories (`../xfc-format-raster`,
the workspace layout). If one is missing, the worker tests are skipped with a message naming it.
In CI, the reusable test workflow clones them and lists their directory in `XFC_MODULE_DIRS`.

Format modules get `format_conformance_tests(factory)`: the manifest is valid, internal formats
declare `api`, and every object from `factory()` survives each transport unchanged (dump → load →
dump gives identical meta and buffers).

## 11. Other modules in phase 1

- **xfc-format-raster** (`fmt.raster`): `Raster` dataclass (width, height, mode, bit depth,
  ICC, frames, EXIF/XMP, buffers) + `__xfc_dump__` / `__xfc_load__`. Stdlib only.
- **xfc-conv-pillow** (`conv.pillow`): PNG/JPEG/WebP/GIF/BMP/TIFF ↔ each other and ↔ `xfc/raster`,
  with `quality`, `lossless`, `optimize` options.
- **xfc-cli** (`entry.cli`): `xfc convert IN [-o OUT] -t FMT [--from FMT] [--opt k=v]…`,
  `xfc detect`, `xfc formats`, `xfc routes FROM TO`, `xfc config list|get|set`.
- **xfc-dev**: `xfcdev.py dev-root [PATH]` writes a dev root (D9) that links every local module
  checkout, and runs `uv sync` in each.

## 12. Implementation order and tests

Each step is a commit with its tests. Steps 1–5 don't start any process.

1. `errors`, `versions`, `schema`, `tomlw` — ordering, specifiers incl. pre-releases, field
   validation and parsing, TOML round-trip.
2. `manifest` — port of the 21 CI tests plus D2–D4 cases. Then the CI copy, template and docs
   get the same changes.
3. `formats` + `detect` — merge rules and conflicts, aliases, magic with `??`, ranking, extension
   fallback, descendant-beats-parent.
4. `planner` — multi-hop, internal formats only in between, is-a edges, fusion grouping,
   filtering, `NoRouteError` details.
5. `root`, `state`, `modules`, `config`, `context` — temp roots, path sources, defaults,
   validation, migrate hook.
6. `converter`, `protocol`, `worker`, `host`, `boot`, `transport` — a fake converter in
   `tests/fixtures/` (stdlib only): handshake, fused run, progress, cancel, crash, stray prints
   on stdout.
7. `engine` — end to end with fake converters: multi-hop across two fake modules through the file
   transport, atomic placement, cleanup after cancel and crash.
8. `testing` — run the suite against the fake converter.

Then `xfc-format-raster`, `xfc-conv-pillow` and `xfc-cli`, and finally the phase-1 acceptance test:
PNG→WebP through a worker from a dev root.

---

## 13. Changes in 0.2.0 (for the manager, phase 2)

Decided in xfc-manager's DESIGN.md (M1, M3, M4):
- **Manager on the path (M1):** `manager` is a shared kind like `format` and `library`. A module that
  requires `xfc.manager` gets its `src` on `sys.path` (one copy, no venv).
- **Runtime pointer (M3):** `installed.json` may hold `"runtime": {"python": "3.13.18"}`, and
  `Root.runtime_python()` uses `runtime/python-3.13.18/`. Without a pointer it takes the newest
  `runtime/python-*` by version (it used to sort by text, so 3.13.9 beat 3.13.10).
- **Instances (M4):** `xfc_core.lock.FileLock` (`fcntl.flock` / `msvcrt.locking`) and
  `xfc_core.instances`. Boot registers every `entry` process as
  `state/instances/<pid>-<token>.instance.{lock,json}`. The lock is held for the process's life,
  and the JSON (its snapshot) is written after the lock is taken. `live_instances(root)` treats an
  instance as alive exactly when its lock is held, and removes the files of dead ones.
- **Boot mode `check`:** sets up the module's paths, imports its package, converter class, entry
  target and internal-format APIs, and exits 0 (1 with the failures on stderr). The manager
  probes staged non-converter modules with it.
- **`Root` paths** for the manager: `downloads_dir`, `uv_cache_dir`, `index_cache_dir`,
  `config_backup_dir`, `manager_lock`, `sources_file`, `secrets_file`, `runtime_dir_for(version)`.

## 14. Changes in 0.3.0 (for the launcher, phase 3)

Decided in xfc-manager's DESIGN-launcher.md (L3, L7):
- **Launcher parent (L3):** the root launcher registers as an instance (`module = "launcher"`) and
  passes its token to the entry point in `XFC_LAUNCHER`. `register()` stores that token as the
  instance's `parent`; `InstanceInfo` has `token` and `parent`. `others_running()` leaves out the
  caller's own launcher, so an entry point under its launcher is still the only instance.
- **Crash exit code (L7):** an `entry` process exits with `boot.EXIT_CRASH` (70) when its target
  can't be imported or raises anything but `XfcError`, `SystemExit` or `KeyboardInterrupt`. The
  traceback goes to stderr and the module's log. `XfcError` stays an ordinary error (exit 1).
  The instance is now registered before the target is imported.
- **`Root` paths:** `launch_file` (`state/launch.ptr`) and `restart_dir` (`state/restart/`).

## 15. Changes in 0.4.0 (for distribution, phase 5)

Decided in xfc-docs `design/distribution.md` (P7): an instance file records the interpreter its
process runs (`"python"`, relative to the root when inside it). `InstanceInfo.python` and
`uses_path(dir)` let the manager's `gc` keep an old `runtime/python-X.Y.Z/` until the last
process using it has ended.
