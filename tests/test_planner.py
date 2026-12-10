from __future__ import annotations

import pytest
from helpers import conv, fmt, internal, make_manifest

from xfc_core.errors import NoRouteError, UnknownFormatError
from xfc_core.formats import Catalog
from xfc_core.planner import Graph

PNG, JPEG, WEBP, HEIC, PDF, DOCX = (
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/heic",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
)
JSON, GEOJSON, CSV = "application/json", "application/geo+json", "text/csv"
RASTER = "xfc/raster"


def build(*manifests):  # type: ignore[no-untyped-def]
    ms = [
        make_manifest("fmt.raster", formats=[internal(RASTER)]),
        make_manifest(
            "conv.formats",
            formats=[
                fmt(PNG, "png"),
                fmt(JPEG, "jpg", aliases=["image/jpg"]),
                fmt(WEBP, "webp"),
                fmt(HEIC, "heic"),
                fmt(PDF, "pdf"),
                fmt(DOCX, "docx"),
                fmt(JSON, "json"),
                fmt(GEOJSON, "geojson", parent=JSON),
                fmt(CSV, "csv"),
            ],
        ),
        *manifests,
    ]
    cat = Catalog.build(ms)
    return Graph.build(ms, cat)


PILLOW = make_manifest(
    "conv.pillow",
    conversions=[
        conv([PNG, JPEG, WEBP], [RASTER], 1),
        conv([RASTER], [PNG, JPEG, WEBP], 1, options={"quality": {"type": "int", "default": 90}}),
        conv([PNG, JPEG, WEBP], [PNG, JPEG, WEBP], 1.5),
    ],
)
HEIF = make_manifest("conv.heif", conversions=[conv(HEIC, RASTER, 1)])
OFFICE = make_manifest("conv.office", conversions=[conv(DOCX, PDF, 3)])
PDFIMG = make_manifest("conv.pdfimg", conversions=[conv(PDF, PNG, 2)])
JSONCSV = make_manifest("conv.jsoncsv", conversions=[conv(JSON, CSV, 1)])


def test_direct_beats_more_expensive_fused() -> None:
    g = build(PILLOW)
    r = g.plan(PNG, WEBP)
    # direct edge costs 1.5, decode+encode costs 2
    assert [(s.source, s.target) for s in r.steps] == [(PNG, WEBP)]
    assert r.cost == 1.5


def test_multi_hop_through_internal_and_fusion() -> None:
    g = build(PILLOW, HEIF)
    r = g.plan(HEIC, JPEG)
    assert [(s.module, s.target) for s in r.steps] == [("conv.heif", RASTER), ("conv.pillow", JPEG)]
    assert [run.module for run in r.runs] == ["conv.heif", "conv.pillow"]
    assert r.steps[1].options.defaults() == {"quality": 90}
    assert str(r) == "image/heic → xfc/raster [conv.heif] → image/jpeg [conv.pillow]"


def test_fused_runs() -> None:
    cheap = make_manifest(
        "conv.cheap",
        conversions=[conv([PNG], [RASTER], 1), conv([RASTER], [WEBP], 1)],
    )
    g = build(cheap)
    r = g.plan(PNG, WEBP)
    assert len(r.steps) == 2 and len(r.runs) == 1 and r.runs[0].source == PNG


def test_ties_prefer_fewer_module_switches() -> None:
    a = make_manifest("conv.a", conversions=[conv(PNG, RASTER, 1), conv(RASTER, WEBP, 1)])
    b = make_manifest("conv.b", conversions=[conv(RASTER, WEBP, 1)])
    # conv.b would win the tie by id order without the switch rule
    r = build(b, a).plan(PNG, WEBP)
    assert r.modules == ["conv.a"]


def test_three_modules() -> None:
    g = build(PILLOW, OFFICE, PDFIMG)
    r = g.plan(DOCX, WEBP)
    assert [s.target for s in r.steps] == [PDF, PNG, WEBP]
    assert r.modules == ["conv.office", "conv.pdfimg", "conv.pillow"]
    assert r.cost == pytest.approx(6.5)


def test_internal_never_source_or_target() -> None:
    g = build(PILLOW)
    with pytest.raises(NoRouteError, match="internal"):
        g.plan(RASTER, PNG)
    with pytest.raises(NoRouteError, match="internal"):
        g.plan(PNG, RASTER)


def test_is_a_source() -> None:
    g = build(JSONCSV)
    r = g.plan(GEOJSON, CSV)
    assert r.source == GEOJSON and r.steps[0].source == JSON


def test_target_descendant_accepted() -> None:
    to_geo = make_manifest("conv.geo", conversions=[conv(CSV, GEOJSON, 1)])
    r = build(to_geo).plan(CSV, JSON)
    assert r.steps[-1].target == GEOJSON


def test_same_format_reencode() -> None:
    g = build(PILLOW)
    r = g.plan(PNG, PNG)
    assert len(r.steps) == 1 and r.steps[0].source == r.steps[0].target == PNG
    with pytest.raises(NoRouteError, match="already is"):
        build(JSONCSV).plan(CSV, CSV)
    roundtrip = make_manifest("conv.rt", conversions=[conv(PNG, RASTER, 1), conv(RASTER, PNG, 1)])
    r = build(roundtrip).plan(PNG, PNG)
    assert [s.target for s in r.steps] == [RASTER, PNG] and len(r.runs) == 1


def test_aliases_resolved() -> None:
    r = build(PILLOW).plan("image/jpg", "image/png")
    assert r.source == JPEG
    with pytest.raises(UnknownFormatError):
        build(PILLOW).plan("image/nope", PNG)


def test_exclude_disabled_via() -> None:
    alt = make_manifest("conv.alt", conversions=[conv(PNG, WEBP, 5)])
    g = build(PILLOW, alt)
    assert g.plan(PNG, WEBP).modules == ["conv.pillow"]
    assert g.plan(PNG, WEBP, exclude=["conv.pillow"]).modules == ["conv.alt"]
    assert g.plan(PNG, WEBP, via=["conv.alt"]).modules == ["conv.alt"]
    r = g.plan(PNG, WEBP, disabled={"conv.pillow": [(PNG, WEBP)]})
    assert [s.target for s in r.steps] == [RASTER, WEBP]
    with pytest.raises(NoRouteError):
        g.plan(PNG, WEBP, exclude=["conv.pillow", "conv.alt"])


def test_no_route_details() -> None:
    g = build(PILLOW, JSONCSV)
    with pytest.raises(NoRouteError) as e:
        g.plan(PNG, CSV)
    assert e.value.reachable == {JPEG, WEBP}
    assert e.value.can_reach_target == {JSON, GEOJSON}


def test_max_hops() -> None:
    chain = [f"text/x-{i}" for i in range(12)]
    m = make_manifest(
        "conv.chain",
        conversions=[conv(a, b, 1) for a, b in zip(chain, chain[1:], strict=False)],
    )
    g = build(m)
    assert len(g.plan(chain[0], chain[8]).steps) == 8
    with pytest.raises(NoRouteError):
        g.plan(chain[0], chain[9])


def test_reachable() -> None:
    g = build(PILLOW, HEIF)
    assert g.reachable(HEIC) == {PNG, JPEG, WEBP}
    assert g.can_reach(PNG) == {JPEG, WEBP, HEIC}
