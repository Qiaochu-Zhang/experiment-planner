"""Read-only source import and transfer workflows shared by desktop and CLI."""
import math

from experiment_planner.application.prediction_scoring import evaluate_record
from experiment_planner.domain.errors import CapabilityError, ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.domain.transfer import measurement_cell, normalize_transfer
from experiment_planner.storage.project import Project


def read_source(path, target_uid, ids=None):
    """Capture the source training inputs from one read-only project revision."""
    with Project(path, read_only=True) as project:
        if project.uid == target_uid:
            raise ValidationError("请选择另一个项目作为旧机来源；当前项目及其同源备份属于新机")
        snapshot = project.snapshot()
        snapshot["uid"] = project.uid
    if ids is not None and (not isinstance(ids, list) or any(type(i) is not int for i in ids)):
        raise ValidationError("旧机选择应为实验编号列表")
    allowed = set(ids) if ids is not None else None
    source_responses = [field["name"] for field in Template(snapshot["template"]).responses]
    record_fields = ("id", "record_uid", "actual", "status", "observations", "derived",
                     "experiment_batch", "performed_at", "updated")
    records = [
        {key: r[key] for key in record_fields if key in r} for r in snapshot["experiments"]
        if (allowed is None or r["id"] in allowed) and any(measurement_cell(r, name) for name in source_responses)
    ]
    if not records or allowed is not None and allowed != {r["id"] for r in records}:
        raise ValidationError("来源选择必须是可用的旧机实测记录")
    snapshot["experiments"] = records
    return snapshot


def prepare_config(project, source, draft):
    if source.get("uid") == project.uid:
        raise ValidationError("迁移需要独立的旧机和新机项目")
    config = normalize_transfer(project.template, source, draft)
    records = {r.get("record_uid") for r in project.experiments()}
    if set(config["calibration_uids"]) - records:
        raise ValidationError("找不到所选新机桥接实验，请重新选择")
    for mapping in config["responses"].values():
        name = mapping["source"]
        if sum(measurement_cell(record, name) is not None for record in source["experiments"]) < 2:
            raise ValidationError(f"旧机响应 {name} 至少需要两条有效实测记录")
    return config


def predict_baseline(template, records, conditions, preset, seed, *, excluded=()):
    from experiment_planner.engine.models import fit_models
    from experiment_planner.engine.objectives import prediction_summary

    excluded = set(excluded)
    eligible = [r for r in records if r["id"] not in excluded]
    if not conditions:
        return [], {}, None
    try:
        model, encoder, names, datasets, _ = fit_models(template, eligible, preset, seed)
        predictions = []
        for start in range(0, len(conditions), 48):
            predictions.extend(prediction_summary(model, encoder, names, template,
                                                  conditions[start:start+48], seed=seed+start))
        return predictions, datasets, None
    except (CapabilityError, ValidationError, RuntimeError) as exc:
        return [None] * len(conditions), {}, str(exc)


def predict_transfer(snapshot, request, fit):
    from experiment_planner.engine.objectives import prediction_summary
    from experiment_planner.domain.input_uncertainty import uncertainty_info

    template = fit.target
    values = request.get("conditions")
    if not isinstance(values, list) or not values:
        raise ValidationError("请为新机提供至少一组完整条件")
    conditions = [template.validate_conditions(row, execution=False) for row in values]
    references = request.get("source_experiments")
    if references is not None and (not isinstance(references, list) or len(references) != len(conditions)
            or any(not isinstance(ref, dict) or type(ref.get("experiment_id")) is not int for ref in references)):
        raise ValidationError("要记录预测时，必须逐点附上对应的新机实验身份")
    points = [fit.coordinates(row) for row in conditions]
    unsupported = [fit.missing_support(point) for point in points]
    positions = [i for i, missing in enumerate(unsupported) if not missing]
    predictions = [None] * len(conditions)
    nominal = Template({**template.data, "input_uncertainty": {"enabled": False}}) if uncertainty_info(template) else template
    if positions:
        for start in range(0, len(positions), 48):
            chunk = positions[start:start+48]
            rows = prediction_summary(fit.model, fit.encoder, fit.names, nominal,
                                      [conditions[i] for i in chunk], seed=request["seed"] + start)
            for index, row in zip(chunk, rows):
                predictions[index] = row
    baseline, baseline_data, fallback_reason = predict_baseline(
        nominal, snapshot["experiments"], conditions, request["model"], request["seed"],
        # Requested records stay out of the comparison model's training data.
        excluded=[ref["experiment_id"] for ref in references or []],
    )
    return {"revision": snapshot["revision"], "template_version": template.data["template_version"],
            "model": "machine_transfer_" + fit.config["method"], "baseline_model": request["model"],
            "seed": request["seed"], "conditions": conditions, "source_experiments": references,
            "coordinates": [list(point) for point in points], "unsupported_responses": unsupported,
            "predictions": predictions, "baseline_predictions": baseline, "baseline_datasets": baseline_data,
            "baseline_reason": fallback_reason, "transfer": fit.provenance(), "model_datasets": fit.datasets,
            "notices": fit.notices + ["区间描述新机潜在响应；两种预测均按名义输入条件比较，未加入未来执行波动和测量噪声。"]}


def bridge_plan(snapshot, request, fit):
    import torch
    from dataclasses import asdict
    from experiment_planner.engine.objectives import Objectives, prediction_summary
    from experiment_planner.engine.space import BatchRequest, changes, key

    template = fit.target
    batch = BatchRequest(**request["batch"])
    if batch.mode != "full_space" or batch.repeat_ids or batch.exploration_count:
        raise ValidationError("桥接规划使用全范围；复测请使用桥接专用复测名额")
    if batch.baseline_id is not None:
        by_id = {r["id"]: r for r in snapshot["experiments"]}
        if batch.baseline_id not in by_id:
            raise ValidationError("桥接参考实验不存在")
        batch.baseline = by_id[batch.baseline_id]["actual"]
    repeat = request.get("replicates", 0)
    if type(repeat) is not int or not 0 <= repeat <= min(2, batch.n // 2):
        raise ValidationError("桥接复测可占 0–2 个名额，且不能超过总数的一半")
    history = [r["actual"] for r in snapshot["experiments"]]
    pool = fit.candidates(batch, history)
    if batch.baseline is not None and fit.supports(batch.baseline):
        pending = {key(r["actual"]) for r in snapshot["experiments"] if r["status"] in ("pending", "running")}
        if key(batch.baseline) not in pending:
            pool = [batch.baseline, *[c for c in pool if key(c) != key(batch.baseline)]]
    if not pool:
        raise CapabilityError("当前范围、约束和容差下找不到新机可执行且有旧机历史支撑的桥接点")
    points = [fit.coordinates(row) for row in pool]
    support = next(iter(fit.support.values()))
    objectives = Objectives(template, fit.names)
    with torch.no_grad():
        means = torch.cat([fit.model.posterior(x.unsqueeze(-2)).mean.squeeze(-2)
                           for x in fit.encoder.encode(pool).split(128)])
        utilities = objectives.transformed(means, optimization=True)
        limits = utilities.amax(dim=0) - utilities.amin(dim=0)
        ranking = ((utilities - utilities.amin(dim=0)) / limits.clamp_min(1e-12)).mean(dim=-1).tolist()
    if not all(map(math.isfinite, ranking)):
        raise CapabilityError("旧机预测不能给桥接候选排序，请核对目标公式和分母设置")
    center = fit.coordinates(batch.baseline) if batch.baseline else tuple(
        (min(column) + max(column)) / 2 for column in zip(*points))
    remaining = set(range(len(pool)))
    chosen = []
    target = min(batch.n - repeat, len(pool))
    for _ in range(target):
        if not chosen:
            index = min(remaining, key=lambda i: (support.distance(center, points[i]), i))
            reason = "重叠区域参考点"
        elif len(chosen) == 1:
            index = max(remaining, key=lambda i: (ranking[i], -i))
            reason = "旧机预测优良条件"
        elif len(chosen) == 2:
            index = min(remaining, key=lambda i: (ranking[i], i))
            reason = "旧机预测目标对照点"
        else:
            index = max(remaining, key=lambda i: (
                min(support.distance(points[i], points[j]) for j, _ in chosen), -i))
            reason = "补足共同条件覆盖"
        chosen.append((index, reason))
        remaining.remove(index)
    chosen += [(i, "桥接工艺复测") for i, _ in chosen[:repeat]]
    nominal = Template({**template.data, "input_uncertainty": {"enabled": False}})
    predictions = prediction_summary(fit.model, fit.encoder, fit.names, nominal,
                                     [pool[i] for i, _ in chosen], seed=batch.seed)
    candidates = [{"conditions": pool[i], "changes": changes(template, batch.baseline, pool[i]),
                   "source_prediction": predicted, "arrangement": "bridge",
                   "transfer_bridge": {"config_id": fit.config["id"], "coordinates": list(points[i]),
                                       "inputs": fit.config["inputs"], "reason": reason}}
                  for (i, reason), predicted in zip(chosen, predictions)]
    return {"stage": "bridge", "revision": snapshot["revision"], "template_version": template.data["template_version"],
            "request": asdict(batch), "candidates": candidates, "transfer": fit.provenance(),
            "notices": ["桥接规划中的数值是旧机在对应条件下的预测，待做记录将等候新机实测。"],
            "shortfall": "重叠区域候选或可安排的复测不足。" if len(candidates) < batch.n else None}


def run_transfer(snapshot, request):
    from experiment_planner.engine.runtime import configure_offline_runtime
    configure_offline_runtime()
    from experiment_planner.engine.transfer import TransferFit

    operation = request.get("operation")
    if operation not in ("bridge", "predict", "recommend"):
        raise ValidationError("未知迁移操作")
    batch = request.get("batch", {})
    parameters = {"model": "gp_rbf_v1", "seed": batch.get("seed", 0), **request}
    fit = TransferFit(snapshot, parameters["seed"])
    if operation == "bridge":
        return bridge_plan(snapshot, parameters, fit)
    fit.calibrate()
    if operation == "predict":
        return predict_transfer(snapshot, parameters, fit)
    from experiment_planner.engine.planner import generate
    from experiment_planner.engine.space import BatchRequest
    return generate(snapshot, BatchRequest(**batch), transfer=fit)


def comparison_report(project):
    """Evaluate frozen predictions and aggregate only model pairs scored on the same run."""
    groups = {}
    rows = []
    for record in project.experiments():
        for entry in record.get("transfer_predictions", []):
            reference_model = (entry.get("baseline") or {}).get("model")
            for method in ("migration", "baseline"):
                if not entry[method]:
                    continue
                result = evaluate_record(project.template, record, entry[method])
                for row in result["rows"]:
                    tolerance = entry["tolerances"].get(row["metric"])
                    row.update(experiment_id=record["id"], method=method, config_id=entry["transfer"]["config_id"],
                               tolerance=tolerance,
                               within_tolerance=row["absolute_error"] <= tolerance
                               if tolerance is not None and row["absolute_error"] is not None else None)
                    rows.append(row)
                    if (row["status"] == "scored" and row["absolute_error"] is not None
                            and row["comparison_kind"] == "事前预测对照"):
                        key = (row["config_id"], row["metric"], row["unit"], reference_model)
                        groups.setdefault(key, {}).setdefault(record["id"], {})[method] = row
    summary = []
    for (config, metric, unit, baseline_model), records in groups.items():
        matched = [pair for pair in records.values() if set(pair) == {"migration", "baseline"}]
        if not matched:
            continue
        result = {"config_id": config, "metric": metric, "unit": unit, "baseline_model": baseline_model,
                  "matched_points": len(matched)}
        for method in ("migration", "baseline"):
            errors = [pair[method] for pair in matched]
            checks = [v["within_tolerance"] for v in errors if v["within_tolerance"] is not None]
            result[method] = {"mae": math.fsum(v["absolute_error"] / len(errors) for v in errors),
                              "bias": math.fsum(v["signed_error"] / len(errors) for v in errors),
                              "within_tolerance_rate": sum(checks) / len(checks) if checks else None}
        summary.append(result)
    return {"entries": rows, "summary": summary}
