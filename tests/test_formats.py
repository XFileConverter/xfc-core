from __future__ import annotations

from pathlib import Path

import pytest
from helpers import conv, fmt, internal, make_manifest

from xfc_core.detect import detect, detect_bytes
from xfc_core.errors import DetectionError, UnknownFormatError
from xfc_core.formats import Catalog

PNG = "89504e470d0a1a0a"
PNG_BYTES = bytes.fromhex(PNG) + b"\x00" * 8
ZIP = "504b0304"


def catalog() -> Catalog:
    a = make_manifest(
        "conv.alpha",
        formats=[
            fmt("image/png", "png", magic=PNG, label="PNG"),
            fmt(
                "image/jpeg", "jpg", "jpeg", magic="ffd8ff", aliases=["image/jpg"], category="image"
            ),
            fmt("image/webp", "webp", magic="52494646 ???????? 57454250"),
            fmt("audio/wav", "wav", magic="52494646 ???????? 57415645"),
            fmt("application/zip", "zip", magic=ZIP),
            fmt("application/json", "json"),
        ],
        conversions=[conv("image/png", "xfc/raster")],
    )
    b = make_manifest(
        "conv.beta",
        formats=[
            fmt("image/png", "png", label="Portable Network Graphics", category="image"),
            fmt("image/jpeg", "jpe", category="photo"),
            fmt("application/geo+json", "geojson", parent="application/json"),
            fmt(
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "docx",
                magic=ZIP,
                parent="application/zip",
            ),
            fmt(
                "application/epub+zip",
                "epub",
                magic=[{"offset": 0, "hex": ZIP}, {"offset": 30, "hex": "6d696d6574797065"}],
                parent="application/zip",
            ),
            fmt("text/plain", "txt", "text"),
            fmt("application/x-tar+gzip", "tar.gz"),
            fmt("application/gzip", "gz", magic="1f8b"),
        ],
    )
    raster = make_manifest(
        "fmt.raster", formats=[internal("xfc/raster", api="xfc_format_raster:R")]
    )
    return Catalog.build([b, raster, a])  # order of input must not matter


def test_merge() -> None:
    c = catalog()
    png = c.get("image/png")
    assert png.extensions == ("png",)  # deduplicated
    assert png.label == "Portable Network Graphics"  # longest label wins
    assert png.declared_by == ("conv.alpha", "conv.beta")
    jpeg = c.get("image/jpeg")
    assert jpeg.extensions == ("jpg", "jpeg", "jpe")
    assert jpeg.category == "image"
    assert any("category" in w.message for w in c.warnings)
    assert c.get("xfc/raster").internal and c.get("xfc/raster").api == "xfc_format_raster:R"


def test_aliases_and_lookup() -> None:
    c = catalog()
    assert c.resolve("image/jpg") == "image/jpeg"
    assert c.resolve("IMAGE/PNG") == "image/png"
    assert "image/jpg" in c and "image/nope" not in c
    assert c.find("jpg").id == "image/jpeg"
    assert c.find(".PNG").id == "image/png"
    assert c.find("image/jpg").id == "image/jpeg"
    with pytest.raises(UnknownFormatError):
        c.find("nope")
    with pytest.raises(UnknownFormatError):
        c.resolve("image/nope")


def test_ambiguous_extension() -> None:
    c = Catalog.build(
        [
            make_manifest("conv.a", formats=[fmt("text/x-a", "dat")]),
            make_manifest("conv.b", formats=[fmt("text/x-b", "dat")]),
        ]
    )
    with pytest.raises(UnknownFormatError, match="ambiguous"):
        c.find("dat")


def test_parents() -> None:
    c = catalog()
    assert c.ancestors("application/geo+json") == ["application/json"]
    assert c.is_a("application/geo+json", "application/json")
    assert not c.is_a("application/json", "application/geo+json")
    assert c.depth("application/zip") == 0


def test_parent_cycle_is_broken() -> None:
    c = Catalog.build(
        [
            make_manifest(
                "conv.a",
                formats=[fmt("text/x-a", parent="text/x-b"), fmt("text/x-b", parent="text/x-a")],
            )
        ]
    )
    assert any("cycle" in w.message for w in c.warnings)
    assert len(c.ancestors("text/x-a")) <= 1


def test_internal_conflicts() -> None:
    c = Catalog.build(
        [
            make_manifest("fmt.raster", formats=[internal("xfc/raster")]),
            make_manifest("fmt.raster2", formats=[internal("xfc/raster2"), internal("xfc/raster")]),
        ]
    )
    assert c.get("xfc/raster").declared_by == ("fmt.raster",)
    assert any("already defined" in w.message for w in c.warnings)


def test_alias_conflicts() -> None:
    c = Catalog.build(
        [
            make_manifest(
                "conv.a", formats=[fmt("text/x-a", aliases=["text/x-shared", "text/x-b"])]
            ),
            make_manifest("conv.b", formats=[fmt("text/x-b", aliases=["text/x-shared"])]),
        ]
    )
    assert c.resolve("text/x-shared") == "text/x-a"
    assert c.resolve("text/x-b") == "text/x-b"
    assert len(c.warnings) == 2


def test_referenced_formats_get_entries() -> None:
    c = Catalog.build([make_manifest("conv.a", conversions=[conv("image/x-new", "image/png")])])
    assert "image/x-new" in c and c.get("image/png").declared_by == ()


@pytest.mark.parametrize(
    ("head", "name", "expected", "method"),
    [
        (PNG_BYTES, "x.bin", "image/png", "magic"),
        (PNG_BYTES, None, "image/png", "magic"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "x", "image/webp", "magic"),
        (b"RIFF\x00\x00\x00\x00WAVEfmt ", "x.webp", "audio/wav", "magic"),
        (b"\xff\xd8\xff\xe0", "photo.jpeg", "image/jpeg", "magic"),
        # same zip signature: the extension decides, else the more general format
        (
            bytes.fromhex(ZIP) + b"\x00" * 40,
            "a.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "magic",
        ),
        (bytes.fromhex(ZIP) + b"\x00" * 40, "a.zip", "application/zip", "magic"),
        (bytes.fromhex(ZIP) + b"\x00" * 40, "a", "application/zip", "magic"),
        # more fixed bytes win
        (bytes.fromhex(ZIP) + b"\x00" * 26 + b"mimetype", "a.zip", "application/epub+zip", "magic"),
        (b'{"type": "x"}', "map.geojson", "application/geo+json", "extension"),
        (b"hello", "README.TXT", "text/plain", "extension"),
        (b"\x1f\x8b\x08", "a.tar.gz", "application/gzip", "magic"),
        (b"xx", "a.tar.gz", "application/x-tar+gzip", "extension"),
        (b"not a png", "broken.png", "image/png", "extension"),
    ],
)
def test_detect_bytes(head: bytes, name: str | None, expected: str, method: str) -> None:
    d = detect_bytes(head, name, catalog())
    assert (d.format, d.method) == (expected, method), d


def test_detect_failures(tmp_path: Path) -> None:
    c = catalog()
    with pytest.raises(DetectionError, match="no installed module"):
        detect_bytes(b"???", "x.unknown", c)
    with pytest.raises(DetectionError, match="empty"):
        detect_bytes(b"", "x.unknown", c)
    with pytest.raises(DetectionError, match="can't read"):
        detect(tmp_path / "missing.png", c)
    with pytest.raises(DetectionError, match="can't read"):
        detect(tmp_path / "missing.png", c, hint="png")  # also when the format is given
    with pytest.raises(DetectionError, match="can't read"):
        detect(tmp_path, c, hint="png")  # a directory
    (tmp_path / "x").write_bytes(b"x")
    with pytest.raises(DetectionError, match="internal"):
        detect(tmp_path / "x", c, hint="xfc/raster")


def test_detect_without_magic_formats(tmp_path: Path) -> None:
    # nothing declares magic bytes (head_size 0): a file with content isn't called "empty"
    p = tmp_path / "in.png"
    p.write_bytes(PNG_BYTES)
    with pytest.raises(DetectionError, match="no installed module"):
        detect(p, Catalog())
    p.write_bytes(b"")
    with pytest.raises(DetectionError, match="empty"):
        detect(p, Catalog())


def test_detect_file(tmp_path: Path) -> None:
    c = catalog()
    p = tmp_path / "image.dat"
    p.write_bytes(PNG_BYTES)
    d = detect(p, c)
    assert d.format == "image/png" and d.candidates[0] == "image/png"
    assert detect(p, c, hint="jpg").format == "image/jpeg"
    assert c.head_size == 38  # epub signature ends at 30 + 8
