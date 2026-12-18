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


def snapshot(session, path, folder, diagnostics, standard):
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
        temp = binding.wrap(bodies[0].Copy(), session._mod.IBody2)
        if standard or diagnostics:
            # Boolean results use IBody2 mass properties. Balance against that
            # same method, never against the document's integration settings.
            baseline = measure(session, temp)
            info["body_volume_mm3"] = baseline["volume_mm3"]
        if diagnostics:
            readings = {}
            for label, obj in (("original", bodies[0]), ("copy", temp)):
                reading = baseline if label == "copy" else measure(session, obj)
                readings[label] = dict(volume_mm3=reading["volume_mm3"], area_mm2=reading["area_mm2"],
                                       faces=obj.GetFaceCount())
            info["body_readings"] = readings
        return temp, info
    finally:
        if session._model is not None and session._model.GetTitle() not in before:
            session._sw.CloseDoc(session._model.GetTitle())
        session._model = None


def boolean(session, op, a, b, retain=None):
    def wrap(obj):
        return binding.wrap(obj, session._mod.IBody2)
    left, right = wrap(a.Copy()), wrap(b.Copy())
    raw, code = left.Operations2(session._BODY_OPERATIONS[op], right, 0)
    if code or (op == "add" and not raw):
        return dict(status="ERROR", code=code)
    objects = [wrap(obj) for obj in (raw or ())]
    bodies = [measure(session, obj) for obj in objects]
    if retain is not None:
        retain.extend(zip(bodies, objects))
    return dict(status="OK", code=0, count=len(bodies), bodies=bodies,
                volume_mm3=sum(x["volume_mm3"] for x in bodies))


def localise(kind, pairs):
    """Rank by volume with a deterministic location tie break. Preserve COM associations."""
    pairs.sort(key=lambda pair: (-pair[0]["volume_mm3"], pair[0]["centroid_mm"]))
    for rank, (info, _) in enumerate(pairs, 1):
        bounds = info["bounds"]
        info["region"] = f"{kind}-{rank:03d}"
        info["size_mm"] = [hi-lo for lo, hi in zip(bounds["min_mm"], bounds["max_mm"])]


def export_regions(session, regions, directory):
    if not regions:
        return []
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / ("residuals-" + uuid.uuid4().hex)
    files = []
    # Publish only after all exports succeed. Each feature consumes a fresh copy.
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        for info, body in regions:
            path = Path(staging) / (info["region"] + ".step")
            session.new_part()
            try:
                part = binding.wrap(session._model, session._mod.IPartDoc)
                if part.CreateFeatureFromBody3(body.Copy(), False, 0) is None:
                    raise SolidWorksError("Could not create a solid for " + info["region"])
                if len(session._part_bodies()) != 1 or not session.rebuild()["rebuild_ok"]:
                    raise SolidWorksError("Invalid temporary part for " + info["region"])
                session.export(str(path))
                if not path.is_file() or not path.stat().st_size:
                    raise SolidWorksError("No STEP output for " + info["region"])
                files.append(dict(region=info["region"], path=str(final / path.name), sha256=digest(path)))
            finally:
                session.close_part()
        Path(staging).rename(final)
    return files


def diagnose(result):
    ref, cand = result["reference"], result["candidate"]
    limit = result["tolerances"]["volume_mm3"]
    data = result["diagnostics"] = {}
    for key, obj in (("reference", ref), ("candidate", cand)):
        readings = obj["body_readings"]
        v = readings["original"]["volume_mm3"]
        data[key] = dict(body_minus_document_mm3=v-obj["volume_mm3"],
                         copy_minus_original_mm3=readings["copy"]["volume_mm3"]-v)
    va, vb = [obj["body_readings"]["copy"]["volume_mm3"] for obj in (ref, cand)]
    data["pre_boolean_body_delta_mm3"] = vb-va
    if "reverse_minus_forward_mm3" not in result:
        return
    ops = result["operations"]
    data["order_sensitive"] = any(abs(v) > limit for v in result["reverse_minus_forward_mm3"].values())
    empty = not ops["missing"]["count"] and not ops["excess"]["count"]
    data["both_differences_empty"] = empty
    if empty:
        errors = {op+suffix: ops[op+suffix]["volume_mm3"]-first
                  for op in ("union", "intersection") for suffix, first in (("", va), ("_reverse", vb))}
        data["result_minus_first_body_mm3"] = errors
        data["tracks_first_body"] = data["order_sensitive"] and all(abs(x) <= limit for x in errors.values())


def compare(session, reference, candidate, profile, linear_mm, volume_mm3, area_mm2,
            diagnostics=False, export_dir=None):
    if profile not in ("quick", "standard"):
        raise SolidWorksError("Use quick or standard.")
    directory = Path(export_dir) if export_dir is not None else None
    if directory is not None and (profile != "standard" or not directory.is_absolute()
                                  or (directory.exists() and not directory.is_dir())):
        raise SolidWorksError("Use standard with an absolute output directory.")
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
            (a, ref), (b, cand) = [snapshot(session, p, folder, diagnostics, profile == "standard")
                                   for p in paths]
            result = dict(ok=True, profile=profile, reference=ref, candidate=cand,
                          alignment="original", operations={})
            if profile == "standard":
                regions = []
                for name, op, x, y in [("missing", "subtract", a, b), ("excess", "subtract", b, a),
                                       ("intersection", "common", a, b), ("union", "add", a, b),
                                       ("intersection_reverse", "common", b, a),
                                       ("union_reverse", "add", b, a)]:
                    pairs = [] if op == "subtract" else None
                    outcome = boolean(session, op, x, y, pairs)
                    if pairs:
                        localise(name, pairs)
                        outcome["bodies"] = [info for info, _ in pairs]
                        regions.extend(pairs)
                    result["operations"][name] = outcome
                if directory is not None and all(o["status"] == "OK" for o in result["operations"].values()):
                    result["exports"] = export_regions(session, regions, directory)
    finally:
        session._model = saved
        session._bring_back_previous_active()
        if hashes != [digest(p) for p in paths]:
            raise SolidWorksError("Input changed during comparison.")
    result["files_unchanged"] = True
    assess(result, linear_mm, volume_mm3, area_mm2)
    if diagnostics:
        diagnose(result)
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
        errors = [common+missing-a.get("body_volume_mm3", a["volume_mm3"]),
                  common+excess-b.get("body_volume_mm3", b["volume_mm3"]),
                  union-common-missing-excess]
        result["balance_basis"] = "IBody2.GetMassProperties"
        result["balance_errors_mm3"] = dict(reference=errors[0], candidate=errors[1], union=errors[2])
        order = {k: ops[k + "_reverse"]["volume_mm3"] - ops[k]["volume_mm3"]
                 for k in ("intersection", "union")}
        result["reverse_minus_forward_mm3"] = order
        if (max(map(abs, errors + list(order.values()))) > volume
                or any(ops[k]["count"] != ops[k + "_reverse"]["count"] for k in order)
                or (not missing and not excess and (abs(dv) > volume or not ops["intersection"]["count"]))):
            result["status"] = "INCONCLUSIVE"
            result["reason"] = ("Reversing Boolean operands changes measured volume beyond tolerance."
                                if max(map(abs, order.values())) > volume else
                                "Boolean volumes, body counts or input measurements disagree.")
        else:
            result["status"] = "PASS" if match and max(missing, excess) <= volume else "FAIL"
