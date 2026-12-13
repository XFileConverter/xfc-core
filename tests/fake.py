"""A fake install root with stdlib-only test modules, for worker and engine tests.

- ``fmt.blob`` defines the internal format ``xfc/blob`` (class ``Blob``: text in one buffer).
- ``conv.fake`` converts text/x-a → text/x-b ("BB:" + upper-case), also through ``xfc/blob``.
  Its ``mode`` option picks a behaviour: ok, fail, crash, print, slow, hang, multi, empty, wrong,
  relative (reports its output relative to the working directory).
- ``conv.other`` decodes text/x-c → xfc/blob, so routes c → b cross modules.
"""

from __future__ import annotations

from pathlib import Path

from helpers import conv, fmt, install, internal, manifest_data

from xfc_core.root import Root
from xfc_core.state import Snapshot

A, B, C, BLOB = "text/x-a", "text/x-b", "text/x-c", "xfc/blob"

MODE = {
    "mode": {
        "type": "enum",
        "default": "ok",
        "choices": [
            "ok",
            "fail",
            "crash",
            "print",
            "slow",
            "hang",
            "multi",
            "empty",
            "wrong",
            "relative",
        ],
        "label": "Behaviour",
    }
}

BLOB_CODE = """
class Blob:
    def __init__(self, text):
        self.text = text

    def __xfc_dump__(self):
        return {"length": len(self.text)}, {"text": self.text.encode("utf-8")}

    @classmethod
    def __xfc_load__(cls, meta, buffers):
        text = bytes(buffers["text"]).decode("utf-8")
        assert len(text) == meta["length"]
        return cls(text)
"""

FAKE_CODE = """
import os
import sys
import time
from pathlib import Path

from xfc_core.converter import Availability, Converter, Result
from xfc_format_blob import Blob


class Plugin(Converter):
    def probe(self):
        if self.ctx.config["broken"]:
            return Availability.unavailable("broken on purpose")
        return Availability(disabled=(("text/x-a", "text/x-c"),))

    def convert(self, job, progress):
        mode = job.options.get("mode", "ok")
        if mode == "crash":
            sys.stderr.write("about to crash\\n")
            sys.stderr.flush()
            os._exit(3)
        if mode == "fail":
            raise ValueError("failed on purpose")
        if mode == "print":
            print("stray output")
            os.write(1, b"native stray output\\n")
        if mode == "slow":
            for i in range(200):
                progress.update(i / 200, f"step {i}")
                progress.check()
                time.sleep(0.02)
        if mode == "hang":
            time.sleep(60)
        text = job.input.text if isinstance(job.input, Blob) else job.input.read_text()
        if job.output is None:
            return Result(object=Blob(text))
        if mode == "empty":
            job.output.write_text("")
            return Result()
        if mode == "wrong":
            job.output.write_text("not the target format")
            return Result()
        job.output.write_text("BB:" + text.upper())  # text/x-b files start with "BB"
        progress.update(1.0, "done")
        if mode == "multi":
            extra = job.output_dir / "page2.b"
            extra.write_text("BB:PAGE 2")
            return Result(outputs=[job.output, extra], warnings=["two pages"])
        if mode == "relative":
            return Result(outputs=[Path(os.path.relpath(job.output))])
        return Result(warnings=["fake warning"] if text == "warn" else [])
"""

OTHER_CODE = """
from xfc_core.converter import Converter, Result
from xfc_format_blob import Blob


class Plugin(Converter):
    def convert(self, job, progress):
        return Result(object=Blob(job.input.read_text() + "+c"))
"""


def make_root(tmp_path: Path) -> tuple[Root, Path]:
    """A root with the fake modules installed; returns (root, snapshot file)."""
    root = Root(tmp_path / "root")
    root.path.mkdir(parents=True, exist_ok=True)
    install(
        root,
        manifest_data("fmt.blob", formats=[internal(BLOB, api="xfc_format_blob:Blob")]),
        files={"__init__.py": BLOB_CODE},
    )
    install(
        root,
        manifest_data(
            "conv.fake",
            formats=[
                fmt(A, "a", magic="41 41"),  # files start with "AA"
                fmt(B, "b", magic="42 42"),  # files start with "BB"
                fmt(C, "c"),
            ],
            conversions=[
                conv(A, B, 3, options=MODE),
                conv(A, BLOB, 1, options=MODE),
                conv(BLOB, B, 1, options=MODE),
                conv(A, C, 1),
            ],
            config={
                "schema-version": 1,
                "fields": {"broken": {"type": "bool", "default": False, "label": "Broken"}},
            },
        ),
        files={"plugin.py": FAKE_CODE},
    )
    install(
        root,
        manifest_data("conv.other", conversions=[conv(C, BLOB, 1)]),
        files={"plugin.py": OTHER_CODE},
    )
    snap = Snapshot.from_installed(root).write(root.state_dir / "snapshot-test.json")
    return root, snap
