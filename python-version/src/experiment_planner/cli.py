"""Local Python interface to the same services used by the desktop application."""
import argparse
import json
from pathlib import Path
import sys

from experiment_planner.application.service import PlannerService
from experiment_planner.domain.template import Template
from experiment_planner.storage.project import Project


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def dispatch(args):
    if args.command == "create":
        template = Template.read(args.template) if args.template else Template.builtin()
        with Project.create(args.project, args.name, template) as project:
            return {"project": str(project.path), "revision": project.revision}
    if args.command == "builtin-template":
        Template.builtin().write(args.output)
        return {"template": str(args.output)}
    with Project(args.project) as project:
        service = PlannerService(project)
        if args.command == "records":
            return project.experiments()
        if args.command == "history":
            return project.history()
        if args.command == "template":
            if args.input:
                service.update_template(Template.read(args.input))
            return project.template.data
        if args.command == "record":
            record = read_json(args.input)
            if args.id is None:
                eid = service.add_record(**record)
            else:
                eid = args.id
                service.revise_record(eid, **record)
            return project.experiment(eid)
        if args.command == "import":
            from experiment_planner.io.exchange import preview_import
            preview = preview_import(service, args.input, read_json(args.mapping) if args.mapping else None, mode="update" if args.update else "append")
            if preview.errors:
                raise ValueError(json.dumps(preview.errors, ensure_ascii=False))
            if args.commit:
                return {"updated_ids" if args.update else "imported_ids": preview.commit(service), "stop_row": preview.stop_row, "notice": preview.stop_message}
            return {"preview": preview.records, "changes": preview.changes, "mode": preview.mode, "revision": preview.revision, "saved": False, "stop_row": preview.stop_row, "notice": preview.stop_message}
        if args.command == "export":
            from experiment_planner.io.exchange import export_records
            export_records(project, args.output)
            return {"export": str(args.output)}
        if args.command == "backup":
            project.backup(args.output)
            return {"backup": str(args.output)}
        if args.command == "recommend":
            from experiment_planner.engine.planner import generate
            from experiment_planner.engine.space import BatchRequest
            batch = generate(project.snapshot(), BatchRequest(**read_json(args.request)))
            if args.commit:
                bid, ids = service.commit_batch(batch)
                batch["saved_batch_id"], batch["experiment_ids"] = bid, ids
            return batch
        if args.command == "predict":
            from experiment_planner.application.analysis import analyze
            return analyze(project.snapshot(), read_json(args.request))
        if args.command.startswith("transfer-"):
            from experiment_planner.application.transfer import read_source, run_transfer, comparison_report
            if args.command == "transfer-scores":
                return comparison_report(project)
            request = read_json(args.request)
            if args.command == "transfer-config":
                revision = project.revision
                source = read_source(args.source, project.uid, request.pop("source_ids", None))
                if "calibration_ids" in request:
                    request["calibration_uids"] = [project.experiment(eid).get("record_uid") for eid in request.pop("calibration_ids")]
                config = service.save_transfer_config(source, request, expected_revision=revision)
                return {"revision": project.revision, "config_id": config["id"], "source_revision": source["revision"]}
            snapshot = project.snapshot(include_transfer=True)
            if "experiment_ids" in request and request.get("operation") == "predict":
                by_id = {r["id"]: r for r in snapshot["experiments"]}
                rows = [by_id[eid] for eid in request.pop("experiment_ids")]
                request["conditions"] = [r["actual"] for r in rows]
                request["source_experiments"] = [{"experiment_id": r["id"], "record_uid": r.get("record_uid")} for r in rows]
            result = run_transfer(snapshot, request)
            if args.commit:
                if request["operation"] == "predict":
                    result["recorded_ids"] = service.save_transfer_predictions(result)
                else:
                    result["saved_batch_id"], result["experiment_ids"] = service.commit_batch(result)
            return result
        if args.command in ("predict-records", "scores"):
            ids = [int(value.strip()) for value in args.ids.split(",") if value.strip()] if args.ids else None
            if args.command == "scores":
                from experiment_planner.io.score_export import prediction_score_report, export_prediction_scores
                report = prediction_score_report(project, ids)
                if args.output: export_prediction_scores(report, args.output)
                return report
            from experiment_planner.application.analysis import analyze
            rows = [project.experiment(eid) for eid in ids] if ids is not None else project.experiments()
            report = analyze(project.snapshot(), {"conditions": [r["actual"] for r in rows],
                "source_experiments": [{"experiment_id": r["id"], "record_uid": r.get("record_uid")} for r in rows],
                "model": args.model, "seed": args.seed})
            if args.commit: report["recorded_ids"] = service.save_record_predictions(report)
            return report
        if args.command == "importance":
            from experiment_planner.application.importance import analyze_importance
            report = analyze_importance(project.snapshot(), {"model": args.model, "seed": args.seed})
            if args.output:
                from experiment_planner.io.exchange import export_importance
                export_importance(report, project.template, args.output)
            return report
    raise ValueError("Unknown command")


def main(argv=None):
    parser = argparse.ArgumentParser(description="实验规划助手 Python 接口（全部计算在本地）")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="创建独立 SQLite 项目")
    create.add_argument("project", type=Path)
    create.add_argument("--name", default="实验项目")
    create.add_argument("--template", type=Path)
    builtin = sub.add_parser("builtin-template", help="导出内置模板，供编辑和复制")
    builtin.add_argument("output", type=Path)
    for name in ("records", "history", "template", "record", "import", "export", "backup", "recommend", "predict", "importance", "predict-records", "scores", "transfer-config", "transfer-run", "transfer-scores"):
        command = sub.add_parser(name)
        command.add_argument("project", type=Path)
        if name == "template":
            command.add_argument("--input", type=Path, help="保存新的模板版本（版本号必须递增）")
        if name in ("record", "import"):
            command.add_argument("input", type=Path)
        if name == "record":
            command.add_argument("--id", type=int, help="更正/回填此实验编号；省略时新增")
        if name == "import":
            command.add_argument("--mapping", type=Path, help="原始表头到模板字段名的 JSON 映射")
            command.add_argument("--update", action="store_true", help="将本项目导出的记录作为批量更正；校验身份与导出版本")
        if name in ("import", "recommend", "predict-records"):
            command.add_argument("--commit", action="store_true", help="把预览结果保存到项目")
        if name in ("export", "backup"):
            command.add_argument("output", type=Path)
        if name in ("recommend", "predict"):
            command.add_argument("request", type=Path)
        if name in ("importance", "predict-records"):
            command.add_argument("--model", default="gp_rbf_v1", choices=("gp_rbf_v1", "gp_matern25_v1", "bayesian_linear_v1"))
            command.add_argument("--seed", default=0, type=int)
        if name in ("importance", "scores"):
            command.add_argument("--output", type=Path, help="可选导出 XLSX / CSV")
        if name in ("predict-records", "scores"):
            command.add_argument("--ids", help="逗号分隔的实验编号；省略时为全部实验")
        if name == "transfer-config":
            command.add_argument("source", type=Path, help="只读的旧机 SQLite 项目")
        if name in ("transfer-config", "transfer-run"):
            command.add_argument("request", type=Path, help="迁移配置或桥接 / 预测 / 推荐 JSON")
        if name == "transfer-run":
            command.add_argument("--commit", action="store_true", help="将候选批次或事前对比保存到新机项目")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(dispatch(args), ensure_ascii=False, indent=2, allow_nan=False))
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0
