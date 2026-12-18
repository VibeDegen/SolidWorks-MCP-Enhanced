"""Compare single-solid snapshots without editing the user's documents."""
import hashlib
import math
import shutil
import tempfile
import uuid
from pathlib import Path

from . import binding
from .errors import SolidWorksError


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def validate(path):
    path = Path(path).resolve()
    if path.suffix.lower() not in {".step", ".stp", ".sldprt"} or not path.is_file():
        raise SolidWorksError(f"Expected an existing STEP or SLDPRT file: {path.name}")
    return path


def measure(session, body, props=None):
    code = body.Check2()
    if code:
        raise SolidWorksError(f"Invalid solid (Check2={code}).")
    if props is None:
        props = body.GetMassProperties(1.0)
    if not props or len(props) < 5 or not all(map(math.isfinite, props[:5])) or min(props[3:5]) <= 0:
        raise SolidWorksError("Invalid solid mass properties.")
    box = {}
    for sign, key in [(-1, "min_mm"), (1, "max_mm")]:
        box[key] = [1000 * session._extreme_point(body, [sign * float(i == j) for j in range(3)])[i]
                    for i in range(3)]
    return dict(valid=True, volume_mm3=props[3]*1e9, area_mm2=props[4]*1e6,
                centroid_mm=[v*1000 for v in props[:3]], bounds=box)


def snapshot(session, path, folder):
    copy = Path(folder) / (uuid.uuid4().hex + path.suffix)
    shutil.copyfile(path, copy)
    before = {d.GetTitle() for d in session._open_documents()}
    session._model = None
    try:
        session.open_part(str(copy))
        doc = session._model
        if doc.GetTitle() in before:
            raise SolidWorksError("Comparison requires an isolated copy.")
        bodies = session._part_bodies()
        if len(bodies) != 1:
            raise SolidWorksError(f"{path.name}: expected one solid, found {len(bodies)}.")
        ext = binding.wrap(doc.Extension, session._mod.IModelDocExtension)
        props, status = ext.GetMassProperties2(2, 0, False)
        if status or not props:
            raise SolidWorksError(f"High accuracy mass properties failed ({status}).")
        info = measure(session, bodies[0], props)
        info.update(file=path.name, count=1, accuracy="maximum")
        return binding.wrap(bodies[0].Copy(), session._mod.IBody2), info
    finally:
        if session._model is not None and session._model.GetTitle() not in before:
            session._sw.CloseDoc(session._model.GetTitle())
        session._model = None


def boolean(session, op, a, b):
    def wrap(obj):
        return binding.wrap(obj, session._mod.IBody2)
    left, right = wrap(a.Copy()), wrap(b.Copy())
    raw, code = left.Operations2(session._BODY_OPERATIONS[op], right, 0)
    if code or (op == "add" and not raw):
        return dict(status="ERROR", code=code)
    bodies = [measure(session, wrap(obj)) for obj in (raw or ())]
    return dict(status="OK", code=0, count=len(bodies), bodies=bodies,
                volume_mm3=sum(x["volume_mm3"] for x in bodies))


def compare(session, reference, candidate, profile, linear_mm, volume_mm3, area_mm2):
    if profile not in ("quick", "standard"):
        raise SolidWorksError("Use quick or standard.")
    if not all(math.isfinite(t) and t >= 0 for t in (linear_mm, volume_mm3, area_mm2)):
        raise SolidWorksError("Tolerances must be finite and nonnegative.")
    paths = [validate(p) for p in (reference, candidate)]
    hashes = [digest(p) for p in paths]
    saved = session._model
    active = binding.wrap(session._ensure().ActiveDoc, session._mod.IModelDoc2)
    if active is not None:
        session._previous_active = active.GetTitle()
    try:
        with tempfile.TemporaryDirectory() as folder:
            (a, ref), (b, cand) = [snapshot(session, p, folder) for p in paths]
            result = dict(ok=True, profile=profile, reference=ref, candidate=cand,
                          alignment="original", operations={})
            if profile == "standard":
                for name, op, x, y in [("missing", "subtract", a, b), ("excess", "subtract", b, a),
                                       ("intersection", "common", a, b), ("union", "add", a, b),
                                       ("intersection_reverse", "common", b, a),
                                       ("union_reverse", "add", b, a)]:
                    result["operations"][name] = boolean(session, op, x, y)
    finally:
        session._model = saved
        session._bring_back_previous_active()
        if hashes != [digest(p) for p in paths]:
            raise SolidWorksError("Input changed during comparison.")
    result["files_unchanged"] = True
    assess(result, linear_mm, volume_mm3, area_mm2)
    return result


def assess(result, linear, volume, area):
    a, b = result["reference"], result["candidate"]
    def delta(x, y):
        return [j-i for i, j in zip(x, y)]
    offset = delta(a["centroid_mm"], b["centroid_mm"])
    bounds = {k: delta(a["bounds"][k], b["bounds"][k]) for k in a["bounds"]}
    dv, da = b["volume_mm3"]-a["volume_mm3"], b["area_mm2"]-a["area_mm2"]
    result["delta"] = dict(centroid_mm=offset, bounds=bounds, volume_mm3=dv, area_mm2=da)
    result["tolerances"] = dict(linear_mm=linear, volume_mm3=volume, area_mm2=area)
    distances = offset + bounds["min_mm"] + bounds["max_mm"]
    match = abs(dv) <= volume and abs(da) <= area and max(map(abs, distances)) <= linear
    ops = result["operations"]
    if not ops:
        result["status"] = "INCONCLUSIVE" if match else "FAIL"
    elif any(o["status"] != "OK" for o in ops.values()):
        result.update(ok=False, status="ERROR", error="Boolean operation failed. See operations.")
    else:
        missing, excess, common, union = [ops[k]["volume_mm3"] for k in
                                          ("missing", "excess", "intersection", "union")]
        errors = [common+missing-a["volume_mm3"], common+excess-b["volume_mm3"],
                  union-common-missing-excess]
        result["balance_errors_mm3"] = dict(reference=errors[0], candidate=errors[1], union=errors[2])
        order = {k: ops[k + "_reverse"]["volume_mm3"] - ops[k]["volume_mm3"]
                 for k in ("intersection", "union")}
        result["reverse_minus_forward_mm3"] = order
        if (max(map(abs, errors + list(order.values()))) > volume
                or any(ops[k]["count"] != ops[k + "_reverse"]["count"] for k in order)
                or (not missing and not excess and (abs(dv) > volume or not ops["intersection"]["count"]))):
            result["status"] = "INCONCLUSIVE"
            result["reason"] = "Boolean volumes, body counts or input measurements disagree."
        else:
            result["status"] = "PASS" if match and max(missing, excess) <= volume else "FAIL"
