"""Desktop setup, bridge design, prediction and held-out comparison for machine transfer."""
from dataclasses import asdict

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QTabWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from experiment_planner.application.transfer import comparison_report, prepare_config, read_source
from experiment_planner.domain.errors import ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.domain.transfer import modeled_inputs, numeric_field, shared_coordinates
from experiment_planner.ui.conditions import ConditionsForm
from experiment_planner.ui.help import show_help
from experiment_planner.ui.messages import exception_diagnostic, user_error
from experiment_planner.worker.process import CalculationTask


class TransferDialog(QDialog):
    def __init__(self, main, experiment_ids=()):
        super().__init__(main)
        self.main = main
        self.service = main.service
        self.project = self.service.project
        self.template = self.project.template
        self.task = self.report = self.operation = None
        self.source = None
        self.setWindowTitle("机台迁移")
        self.resize(1020, 690)
        self.timer = QTimer(self)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.poll)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.setup_tab()
        self.analysis_tab(experiment_ids)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.status = QLabel("保存配置和结果后，关闭此窗口，在主窗口按 Ctrl+S 写入新机项目文件。")
        self.status.setWordWrap(True)
        bar.addWidget(self.status, 1)
        self.button(bar, "迁移操作说明", lambda: show_help("machine_transfer", self))
        self.button(bar, "关闭", self.reject)
        self.populate(self.project.transfer_config())
        self.finished.connect(self.cancel)

    def button(self, layout, label, callback):
        widget = QPushButton(label)
        widget.clicked.connect(lambda: self.guard(callback))
        layout.addWidget(widget)
        return widget

    def guard(self, callback):
        try:
            callback()
        except Exception as exc:
            self.main.show_failure(user_error(exc), exception_diagnostic(exc), "机台迁移未完成")

    def setup_tab(self):
        page = QWidget()
        self.setup_page = page
        layout = QVBoxLayout(page)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.button(bar, "选择旧机 SQLite 项目", self.open_source)
        self.source_label = QLabel("尚未选择旧机。")
        bar.addWidget(self.source_label, 1)
        form = QFormLayout()
        layout.addLayout(form)
        self.source_ids, self.calibration_ids = QLineEdit(), QLineEdit()
        self.source_ids.setPlaceholderText("留空使用已加载的全部有效记录")
        self.calibration_ids.setPlaceholderText("可先选待做桥接点，填写实测后才能校正")
        for label, editor, side in (
            ("旧机来源实验编号", self.source_ids, "source"),
            ("新机桥接校准编号", self.calibration_ids, "target"),
        ):
            row = QHBoxLayout()
            row.addWidget(editor)
            self.button(row, "勾选实验", lambda side=side, editor=editor: self.choose_ids(side, editor))
            form.addRow(label, row)
        self.source_model = QComboBox()
        for label, value in (("GP / RBF", "gp_rbf_v1"), ("GP / Matérn", "gp_matern25_v1"),
                             ("贝叶斯线性", "bayesian_linear_v1")):
            self.source_model.addItem(label, value)
        self.method = QComboBox()
        self.method.addItem("固定偏移（至少 2 个不同已测条件）", "offset")
        self.method.addItem("线性校正（至少 3 个不同已测条件）", "linear")
        form.addRow("旧机模型", self.source_model)
        form.addRow("校正方式", self.method)
        hint = QLabel("共同量 = 原值 × 各机倍数 + 各机偏移。容差用共同单位，限制候选与旧机实际条件的距离。请核对物理含义、量测口径及未映射的固定条件。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.inputs = QTableWidget(0, 9)
        self.inputs.setHorizontalHeaderLabels(["共同量", "单位", "旧机输入", "旧机倍数", "旧机偏移", "新机输入", "新机倍数", "新机偏移", "容差"])
        layout.addWidget(self.inputs, 3)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.button(bar, "添加映射", self.append_mapping)
        self.button(bar, "移除所选映射", self.remove_mapping)
        bar.addStretch()
        self.responses = QTableWidget(0, 3)
        self.responses.setHorizontalHeaderLabels(["新机响应", "旧机对应响应", "允许预测误差（新机单位，可空）"])
        layout.addWidget(self.responses, 2)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.button(bar, "预览历史条件换算", self.preview_mapping)
        self.button(bar, "保存迁移配置", self.save_setup)
        self.tabs.addTab(page, "1. 配置与校准点")

    def analysis_tab(self, experiment_ids):
        page = QWidget()
        layout = QVBoxLayout(page)
        top = QHBoxLayout()
        layout.addLayout(top)
        top.addWidget(QLabel("桥接总数"))
        self.count = QSpinBox()
        self.count.setRange(1, 100)
        self.count.setValue(8)
        top.addWidget(self.count)
        top.addWidget(QLabel("含复测"))
        self.replicates = QSpinBox()
        self.replicates.setRange(0, 2)
        self.replicates.setValue(2)
        top.addWidget(self.replicates)
        self.button(top, "预览桥接实验", self.plan_bridge)
        self.button(top, "验证后预览迁移推荐", self.recommend)
        self.button(top, "查看事前对比评分", self.show_scores)
        if self.main.model.currentText():
            hint = QLabel(f"仅新机对照模型使用“下一批实验”的设置（当前 {self.main.model.currentText()}）。")
            layout.addWidget(hint)
        form = QFormLayout()
        layout.addLayout(form)
        self.predict_ids = QLineEdit("、".join(map(str, experiment_ids)))
        self.predict_ids.setPlaceholderText("输入待做实验编号，可批量保存事前预测")
        row = QHBoxLayout()
        row.addWidget(self.predict_ids)
        self.button(row, "勾选实验", lambda: self.choose_ids("target", self.predict_ids))
        self.button(row, "预测这些实验", self.predict_records)
        form.addRow("新机实验编号", row)
        self.condition = ConditionsForm()
        self.condition.set_template(self.template)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.condition)
        scroll.setMinimumHeight(115)
        layout.addWidget(scroll, 1)
        self.manual_reference = QCheckBox("桥接规划使用上方条件作参考")
        layout.addWidget(self.manual_reference)
        self.button(layout, "预测上方新机条件", self.predict_condition)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        layout.addWidget(self.output, 2)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.cancel_button = self.button(bar, "取消计算", self.cancel)
        self.cancel_button.setEnabled(False)
        self.commit_button = self.button(bar, "保存当前结果", self.commit)
        self.commit_button.setEnabled(False)
        self.export_button = self.button(bar, "导出 Excel", self.export)
        self.export_button.setEnabled(False)
        self.button(bar, "技术详情", lambda: self.main.show_details(self.report or {}))
        self.tabs.addTab(page, "2. 桥接、预测与评分")

    @staticmethod
    def parse_ids(editor):
        text = editor.text().replace("，", ",").replace("、", ",")
        try:
            return list(dict.fromkeys(int(piece) for piece in text.split(",") if piece.strip()))
        except ValueError as exc:
            raise ValidationError("实验编号须用逗号分隔，每项填整数") from exc

    def choose_ids(self, side, editor):
        records = self.source["experiments"] if side == "source" and self.source else self.project.experiments() if side == "target" else []
        current = set(self.parse_ids(editor))
        def describe(record):
            point = record.get("transfer_bridge")
            note = ""
            if point:
                actual = shared_coordinates(record["actual"], point["inputs"], "target")
                matches = all(abs(v - p) <= field["tolerance"] for v, p, field in zip(actual, point["coordinates"], point["inputs"]))
                note = " · 桥接条件匹配" if matches else " · 桥接条件超出原匹配容差"
            return f"实验 {record['id']} · {record['status']} · {record.get('experiment_batch', '')}{note}"
        result = self.main.select_items("选择旧机来源实验" if side == "source" else "选择新机实验",
                                        [(describe(r), r["id"]) for r in records], current, parent=self)
        if result is not None:
            editor.setText("、".join(map(str, result)))

    def open_source(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择旧机项目或一致性备份", "", "SQLite 项目 (*.sqlite *.db);;所有文件 (*)")
        if path:
            self.populate(None, read_source(path, self.project.uid))
            self.status.setText("已读取旧机实测快照。请核对输入映射和响应，再保存配置。")

    def populate(self, config, source=None):
        self.source = config["source_snapshot"] if config else source
        self.inputs.setRowCount(0)
        self.responses.setRowCount(0)
        self.source_ids.clear()
        self.calibration_ids.clear()
        if not self.source:
            return
        self.source_label.setText(f"{self.source['name']} · 数据版本 {self.source['revision']} · {len(self.source['experiments'])} 条有效记录")
        src = Template(self.source["template"])
        src_inputs = modeled_inputs(src)
        if config:
            for mapping in config["inputs"]:
                self.append_mapping(mapping)
            ids = [r["id"] for r in self.project.experiments() if r.get("record_uid") in config["calibration_uids"]]
            self.calibration_ids.setText("、".join(map(str, ids)))
            self.source_model.setCurrentIndex(self.source_model.findData(config["source_model"]))
            self.method.setCurrentIndex(self.method.findData(config["method"]))
        else:
            preset = src.data["optimization"].get("default_model_preset", self.main.model.currentData())
            self.source_model.setCurrentIndex(max(0, self.source_model.findData(preset)))
            for name, field in modeled_inputs(self.template).items():
                if numeric_field(field) and ("fixed_value" not in field or name in src_inputs):
                    bounds = src_inputs.get(name, {}).get("bounds")
                    tolerance = (bounds[1] - bounds[0]) / 8 if bounds and src_inputs[name].get("unit", "1") == field.get("unit", "1") else ""
                    self.append_mapping({"source": name, "target": name, "tolerance": tolerance,
                                         "label": field.get("label", name), "unit": field.get("unit", "1")})
        for row, field in enumerate(self.template.responses):
            name = field["name"]
            self.responses.insertRow(row)
            self.responses.setItem(row, 0, QTableWidgetItem(f"{field.get('label', name)} [{field.get('unit', '1')}]"))
            self.responses.item(row, 0).setFlags(self.responses.item(row, 0).flags() & ~Qt.ItemFlag.ItemIsEditable)
            preferred = config["responses"].get(name, {}).get("source") if config else name
            self.responses.setCellWidget(row, 1, self.field_picker(src.responses, preferred))
            tolerance = config["error_tolerances"].get(name, "") if config else ""
            self.responses.setItem(row, 2, QTableWidgetItem(str(tolerance)))
        self.inputs.resizeColumnsToContents()
        self.responses.resizeColumnsToContents()

    @staticmethod
    def field_picker(fields, preferred):
        editor = QComboBox()
        editor.addItem("请选择", "")
        for field in fields:
            if numeric_field(field):
                name = field["name"]
                editor.addItem(f"{field.get('label', name)} · {name} [{field.get('unit', '1')}]", name)
        editor.setCurrentIndex(max(0, editor.findData(preferred)))
        return editor

    def append_mapping(self, mapping=None):
        if not self.source:
            raise ValidationError("请先选择旧机项目")
        values = mapping or {}
        row = self.inputs.rowCount()
        self.inputs.insertRow(row)
        for column, key, default in ((0, "label", ""), (1, "unit", "1"), (3, "source_scale", 1),
                                     (4, "source_offset", 0), (6, "target_scale", 1),
                                     (7, "target_offset", 0), (8, "tolerance", "")):
            self.inputs.setItem(row, column, QTableWidgetItem(str(values.get(key, default))))
        src = Template(self.source["template"])
        self.inputs.setCellWidget(row, 2, self.field_picker(modeled_inputs(src).values(), values.get("source")))
        self.inputs.setCellWidget(row, 5, self.field_picker(modeled_inputs(self.template).values(), values.get("target")))

    def remove_mapping(self):
        for row in sorted({index.row() for index in self.inputs.selectedIndexes()}, reverse=True):
            self.inputs.removeRow(row)

    @staticmethod
    def number(table, row, column):
        try:
            return float(table.item(row, column).text())
        except ValueError as exc:
            raise ValidationError(f"第 {row+1} 行的 {table.horizontalHeaderItem(column).text()}需要填写数字") from exc

    def settings(self):
        if not self.source:
            raise ValidationError("请先选择旧机项目")
        source_ids = set(self.parse_ids(self.source_ids))
        records = [r for r in self.source["experiments"] if not source_ids or r["id"] in source_ids]
        if source_ids - {r["id"] for r in records}:
            raise ValidationError("有旧机实验编号不在已加载的有效记录中")
        source = {**self.source, "experiments": records}
        inputs = [{"label": self.inputs.item(i, 0).text(), "unit": self.inputs.item(i, 1).text(),
                   "source": self.inputs.cellWidget(i, 2).currentData(),
                   "target": self.inputs.cellWidget(i, 5).currentData(),
                   "source_scale": self.number(self.inputs, i, 3), "source_offset": self.number(self.inputs, i, 4),
                   "target_scale": self.number(self.inputs, i, 6), "target_offset": self.number(self.inputs, i, 7),
                   "tolerance": self.number(self.inputs, i, 8)} for i in range(self.inputs.rowCount())]
        responses, tolerances = {}, {}
        for i, field in enumerate(self.template.responses):
            name = field["name"]
            responses[name] = self.responses.cellWidget(i, 1).currentData()
            if self.responses.item(i, 2).text().strip():
                tolerances[name] = self.number(self.responses, i, 2)
        return source, {"inputs": inputs, "responses": responses, "error_tolerances": tolerances,
                        "calibration_uids": [self.project.experiment(i).get("record_uid") for i in self.parse_ids(self.calibration_ids)],
                        "method": self.method.currentData(), "source_model": self.source_model.currentData()}

    def save_setup(self):
        if self.task:
            raise ValidationError("请先等待或取消计算")
        source, draft = self.settings()
        self.service.save_transfer_config(source, draft, expected_revision=self.project.revision)
        self.commit_button.setEnabled(False)
        self.status.setText("已保存迁移配置。可以生成桥接条件，或在回填已选校准点后预测新机。")

    def preview_mapping(self):
        source, draft = self.settings()
        inputs = prepare_config(self.project, source, draft)["inputs"]
        rows = []
        for label, side, records in (("旧机", "source", source["experiments"]),
                                     ("新机", "target", self.project.experiments())):
            for record in records:
                point = shared_coordinates(record["actual"], inputs, side)
                rows.append({"机台": label, "实验": record["id"], "原始设置": record["actual"],
                             "共同坐标": {f"{field['label']} [{field['unit']}]": value
                                          for field, value in zip(inputs, point)}})
        self.main.show_details(rows)

    def start(self, request):
        if self.task:
            raise ValidationError("正在计算，请等待或取消")
        source, draft = self.settings()
        config = self.project.transfer_config()
        if not config or {k: v for k, v in config.items() if k != "id"} != {
                **prepare_config(self.project, source, draft), "source_snapshot": source}:
            raise ValidationError("请先在配置页保存当前迁移设置")
        self.operation = request["operation"]
        self.report = None
        self.commit_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.output.setPlainText("正在本地计算，可取消。")
        self.task = CalculationTask(self.project, request, operation="transfer")
        self.cancel_button.setEnabled(True)
        self.timer.start()

    def plan_bridge(self):
        batch = {"n": self.count.value(), "seed": self.main.seed.value(),
                 "pool_size": max(256, self.main.pool_size.value())}
        if self.manual_reference.isChecked():
            batch["baseline"] = self.condition.values()
        elif self.main.baseline.currentData() is not None:
            batch["baseline_id"] = self.main.baseline.currentData()
        self.start({"operation": "bridge", "batch": batch, "replicates": self.replicates.value()})

    def recommend(self):
        self.start({"operation": "recommend", "batch": asdict(self.main.batch_request())})

    def predict_condition(self):
        self.predict([self.condition.values()])

    def predict_records(self):
        ids = self.parse_ids(self.predict_ids)
        if not ids:
            raise ValidationError("请填写一个或多个新机实验编号")
        records = [self.project.experiment(i) for i in ids]
        self.predict([r["actual"] for r in records],
                     [{"experiment_id": r["id"], "record_uid": r.get("record_uid")} for r in records])

    def predict(self, conditions, sources=None):
        self.start({"operation": "predict", "conditions": conditions, "source_experiments": sources,
                    "model": self.main.model.currentData(), "seed": self.main.seed.value()})

    def cancel(self, *_):
        if self.task:
            self.task.cancel()
            self.task = None
            self.output.setPlainText("计算已取消。")
        self.timer.stop()
        self.cancel_button.setEnabled(False)

    def poll(self):
        result = self.task.poll()
        if result is None:
            return
        self.task = None
        self.timer.stop()
        self.cancel_button.setEnabled(False)
        if "error" in result:
            self.output.setPlainText(result["error"])
            self.main.show_failure(result["error"], result.get("diagnostic"), "机台迁移未完成")
            return
        self.guard(lambda: self.display(result["result"]))

    def display(self, report):
        self.report = report
        from experiment_planner.io.transfer_report import transfer_text
        self.output.setPlainText(transfer_text(report, self.operation))
        self.export_button.setEnabled(True)
        can_save = bool(report["candidates"]) if self.operation != "predict" else (
            bool(report.get("source_experiments")) and all(report["predictions"]) and
            all(self.project.experiment(ref["experiment_id"])["status"] in ("pending", "running")
                for ref in report["source_experiments"]))
        self.commit_button.setEnabled(can_save and report["revision"] == self.project.revision)

    def commit(self):
        if self.operation == "predict":
            ids = self.service.save_transfer_predictions(self.report)
        else:
            _, ids = self.service.commit_batch(self.report)
        self.status.setText("已保存到新机项目的实验编号：" + "、".join(map(str, ids)) + "。关闭窗口后按 Ctrl+S 写入项目文件。")
        self.commit_button.setEnabled(False)

    def show_scores(self):
        if self.task:
            raise ValidationError("请先等待或取消计算")
        self.operation = "scores"
        self.report = comparison_report(self.project)
        from experiment_planner.io.transfer_report import transfer_text
        self.output.setPlainText(transfer_text(self.report, self.operation))
        self.commit_button.setEnabled(False)
        self.export_button.setEnabled(bool(self.report["entries"]))

    def export(self):
        from experiment_planner.io.transfer_report import export_transfer
        path, _ = QFileDialog.getSaveFileName(self, "导出机台迁移结果", "机台迁移.xlsx", "Excel (*.xlsx)")
        if path:
            export_transfer(self.report, self.operation, path if path.lower().endswith(".xlsx") else path + ".xlsx")
