import hashlib
import json
from pathlib import Path

import pytest

from solidworks_mcp.comparison import assess, diagnose, localise, validate
from solidworks_mcp.errors import SolidWorksError
from solidworks_mcp.session import SolidWorksSession


def test_bad_inputs(tmp_path):
    with pytest.raises(SolidWorksError, match="existing STEP"):
        validate(tmp_path / "missing.step")
    for value in (-1, float("inf"), float("nan")):
        with pytest.raises(SolidWorksError, match="Tolerances"):
            SolidWorksSession().compare_parts("a", "b", volume_mm3=value)
    with pytest.raises(SolidWorksError, match="quick"):
        SolidWorksSession().compare_parts("a", "b", profile="unknown")


@pytest.mark.parametrize("case,expected", [
    ("empty", "PASS"), ("error", "ERROR"), ("order", "INCONCLUSIVE"),
    ("balance", "INCONCLUSIVE"), ("quick", "INCONCLUSIVE"), ("difference", "FAIL"),
    ("same_file", "PASS"), ("mixed_formats", "INCONCLUSIVE"),
])
def test_verdict(case, expected):
    info = dict(centroid_mm=[0]*3, bounds=dict(min_mm=[0]*3, max_mm=[10]*3),
                volume_mm3=1000, area_mm2=600)
    ops = {}
    for name in ("missing", "excess", "intersection", "union", "intersection_reverse", "union_reverse"):
        v = 0 if name in ("missing", "excess") else 1000
        ops[name] = dict(status="OK", count=int(v > 0), volume_mm3=v)
    if case == "error":
        ops["missing"] = dict(status="ERROR", code=1058)
    if case == "order":
        ops["union_reverse"]["volume_mm3"] += 0.1
    if case == "balance":
        for k in ("intersection", "intersection_reverse"):
            ops[k]["volume_mm3"] -= 0.1
    if case == "quick":
        ops.clear()
    if case == "difference":
        for key in ops:
            v = 900 if key.startswith("intersection") else 1100 if key.startswith("union") else 100
            ops[key].update(count=1, volume_mm3=v)
    report = dict(reference=info.copy(), candidate=info.copy(), operations=ops)
    if case in ("same_file", "mixed_formats"):
        for side in ("reference", "candidate"):
            report[side].update(volume_mm3=999.97, body_volume_mm3=1000)
        if case == "mixed_formats":
            report["candidate"].update(volume_mm3=1000.01, body_volume_mm3=1000.06)
            for op in ("union_reverse", "intersection_reverse"):
                ops[op]["volume_mm3"] = 1000.06
    assess(report, 0.001, 0.001, 0.001)
    assert report["status"] == expected


def test_localise():
    def item(v, x):
        return dict(volume_mm3=v, centroid_mm=[x, 0, 0],
                    bounds=dict(min_mm=[x, 0, 0], max_mm=[x+1, 2, 3]))
    pairs = [(item(1, 5), "a"), (item(2, 6), "b"), (item(1, 4), "c")]
    localise("missing", pairs)
    assert [token for _, token in pairs] == ["b", "c", "a"]
    assert pairs[1][0]["region"] == "missing-002"
    assert pairs[1][0]["size_mm"] == [1, 2, 3]


def test_diagnostics():
    def input_data(v):
        return dict(volume_mm3=10, body_readings={k: dict(volume_mm3=v) for k in ("original", "copy")})
    ops = {name: dict(count=0) for name in ("missing", "excess")}
    for op in ("intersection", "union"):
        ops[op] = dict(volume_mm3=10)
        ops[op+"_reverse"] = dict(volume_mm3=11)
    r = dict(reference=input_data(10), candidate=input_data(11), operations=ops,
             tolerances=dict(volume_mm3=.001), reverse_minus_forward_mm3=dict(intersection=1, union=1))
    diagnose(r)
    assert r["diagnostics"]["tracks_first_body"]
    ops["union"]["volume_mm3"] = 11
    diagnose(r)
    assert not r["diagnostics"]["tracks_first_body"]


@pytest.mark.parametrize("profile,path", [("quick", None), ("standard", "relative")])
def test_invalid_export(tmp_path, profile, path):
    with pytest.raises(SolidWorksError, match="absolute"):
        SolidWorksSession().compare_parts("a", "b", profile=profile, export_dir=path or str(tmp_path))


@pytest.mark.solidworks
def test_compare_shifted_cubes(sw, tmp_path):
    paths = [tmp_path / f"cube_{i}.SLDPRT" for i in range(2)]
    for x, path in enumerate(paths):
        sw.new_part()
        try:
            sw.add_extruded_profile([[x, 0], [x+10, 0], [x+10, 10], [x, 10]], 10)
            sw.save_part(str(path))
        finally:
            sw.close_part()

    def hashes():
        return [hashlib.sha256(p.read_bytes()).digest() for p in paths]

    before = hashes()
    pair = [str(p) for p in paths]
    out = tmp_path / "exports"
    report = sw.compare_parts(*pair, diagnostics=True, export_dir=str(out))
    (tmp_path / "cube-comparison.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    assert not report["diagnostics"]["order_sensitive"]
    assert len(report["exports"]) == 2
    for file, x in zip(report["exports"], (0, 10)):
        path = Path(file["path"])
        assert path.is_relative_to(out) and file["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        sw.open_part(str(path))
        try:
            body, = sw.list_bodies()["bodies"]
            assert body["volume_mm3"] == pytest.approx(100)
            assert body["bounding_box_mm"]["min_mm"] == pytest.approx([x, 0, 0])
            assert body["bounding_box_mm"]["max_mm"] == pytest.approx([x+1, 10, 10])
            assert file["region"] == ("missing-001" if x == 0 else "excess-001")
        finally:
            sw.close_part()
    assert report["status"] == "FAIL", report
    assert report["delta"]["centroid_mm"] == pytest.approx([1, 0, 0], abs=1e-6)
    ops = report["operations"]
    for key, expected in [("missing", 100), ("excess", 100), ("intersection", 900), ("union", 1100)]:
        assert ops[key]["volume_mm3"] == pytest.approx(expected)
    for key, x in [("missing", 0), ("excess", 10)]:
        assert ops[key]["bodies"][0]["region"] == key+"-001"
        assert ops[key]["bodies"][0]["size_mm"] == pytest.approx([1, 10, 10])
        assert ops[key]["bodies"][0]["centroid_mm"] == pytest.approx([x+.5, 5, 5])
        box = ops[key]["bodies"][0]["bounds"]
        assert box["min_mm"][0] == pytest.approx(x)
        assert box["max_mm"][0] == pytest.approx(x+1)
    quick = sw.compare_parts(*pair, profile="quick")
    assert quick["operations"] == {} and quick["status"] == "FAIL"
    assert "exports" not in quick and "diagnostics" not in quick
    assert before == hashes()
