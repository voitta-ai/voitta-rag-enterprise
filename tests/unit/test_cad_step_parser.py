"""Tests for the STEP CAD parser.

We can't easily ship a binary STEP fixture (and committing a real
file means committing a CAD project's geometry too — not worth it).
Instead each test synthesizes a minimal STEP via OCP's
``STEPControl_Writer`` from a primitive geometry built in-memory.

Tests are skipped automatically if ``cadquery-ocp`` is not installed
locally; the CI image and the deploy box both have it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

# Skip the whole module if OCP isn't available — keeps the suite green
# on a contributor's laptop without the ~500 MB dependency.
ocp = pytest.importorskip("OCP")

from voitta_rag_enterprise.services.parsers.cad_step_parser import (  # noqa: E402
    CadStepParser,
    _bucket_labels,
    _clean_part_name,
    _dedupe_to_topmost,
    _route_name,
    _slugify,
)


# ---------------------------------------------------------------------------
# Pure-function tests — no OCP runtime needed
# ---------------------------------------------------------------------------


def test_route_name_double_colon() -> None:
    g, p = _route_name("Runway A :: p400")
    assert g == "Runway A"
    assert p == "p400"


def test_route_name_bracket_group() -> None:
    g, p = _route_name("Bearing 60206 [Floor pulley RR-a]")
    assert g == "Floor pulley RR-a"
    assert p == "Bearing 60206"


def test_route_name_unrouted_returns_fallback() -> None:
    """Anything that doesn't match either convention returns
    ``(None, name)`` — the caller buckets that under Unclassified
    rather than dropping it."""
    g, p = _route_name("Assembly 01-153.02.402")
    assert g is None
    assert p == "Assembly 01-153.02.402"


def test_route_name_skips_origin_markers() -> None:
    """FreeCAD-exported STEP files often contain ``OriginNNN`` nodes
    for the per-body coordinate system. They carry no geometry."""
    g, p = _route_name("Origin042")
    assert g is None and p is None


def test_clean_part_name_strips_instance_counter() -> None:
    """``Bearing 60206 (GOST 7242)003`` → ``Bearing 60206 (GOST 7242)``
    (the trailing 003 is a FreeCAD per-instance counter)."""
    assert _clean_part_name("Bearing 60206 (GOST 7242)003") == "Bearing 60206 (GOST 7242)"


def test_clean_part_name_keeps_space_separated_numbers() -> None:
    """``Bearing 60206`` (no instance suffix) must NOT be mangled —
    60206 is the real part number, not a counter."""
    assert _clean_part_name("Bearing 60206") == "Bearing 60206"


def test_dedupe_to_topmost_drops_descendants() -> None:
    """An XCAF entry like ``0:1:1`` covers ``0:1:1:3`` via
    ``GetShape``'s chained-location semantics; the descendant must be
    dropped or the leaf's local Location gets re-applied on top of
    the ancestor's already-positioned compound."""
    entries = ["0:1:1:3", "0:1:1", "0:1:1:5", "0:1:2:7"]
    out = _dedupe_to_topmost(entries)
    # Order preserved relative to input; only the topmost entries
    # under each ancestor survive.
    assert out == ["0:1:1", "0:1:2:7"]


def test_dedupe_to_topmost_keeps_unrelated_siblings() -> None:
    """Sibling entries — same depth, different last segment — share
    no ancestor relationship; both must be kept."""
    entries = ["0:1:1:3", "0:1:1:4", "0:1:2:9"]
    assert _dedupe_to_topmost(entries) == entries


def test_dedupe_to_topmost_handles_duplicates() -> None:
    """Exact duplicates collapse to one without breaking dedupe of
    actual descendants."""
    entries = ["0:1:1", "0:1:1", "0:1:1:3"]
    assert _dedupe_to_topmost(entries) == ["0:1:1"]


def test_slugify_collision_resolution() -> None:
    seen: set[str] = set()
    assert _slugify("Foo Bar", seen) == "foo-bar"
    assert _slugify("Foo Bar", seen) == "foo-bar-2"
    assert _slugify("Foo  Bar!!", seen) == "foo-bar-3"


# ---------------------------------------------------------------------------
# Routing — uses a fake shape_tool stub to drive _bucket_labels
# ---------------------------------------------------------------------------


class _FakeLabel:
    """Stand-in for a TDF_Label that just knows its name + entry. The
    parser code reads labels through ``_label_name`` / ``_label_entry``
    helpers; we monkey-patch those to avoid pulling in OCP for pure
    routing tests."""

    def __init__(self, name: str, entry: str = "0:1:1:1") -> None:
        self.name = name
        self.entry = entry


def test_bucket_labels_aggregates_hardware(monkeypatch: pytest.MonkeyPatch) -> None:
    """3 bearings with the same name and a circlip in the same group
    must collapse into a ``hardware`` Counter with the right totals.
    The fabricated sheave shows up under ``parts`` exactly once."""
    from voitta_rag_enterprise.services.parsers import cad_step_parser

    names = [
        "Floor pulley RR-a :: sheave [101]",
        "Bearing 60206 (GOST 7242)001 [Floor pulley RR-a]",
        "Bearing 60206 (GOST 7242)002 [Floor pulley RR-a]",
        "Bearing 60206 (GOST 7242)003 [Floor pulley RR-a]",
        "Circlip DIN 472 62x2 [Floor pulley RR-a]",
    ]
    labels = [_FakeLabel(n, f"0:1:1:{i+1}") for i, n in enumerate(names)]

    monkeypatch.setattr(cad_step_parser, "_label_name", lambda lab: lab.name)
    monkeypatch.setattr(cad_step_parser, "_label_entry", lambda lab: lab.entry)
    monkeypatch.setattr(
        cad_step_parser, "_walk_tree", lambda st, lab, depth=0: [(lab, lab.name)]
    )

    class _Tools:
        @staticmethod
        def IsAssembly_s(_label):
            return False
    # Simulate a label sequence with the .Length()/.Value() API the
    # parser uses.

    class _Seq:
        def __init__(self, items): self._items = items
        def Length(self): return len(self._items)
        def Value(self, i): return self._items[i - 1]

    comps = _bucket_labels(_Tools(), _Seq(labels))
    assert "Floor pulley RR-a" in comps
    c = comps["Floor pulley RR-a"]
    assert c.parts == ["sheave [101]"]  # fabricated, unique
    assert c.hardware["Bearing 60206 (GOST 7242)"] == 3
    assert c.hardware["Circlip DIN 472 62x2"] == 1
    # Entry paths preserved for the render handler
    assert len(c.entry_paths) == 5


def test_bucket_labels_routes_double_colon_with_bracket_inside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Floor pulley :: sheave [101]`` matches BOTH regexes. The
    ``::`` reading must win: the part is the fabricated ``sheave
    [101]`` (an inventory tag in brackets), not a hardware bucket
    named ``101``."""
    from voitta_rag_enterprise.services.parsers import cad_step_parser

    monkeypatch.setattr(cad_step_parser, "_label_name", lambda lab: lab.name)
    monkeypatch.setattr(cad_step_parser, "_label_entry", lambda lab: lab.entry)
    monkeypatch.setattr(
        cad_step_parser, "_walk_tree", lambda st, lab, depth=0: [(lab, lab.name)]
    )

    class _Seq:
        def __init__(self, items): self._items = items
        def Length(self): return len(self._items)
        def Value(self, i): return self._items[i - 1]

    labels = [_FakeLabel("Floor pulley :: sheave [101]")]
    comps = _bucket_labels(None, _Seq(labels))
    assert "Floor pulley" in comps
    assert comps["Floor pulley"].parts == ["sheave [101]"]
    assert not comps["Floor pulley"].hardware


# ---------------------------------------------------------------------------
# End-to-end parser on a real synthesized STEP
# ---------------------------------------------------------------------------


def _write_minimal_step(path: Path) -> None:
    """Build a tiny STEP file in memory: a single named cube.

    Synthesizing the STEP via OCP rather than committing a binary
    fixture keeps the test repo lean and ensures the file matches the
    OCP version the rest of the deploy uses."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_ReturnStatus
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs

    box = BRepPrimAPI_MakeBox(10.0, 10.0, 10.0).Shape()
    writer = STEPControl_Writer()
    writer.Transfer(box, STEPControl_AsIs)
    status = writer.Write(str(path))
    assert status == IFSelect_ReturnStatus.IFSelect_RetDone, f"write status {status}"


def test_parser_handles_minimal_step(tmp_path: Path) -> None:
    """Round-trip: synthesize a tiny cube STEP, run the parser, expect
    success + at least one component + the asset menu."""
    step_path = tmp_path / "cube.step"
    _write_minimal_step(step_path)

    p = CadStepParser()
    r = p.parse(step_path)
    assert r.success, r.error
    assert "# cube" in r.content
    # The cube has no name attribute, so it lands in Unclassified —
    # still produces a renderable AssetSpec so the LLM can ask for it.
    assert len(r.on_demand_assets) >= 1
    spec = r.on_demand_assets[0]
    assert spec.asset_type == "cad_projection"
    # The bulletproof handle for the render path: at least one entry
    # path stored on the spec.
    assert spec.params_schema.get("x-entry-paths"), spec.params_schema


def test_parser_failure_on_bogus_step(tmp_path: Path) -> None:
    """Anything OCP rejects produces a ``ParserResult.failure`` rather
    than throwing, so the indexer marks the file as ``state='error'``
    instead of the whole extract crashing."""
    bad = tmp_path / "not_a_step.step"
    bad.write_text("ISO-10303-21;\nHEADER;\nthis isn't a real step file\n")
    r = CadStepParser().parse(bad)
    assert not r.success
    assert "STEP parse failed" in r.error


def test_parser_extracts_schema_from_step_header(tmp_path: Path) -> None:
    """The markdown lead-in surfaces the STEP application protocol
    (AP203/AP214/AP242). We grep it from the file's HEADER block."""
    step_path = tmp_path / "cube.step"
    _write_minimal_step(step_path)
    r = CadStepParser().parse(step_path)
    # AP214 / AP242 / AP203 — whichever OCP defaults to. Just verify
    # *some* schema string made it into the markdown.
    schema_match = re.search(r"Schema: (\S+)", r.content)
    assert schema_match, f"no Schema: in markdown:\n{r.content[:300]}"


def test_parser_extensions_include_stp(tmp_path: Path) -> None:
    """STEP files routinely arrive with ``.stp`` (older convention)
    instead of ``.step``. Both must dispatch."""
    p = CadStepParser()
    assert p.can_parse(Path("/tmp/x.step"))
    assert p.can_parse(Path("/tmp/x.stp"))
    assert not p.can_parse(Path("/tmp/x.gltf"))


def _write_assembly_step(path: Path) -> None:
    """A named two-part assembly ("Bracket" + "Screw" under "Fixture"),
    written through XCAF so the parser walks GetFreeShapes AND
    GetComponents — the label-sequence API cadquery-ocp 8 renamed."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Trsf, gp_Vec
    from OCP.IFSelect import IFSelect_ReturnStatus
    from OCP.STEPCAFControl import STEPCAFControl_Writer
    from OCP.STEPControl import STEPControl_AsIs
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopLoc import TopLoc_Location
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    doc = TDocStd_Document(TCollection_ExtendedString("XmlXCAF"))
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    asm = tool.NewShape()
    TDataStd_Name.Set_s(asm, TCollection_ExtendedString("Fixture"))
    for name, shape, dx in (
        ("Bracket", BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape(), 0.0),
        ("Screw", BRepPrimAPI_MakeCylinder(2.0, 12.0).Shape(), 30.0),
    ):
        part = tool.AddShape(shape, False)
        TDataStd_Name.Set_s(part, TCollection_ExtendedString(name))
        trsf = gp_Trsf()
        trsf.SetTranslation(gp_Vec(dx, 0.0, 0.0))
        comp = tool.AddComponent(asm, part, TopLoc_Location(trsf))
        TDataStd_Name.Set_s(comp, TCollection_ExtendedString(name))
    tool.UpdateAssemblies()
    writer = STEPCAFControl_Writer()
    assert writer.Transfer(doc, STEPControl_AsIs)
    status = writer.Write(str(path))
    assert status == IFSelect_ReturnStatus.IFSelect_RetDone, f"write status {status}"


def test_parser_walks_assembly_components(tmp_path: Path) -> None:
    """End-to-end on an assembly: both named parts must surface. Before
    the cadquery-ocp 8 fix this raised ImportError(TDF_LabelSequence)."""
    step_path = tmp_path / "fixture.step"
    _write_assembly_step(step_path)
    r = CadStepParser().parse(step_path)
    assert r.success, r.error
    assert "Bracket" in r.content and "Screw" in r.content, r.content[:600]
    assert r.on_demand_assets, "expected renderable components"


def test_new_label_sequence_works_on_installed_ocp() -> None:
    from voitta_rag_enterprise.services.parsers.cad_step_parser import _new_label_sequence

    seq = _new_label_sequence()
    assert seq.Length() == 0
    assert hasattr(seq, "Value") and hasattr(seq, "Append")


def test_step_render_and_glb_on_installed_ocp(tmp_path: Path) -> None:
    """The real preview + 3D-export paths on a STEP assembly.

    Guards the cadquery-ocp 8 break where ``TopoDS.Face_s`` vanished (the
    static downcast is ``TopoDS.Face`` on both 7.x and 8.x): previews and
    GLB downloads failed while parsing still worked.
    """
    pytest.importorskip("vtk")
    from voitta_rag_enterprise.services import cad_mesh, cad_render

    step_path = tmp_path / "fixture.step"
    _write_assembly_step(step_path)
    r = CadStepParser().parse(step_path)
    assert r.success, r.error
    entries = r.on_demand_assets[0].params_schema.get("x-entry-paths") or []

    import time

    png = cad_render._render_subshape(
        step_path=str(step_path), entry_paths=entries, projection="iso",
        size=160, deadline=time.perf_counter() + 120,
    )
    assert png[:4] == bytes([0x89]) + b"PNG" and len(png) > 500

    parts = cad_mesh._compose_step_iges_all(str(step_path), ".step", step_path.name)
    glb = cad_mesh._arrays_to_glb(cad_mesh._tessellate_parts(parts, linear_deflection=0.5))
    assert glb[:4] == b"glTF"
