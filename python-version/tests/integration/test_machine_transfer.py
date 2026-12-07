from copy import deepcopy

import pytest

from experiment_planner.application.service import PlannerService
from experiment_planner.application.transfer import comparison_report, read_source, run_transfer
from experiment_planner.domain.errors import CapabilityError, StaleVersionError, ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.domain.transfer import HistoricalSupport
from experiment_planner.storage.project import Project


def template(field, high):
    return Template({"schema_version": 2, "template_version": 1,
                     "parameters": [{"name": field, "bounds": [0, high], "unit": "W"}],
                     "measurements": [{"name": "loss", "is_response": True, "unit": "nm"}],
                     "derived_metrics": [{"name": "double_loss", "expression": "loss * 2", "unit": "nm"}],
                     "objectives": [{"metric": "loss", "direction": "maximize"}],
                     "optimization": {"mode": "single"}, "ratio_policy": {"mode": "remove"}})


def observed(value):
    return {"loss": {"value": value, "uncertainty": {"kind": "std", "amount": .1}}}


@pytest.fixture
def pair(tmp_path):
    source_path = tmp_path / "old machine.sqlite"
    with Project.create(source_path, "旧机", template("old_power", 10)) as source:
        service = PlannerService(source)
        for x in range(11):
            service.add_record({"old_power": x}, {"loss": 5+x})
    with Project.create(tmp_path / "new.sqlite", "新机", template("new_power", 24)) as target:
        service = PlannerService(target)
        source = read_source(source_path, target.uid)
        draft = {"inputs": [{"source": "old_power", "target": "new_power", "unit": "W/cm2",
                             "source_scale": .995, "target_scale": .4975, "tolerance": .75}],
                 "responses": {"loss": "loss"}, "source_model": "bayesian_linear_v1",
                 "error_tolerances": {"loss": .5}}
        yield service, source_path, source, draft


def select_calibration(service, source, draft, *, linear=False):
    project = service.project
    for z in (2., 5., 8.):
        new_loss = 1 + 1.5 * (5+z) if linear else 5+z+2
        service.add_record({"new_power": z*2}, observed(new_loss))
    draft.update(calibration_uids=[r["record_uid"] for r in project.experiments()])
    if linear:
        draft["method"] = "linear"
    return service.save_transfer_config(source, draft, expected_revision=project.revision)


def test_different_settings_prediction_reopen_and_frozen_validation(pair):
    service, source_path, source, draft = pair
    project = service.project
    original = source_path.read_bytes()
    config = select_calibration(service, source, draft)
    assert source_path.read_bytes() == original
    source_path.rename(source_path.with_name("moved.sqlite"))
    point = service.add_record({"new_power": 12.}, {}, status="pending")
    record = project.experiment(point)
    report = run_transfer(project.snapshot(include_transfer=True), {
        "operation": "predict", "model": "bayesian_linear_v1",
        "conditions": [{"new_power": 12.}],
        "source_experiments": [{"experiment_id": point, "record_uid": record["record_uid"]}],
    })
    item = report["predictions"][0]
    assert item["loss"]["mean"] == pytest.approx(13., abs=.2)
    assert item["double_loss"]["mean"] == pytest.approx(26., abs=.4)
    lower, _, upper = item["loss"]["quantiles"]
    assert lower < 13 < upper
    assert report["transfer"]["coefficients"]["loss"]["offset"] == pytest.approx(2, abs=.12)
    assert point not in report["transfer"]["calibration_ids"]["loss"]
    assert service.save_transfer_predictions(report) == [point]
    with pytest.raises(StaleVersionError):
        service.save_transfer_predictions(report)
    before = deepcopy(project.experiment(point)["transfer_predictions"])
    service.revise_record(point, {"new_power": 12.}, {"loss": 13.}, status="completed")
    assert project.experiment(point)["transfer_predictions"] == before
    score = comparison_report(project)["summary"][0]
    assert score["config_id"] == config["id"]
    assert score["matched_points"] == 1
    assert score["migration"]["mae"] < .2
    with Project(project.path) as reopened:
        assert reopened.transfer_config() == config
        assert comparison_report(reopened) == comparison_report(project)


def test_bridge_candidate_selection_and_unsupported_prediction(pair):
    service, _, source, draft = pair
    project = service.project
    config = service.save_transfer_config(source, draft, expected_revision=0)
    request = {"operation": "bridge", "batch": {"n": 8, "pool_size": 140}, "replicates": 2}
    batch = run_transfer(project.snapshot(include_transfer=True), request)
    conditions = [r["conditions"]["new_power"] for r in batch["candidates"]]
    assert len(conditions) == 8 and len(set(conditions)) == 6
    assert all(c <= 20 for c in conditions)
    assert all("loss" in r["source_prediction"] for r in batch["candidates"])
    _, ids = service.commit_batch(batch)
    assert len(ids) == 8
    assert project.experiment(ids[0])["transfer_bridge"]["config_id"] == config["id"]
    assert "last_prediction" not in project.experiment(ids[0])
    with pytest.raises(CapabilityError, match="校准数据不足"):
        run_transfer(project.snapshot(include_transfer=True), {"operation": "predict", "conditions": [{"new_power": 12}]})


def test_linear_transfer_outside_support_and_recommendation(pair):
    service, _, source, draft = pair
    project = service.project
    select_calibration(service, source, draft, linear=True)
    snapshot = project.snapshot(include_transfer=True)
    report = run_transfer(snapshot, {"operation": "predict", "model": "bayesian_linear_v1",
                                     "conditions": [{"new_power": 12.}, {"new_power": 22.}]})
    assert report["predictions"][0]["loss"]["mean"] == pytest.approx(17.5, abs=.2)
    assert report["predictions"][1] is None
    assert report["baseline_predictions"][1]["loss"]["mean"] is not None
    assert report["unsupported_responses"][1] == ["loss"]
    recommendation = run_transfer(snapshot, {"operation": "recommend",
                                              "batch": {"n": 2, "pool_size": 20, "model": "bayesian_linear_v1"}})
    assert recommendation["stage"] == "model_driven"
    assert len(recommendation["candidates"]) == 2
    assert all(c["conditions"]["new_power"] <= 20 for c in recommendation["candidates"])
    _, ids = service.commit_batch(recommendation)
    assert all(project.experiment(i)["transfer_predictions"][0]["baseline"] for i in ids)


def test_bad_config_self_source_and_joint_support(pair):
    service, _, source, draft = pair
    project = service.project
    with pytest.raises(ValidationError, match="另一个"):
        read_source(project.path, project.uid)
    draft["inputs"][0]["source_scale"] = 0
    with pytest.raises(ValidationError, match="不能为零"):
        service.save_transfer_config(source, draft, expected_revision=0)
    assert project.revision == 0 and project.transfer_config() is None
    support = HistoricalSupport([(0., 0.), (1., 1.)], [.21, .21])
    assert support.includes((.15, .15))
    assert not support.includes((.1, .9))
    assert not support.includes((-.01, -.01))


@pytest.mark.parametrize("preset", ["gp_rbf_v1", "gp_matern25_v1"])
def test_gp_source_uncertainty_transfers_to_mapped_new_machine(pair, preset):
    service, _, source, draft = pair
    draft["source_model"] = preset
    select_calibration(service, source, draft)
    snapshot = service.project.snapshot(include_transfer=True)
    report = run_transfer(snapshot, {"operation": "predict", "model": "bayesian_linear_v1",
                                     "conditions": [{"new_power": 11.}, {"new_power": 13.}]})
    assert report["transfer"]["source_model"] == preset
    for prediction, expected in zip(report["predictions"], [12.5, 13.5]):
        mean = prediction["loss"]["mean"]
        lower, _, upper = prediction["loss"]["quantiles"]
        assert mean == pytest.approx(expected, abs=.25)
        assert lower < mean < upper


def test_changed_verification_condition_invalidates_prior_comparison(pair):
    service, _, source, draft = pair
    project = service.project
    select_calibration(service, source, draft)
    point = service.add_record({"new_power": 12.}, {}, status="pending")
    record = project.experiment(point)
    request = {"operation": "predict", "model": "bayesian_linear_v1",
               "conditions": [record["actual"]],
               "source_experiments": [{"experiment_id": point, "record_uid": record["record_uid"]}]}
    report = run_transfer(project.snapshot(include_transfer=True), request)
    service.save_transfer_predictions(report)
    service.revise_record(point, {"new_power": 13.}, {"loss": 13.5}, status="completed")
    result = comparison_report(project)
    assert not result["summary"]
    assert all("条件已改变" in r["reason"] for r in result["entries"])


def test_narrow_common_window_uses_reverse_mapped_historical_conditions(pair):
    service, _, source, draft = pair
    project = service.project
    draft["inputs"][0]["tolerance"] = 1e-9
    service.save_transfer_config(source, draft, expected_revision=project.revision)
    batch = run_transfer(project.snapshot(include_transfer=True), {
        "operation": "bridge", "batch": {"n": 4, "pool_size": 16, "baseline": {"new_power": 10.}},
    })
    assert len(batch["candidates"]) == 4
    assert batch["candidates"][0]["conditions"]["new_power"] == 10
    assert all(r["conditions"]["new_power"] / 2 == pytest.approx(round(r["conditions"]["new_power"] / 2))
               for r in batch["candidates"])
