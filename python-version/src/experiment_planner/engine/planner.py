from dataclasses import asdict
import importlib.metadata

import torch
from botorch.acquisition.multi_objective.logei import qLogNoisyExpectedHypervolumeImprovement
from botorch.acquisition.logei import qLogNoisyExpectedImprovement
from botorch.sampling.get_sampler import get_sampler

from experiment_planner.domain.errors import CapabilityError, ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.engine.ax_bridge import rebuild, snapshot as ax_snapshot
from experiment_planner.engine.models import fit_models
from experiment_planner.engine.objectives import Objectives, prediction_summary
from experiment_planner.engine.space import BatchRequest, candidate_pool, changes, key
from experiment_planner.engine.coverage import BatchCoverage, coverage_variables
from experiment_planner.knowledge.priors import check_capabilities
from experiment_planner.engine.exploration import candidate_statistics, adjusted_scores, dedicated_scores
from experiment_planner.domain.input_uncertainty import uncertainty_info, INPUT_UNCERTAINTY_NOTICE


def generate(snapshot, request, *, transfer=None):
    from experiment_planner.engine.runtime import configure_offline_runtime
    configure_offline_runtime()
    template = Template(snapshot["template"])
    records = snapshot["experiments"]
    by_id = {r["id"]: r for r in records}
    if request.baseline_id is not None:
        if request.baseline_id not in by_id: raise ValidationError("基准实验不存在")
        request.baseline = by_id[request.baseline_id]["actual"].copy()
    request.validate(template)
    template.require_ratio_configuration()
    check_capabilities(template, request.model)
    if transfer and uncertainty_info(template):
        raise CapabilityError("跨机台推荐当前按名义输入运行；如需考虑执行波动，请使用仅新机推荐")
    ax_experiment, ax_mapping = rebuild(template, records, snapshot["name"])
    candidates = []
    exploration_info = {"algorithm": "uncertainty_bonus_v1", "posterior_samples": 128, "objective_scales": None}
    for rid in request.repeat_ids:
        if rid not in by_id or by_id[rid]["status"] not in ("completed", "partial"):
            raise ValidationError("复测只能选择已有有效实验")
        conditions = by_id[rid]["actual"].copy()
        template.validate_conditions(conditions)
        candidates.append({"conditions": conditions, "arrangement": "repeat", "repeat_of": rid})
    if request.mode == "cross":
        a, b = request.cross_values
        rows = [(False, False)] if request.repeat_baseline else []
        rows += [(True, False), (False, True), (True, True)]
        pending = {key(e["actual"]) for e in records if e["status"] in ("pending", "running")}
        for ca, cb in rows:
            condition = request.baseline.copy()
            if ca: condition[a] = request.cross_values[a]
            if cb: condition[b] = request.cross_values[b]
            template.validate_conditions(condition)
            if key(condition) in pending: raise ValidationError("交叉布局包含现有待做条件，请先完成或取消原计划")
            candidates.append({"conditions": condition, "arrangement": "cross", "cross_members": [n for n, flag in ((a,ca),(b,cb)) if flag]})
        pool = []
    else:
        excluded = [r["actual"] for r in records] + [c["conditions"] for c in candidates]
        pool = transfer.candidates(request, excluded) if transfer else candidate_pool(template, request, excluded=excluded)
    if transfer:
        if any(not transfer.supports(c["conditions"]) for c in candidates):
            raise ValidationError("指定的复测或交叉条件在旧机覆盖之外，请改用仅新机推荐")
        if not pool and not candidates:
            raise CapabilityError("没有得到旧机历史支持的新机候选，请使用仅新机推荐或补点")
    coverage = BatchCoverage(template, coverage_variables(template, request) if request.mode != "cross" else [])
    available_coverage = BatchCoverage(template, list(coverage.fields))
    for candidate in candidates:
        coverage.add(candidate["conditions"])
        available_coverage.add(candidate["conditions"])
    for condition in pool:
        available_coverage.add(condition)
    # Insufficient responses are an initialization state, never synthetic predictions.
    counts = {}
    for response in template.responses:
        name = response["name"]
        counts[name] = sum(1 for r in records if r["status"] in ("completed", "partial") and (cell := r["derived"].get(name, r["observations"].get(name))) is not None and cell.get("value") is not None and cell.get("status", "valid") == "valid")
    initialized = transfer is not None or bool(counts) and all(c >= 2 for c in counts.values())
    stage, notices, reference, datasets, fitted = "initialization", ["初始化：基础响应数据不足，预测尚不可用"], None, {}, None
    if initialized:
        if transfer:
            model, encoder, names, datasets = transfer.model, transfer.encoder, transfer.names, transfer.datasets
            notices = [*transfer.notices, "本批使用跨机台校正后的新机模型，候选限于旧机历史联合覆盖区域。"]
        else:
            model, encoder, names, datasets, notices = fit_models(template, records, request.model, request.seed)
        fitted = model, encoder, names
        stage = "model_driven"
        objectives = Objectives(template, names)
        input_info = uncertainty_info(template)
        if input_info:
            from experiment_planner.engine.input_uncertainty import InputDistribution, ExpectedInputModel, ExpectedObjectives
            model = ExpectedInputModel(model, InputDistribution(template, encoder, request.seed), objectives)
            objectives = ExpectedObjectives(objectives)
            notices.append(INPUT_UNCERTAINTY_NOTICE)
            notices.append("推荐按输入扰动后的平均有向目标计算改进；输出约束要求全部扰动采样点通过，属于有限采样近似，不是全范围保证。")
        all_conditions = []
        seen = set()
        for dataset in datasets.values():
            for condition in dataset["conditions"]:
                if key(condition) not in seen: all_conditions.append(condition); seen.add(key(condition))
        baseline = encoder.encode(all_conditions)
        pending_conditions = [r["actual"] for r in records if r["status"] in ("pending", "running")] + [c["conditions"] for c in candidates]
        if transfer:
            pending_conditions = [condition for condition in pending_conditions if transfer.supports(condition)]
        pending = encoder.encode(pending_conditions) if pending_conditions else None
        with torch.no_grad(), torch.random.fork_rng():
            torch.manual_seed(request.seed)
            sampler = get_sampler(model.posterior(baseline[:1]), torch.Size([32]), seed=request.seed)
            sampled = model.posterior(baseline).rsample(torch.Size([64]))
            transformed = objectives.transformed(sampled)
            if not torch.isfinite(transformed).all(): raise CapabilityError("目标公式产生非有限后验样本；需要配置适用的目标策略")
            config = template.data["optimization"]
            if config["mode"] == "pareto":
                reference = config.get("reference_point")
                if reference is None:
                    means = transformed.mean(0)
                    reference = (means.amin(0) - .1 * (means.amax(0)-means.amin(0)).clamp_min(1)).tolist()
                    notices.append("参考点按有向目标的后验均值最小值减 10% 范围生成，已保存在本批次；最小化目标在有向空间为负值")
                if len(reference) != len(objectives.objectives): raise ValidationError("Pareto 参考点维数不符")
                acquisition = qLogNoisyExpectedHypervolumeImprovement(model=model, ref_point=reference, X_baseline=baseline, sampler=sampler, objective=objectives.botorch_objective(), constraints=objectives.constraints() or None, X_pending=pending, cache_root=False, cache_pending=not bool(input_info), prune_baseline=False)
            elif config["mode"] in ("single", "weighted"):
                acquisition = qLogNoisyExpectedImprovement(model=model, X_baseline=baseline, sampler=sampler, objective=objectives.botorch_objective(), constraints=objectives.constraints() or None, X_pending=pending, cache_root=False)
            else: raise ValidationError("未知优化模式")
            remaining_exploration = request.exploration_count
            if pool and (request.exploration_strength or remaining_exploration):
                scales = transformed.flatten(0, 1).std(0).clamp_min(1e-8)
                exploration_info["objective_scales"] = scales.tolist()
                uncertainty, feasibility = candidate_statistics(model, encoder.encode(pool), objectives, scales, request.seed)
            else:
                uncertainty = torch.zeros(len(pool), dtype=torch.double)
                feasibility = torch.ones(len(pool), dtype=torch.double)
            while pool and len(candidates) < request.n:
                X = encoder.encode(pool)
                scores = torch.cat([acquisition(chunk.unsqueeze(-2)).reshape(-1) for chunk in X.split(4 if input_info else 16)])
                if not torch.isfinite(scores).all(): raise CapabilityError("采集函数返回非有限评分，未保存批次")
                if remaining_exploration:
                    selection_scores = dedicated_scores(X, uncertainty, feasibility, encoder.encode(pending_conditions) if pending_conditions else None)
                    arrangement = "exploration"
                    remaining_exploration -= 1
                else:
                    selection_scores = adjusted_scores(scores, uncertainty, feasibility, request.exploration_strength)
                    arrangement = "new"
                chosen = coverage.choose(pool, selection_scores.tolist())
                condition = pool.pop(chosen)
                coverage.add(condition)
                candidates.append({"conditions": condition, "arrangement": arrangement, "log_acquisition": scores[chosen].item(), "selection_score": selection_scores[chosen].item(), "normalized_uncertainty": uncertainty[chosen].item(), "selection_feasibility": feasibility[chosen].item()})
                mask = torch.arange(len(uncertainty)) != chosen
                uncertainty, feasibility = uncertainty[mask], feasibility[mask]
                pending_conditions.append(condition)
                acquisition.set_X_pending(encoder.encode(pending_conditions))
            if request.exploration_strength or request.exploration_count:
                notices.append(f"探索强度 {request.exploration_strength:g}；专门探索要求 {request.exploration_count} 个，实际生成 {sum(c['arrangement'] == 'exploration' for c in candidates)} 个；评分使用标准化目标不确定性、可行概率，专门探索额外考虑与待做条件的距离")
    else:
        for i in range(min(len(pool), max(0, request.n-len(candidates)))):
            condition = pool.pop(coverage.choose(pool))
            coverage.add(condition)
            candidates.append({"conditions": condition, "arrangement": "exploration" if i < request.exploration_count else "initialization"})
        if request.exploration_count:
            notices.append("数据不足，专门探索名额使用初始化候选；其余新条件也处于初始化阶段，尚未执行模型优化")
        if uncertainty_info(template):
            notices.append("输入不确定度已配置；当前数据不足，初始化推荐尚未进行输入波动预测或稳健评分。")
    if fitted and candidates:
        predictions = prediction_summary(*fitted, template, [c["conditions"] for c in candidates], seed=request.seed)
    else: predictions = [None] * len(candidates)
    for candidate, prediction in zip(candidates, predictions):
        template.validate_conditions(candidate["conditions"])
        candidate["changes"] = changes(template, request.baseline, candidate["conditions"])
        candidate["prediction"] = prediction
        candidate["baseline_id"] = request.baseline_id
    shortfall = None
    if len(candidates) < request.n:
        shortfall = "完整交叉布局已返回；其余配额未自动追加实验" if request.mode == "cross" else "当前合法候选池不足（含冻结、网格、约束与历史去重）；未放宽条件；有限采样不证明全空间无解"
    if request.show_trend_plots: notices.append("本批次保存趋势图请求；当前原型需通过独立分析接口生成切片，尚未自动生成批次图")
    exploration_info["actual_count"] = sum(c["arrangement"] == "exploration" for c in candidates)
    if uncertainty_info(template):
        exploration_info["input_uncertainty"] = uncertainty_info(template)
    coverage_info = coverage.report() if request.mode != "cross" else None
    if coverage_info is not None:
        coverage_info["pool_constant_variables"] = available_coverage.report()["constant_variables"]
        labels = {p["name"]: p.get("label", p["name"]) for p in template.parameters}
        if coverage_info["constant_variables"]:
            names = "、".join(labels[name] for name in coverage_info["constant_variables"])
            notices.append(f"变量覆盖：本批次（含复测）仍未出现不同取值的参数：{names}。已尽量覆盖；可能受本轮名额、复测占位、模式、执行网格、约束、历史去重或有限候选池影响；未放宽限制。")
            if coverage_info["pool_constant_variables"]:
                names = "、".join(labels[name] for name in coverage_info["pool_constant_variables"])
                notices.append(f"当前候选池与指定复测中未找到不同取值：{names}。有限采样不证明全空间无法变化；可检查限制或增大候选池。")
        elif coverage_info["requested_variables"]:
            notices.append(f"变量覆盖：本批次（含复测）的 {len(coverage_info['requested_variables'])} 项允许变化参数均出现不同取值。单/双变量限制作用于每条新实验，变化的变量可逐条不同。")
    report = {"revision": snapshot["revision"], "template_version": template.data["template_version"], "request": asdict(request), "stage": stage, "candidates": candidates, "shortfall": shortfall, "notices": notices, "reference_point": reference, "exploration": exploration_info, "variable_coverage": coverage_info, "model_datasets": datasets, "ax_snapshot": ax_snapshot(ax_experiment, ax_mapping), "versions": {p: importlib.metadata.version(p) for p in ("ax-platform", "botorch", "torch")}}
    if transfer:
        from experiment_planner.application.transfer import predict_baseline
        baseline, _, reason = predict_baseline(template, records, [c["conditions"] for c in candidates],
                                               request.model, request.seed)
        report.update(transfer=transfer.provenance(), baseline_model=request.model, baseline_reason=reason)
        report["request"]["model"] = "machine_transfer_" + transfer.config["method"]
        for candidate, prediction in zip(candidates, baseline):
            candidate["target_baseline"] = prediction
    return report
