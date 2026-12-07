import copy
import hashlib
import uuid
from functools import wraps

from experiment_planner.application.records import derive, normalize_observations
from experiment_planner.application.measurement_uncertainty import plan_measurement_uncertainty
from experiment_planner.application.prediction_scoring import (
    evaluate_record, snapshot_for_record, make_prediction_snapshot, known_results,
)
from experiment_planner.domain.errors import ValidationError
from experiment_planner.domain.reliability import batch_name, confidence_value, experiment_time, record_time
from experiment_planner.storage.project import Project, encode, now


def reversible(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        p = self.project
        with p.transaction():
            before = self._state_without_transaction()
            revision = before["revision"]
            self._action_revision = revision
            result = method(self, *args, **kwargs)
            after = self._state_without_transaction()
        if revision != self._history_revision:
            self._undo.clear(); self._redo.clear()
        if after["revision"] != revision:
            self._undo.append((before, after))
            self._undo = self._undo[-50:]
            self._redo.clear()
        self._history_revision = after["revision"]
        return result
    return wrapped


class PlannerService:
    def __init__(self, project):
        self.project = project
        self._undo, self._redo = [], []
        self._history_revision = project.revision
        self._prediction_batch_cache = {}

    def _restore(self, state, action):
        p = self.project
        with p.transaction(self._history_revision):
            old = self._state_without_transaction()
            data = copy.deepcopy(state["template"])
            current = p.template.data
            semantic = lambda value: {k: v for k, v in value.items() if k != "template_version"}
            if semantic(data) != semantic(current):
                # A restored configuration receives a new version, never an old one.
                data["template_version"] = current["template_version"] + 1
                p.db.execute("UPDATE project SET template=? WHERE id=1", (encode(data),))
            p.db.execute("DELETE FROM experiments")
            p.db.executemany("INSERT INTO experiments(id,payload,import_key) VALUES(?,?,?)", state["rows"])
            p.bump()
            p.log(action, 1, old, self._state_without_transaction())
        self._history_revision = p.revision

    def _state_without_transaction(self):
        return {"revision": self.project.revision, "template": self.project.template.data,
                "rows": [tuple(row) for row in self.project.db.execute("SELECT id,payload,import_key FROM experiments ORDER BY id")]}

    def undo(self):
        if not self._undo: raise ValidationError("没有可撤销的已保存操作")
        before, after = self._undo[-1]
        self._restore(before, "undo")
        self._undo.pop(); self._redo.append((before, after))

    def redo(self):
        if not self._redo: raise ValidationError("没有可重做的操作")
        before, after = self._redo[-1]
        self._restore(after, "redo")
        self._redo.pop(); self._undo.append((before, after))

    def prepare_record(self, conditions, observations, *, status="completed", note="", field_notes=None,
                       suggested=None, experiment_batch="", performed_at=None):
        if status not in ("pending", "running", "completed", "partial", "failed", "cancelled"):
            raise ValidationError("未知实验状态")
        t = self.project.template
        actual = t.validate_conditions(conditions, execution=False)
        cells = normalize_observations(t, observations)
        if suggested is not None: t.validate_conditions(suggested)
        return {"record_uid": str(uuid.uuid4()), "actual": actual, "suggested": suggested, "observations": cells,
                "derived": derive(t, actual, cells), "status": status, "note": note,
                "experiment_batch": batch_name(experiment_batch),
                "performed_at": experiment_time(performed_at) or (now() if status in ("completed", "partial") else None),
                "field_notes": field_notes or {}, "template_version": t.data["template_version"], "updated": now()}

    def _revised_record(self, old, conditions, observations, **kwargs):
        kwargs.setdefault("experiment_batch", old.get("experiment_batch", ""))
        if "performed_at" not in kwargs:
            kwargs["performed_at"] = record_time(old)
        new = self.prepare_record(conditions, observations, suggested=old.get("suggested"), **kwargs)
        for key in ("record_uid", "repeat_of_uid", "baseline_id_uid", "batch_id", "prediction", "arrangement", "changes", "repeat_of", "baseline_id", "cross_members", "prediction_conditions", "last_prediction", "transfer_predictions", "transfer_bridge"):
            if key in old: new[key] = old[key]
        # Backfill a stable condition snapshot for older recommended records.
        if old.get("prediction") and "prediction_conditions" not in new:
            new["prediction_conditions"] = copy.deepcopy(old.get("suggested") or old["actual"])
        self._refresh_prediction_score(new, old)
        return new

    def _refresh_prediction_score(self, record, source=None, template=None):
        snapshot = record.get("last_prediction") or snapshot_for_record(
            self.project, source or record, self._prediction_batch_cache)
        if snapshot:
            record["last_prediction"] = copy.deepcopy(snapshot)
            record["prediction_evaluation"] = evaluate_record(template or self.project.template, record, snapshot)

    def save_transfer_config(self, source, draft, *, expected_revision):
        """Pin the selected source data and mapping in an atomic target-project revision."""
        from experiment_planner.application.transfer import prepare_config

        p = self.project
        with p.transaction(expected_revision):
            config = {**prepare_config(p, source, draft), "source_snapshot": source}
            previous = p.transfer_config()
            if previous and {k: v for k, v in previous.items() if k != "id"} == config:
                return previous
            config["id"] = str(uuid.uuid4())
            p.bump()
            p.db.execute("INSERT INTO snapshots(revision,kind,payload) VALUES(?,?,?)",
                         (p.revision, "machine_transfer", encode(config)))
            p.log("machine_transfer", config["id"], previous and {"id": previous["id"]},
                  {"id": config["id"], "source_uid": source["uid"], "source_revision": source["revision"],
                   "calibration_uids": config["calibration_uids"]})
        self._undo.clear()
        self._redo.clear()
        self._history_revision = p.revision
        return config

    def _freeze_transfer_pair(self, record, *, config, prediction, baseline, metadata, seed, revision):
        """Attach contemporaneous predictions to an as-yet unmeasured target run."""
        p = self.project
        transfer = metadata["transfer"]
        if not config or transfer["config_id"] != config["id"]:
            raise ValidationError("迁移配置已变化，请重新计算后保存")
        known = known_results(record)
        if any(r["name"] in known for r in p.template.responses):
            raise ValidationError("实验已有基础响应测量值，不能补记为事前迁移预测")
        if record.get("record_uid") in config["calibration_uids"]:
            raise ValidationError("已选为桥接校准的实验不能同时保存为本配置的独立验证点")
        snapshots = record.setdefault("transfer_predictions", [])
        if any(item["transfer"]["config_id"] == config["id"] for item in snapshots):
            raise ValidationError("该实验在此迁移配置下已有事前快照")
        def freeze(values, model):
            return make_prediction_snapshot(p.template.data, record["actual"], values, model=model,
                                            seed=seed, revision=revision, source="machine_transfer",
                                            saved_at=now(), record_uid=record.get("record_uid"),
                                            known_values=known) if values else None
        primary = freeze(prediction, "machine_transfer_" + config["method"])
        if not primary:
            raise ValidationError("此点没有可保存的迁移预测，请检查旧机条件覆盖")
        snapshots.append({"migration": primary, "baseline": freeze(baseline, metadata.get("baseline_model")),
                          "transfer": copy.deepcopy(transfer), "tolerances": config["error_tolerances"]})
        record["last_prediction"] = primary
        self._refresh_prediction_score(record)

    @reversible
    def save_transfer_predictions(self, report):
        from experiment_planner.domain.errors import StaleVersionError

        p = self.project
        if report.get("revision") != self._action_revision or report.get("template_version") != p.template.data["template_version"]:
            raise StaleVersionError("新机项目已修改，请重新计算迁移预测")
        sources = report.get("source_experiments")
        conditions, predictions, baseline = (report.get(k) for k in ("conditions", "predictions", "baseline_predictions"))
        if (not all(isinstance(rows, list) for rows in (sources, conditions, predictions, baseline))
                or not sources or not len(sources) == len(conditions) == len(predictions) == len(baseline)):
            raise ValidationError("请选择已录入的待做实验，逐点保存两种事前预测")
        config = p.transfer_config()
        changes = []
        for source, condition, prediction, comparison in zip(sources, conditions, predictions, baseline):
            old = p.experiment(source["experiment_id"])
            if old.get("record_uid") != source.get("record_uid") or old["actual"] != condition:
                raise StaleVersionError(f"实验 {old['id']} 身份或条件已改变，请重新预测")
            if old["status"] not in ("pending", "running"):
                raise ValidationError(f"实验 {old['id']} 须为待做或进行中，才能记录事前预测")
            new = copy.deepcopy(old)
            self._freeze_transfer_pair(new, config=config, prediction=prediction, baseline=comparison, metadata=report,
                                       seed=report["seed"], revision=report["revision"])
            changes.append((old, new))
        ids = [old["id"] for old, _ in changes]
        if len(set(ids)) != len(ids):
            raise ValidationError("验证点不能重复保存")
        p.bump()
        for old, new in changes:
            eid = new.pop("id")
            p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(new), eid))
            p.log("record_prediction", eid, old, new)
        return ids

    @reversible
    def save_record_predictions(self, report):
        """Freeze an explicit prediction request as one reversible record operation."""
        from experiment_planner.domain.errors import StaleVersionError
        p = self.project
        if report.get("revision") != self._action_revision or report.get("template_version") != p.template.data["template_version"]:
            raise StaleVersionError("项目已修改，请重新预测后记录，旧预测不能覆盖当前记录")
        conditions, predictions, sources = (report.get(k) for k in ("conditions", "predictions", "source_experiments"))
        if (not isinstance(conditions, list) or not conditions or not isinstance(predictions, list)
                or not isinstance(sources, list) or len(conditions) != len(predictions) or len(sources) != len(conditions)):
            raise ValidationError("保存预测需要逐行对应的完整条件、来源实验和模型预测")
        template = p.template
        changes, seen = [], set()
        training_ids = {eid for data in report.get("model_datasets", {}).values() for eid in data.get("experiment_ids", [])}
        for condition, prediction, source in zip(conditions, predictions, sources):
            if not isinstance(source, dict): raise ValidationError("预测来源实验格式无效")
            eid = source.get("experiment_id")
            if type(eid) is not int or eid <= 0 or eid in seen:
                raise ValidationError("预测来源实验编号无效或重复")
            seen.add(eid)
            old = p.experiment(eid)
            if "record_uid" not in source or source["record_uid"] != old.get("record_uid"):
                raise ValidationError(f"实验 {eid} 身份已改变，请重新选择并预测")
            if template.validate_conditions(condition, execution=False) != old["actual"]:
                raise ValidationError(f"实验 {eid} 条件已改变，请重新预测实际条件后再记录")
            if not isinstance(prediction, dict) or not any(isinstance(v, dict) and ("mean" in v or "quantiles" in v) for v in prediction.values()):
                raise ValidationError(f"实验 {eid} 没有可记录的模型预测")
            new = copy.deepcopy(old)
            new.setdefault("record_uid", str(uuid.uuid4()))
            new.setdefault("performed_at", record_time(old))
            new["last_prediction"] = make_prediction_snapshot(template.data, condition, prediction,
                model=report.get("model"), seed=report.get("seed"), revision=report["revision"],
                source="record_prediction", saved_at=now(), record_uid=new["record_uid"],
                known_values=known_results(old), training_includes_record=eid in training_ids)
            self._refresh_prediction_score(new)
            new["updated"] = now()
            changes.append((old, new))
        p.bump()
        for old, new in changes:
            eid = new.pop("id")
            p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(new), eid))
            p.log("record_prediction", eid, old, new)
        return [old["id"] for old, _ in changes]

    @reversible
    def add_record(self, conditions, observations, **kwargs):
        revision=self._action_revision
        record = self.prepare_record(conditions, observations, **kwargs)
        p = self.project
        with p.transaction(revision):
            cursor = p.insert_experiment(record)
            p.bump()
            p.log("experiment", cursor.lastrowid, None, record)
        return cursor.lastrowid

    @reversible
    def revise_record(self, experiment_id, conditions, observations, **kwargs):
        p = self.project
        revision=self._action_revision
        old = p.experiment(experiment_id)
        new = self._revised_record(old, conditions, observations, **kwargs)
        with p.transaction(revision):
            p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(new), experiment_id))
            p.bump()
            p.log("experiment", experiment_id, old, new)

    @reversible
    def assign_experiment_batch(self, experiment_ids, name, *, confidence=None, performed_at=None, expected_revision=None):
        if expected_revision is not None and expected_revision != self._action_revision:
            from experiment_planner.domain.errors import StaleVersionError
            raise StaleVersionError("项目已修改，请重新选择实验并设置批次")
        ids = list(dict.fromkeys(experiment_ids))
        if not ids or any(type(eid) is not int or eid <= 0 for eid in ids):
            raise ValidationError("请选择至少一条实验记录以设置批次")
        name = batch_name(name)
        stamp = experiment_time(performed_at)
        p = self.project
        records = [p.experiment(eid) for eid in ids]
        config = copy.deepcopy(p.template.data.get("data_weighting", {}))
        if confidence is not None:
            if not name: raise ValidationError("设置可信度前请填写批次名称")
            config.setdefault("batch_confidence", {})[name] = confidence_value(confidence)
        old_template = p.template
        template_changed = config != old_template.data.get("data_weighting", {})
        template = old_template.revised(data_weighting=config) if template_changed else old_template
        changes = []
        for old in records:
            new = copy.deepcopy(old)
            new["experiment_batch"] = name
            if stamp is not None: new["performed_at"] = stamp
            if new != old: changes.append((old, new))
        if changes or template_changed: p.bump()
        if template_changed:
            p.db.execute("UPDATE project SET template=? WHERE id=1", (encode(template.data),))
            p.log("data_weighting", 1, old_template.data, template.data)
        for old, new in changes:
            eid = new.pop("id")
            new["updated"] = now()
            # Assigning a batch must not make a legacy record look newly performed.
            new.setdefault("performed_at", record_time(old))
            p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(new), eid))
            p.log("experiment_batch", eid, old, new)
        return ids

    @reversible
    def update_records(self, records, expected_revision):
        """Apply a reviewed exported table atomically, protecting identity and stale rows."""
        from experiment_planner.io.exchange import record_token
        p = self.project
        prepared, seen = [], set()
        with p.transaction(expected_revision):
            project_uid = p.db.execute("SELECT uuid FROM project WHERE id=1").fetchone()[0]
            for item in records:
                eid = item.get("experiment_id")
                if type(eid) is not int or eid <= 0 or eid in seen:
                    raise ValidationError("批量修改的实验编号无效或重复")
                seen.add(eid)
                old = p.experiment(eid)
                if (item.get("project_uid") != project_uid or item.get("record_uid") != old.get("record_uid", "")
                        or item.get("record_token") != record_token(old)):
                    raise ValidationError(f"实验 {eid} 的身份或导出版本不匹配，请重新导出最新记录；不能覆盖其他项目、已删除或编号复用的记录")
                new = self._revised_record(old, item["conditions"], item["observations"],
                    status=item["status"], note=item.get("note", ""), field_notes=item.get("field_notes"),
                    experiment_batch=item.get("experiment_batch", ""), performed_at=item.get("performed_at"))
                from experiment_planner.io.exchange import editable_record
                if editable_record(old) != editable_record(new): prepared.append((eid, old, new))
            if prepared:
                p.bump()
                for eid, old, new in prepared:
                    p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(new), eid))
                    p.log("bulk_update", eid, old, new)
        return [eid for eid, _, _ in prepared]

    @reversible
    def set_measurement_uncertainty(self, experiment_ids, measurement_names, amount, *,
                                    kind="std", only_unknown=False, expected_revision=None,
                                    trusted_experiment_ids=(), trusted_factor=None, reason=""):
        """Apply one reversible, audited bulk edit to existing measured cells."""
        ids = list(experiment_ids)
        if not ids or any(type(eid) is not int or eid <= 0 for eid in ids):
            raise ValidationError("请选择至少一条有效实验记录")
        ids = list(dict.fromkeys(ids))
        p = self.project
        with p.transaction(self._action_revision if expected_revision is None else expected_revision):
            template = p.template
            plan = plan_measurement_uncertainty(template, [p.experiment(eid) for eid in ids],
                                             measurement_names, amount, kind=kind, only_unknown=only_unknown,
                                             trusted_experiment_ids=trusted_experiment_ids,
                                             trusted_factor=trusted_factor, reason=reason)
            for old, new in plan.changes:
                new.setdefault("performed_at", record_time(old))
                new["derived"] = derive(template, new["actual"], new["observations"])
                new["template_version"] = template.data["template_version"]
                new["updated"] = now()
                self._refresh_prediction_score(new, old)
            if plan.changes:
                p.bump()
                for old, new in plan.changes:
                    eid = new.pop("id")
                    p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(new), eid))
                    p.log("measurement_uncertainty", eid, old, new)
        return plan.summary()

    @reversible
    def delete_records(self, experiment_ids, expected_revision=None):
        """Remove active records atomically, retaining audit data; inactive numbers can be reused."""
        ids = list(experiment_ids)
        if not ids or any(type(eid) is not int or eid <= 0 for eid in ids):
            raise ValidationError("请选择至少一条有效实验记录")
        ids = list(dict.fromkeys(ids))
        p = self.project
        with p.transaction(self._action_revision if expected_revision is None else expected_revision):
            records = [p.experiment(eid) for eid in ids]
            old_template = p.template
            defaults = copy.deepcopy(old_template.data.get("batch_defaults", {}))
            if defaults.get("baseline_experiment_id") in ids:
                defaults["baseline_experiment_id"] = None
            if "repeat_ids" in defaults:
                defaults["repeat_ids"] = [eid for eid in defaults["repeat_ids"] if eid not in ids]
            revised = old_template.revised(batch_defaults=defaults) if defaults != old_template.data.get("batch_defaults", {}) else None
            # Older applications must not reopen tombstones as active experiments.
            p.db.execute("PRAGMA user_version=2")
            p.bump()
            for old in records:
                eid = old["id"]
                removed = {**old, "deleted_at": now()}
                removed.pop("id")
                # Keep deleted payload until this number is reused; audit remains permanent.
                # Release import identity so the same source can be imported again.
                p.db.execute("UPDATE experiments SET payload=?, import_key=NULL WHERE id=?", (encode(removed), eid))
                p.log("experiment_delete", eid, old, removed)
            if revised:
                p.db.execute("UPDATE project SET template=? WHERE id=1", (encode(revised.data),))
                p.log("template", 1, old_template.data, revised.data)
        return ids

    @reversible
    def import_records(self, records, expected_revision):
        p = self.project
        prepared = []
        for item in records:
            record = self.prepare_record(item["conditions"], item["observations"], note=item.get("note", ""), field_notes=item.get("field_notes"), status=item.get("status", "completed"), experiment_batch=item.get("experiment_batch", ""), performed_at=item.get("performed_at"))
            identity = str(item["external_id"]) if item.get("external_id") is not None else None
            # Content fallback preserves actual inputs, never rounded modeling inputs.
            key = hashlib.sha256(encode({"external_id": identity} if identity else item).encode()).hexdigest()
            prepared.append((key, record, bool(item.get("performed_at"))))
        ids = []
        if expected_revision != self._action_revision:
            from experiment_planner.domain.errors import StaleVersionError
            raise StaleVersionError("项目已修改，请重新预览导入")
        with p.transaction(expected_revision):
            for key, record, explicit_date in prepared:
                existing = p.db.execute("SELECT id,payload FROM experiments WHERE import_key=?", (key,)).fetchone()
                if existing:
                    prior = __import__("json").loads(existing[1])
                    for obj in (prior, record):
                        obj.pop("updated", None); obj.pop("record_uid", None); obj.pop("template_version", None)
                        obj.pop("last_prediction", None); obj.pop("prediction_evaluation", None)
                        if not explicit_date: obj.pop("performed_at", None)
                        obj.setdefault("experiment_batch", "")
                    if prior != record: raise ValidationError("同一外部实验编号内容冲突，请使用更正功能")
                    continue
                cursor = p.insert_experiment(record, key)
                ids.append(cursor.lastrowid)
                p.bump()
                p.log("import", cursor.lastrowid, None, record)
        return ids

    @reversible
    def update_template(self, template):
        p = self.project
        revision=self._action_revision
        old = p.template
        # Structural edits require a new project; formula/role/goal changes are explicit revisions.
        for section in ("parameters", "measurements"):
            keys = ("name", "unit", "value_type", "bounds", "values", "fixed_value")
            signature = lambda t: [{k: f.get(k) for k in keys} for f in t.data.get(section, [])]
            if signature(old) != signature(template) and p.experiments():
                raise ValidationError("已有实验记录的字段结构、单位或范围不同，请将修改另存为模板或使用它新建项目")
        if template.data["template_version"] <= old.data["template_version"]:
            raise ValidationError("模板修改必须递增版本")
        recomputed = []
        for exp in p.experiments():
            exp["derived"] = derive(template, exp["actual"], exp["observations"])
            exp["template_version"] = template.data["template_version"]
            self._refresh_prediction_score(exp, template=template)
            recomputed.append(exp)
        with p.transaction(revision):
            p.db.execute("UPDATE project SET template=? WHERE id=1", (encode(template.data),))
            p.bump()
            p.log("template", 1, old.data, template.data)
            for exp in recomputed:
                eid = exp.pop("id")
                p.db.execute("UPDATE experiments SET payload=? WHERE id=?", (encode(exp), eid))
        p.template = template

    def commit_batch(self, batch):
        p = self.project
        if len(batch["candidates"]) > batch["request"]["n"]: raise ValidationError("批次超过总配额")
        if "transfer" in batch and not batch["candidates"]:
            raise ValidationError("本批没有可保存的跨机台候选")
        for candidate in batch["candidates"]: p.template.validate_conditions(candidate["conditions"])
        with p.transaction(batch["revision"]):
            saved_batch = copy.deepcopy(batch)
            transfer_config = p.transfer_config() if "transfer" in saved_batch else None
            if "transfer" in saved_batch and (not transfer_config or transfer_config["id"] != saved_batch["transfer"]["config_id"]):
                raise ValidationError("迁移配置已变化，请重新生成本批")
            saved_batch["template_snapshot"] = p.template.data
            cursor = p.db.execute("INSERT INTO batches(revision,payload) VALUES(?,?)", (p.revision, encode(saved_batch)))
            bid = cursor.lastrowid
            ids = []
            for candidate in saved_batch["candidates"]:
                record = self.prepare_record(candidate["conditions"], {}, status="pending", suggested=candidate["conditions"])
                record.update({"batch_id": bid, "experiment_batch": f"推荐批次 {bid}", "prediction": candidate.get("prediction"), "prediction_conditions": copy.deepcopy(candidate["conditions"]), "arrangement": candidate.get("arrangement", "new"), "changes": candidate.get("changes", {})})
                if candidate.get("prediction"):
                    record["last_prediction"] = make_prediction_snapshot(p.template.data, candidate["conditions"], candidate["prediction"],
                        model=saved_batch["request"].get("model"), seed=saved_batch["request"].get("seed"),
                        revision=batch["revision"], source="recommendation", saved_at=now(), record_uid=record["record_uid"])
                    self._refresh_prediction_score(record)
                if "transfer_bridge" in candidate:
                    record["transfer_bridge"] = copy.deepcopy(candidate["transfer_bridge"])
                if "transfer" in saved_batch and saved_batch["stage"] == "model_driven":
                    self._freeze_transfer_pair(record, config=transfer_config, prediction=candidate.get("prediction"),
                                               baseline=candidate.get("target_baseline"), metadata=saved_batch,
                                               seed=saved_batch["request"]["seed"], revision=batch["revision"])
                for name in ("repeat_of","baseline_id","cross_members"):
                    if name in candidate:record[name]=candidate[name]
                for ref in ("repeat_of", "baseline_id"):
                    if candidate.get(ref) is not None:
                        record[ref + "_uid"] = p.experiment(candidate[ref]).get("record_uid")
                c = p.insert_experiment(record)
                ids.append(c.lastrowid)
                candidate["experiment_id"] = c.lastrowid
                candidate["record_uid"] = record["record_uid"]
            p.db.execute("UPDATE batches SET payload=? WHERE id=?", (encode(saved_batch), bid))
            p.bump()
            p.log("batch", bid, None, {"experiment_ids": ids, "source_revision": batch["revision"]})
        self._undo.clear(); self._redo.clear()
        self._history_revision = p.revision
        return bid, ids
