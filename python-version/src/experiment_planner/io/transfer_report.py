"""Readable versions of predictive, bridge, and matched validation reports."""
import json


METHODS = {"migration": "迁移预测", "baseline": "仅新机实测", "source": "旧机参照"}


def prediction_rows(report, operation):
    mappings = report["transfer"]["inputs"]
    if operation == "predict":
        descriptors = zip(report["conditions"], report["coordinates"], report["predictions"],
                          report["baseline_predictions"], report["unsupported_responses"])
        for i, (condition, point, migration, baseline, missing) in enumerate(descriptors, 1):
            outcomes = {"migration": migration, "baseline": baseline}
            reason = "旧机缺少联合覆盖：" + "、".join(missing) if missing else ""
            references = report.get("source_experiments")
            yield ({"点": i, "实验编号": references[i-1]["experiment_id"] if references else None,
                    **{"新机 " + name: value for name, value in condition.items()},
                    **{f"共同 {m['label']} [{m['unit']}]": value for m, value in zip(mappings, point)},
                    "说明": reason}, outcomes)
    else:
        from experiment_planner.domain.transfer import shared_coordinates
        for i, candidate in enumerate(report["candidates"], 1):
            bridge = candidate.get("transfer_bridge")
            condition = candidate["conditions"]
            point = bridge["coordinates"] if bridge else shared_coordinates(condition, mappings, "target")
            outcomes = {"source": candidate.get("source_prediction")} if bridge else {
                "migration": candidate.get("prediction"), "baseline": candidate.get("target_baseline")}
            yield ({"点": i, "实验编号": candidate.get("experiment_id"),
                    **{"新机 " + name: value for name, value in condition.items()},
                    **{f"共同 {m['label']} [{m['unit']}]": value for m, value in zip(mappings, point)},
                    "说明": bridge["reason"] if bridge else candidate["arrangement"]}, outcomes)


def metrics(prediction):
    return ((name, entry) for name, entry in (prediction or {}).items()
            if isinstance(entry, dict) and ("mean" in entry or "quantiles" in entry))


def interval(entry):
    values = entry.get("quantiles")
    return values if values is not None else (None, None, None)


def display_number(value):
    return "—" if value is None else f"{value:.6g}"


def transfer_text(report, operation):
    if operation == "scores":
        lines = ["同一新机点的事前预测比较（只汇总两种预测都有评分的点）。"]
        for row in report["summary"]:
            lines.append(f"{row['metric']} [{row['unit']}] · 配置 {row['config_id'][:8]} · "
                         f"{row['matched_points']} 对 · 新机基准 {row['baseline_model']}")
            for method in ("migration", "baseline"):
                score = row[method]
                rate = score["within_tolerance_rate"]
                rate_text = f"{rate:.1%}" if rate is not None else "—"
                lines.append(f"  {METHODS[method]}：MAE {display_number(score['mae'])}，"
                             f"偏差 {display_number(score['bias'])}，"
                             f"容差达标率 {rate_text}")
        if not report["summary"]:
            lines.append("暂无两种预测均可评分的匹配点。")
        for entry in report["entries"]:
            lines.append(f"实验 {entry['experiment_id']} · {entry['metric']} · {METHODS[entry['method']]} · "
                         f"误差 {display_number(entry['absolute_error'])} · {entry['reason']}")
        return "\n".join(lines)

    info = report["transfer"]
    lines = [f"旧机来源：{info['source_name']} · 版本 {info['source_revision']} · 配置 {info['config_id'][:8]}"]
    for name, values in info["coefficients"].items():
        lines.append(f"{name} · 偏移 {values['offset']:.6g} · 斜率 {values['slope']:.6g} · "
                     f"校准编号 {info['calibration_ids'][name]}" +
                     (" · 部分桥接噪声由残差估计" if values["estimated_calibration_noise"] else ""))
    for descriptor, outcomes in prediction_rows(report, operation):
        lines.append("\n" + " · ".join(f"{k} {v}" for k, v in descriptor.items() if v not in (None, "")))
        for method, prediction in outcomes.items():
            if not prediction:
                lines.append(f"  {METHODS[method]}：暂无")
            for name, entry in metrics(prediction):
                field = info["target_fields"].get(name, {})
                label, unit = field.get("label", name), field.get("unit", "1")
                low, middle, high = interval(entry)
                center = entry.get("mean") if entry.get("mean") is not None else middle
                lines.append(f"  {METHODS[method]} {label} [{unit}]：{display_number(center)}"
                             f"  95% [{display_number(low)}, {display_number(high)}]")
    if report.get("baseline_reason"):
        lines.append("\n仅新机模型： " + report["baseline_reason"])
    if report.get("shortfall"):
        lines.append(report["shortfall"])
    lines.extend(report.get("notices", []))
    return "\n".join(lines)


def export_transfer(report, operation, path):
    from openpyxl import Workbook
    from experiment_planner.io.prediction_export import write_sheet

    workbook = Workbook()
    notes = workbook.active
    notes.title = "说明"
    for line in transfer_text(report, operation).splitlines():
        notes.append([line])
        notes.cell(notes.max_row, 1).data_type = "s"
    notes.column_dimensions["A"].width = 100
    if operation == "scores":
        entries = [{**r, "method": METHODS[r["method"]]} for r in report["entries"]]
        groups = [{k: v for k, v in group.items() if k not in ("migration", "baseline")} |
                  {f"{METHODS[m]} {key}": value for m in ("migration", "baseline")
                   for key, value in group[m].items()} for group in report["summary"]]
        sheets = {"匹配汇总": groups, "逐项评分": entries}
    else:
        rows, details = [], []
        for descriptor, outputs in prediction_rows(report, operation):
            rows.append(descriptor)
            for method, prediction in outputs.items():
                for response, entry in metrics(prediction):
                    field = report["transfer"]["target_fields"].get(response, {})
                    low, mid, high = interval(entry)
                    details.append({**descriptor, "来源": METHODS[method], "响应": response,
                                    "指标名称": field.get("label", response), "单位": field.get("unit"),
                                    "均值": entry.get("mean"), "中位数": mid,
                                    "2.5%": low, "97.5%": high, "区间口径": entry.get("interval_kind")})
        info = report["transfer"]
        sheets = {"条件": rows, "预测明细": details, "映射": info["inputs"],
                  "来源与校正": [{k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                                 for k, v in info.items() if k != "inputs"}]}
    for title, rows in sheets.items():
        write_sheet(workbook, title, rows or [{"说明": "暂无记录"}])
    workbook.save(path)
