import hashlib

import pytest

from solidworks_mcp.comparison import assess, validate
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
    report = dict(reference=info, candidate=info, operations=ops)
    assess(report, 0.001, 0.001, 0.001)
    assert report["status"] == expected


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
    report = sw.compare_parts(*pair)
    assert report["status"] == "FAIL", report
    assert report["delta"]["centroid_mm"] == pytest.approx([1, 0, 0], abs=1e-6)
    ops = report["operations"]
    for key, expected in [("missing", 100), ("excess", 100), ("intersection", 900), ("union", 1100)]:
        assert ops[key]["volume_mm3"] == pytest.approx(expected)
    for key, x in [("missing", 0), ("excess", 10)]:
        box = ops[key]["bodies"][0]["bounds"]
        assert box["min_mm"][0] == pytest.approx(x)
        assert box["max_mm"][0] == pytest.approx(x+1)
    quick = sw.compare_parts(*pair, profile="quick")
    assert quick["operations"] == {} and quick["status"] == "FAIL"
    assert before == hashes()
