"""Condition a frozen source model on target bridge data using a calibrated trend."""
from math import isfinite
from random import Random

import torch
from botorch.models.model import Model, ModelList
from botorch.posteriors.gpytorch import GPyTorchPosterior
from gpytorch.distributions import MultivariateNormal
from linear_operator.operators import CholLinearOperator, TriangularLinearOperator

from experiment_planner.domain.errors import CapabilityError, ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.domain.transfer import (
    HistoricalSupport, measurement_cell, shared_coordinates, target_signature,
)
from experiment_planner.engine.models import DTYPE, Encoder, fit_models, numeric_bounds
from experiment_planner.metrics.uncertainty import Uncertainty


class SourceResponse(Model):
    """Translate encoded target inputs and source response units without refitting priors."""

    def __init__(self, model, source, target, mappings, scale):
        super().__init__()
        self.model = model
        self.scale = scale
        # Compose target decoding, the shared-coordinate mapping, and source encoding.
        # Fixed source fields already have their encoded values in the affine bias.
        matrix = torch.zeros((target.width, source.width), dtype=DTYPE)
        bias = source.encode([{f["name"]: f.get("fixed_value", None)
                              if "fixed_value" in f else
                              0. for f in source.fields}])[0]
        for m in mappings:
            src, dst = m["source"], m["target"]
            i, j = target.indices[dst][0], source.indices[src][0]
            lo_source, hi_source = numeric_bounds(next(f for f in source.fields if f["name"] == src))
            lo_target, hi_target = numeric_bounds(next(f for f in target.fields if f["name"] == dst))
            width_source = hi_source - lo_source
            if width_source:
                source_per_target = m["target_scale"] / m["source_scale"]
                matrix[i, j] = (hi_target - lo_target) * source_per_target / width_source
                raw_at_zero = (lo_target * m["target_scale"] + m["target_offset"] - m["source_offset"]) / m["source_scale"]
                bias[j] = (raw_at_zero - lo_source) / width_source
        if not torch.isfinite(matrix).all() or not torch.isfinite(bias).all():
            raise ValidationError("共享条件换算发生数值溢出，请核对映射系数和单位")
        self.register_buffer("matrix", matrix)
        self.register_buffer("bias", bias)

    @property
    def num_outputs(self):
        return 1

    @property
    def batch_shape(self):
        return torch.Size()

    def posterior(self, X, output_indices=None, observation_noise=False, posterior_transform=None):
        if observation_noise is not False:
            raise CapabilityError("新机观测噪声需使用新机的独立量测设置")
        distribution = self.model.posterior(X @ self.matrix + self.bias).distribution
        result = GPyTorchPosterior(MultivariateNormal(
            distribution.mean * self.scale, distribution.lazy_covariance_matrix * self.scale**2,
        ))
        return posterior_transform(result) if posterior_transform else result


def measurement_std(cell):
    error = cell.get("uncertainty") or {}
    return Uncertainty(**error).standard() if "kind" in error else error.get("standard")


def factor_psd(covariance):
    diagonal_scale = covariance.diagonal(dim1=-2, dim2=-1).abs().amax().clamp_min(1e-12)
    eye = torch.eye(covariance.shape[-1], dtype=covariance.dtype, device=covariance.device)
    return torch.linalg.cholesky((covariance + covariance.mT) / 2 + diagonal_scale * 1e-9 * eye)


class CalibratedResponse(Model):
    """Condition the source posterior on bridge data with an uncertain calibration trend.

    The trend adds a constant and, in linear mode, a coefficient on the centered
    source mean. The source covariance supplies the correlated residual model.
    """

    def __init__(self, source, coords, cells, method):
        super().__init__()
        self.source = source
        self.method = method
        self.register_buffer("coords", coords)
        with torch.no_grad():
            prior = source.posterior(coords).distribution
            mean = prior.mean
            y = mean.new_tensor([cell["value"] for cell in cells])
            self.register_buffer("center", mean.mean())
            self.register_buffer("spread", mean.std(unbiased=False) if method == "linear" else mean.new_tensor(1))
            if method == "linear" and self.spread <= 1e-8 * self.center.abs().clamp_min(1):
                raise CapabilityError("斜率校正需要桥接条件覆盖不同的旧机预测值")
            design = self.design(mean)
            residual = (y - mean).unsqueeze(-1)
            errors = [measurement_std(cell) for cell in cells]
            if any(value is None for value in errors):
                # Estimate only the missing observation variances from bridge residuals.
                unexplained = residual - design @ torch.linalg.lstsq(design, residual).solution
                estimated = unexplained.square().sum() / max(1, len(cells) - design.shape[-1])
            else:
                estimated = mean.new_zeros(())
            variances = torch.stack([estimated if error is None else mean.new_tensor(error**2) for error in errors])
            covariance_factor = factor_psd(prior.covariance_matrix + torch.diag(variances))
            solved_design = torch.cholesky_solve(design, covariance_factor)
            trend_factor = factor_psd(design.mT @ solved_design)
            trend = torch.cholesky_solve(solved_design.mT @ residual, trend_factor)
            weights = torch.cholesky_solve(residual - design @ trend, covariance_factor)
            for name, tensor in (("covariance_factor", covariance_factor), ("solved_design", solved_design),
                                 ("trend_factor", trend_factor), ("trend", trend), ("weights", weights)):
                self.register_buffer(name, tensor)
        self.noise_estimated = any(error is None for error in errors)

    @property
    def num_outputs(self):
        return 1

    @property
    def batch_shape(self):
        return torch.Size()

    def design(self, mean):
        ones = torch.ones_like(mean)
        if self.method == "linear":
            return torch.stack((ones, (mean - self.center) / self.spread), dim=-1)
        return ones.unsqueeze(-1)

    def coefficients(self):
        slope_adjust = (self.trend[1, 0] / self.spread).item() if self.method == "linear" else 0.
        return {"offset": self.trend[0, 0].item() - slope_adjust * self.center.item(),
                "slope": 1 + slope_adjust, "estimated_calibration_noise": self.noise_estimated}

    def posterior(self, X, output_indices=None, observation_noise=False, posterior_transform=None):
        if observation_noise is not False:
            raise CapabilityError("迁移区间描述新机潜在响应，未来量测需另有噪声估计")
        calibration = self.coords.expand(*X.shape[:-2], *self.coords.shape)
        distribution = self.source.posterior(torch.cat((calibration, X), dim=-2)).distribution
        n = self.coords.shape[-2]
        prior_mean = distribution.mean[..., n:]
        cross = distribution.lazy_covariance_matrix[..., n:, :n].to_dense()
        prior_covariance = distribution.lazy_covariance_matrix[..., n:, n:].to_dense()
        design = self.design(prior_mean)
        mean = prior_mean + (design @ self.trend + cross @ self.weights).squeeze(-1)
        trend_residual = design - cross @ self.solved_design
        solved_cross = torch.cholesky_solve(cross.mT, self.covariance_factor.expand(*cross.shape[:-2], n, n))
        q = self.trend_factor.shape[-1]
        solved_trend = torch.cholesky_solve(trend_residual.mT, self.trend_factor.expand(*cross.shape[:-2], q, q))
        # Conditioning reduces source covariance. Estimating the trend adds uncertainty back.
        covariance = prior_covariance - cross @ solved_cross + trend_residual @ solved_trend
        factor = TriangularLinearOperator(factor_psd(covariance))
        result = GPyTorchPosterior(MultivariateNormal(mean, CholLinearOperator(factor)))
        return posterior_transform(result) if posterior_transform else result


class TransferFit:
    def __init__(self, snapshot, seed):
        config = snapshot.get("transfer")
        if not config:
            raise ValidationError("请先在新机项目保存机台迁移配置")
        self.config = config
        self.target = Template(snapshot["template"])
        if target_signature(self.target) != config["target_signature"]:
            raise ValidationError("新机建模字段、响应口径或固定条件已变化，请重新核对并保存迁移配置")
        self.encoder = Encoder(self.target)
        source_data = config["source_snapshot"]
        source = Template(source_data["template"])
        self.names = [f["name"] for f in self.target.responses]
        source, source_encoder, source_names, _, notices = fit_models(
            source, source_data["experiments"], config["source_model"], seed,
            response_names=[entry["source"] for entry in config["responses"].values()],
        )
        self.notices = ["旧机：" + notice for notice in notices]
        self.responses, self.support, self.source_ids = {}, {}, {}
        mappings = config["inputs"]
        for dst in self.names:
            mapping = config["responses"][dst]
            src = mapping["source"]
            actual = [r for r in source_data["experiments"] if measurement_cell(r, src)]
            points = [shared_coordinates(r["actual"], mappings, "source") for r in actual]
            self.support[dst] = HistoricalSupport(points, [m["tolerance"] for m in mappings])
            self.source_ids[dst] = [r["id"] for r in actual]
            self.responses[dst] = SourceResponse(source.models[source_names.index(src)],
                                                source_encoder, self.encoder, mappings, mapping["scale"])
        self.model = ModelList(*self.responses.values())
        self.datasets = {}
        self.coefficients = {}
        self.skipped_calibration = {}
        self.target_records = snapshot["experiments"]

    def coordinates(self, conditions):
        return shared_coordinates(conditions, self.config["inputs"], "target")

    def missing_support(self, point):
        return [name for name, support in self.support.items() if not support.includes(point)]

    def supports(self, conditions):
        return not self.missing_support(self.coordinates(conditions))

    def candidates(self, request, excluded):
        """Include mapped history so narrow common windows can be reached by the search."""
        from experiment_planner.engine.coverage import coverage_variables, retain_coverage
        from experiment_planner.engine.space import candidate_pool, key, parameter_values, valid_candidate
        from experiment_planner.precision.rounding import quantize

        pool = candidate_pool(self.target, request, excluded)
        rng = Random(request.seed)
        defaults = request.baseline or {f["name"]: values[0] for f in self.target.parameters
                                        if (values := parameter_values(f, rng, 1))}
        fields = {f["name"]: f for f in self.target.parameters}
        seen = {key(condition) for condition in excluded}
        mapped = []
        for point in next(iter(self.support.values())).points:
            condition = defaults.copy()
            for value, m in zip(point, self.config["inputs"]):
                name = m["target"]
                if request.variables and name not in request.variables:
                    continue
                field = fields[name]
                raw = (value - m["target_offset"]) / m["target_scale"]
                if "fixed_value" in field:
                    raw = field["fixed_value"]
                elif "values" in field:
                    raw = min(field["values"], key=lambda v: abs(v-raw))
                else:
                    if not isfinite(raw):
                        break
                    if field.get("value_type") == "int":
                        raw = round(raw)
                    raw = quantize(raw, field.get("execution_rounding", {}))
                condition[name] = raw
            else:
                if key(condition) not in seen and valid_candidate(self.target, request, condition) and self.supports(condition):
                    mapped.append(condition)
                    seen.add(key(condition))
        combined = mapped + [c for c in pool if key(c) not in seen and self.supports(c)]
        return retain_coverage(self.target, coverage_variables(self.target, request), combined, request.pool_size)

    def calibrate(self):
        records = {r.get("record_uid"): r for r in self.target_records}
        chosen = [records[uid] for uid in self.config["calibration_uids"] if uid in records]
        calibrated, missing = [], []
        method = self.config["method"]
        for name in self.names:
            usable, cells, points, skipped = [], [], [], []
            for record in chosen:
                cell = measurement_cell(record, name)
                try:
                    condition = self.target.validate_conditions(record["actual"], execution=False)
                    point = self.coordinates(condition)
                except ValidationError:
                    point = None
                if cell is None or point is None or not self.support[name].includes(point):
                    skipped.append(record["id"])
                    continue
                usable.append(record)
                cells.append(cell)
                points.append(point)
            self.skipped_calibration[name] = skipped
            minimum = 3 if method == "linear" else 2
            if len(set(points)) < minimum:
                missing.append(f"{name}（{len(set(points))}/{minimum} 个不同且有旧机支撑的已测条件）")
                continue
            sources = [cell.get("uncertainty", {}).get("source") for cell in cells if cell.get("uncertainty")]
            sources = [source for source in sources if source]
            if len(sources) != len(set(sources)):
                raise CapabilityError(f"{name}：校准记录共享量测误差来源，当前迁移校正要求记录间观测误差独立")
            conditions = [r["actual"] for r in usable]
            try:
                model = CalibratedResponse(self.responses[name], self.encoder.encode(conditions), cells, method)
            except (torch.linalg.LinAlgError, CapabilityError) as exc:
                raise CapabilityError(f"{name}：校正失败，请核对桥接条件、响应范围和误差。{exc}") from exc
            calibrated.append(model)
            self.coefficients[name] = model.coefficients()
            self.datasets[name] = {"conditions": conditions, "experiment_ids": [r["id"] for r in usable],
                                   "source_experiment_ids": self.source_ids[name], "count": len(cells)}
        if missing:
            raise CapabilityError("新机桥接校准数据不足：" + "、".join(missing))
        self.model = ModelList(*calibrated)
        return self

    def provenance(self):
        source = self.config["source_snapshot"]
        return {"config_id": self.config["id"], "source_name": source["name"], "source_uid": source["uid"],
                "source_revision": source["revision"], "method": self.config["method"],
                "source_model": self.config["source_model"], "inputs": self.config["inputs"],
                "target_fields": {field["name"]: {"label": field.get("label", field["name"]), "unit": field.get("unit", "1")}
                                  for field in self.target.fields},
                "response_mapping": self.config["responses"], "coefficients": self.coefficients,
                "calibration_ids": {k: d["experiment_ids"] for k, d in self.datasets.items()},
                "skipped_calibration_ids": self.skipped_calibration}
