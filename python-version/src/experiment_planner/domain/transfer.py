"""Configuration, shared coordinates, and local historical support for machine transfer."""
import math

from experiment_planner.application.prediction_scoring import definition
from experiment_planner.domain.errors import ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.metrics.formulas import unit_dimension


NUMERIC = {"float", "int"}
SOURCE_MODELS = {"gp_rbf_v1", "gp_matern25_v1", "bayesian_linear_v1"}
METHODS = {"offset", "linear"}


def numeric_field(field):
    return field.get("value_type", "float") in NUMERIC


def finite_number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValidationError(f"{label}必须是有限数值")
    return float(value)


def modeled_inputs(template):
    return {p["name"]: p for p in template.parameters
            if p.get("use_as_model_input", True) and p.get("value_type") != "text"}


def measurement_cell(record, name):
    cell = record.get("derived", {}).get(name) or record.get("observations", {}).get(name) or {}
    value = cell.get("value")
    if record["status"] in ("completed", "partial") and cell.get("status", "valid") == "valid":
        if type(value) in (int, float) and math.isfinite(value):
            return cell
    return None


def target_signature(template):
    return {
        "inputs": {name: {key: f.get(key, default) for key, default in
                          (("unit", "1"), ("value_type", "float"), ("fixed_value", None),
                           ("values", None))}
                   for name, f in modeled_inputs(template).items()},
        "responses": {f["name"]: definition(template.data, f["name"]) for f in template.responses},
    }


def response_scale(source_unit, target_unit):
    if source_unit == target_unit:
        return 1.
    if source_unit == "um" and target_unit == "nm":
        return 1000.
    if source_unit == "nm" and target_unit == "um":
        return .001
    raise ValidationError(f"响应单位无法可靠换算：{source_unit} → {target_unit}")


def normalize_transfer(target, source_data, draft):
    source = Template(source_data["template"])
    source_fields, target_fields = modeled_inputs(source), modeled_inputs(target)
    maps = draft.get("inputs")
    if not isinstance(maps, list) or not maps or any(not isinstance(m, dict) for m in maps):
        raise ValidationError("至少配置一个共享工艺条件")
    inputs, used_source, used_target = [], set(), set()
    for row in maps:
        src, dst = row.get("source"), row.get("target")
        if not isinstance(src, str) or not isinstance(dst, str) or src not in source_fields or dst not in target_fields:
            raise ValidationError(f"输入映射引用了未知或未参与建模的字段：{src} → {dst}")
        if src in used_source or dst in used_target:
            raise ValidationError("共享输入映射中的旧机和新机字段每项只能出现一次")
        if not numeric_field(source_fields[src]) or not numeric_field(target_fields[dst]):
            raise ValidationError(f"{src} / {dst}：首版支持数值输入，类别条件请在双方固定并核对")
        label = str(row.get("label") or dst).strip()
        unit = row.get("unit", target_fields[dst].get("unit", "1"))
        unit_dimension(unit)
        m = {"source": src, "target": dst, "label": label, "unit": unit}
        for side, f in (("source", source_fields[src]), ("target", target_fields[dst])):
            scale = finite_number(row.get(f"{side}_scale", 1), f"{label}换算倍数")
            shift = finite_number(row.get(f"{side}_offset", 0), f"{label}换算偏移")
            if scale == 0:
                raise ValidationError(f"{label}：换算倍数不能为零")
            if scale == 1 and shift == 0 and f.get("unit", "1") != unit:
                raise ValidationError(f"{label}：字段单位与共同单位不同，请填写实际换算")
            m[f"{side}_scale"], m[f"{side}_offset"] = scale, shift
        m["tolerance"] = finite_number(row.get("tolerance"), f"{label}容差")
        if not label or m["tolerance"] <= 0:
            raise ValidationError("共同量名称必须非空，且容差必须大于零")
        inputs.append(m)
        used_source.add(src)
        used_target.add(dst)
    if len({m["label"] for m in inputs}) != len(inputs):
        raise ValidationError("共同量名称必须唯一")
    missing = []
    for side, fields, used in (("旧机", source_fields, used_source), ("新机", target_fields, used_target)):
        missing += [f"{side} {name}" for name, f in fields.items() if name not in used and "fixed_value" not in f]
    if missing:
        raise ValidationError("以下参与建模的变量需要映射或在各自模板固定：" + "、".join(missing))

    src_responses = {f["name"]: f for f in source.responses if numeric_field(f)}
    dst_responses = {f["name"]: f for f in target.responses}
    mappings = draft.get("responses")
    if not isinstance(mappings, dict) or set(mappings) != set(dst_responses) or not mappings:
        raise ValidationError("需要给新机的每个基础响应指定一个等义的旧机响应")
    responses = {}
    used_responses = set()
    for dst, src in mappings.items():
        if not isinstance(src, str) or src not in src_responses or not numeric_field(dst_responses[dst]):
            raise ValidationError(f"{dst}：迁移需要可比的数值基础响应")
        if src in used_responses:
            raise ValidationError("每个旧机响应只可对应一个新机响应")
        src_unit, dst_unit = src_responses[src].get("unit", "1"), dst_responses[dst].get("unit", "1")
        responses[dst] = {"source": src, "scale": response_scale(src_unit, dst_unit)}
        used_responses.add(src)
    tolerances = draft.get("error_tolerances", {})
    if not isinstance(tolerances, dict) or set(tolerances) - set(dst_responses):
        raise ValidationError("工程误差容差引用了未知响应")
    tolerances = {k: finite_number(v, k + "工程误差容差") for k, v in tolerances.items()}
    if any(v <= 0 for v in tolerances.values()):
        raise ValidationError("工程误差容差必须大于零")
    method, model = draft.get("method", "offset"), draft.get("source_model", "gp_rbf_v1")
    if method not in METHODS or model not in SOURCE_MODELS:
        raise ValidationError("迁移方法或旧机模型预设无效")
    uids = draft.get("calibration_uids", [])
    if not isinstance(uids, list) or any(not isinstance(uid, str) or not uid for uid in uids):
        raise ValidationError("桥接校准记录身份无效")
    return {"inputs": inputs, "responses": responses, "error_tolerances": tolerances,
            "method": method, "source_model": model, "calibration_uids": list(dict.fromkeys(uids)),
            "target_signature": target_signature(target)}


def shared_coordinates(condition, inputs, side):
    z = []
    for m in inputs:
        name = m[side]
        value = finite_number(condition.get(name), name)
        z.append(finite_number(value * m[f"{side}_scale"] + m[f"{side}_offset"], m["label"]))
    return tuple(z)


class HistoricalSupport:
    """Require observed per-axis limits and a single historical neighbor.

    The largest axis difference in tolerance units determines whether that same
    neighbor meets every tolerance at once.
    """

    def __init__(self, coordinates, tolerances):
        self.points = tuple(dict.fromkeys(coordinates))
        self.tolerances = tolerances
        self.limits = [(min(column), max(column)) for column in zip(*self.points)]

    def distance(self, left, right):
        return max(abs(a - b) / tolerance for a, b, tolerance in zip(left, right, self.tolerances))

    def includes(self, point):
        if not self.points:
            return False
        for value, (low, high) in zip(point, self.limits):
            if value < low and not math.isclose(value, low, rel_tol=1e-12, abs_tol=1e-12):
                return False
            if value > high and not math.isclose(value, high, rel_tol=1e-12, abs_tol=1e-12):
                return False
        return any(self.distance(point, other) <= 1 + 1e-12 for other in self.points)
