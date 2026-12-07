"""Desktop access to template revisions, restricted batches and local analysis."""
import json
from pathlib import Path

from PySide6.QtCore import QTimer, Qt, QSettings
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QWidget, QFormLayout, QVBoxLayout, QHBoxLayout, QPushButton, QCheckBox,
    QLineEdit, QPlainTextEdit, QDialog, QDialogButtonBox, QFileDialog, QLabel,
    QComboBox, QDoubleSpinBox, QSpinBox, QListWidget, QListWidgetItem, QGridLayout, QTabWidget, QScrollArea, QTableWidget, QTableWidgetItem, QMessageBox,
)

from experiment_planner.domain.errors import ValidationError
from experiment_planner.domain.template import Template
from experiment_planner.application.template_editing import blank_template
from experiment_planner.io.exchange import preview_import, export_import_template, export_analysis
from experiment_planner.io.batch_export import export_batch
from experiment_planner.io.prediction_export import export_point_predictions
from experiment_planner.ui.window import MainWindow, button
from experiment_planner.ui.template_editor import TemplateEditor
from experiment_planner.ui.conditions import ConditionsForm
from experiment_planner.ui.plot_ranges import PlotRangesForm
from experiment_planner.ui.point_prediction import PointPredictionPanel
from experiment_planner.ui.data_quality import ExperimentBatchDialog, DataWeightingDialog, ImportancePanel
from experiment_planner.ui.prediction_scores import PredictionScoresDialog
from experiment_planner.ui.help import attach_help, help_label, show_help
from experiment_planner.ui.tree_editor import chinese_buttons
from experiment_planner.ui.messages import analysis_text
from experiment_planner.ui.interaction import ask_save_changes
from experiment_planner.storage.session import ProjectSession
from experiment_planner.application.service import PlannerService
from experiment_planner.io.template_excel import read_template_draft


class PythonWindow(MainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("实验规划助手 · 0.4.2 · Python 3.12 / 3.13")
        self.loaded_template_key = None
        self.analysis_report = None
        self.summary.setText("新建或打开本地项目，录入实验后规划下一批条件。")
        self.analysis_task = None
        self.analysis_kind = "single"
        self.analysis_timer = QTimer(self)
        self.analysis_timer.setInterval(200)
        self.analysis_timer.timeout.connect(self.poll_analysis)

        form = self.tabs.widget(1).layout()
        self.mode.addItem("基准 / 单 A / 单 B / AB 交叉布局", "cross")
        self.exact_two = QCheckBox("双变量模式每条实验恰好改变两项")
        self.cross_fields = [QComboBox(), QComboBox()]
        self.cross_inputs = [QLineEdit(), QLineEdit()]
        cross_row = QHBoxLayout()
        for field, value in zip(self.cross_fields,self.cross_inputs):
            cross_row.addWidget(field);cross_row.addWidget(value)
            value.setPlaceholderText("新值")
        self.repeat_baseline = QCheckBox("交叉布局包含基准复测（4 组；不选为 3 组）")
        self.repeat_baseline.setChecked(True)
        form.insertRow(8, "双变量限制", self.exact_two)
        form.insertRow(9, "交叉布局的两个参数和新值", cross_row)
        form.insertRow(10, self.repeat_baseline)
        def layout_changed(_):
            cross=self.mode.currentData()=="cross"
            form.setRowVisible(cross_row,cross);form.setRowVisible(self.repeat_baseline,cross)
            form.setRowVisible(self.exact_two,self.mode.currentData()=="double")
        self.mode.currentIndexChanged.connect(layout_changed);layout_changed(0)

        self.exploration_strength = QDoubleSpinBox();self.exploration_strength.setRange(0,100);self.exploration_strength.setDecimals(2);self.exploration_strength.setSingleStep(.25)
        self.exploration_count = QSpinBox();self.exploration_count.setRange(0,100)
        self.pool_size = QSpinBox();self.pool_size.setRange(1,10000);self.pool_size.setValue(128)
        self.seed = QSpinBox();self.seed.setRange(0,2147483647)
        for key, title, widget in (("exploration_strength","探索强度",self.exploration_strength),("exploration_count","专门探索名额",self.exploration_count),("pool_size","候选池大小",self.pool_size),("seed","随机种子",self.seed)):
            form.insertRow(form.rowCount()-3,help_label(title,key),attach_help(widget,key))
        self.quota_hint=QLabel();self.quota_hint.setWordWrap(True)
        form.insertRow(form.rowCount()-3,self.quota_hint)
        for w in (self.n,self.exploration_count):w.valueChanged.connect(self.update_quota_hint)
        self.repeats.textChanged.connect(self.update_quota_hint)
        self.mode.currentIndexChanged.connect(self.update_quota_hint)
        self.repeat_baseline.toggled.connect(self.update_quota_hint)
        choose_variables=QPushButton("勾选允许变化的参数");choose_variables.clicked.connect(lambda:self.guard(self.choose_variables))
        choose_repeats=QPushButton("勾选复测实验");choose_repeats.clicked.connect(lambda:self.guard(self.choose_repeats))
        form.insertRow(form.rowCount()-3,choose_variables);form.insertRow(form.rowCount()-3,choose_repeats)
        save_defaults=QPushButton("保存为本项目的推荐默认设置");save_defaults.clicked.connect(lambda:self.guard(self.save_batch_defaults))
        form.insertRow(form.rowCount()-3,save_defaults)
        self.export_batch_button = QPushButton("导出本批次 Excel（完整条件与预测）")
        self.export_batch_button.setEnabled(False)
        self.export_batch_button.clicked.connect(lambda: self.guard(self.export_batch_data))
        form.insertRow(form.rowCount()-1, self.export_batch_button)
        technical=QPushButton("本批次技术详情");technical.clicked.connect(lambda:self.guard(self.show_batch_details));form.addRow(technical)
        for key,w in (("n",self.n),("mode",self.mode),("baseline",self.baseline),("variables",self.variables),("repeat_ids",self.repeats),("model",self.model),("ratio_policy",self.ratio),("epsilon_nm",self.epsilon)):
            attach_help(w,key)
            label=form.labelForField(w)
            if label:attach_help(label,key)
        self.update_quota_hint()
        template_page = QWidget()
        layout = QVBoxLayout(template_page)
        label = QLabel("编辑模板的字段、公式、目标、精度、误差与先验；保存时校验并重算派生值。\n"
                       "支持空白新建、复制当前模板或修改模板文件。已有记录且结构不兼容时，可直接另存模板或用新模板创建项目。")
        label.setWordWrap(True)
        layout.addWidget(label)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        button("编辑项目模板", lambda: self.guard(self.edit_template), actions)
        button("输入不确定度", lambda: self.guard(lambda: self.edit_template("input_uncertainty")), actions)
        button("新建 / 复制 / 修改模板文件", lambda:self.guard(self.create_template),actions)
        button("模板导出",lambda:self.guard(self.export_template),actions)
        button("从模板新建项目",lambda:self.guard(self.create_from_template),actions)
        button("查看修订历史", lambda: self.guard(self.show_history), actions)
        self.template_view = QPlainTextEdit()
        self.template_view.setReadOnly(True)
        layout.addWidget(self.template_view)
        self.tabs.addTab(template_page, "项目与模板")
        utilities=QHBoxLayout();layout.addLayout(utilities)
        for text,callback in (("导入 CSV / Excel",self.import_data),("下载导入 CSV / Excel 模板",self.download_import_template),("导出实验记录",self.export_data),("一致性备份",self.backup)):
            button(text,lambda checked=False,f=callback:self.guard(f),utilities)
        button("机台迁移", lambda: self.guard(self.open_transfer), utilities)

        analysis_page = QWidget()
        analysis_layout = QVBoxLayout(analysis_page)
        self.conditions = ConditionsForm()
        self.condition_scroll=QScrollArea();self.condition_scroll.setWidgetResizable(True);self.condition_scroll.setWidget(self.conditions)
        self.condition_scroll.setMinimumHeight(190)
        button("从选中实验复制条件", lambda: self.guard(self.copy_conditions), analysis_layout)
        analysis_layout.addWidget(self.condition_scroll)
        settings = QFormLayout()
        analysis_layout.addLayout(settings)
        self.plot_variables = QLineEdit()
        self.plot_variables.setPlaceholderText("使用下方按钮选择 1 或 2 项；空白表示只预测")
        self.plot_metric = QLineEdit()
        settings.addRow("趋势图变量（1 或 2 项）", self.plot_variables)
        settings.addRow("趋势图响应/指标", self.plot_metric)
        choose_plot=QPushButton("选择趋势图变量 / 指标")
        choose_plot.clicked.connect(lambda:self.guard(self.choose_plot));settings.addRow(choose_plot)
        self.plot_ranges = PlotRangesForm()
        self.plot_variables.textChanged.connect(self.plot_ranges.set_variables)
        settings.addRow("绘图范围", self.plot_ranges)
        range_hint = QLabel("选择变量后可分别填写绘图下限、上限；留空使用模板范围。其余输入保持上方条件。")
        range_hint.setWordWrap(True)
        settings.addRow(range_hint)
        reset_ranges = QPushButton("恢复模板全范围")
        reset_ranges.clicked.connect(self.plot_ranges.reset)
        settings.addRow(reset_ranges)
        self.analyze_button = QPushButton("按「下一批实验」所选模型预测 / 绘图")
        self.analyze_button.clicked.connect(lambda: self.guard(self.start_analysis))
        analysis_layout.addWidget(self.analyze_button)
        button("机台迁移 / 新机预测", lambda: self.guard(self.open_transfer), analysis_layout)
        button("取消分析", self.cancel_analysis, analysis_layout)
        button("导出预测 / 图线 Excel 数据", lambda:self.guard(self.export_analysis_data), analysis_layout)
        self.analysis_output = QPlainTextEdit()
        self.analysis_output.setReadOnly(True)
        analysis_layout.addWidget(self.analysis_output)
        self.plot_image = QLabel()
        self.plot_image.setAlignment(Qt.AlignCenter)
        analysis_layout.addWidget(self.plot_image)
        button("预测技术详情",lambda:self.guard(lambda:self.show_details(self.analysis_report or {})),analysis_layout)
        self.single_prediction_page = analysis_page
        self.prediction_tabs = QTabWidget()
        self.prediction_tabs.addTab(analysis_page, "单点预测 / 趋势图")
        self.point_prediction = PointPredictionPanel()
        self.point_prediction.copy_requested.connect(lambda:self.guard(self.copy_point_conditions))
        self.point_prediction.predict_requested.connect(lambda:self.guard(self.start_point_prediction))
        self.point_prediction.cancel_requested.connect(self.cancel_analysis)
        self.point_prediction.export_requested.connect(lambda:self.guard(self.export_point_prediction_data))
        self.point_prediction.details_requested.connect(lambda:self.guard(lambda:self.show_details(self.point_prediction.report or {})))
        self.point_prediction.record_requested.connect(lambda:self.guard(self.record_point_predictions))
        self.model.currentTextChanged.connect(self.update_prediction_model_hint)
        self.seed.valueChanged.connect(self.update_prediction_model_hint)
        self.update_prediction_model_hint()
        self.prediction_tabs.addTab(self.point_prediction, "批量实验点预测")
        self.importance = ImportancePanel()
        self.importance.run_requested.connect(lambda:self.guard(self.start_importance))
        self.importance.cancel_requested.connect(self.cancel_analysis)
        self.importance.export_requested.connect(lambda:self.guard(self.export_importance_data))
        self.prediction_tabs.addTab(self.importance, "实验条件重要度")
        self.tabs.addTab(self.prediction_tabs, "预测 / 趋势图")
        record_actions = self.tabs.widget(0).layout().itemAt(0).layout()
        self.copy_points_button = button("复制所选条件到批量预测", lambda:self.guard(self.copy_point_conditions), record_actions)
        quality_actions = QHBoxLayout(); self.tabs.widget(0).layout().insertLayout(1, quality_actions)
        self.batch_button = button("设置所选实验批次 / 日期", lambda:self.guard(self.assign_experiment_batch), quality_actions)
        self.weighting_button = button("批次可信度 / 近期权重", lambda:self.guard(self.edit_data_weighting), quality_actions)
        button("导出实验记录", lambda:self.guard(self.export_data), quality_actions)
        self.bulk_update_button = button("导入 Excel / CSV 批量修改", lambda:self.guard(lambda:self.import_data("update")), quality_actions)
        prediction_actions = QHBoxLayout(); self.tabs.widget(0).layout().insertLayout(2, prediction_actions)
        self.record_prediction_button = button("预测并记录上次预测（所选 / 全部）", lambda:self.guard(self.start_record_prediction), prediction_actions)
        self.prediction_scores_button = button("查看上次预测 / 回填评分", lambda:self.guard(self.show_prediction_scores), prediction_actions)
        button("取消记录预测", self.cancel_analysis, prediction_actions)
        button("机台迁移 / 新机预测", lambda: self.guard(self.open_transfer), prediction_actions)
        self.record_prediction_status = QLabel("推荐实验自动保留预测；手动记录可先预测并记录，再回填测量值评分。")
        self.record_prediction_status.setWordWrap(True); self.tabs.widget(0).layout().insertWidget(3, self.record_prediction_status)
        self.build_workspace()
        project_actions = QHBoxLayout()
        self.centralWidget().layout().insertLayout(1, project_actions)
        self.save_project_button = button("保存项目", lambda: self.guard(self.save_project), project_actions)
        button("项目另存为（可覆盖同名）", lambda: self.guard(self.save_project_as), project_actions)
        from PySide6.QtGui import QKeySequence, QShortcut
        self.save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        self.save_shortcut.activated.connect(lambda: self.guard(self.save_project))

    def set_project(self, project):
        if not self.close_project():
            project.close()
            return False
        self.service = PlannerService(project)
        self.refresh()
        return True

    def create_project(self, template=None):
        path, _ = QFileDialog.getSaveFileName(self, "新建项目（保存时可覆盖同名项目）", "project.sqlite", "项目 (*.sqlite)")
        if path and self.close_project(): self.set_project(ProjectSession(path, template=template, creating=True))

    def open_project(self):
        path, _ = QFileDialog.getOpenFileName(self, "打开项目或备份", "", "项目 (*.sqlite)")
        if path and self.close_project(): self.set_project(ProjectSession(path))

    def create_from_template(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择实验模板", "", "模板 (*.json *.xlsx);;Excel 模板 (*.xlsx);;JSON 模板 (*.json)")
        if path: self.create_project(Template.read(path))

    def save_project(self):
        project = self.require_project()
        if isinstance(project, ProjectSession): project.save()
        self.refresh()
        self.statusBar().showMessage("项目已保存", 5000)

    def save_project_as(self):
        project = self.require_project()
        default = str(getattr(project, "target_path", project.path))
        path, _ = QFileDialog.getSaveFileName(self, "项目另存为（可覆盖同名项目）", default, "项目 (*.sqlite)")
        if not path: return
        target = Path(path).resolve()
        if isinstance(project, ProjectSession):
            old_target, old_fingerprint = project.target_path, project._saved_fingerprint
            from experiment_planner.storage.session import fingerprint
            project.target_path = target
            project._saved_fingerprint = fingerprint(target) if target != old_target else old_fingerprint
            try: self.save_project()
            except BaseException:
                project.target_path, project._saved_fingerprint = old_target, old_fingerprint
                raise
        else:
            project.backup(target)

    def export_template(self):
        project = self.require_project()
        path, _ = QFileDialog.getSaveFileName(self, "导出模板定义", "实验模板.xlsx", "Excel 模板 (*.xlsx);;JSON 模板 (*.json)")
        if path: project.template.write(path)

    def download_import_template(self):
        template = self.require_project().template
        path, _ = QFileDialog.getSaveFileName(self, "保存当前模板的导入空表", "实验导入模板.xlsx", "Excel (*.xlsx);;CSV (*.csv)")
        if path: export_import_template(template, path)

    def export_analysis_data(self):
        self.require_project()
        if not self.analysis_report: raise ValidationError("请先完成预测或趋势图计算")
        path, _ = QFileDialog.getSaveFileName(self, "导出当前预测 / 图线数据", "预测与趋势数据.xlsx", "Excel (*.xlsx);;CSV (*.csv)")
        if path: export_analysis(self.analysis_report, self.analysis_template, path)

    def export_batch_data(self):
        project = self.require_project()
        batches = project.batches()
        if not batches or not batches[-1].get("candidates"):
            raise ValidationError("请先计算并保存含有实验的推荐批次")
        batch_id = batches[-1]["id"]
        path, _ = QFileDialog.getSaveFileName(self, "导出本批次完整条件与预测",
                                            f"推荐实验_批次{batch_id}.xlsx", "Excel (*.xlsx)")
        if path:
            if not Path(path).suffix: path += ".xlsx"
            export_batch(project, path, batch_id=batch_id)
            self.statusBar().showMessage(f"已导出批次 {batch_id}：{path}", 8000)

    def export_point_prediction_data(self):
        self.require_project()
        panel = self.point_prediction
        if panel.report is None:
            raise ValidationError("请先完成批量实验点预测")
        path, _ = QFileDialog.getSaveFileName(self, "导出批量实验点预测", "实验点批量预测.xlsx", "Excel (*.xlsx)")
        if path:
            if not Path(path).suffix: path += ".xlsx"
            export_point_predictions(panel.report, panel.report_template, path)
            self.statusBar().showMessage(f"已导出 {len(panel.report['conditions'])} 个实验点的预测：{path}", 8000)

    def batch_request(self):
        request = super().batch_request()
        request.exact_two = self.exact_two.isChecked()
        request.repeat_baseline = self.repeat_baseline.isChecked()
        if request.mode == "cross":
            from experiment_planner.domain.template import parse_value
            template=self.require_project().template
            fields={p["name"]:p for p in template.parameters}
            names=[w.currentData() for w in self.cross_fields]
            if len(set(names))!=2:raise ValidationError("交叉布局请选择两个不同参数")
            request.cross_values={name:parse_value(w.text(),fields[name]) for name,w in zip(names,self.cross_inputs)}
        request.exploration_strength=self.exploration_strength.value()
        request.exploration_count=self.exploration_count.value()
        request.pool_size=self.pool_size.value()
        request.seed=self.seed.value()
        return request

    def refresh(self):
        selected_baseline=self.baseline.currentData()
        selected_model, selected_seed = self.model.currentData(), self.seed.value()
        super().refresh()
        project = self.require_project()
        if hasattr(self, "export_batch_button"):
            batches = project.batches()
            self.export_batch_button.setEnabled(bool(batches and batches[-1].get("candidates")))
        if isinstance(project, ProjectSession):
            self.summary.setText(self.summary.text().replace(str(project.path), str(project.target_path)) + ("\n有未保存变化；点击“保存项目”写回文件。" if project.dirty else "\n项目已保存。"))
        if hasattr(self, "template_view"):
            project=self.require_project();template=project.template
            key=(str(project.path),template.data["template_version"])
            if key!=self.loaded_template_key:
                self.point_prediction.set_template(template)
                self.conditions.set_template(template)
                self.plot_ranges.set_template(template)
                self.plot_ranges.set_variables(self.plot_variables.text())
                metrics=template.metrics or template.responses
                if self.plot_metric.text() not in {f["name"] for f in template.fields}:
                    self.plot_metric.setText(metrics[0]["name"] if metrics else "")
                for index,box in enumerate(self.cross_fields):
                    box.clear()
                    for p in template.parameters:box.addItem(p.get("label",p["name"]),p["name"])
                    box.setCurrentIndex(min(index,box.count()-1))
                defaults=template.data.get("batch_defaults",{})
                model_defaults = (str(project.path), template.data["optimization"].get("default_model_preset", "gp_rbf_v1"), defaults.get("seed", 0))
                keep_model_settings = getattr(self, "loaded_model_defaults", None) == model_defaults
                self.n.setValue(defaults.get("total_count",6));self.exploration_strength.setValue(defaults.get("exploration_strength",0));self.exploration_count.setValue(defaults.get("exploration_count",0))
                self.pool_size.setValue(defaults.get("pool_size",128));self.seed.setValue(defaults.get("seed",0))
                self.model.setCurrentIndex(max(0,self.model.findData(template.data["optimization"].get("default_model_preset","gp_rbf_v1"))))
                if keep_model_settings:
                    self.model.setCurrentIndex(max(0, self.model.findData(selected_model))); self.seed.setValue(selected_seed)
                self.loaded_model_defaults = model_defaults
                self.mode.setCurrentIndex(max(0,self.mode.findData(defaults.get("search_mode","full_space"))))
                self.baseline.setCurrentIndex(max(0,self.baseline.findData(defaults.get("baseline_experiment_id"))))
                self.variables.setText(",".join(defaults.get("changed_parameter_names",[])))
                self.repeats.setText(",".join(map(str,defaults.get("repeat_ids",[]))))
                self.exact_two.setChecked(defaults.get("exact_two",False));self.repeat_baseline.setChecked(defaults.get("repeat_baseline",True))
                for index,(name,value) in enumerate(list(defaults.get("cross_values",{}).items())[:2]):
                    self.cross_fields[index].setCurrentIndex(max(0,self.cross_fields[index].findData(name)))
                    self.cross_inputs[index].setText(str(value))
                self.loaded_template_key=key
            elif selected_baseline is not None:
                self.baseline.setCurrentIndex(max(0,self.baseline.findData(selected_baseline)))
            labels={f["name"]:f.get("label",f["name"]) for f in template.fields}
            goals="\n".join(f"• {labels.get(o['metric'],o['metric'])}："+{"identity":"原值","abs":"绝对值","absolute_distance":f"距 {o.get('target',0)} 的距离"}.get(o.get("transform","identity"),"")+"，"+{"maximize":"尽量大","minimize":"尽量小"}[o["direction"]] for o in template.data["objectives"])
            self.template_view.setPlainText(f"模板：{template.data.get('name','')}\n版本：{template.data['template_version']}\n\n当前目标：\n{goals}\n\n先验关系：{len(template.data.get('knowledge_priors',[]))} 条\n\n所有设置均可通过“编辑项目模板”修改；全部属性使用树形表单。旧项目目标保留原定义。")
            if hasattr(self,"home_summary"):self.home_summary.setText(self.summary.text()+"\n\n"+goals)
            self.point_prediction.mark_revision(project.revision)
            self.importance.mark_stale(project.revision)

    def close_project(self):
        if self.service and isinstance(self.service.project, ProjectSession) and self.service.project.dirty:
            choice = ask_save_changes(self)
            if choice == QMessageBox.StandardButton.Cancel: return False
            if choice == QMessageBox.StandardButton.Save:
                try: self.save_project()
                except Exception as exc:
                    from experiment_planner.ui.messages import user_error
                    QMessageBox.warning(self, "项目未保存", user_error(exc)); return False
        super().close_project()
        self.loaded_template_key=None
        self.loaded_model_defaults=None
        self.analysis_report=None
        if hasattr(self, "point_prediction"): self.point_prediction.clear()
        if hasattr(self, "importance"): self.importance.clear()
        if hasattr(self, "record_prediction_status"): self.record_prediction_status.setText("")
        if hasattr(self, "export_batch_button"): self.export_batch_button.setEnabled(False)
        if hasattr(self,"home_summary"):self.home_summary.setText("请新建或打开项目。")
        for name in ("template_view", "conditions", "plot_ranges", "plot_variables", "analysis_output", "plot_image"):
            if hasattr(self, name):
                getattr(self, name).clear()
        return True

    def closeEvent(self, event):
        if not self.close_project(): event.ignore(); return
        from PySide6.QtWidgets import QApplication
        QApplication.instance().removeEventFilter(self)
        event.accept()

    def edit_template(self, section="precision"):
        project=self.require_project()
        dialog=TemplateEditor(project.template,self,section=section)
        while dialog.exec():
            try:self.service.update_template(dialog.result_template)
            except ValidationError as exc:
                choice=QMessageBox(self);choice.setWindowTitle("保留修改后的模板")
                choice.setText(str(exc));choice.setInformativeText("当前修改已保留，可用它直接创建独立项目或另存模板文件。原项目数据保持原来的字段含义。")
                new_project=choice.addButton("用此模板新建项目",QMessageBox.ButtonRole.AcceptRole)
                save_file=choice.addButton("另存模板文件",QMessageBox.ButtonRole.ActionRole)
                choice.addButton("返回继续编辑",QMessageBox.ButtonRole.RejectRole)
                choice.exec()
                if choice.clickedButton()==new_project:
                    self.create_project(dialog.result_template)
                    if self.service.project is not project:return
                elif choice.clickedButton()==save_file:
                    path,_=QFileDialog.getSaveFileName(self,"另存修改后的模板","修改后的模板.xlsx","Excel 模板 (*.xlsx);;JSON 模板 (*.json)")
                    if path:dialog.result_template.write(path);return
                continue
            self.refresh();break

    def show_history(self):
        self.template_view.setPlainText(json.dumps(self.require_project().history(), ensure_ascii=False, indent=2))

    def copy_conditions(self):
        project = self.require_project()
        rows = sorted(index.row() for index in self.table.selectionModel().selectedRows())
        if len(rows) > 1:
            return self.copy_point_conditions()
        if not rows:
            raise ValidationError("请先在实验记录页选择一行或多行")
        row = rows[0]
        eid = int(self.table.item(row, 0).text())
        self.conditions.setPlainText(json.dumps(project.experiment(eid)["actual"], ensure_ascii=False, indent=2))
        self.prediction_tabs.setCurrentWidget(self.single_prediction_page)

    def copy_point_conditions(self):
        project = self.require_project()
        if self.analysis_task:
            raise ValidationError("请先等待或取消当前预测，再复制实验条件")
        rows = sorted(index.row() for index in self.table.selectionModel().selectedRows())
        if not rows:
            raise ValidationError("请先在实验记录页用 Ctrl 或 Shift 选择一个或多个实验")
        points = []
        with project.transaction():
            template, revision = project.template, project.revision
            for row in rows:
                eid = int(self.table.item(row, 0).text())
                record = project.experiment(eid)
                try:
                    condition = template.validate_conditions(record["actual"], execution=False)
                except ValidationError as exc:
                    raise ValidationError(f"来源实验 {eid} 的条件不可用于当前模板预测：{exc}") from exc
                points.append({"conditions": condition, "source": {"experiment_id": eid,
                               "record_uid": record.get("record_uid"), "copied_revision": revision}})
        self.point_prediction.set_points(points)
        self.go_to(3)
        self.prediction_tabs.setCurrentWidget(self.point_prediction)
        self.statusBar().showMessage(f"已复制 {len(points)} 个实验点到批量预测", 5000)

    def start_point_prediction(self):
        project = self.require_project()
        request = self.point_prediction.request(project.template)
        request.update(model=self.model.currentData(), seed=self.seed.value())
        self.start_analysis_task(project, request, "points")

    def open_transfer(self):
        from experiment_planner.ui.transfer import TransferDialog
        project = self.require_project()
        ids = [int(self.table.item(row.row(), 0).text()) for row in self.table.selectionModel().selectedRows()]
        revision = project.revision
        dialog = TransferDialog(self, ids)
        if ids:
            dialog.tabs.setCurrentIndex(1)
        dialog.exec()
        if revision != project.revision:
            self.refresh()

    def start_record_prediction(self):
        project = self.require_project()
        ids = [int(self.table.item(row.row(), 0).text()) for row in self.table.selectionModel().selectedRows()]
        with project.transaction():
            records = [project.experiment(eid) for eid in sorted(ids)] if ids else project.experiments()
            if not records: raise ValidationError("请先录入或推荐至少一条实验，再记录模型预测")
            request = {"conditions": [r["actual"] for r in records],
                       "source_experiments": [{"experiment_id": r["id"], "record_uid": r.get("record_uid"), "copied_revision": project.revision} for r in records],
                       "model": self.model.currentData(), "seed": self.seed.value()}
        self.start_analysis_task(project, request, "record_predictions")

    def record_point_predictions(self):
        report = self.point_prediction.report
        if report is None: raise ValidationError("请先完成批量实验点预测，再记录到原实验")
        ids = self.service.save_record_predictions(report)
        self.refresh(); self.point_prediction.record_button.setEnabled(False)
        self.statusBar().showMessage(f"已将 {len(ids)} 条预测记录到原实验，回填或更正测量后可评分；Ctrl+S 保存。", 15000)

    def show_prediction_scores(self):
        from experiment_planner.io.score_export import prediction_score_report
        project = self.require_project()
        ids = [int(self.table.item(row.row(), 0).text()) for row in self.table.selectionModel().selectedRows()]
        report = prediction_score_report(project, ids or None)
        if not report["entries"]: raise ValidationError("请先录入或推荐实验记录")
        PredictionScoresDialog(report, self).exec()

    def update_prediction_model_hint(self, *_):
        self.point_prediction.model_hint.setText(f"当前模型：{self.model.currentText()}；随机种子：{self.seed.value()}。可在“下一批实验”中更改。")

    def start_analysis(self):
        project = self.require_project()
        condition = project.template.validate_conditions(self.conditions.values(), execution=False)
        request = {"conditions": [condition], "model": self.model.currentData(), "seed": self.seed.value()}
        variables = [v.strip() for v in self.plot_variables.text().split(",") if v.strip()]
        if variables:
            from experiment_planner.plots.trends import slice_conditions
            ranges = self.plot_ranges.values()
            slice_conditions(project.template, condition, variables, points=15, ranges=ranges)
            path, _ = QFileDialog.getSaveFileName(self, "保存趋势图", "trend.png", "PNG (*.png)")
            if not path:
                return
            request.update(plot_path=path, variables=variables, metric=self.plot_metric.text().strip(), plot_ranges=ranges)
        self.start_analysis_task(project, request, "single")

    def assign_experiment_batch(self):
        project = self.require_project()
        ids = [int(self.table.item(row.row(), 0).text()) for row in self.table.selectionModel().selectedRows()]
        if not ids: raise ValidationError("请先在实验记录中用 Ctrl / Shift 选择要设置批次的实验")
        revision = project.revision
        dialog = ExperimentBatchDialog(project.template, project.experiments(), ids, self)
        if dialog.exec():
            self.service.assign_experiment_batch(**dialog.values(), expected_revision=revision); self.refresh()
            self.statusBar().showMessage("已设置所选实验批次 / 日期；Ctrl+Z 撤销，Ctrl+S 保存项目。", 12000)

    def edit_data_weighting(self):
        project = self.require_project()
        revision = project.revision
        dialog = DataWeightingDialog(project.template, project.experiments(), self)
        if dialog.exec():
            if project.revision != revision:
                raise ValidationError("项目已修改，请重新打开可信度设置以使用最新批次")
            self.service.update_template(project.template.revised(data_weighting=dialog.values())); self.refresh()
            self.statusBar().showMessage("可信度 / 近期权重已应用；下一次预测、推荐及重要度分析使用新设置。Ctrl+S 保存项目。", 15000)

    def start_importance(self):
        project = self.require_project()
        self.start_analysis_task(project, {"model": self.model.currentData(), "seed": self.seed.value()}, "importance")

    def export_importance_data(self):
        if not self.importance.report: raise ValidationError("请先完成实验条件重要度分析")
        path, _ = QFileDialog.getSaveFileName(self, "导出实验条件重要度", "实验条件重要度.xlsx", "Excel (*.xlsx);;CSV (*.csv)")
        if path:
            from experiment_planner.io.exchange import export_importance
            export_importance(self.importance.report, self.importance_template, path)

    def start_analysis_task(self, project, request, kind):
        from experiment_planner.worker.process import CalculationTask
        if self.analysis_task:
            raise ValidationError("请先等待或取消当前预测")
        task = CalculationTask(project, request, operation="importance" if kind == "importance" else "analyze")
        self.analysis_kind = kind
        self.active_analysis_template = project.template
        if kind == "single": self.analysis_template = self.active_analysis_template
        self.analysis_task = task
        self.analyze_button.setEnabled(False)
        self.point_prediction.set_busy(True)
        self.importance.set_busy(True)
        self.record_prediction_button.setEnabled(False)
        if kind == "importance":
            self.importance.clear(); self.importance.set_busy(True)
            self.importance_template = self.active_analysis_template
            self.importance.output.setPlainText("正在根据有效实测数据拟合模型并估算条件重要度；可取消。")
        elif kind == "points":
            self.point_prediction.reset_result()
            self.point_prediction.output.setPlainText(f"正在拟合所选模型并批量预测 {len(request['conditions'])} 个实验点；可取消。")
        elif kind == "record_predictions":
            self.record_prediction_status.setText(f"正在拟合当前模型并预测 {len(request['conditions'])} 条实验；完成后保存为上次预测，可取消。")
        else:
            self.analysis_report = None
            self.analysis_output.setPlainText("正在本地拟合与预测；区间表示潜在响应，不包含未知的未来量测误差。")
            self.plot_image.clear()
        self.analysis_timer.start()

    def poll_analysis(self):
        result = self.poll_calculation("analysis_task", self.analysis_timer, self.analyze_button)
        if result is None:
            return
        self.point_prediction.set_busy(False)
        self.importance.set_busy(False)
        self.record_prediction_button.setEnabled(True)
        if "error" in result:
            if self.analysis_kind == "record_predictions":
                self.record_prediction_status.setText(result["error"] + "；原预测保留，可查看原始诊断。")
            else:
                output = self.importance.output if self.analysis_kind == "importance" else self.point_prediction.output if self.analysis_kind == "points" else self.analysis_output
                output.setPlainText(result["error"] + "\n点击窗口顶部“查看原始诊断”可重新查看本次失败详情。")
            title = "实验条件重要度分析未完成" if self.analysis_kind == "importance" else "批量实验点预测未完成" if self.analysis_kind == "points" else "预测 / 绘图未完成"
            self.show_failure(result["error"], result.get("diagnostic"), title)
            return
        self.guard(lambda: self.display_analysis(result["result"]))

    def display_analysis(self, report):
        if self.analysis_kind == "record_predictions":
            try:
                ids = self.service.save_record_predictions(report)
            except Exception:
                self.record_prediction_status.setText("本次预测未保存；原预测保留，请重新预测或查看原始诊断。")
                raise
            self.refresh()
            self.record_prediction_status.setText(f"已记录 {len(ids)} 条实验的模型预测；回填或更正测量值后自动评分。Ctrl+S 保存，Ctrl+Z 撤销。")
            return
        if self.analysis_kind == "importance":
            self.importance.display_report(report, self.active_analysis_template, self.require_project().revision)
            return
        if self.analysis_kind == "points":
            self.point_prediction.display_report(report, self.active_analysis_template, self.require_project().revision)
            return
        self.analysis_report=report
        message = analysis_text(report,self.analysis_template)
        if report["revision"] != self.require_project().revision:
            message = "项目已更改：以下分析属于旧数据版本，请重新计算。\n" + message
        self.analysis_output.setPlainText(message)
        if report.get("plot_path"):
            pixmap = QPixmap(report["plot_path"])
            self.plot_image.setPixmap(pixmap.scaled(720, 350, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def cancel_analysis(self):
        if getattr(self, "analysis_task", None):
            self.analysis_task.cancel()
            self.analysis_task = None
            if self.analysis_kind == "points":
                self.point_prediction.output.setPlainText("批量预测已取消，尚无可导出的新结果。可重新点击批量预测。")
            elif self.analysis_kind == "importance":
                self.importance.output.setPlainText("重要度分析已取消，可重新计算。")
            elif self.analysis_kind == "record_predictions":
                self.record_prediction_status.setText("记录预测已取消，原来保存的预测保留。")
        if hasattr(self, "analysis_timer"):
            self.analysis_timer.stop()
            self.analyze_button.setEnabled(True)
        if hasattr(self, "point_prediction"):
            self.point_prediction.set_busy(False)
        if hasattr(self, "importance"):
            self.importance.set_busy(False)
        if hasattr(self, "record_prediction_button"):
            self.record_prediction_button.setEnabled(True)

    def cancel(self):
        self.cancel_analysis()
        super().cancel()

    def import_data(self, requested_mode=None):
        from experiment_planner.io.exchange import read_headers
        project=self.require_project()
        path,_=QFileDialog.getOpenFileName(self,"选择历史实验记录","","表格 (*.csv *.xlsx)")
        if not path:return
        headers=read_headers(path)
        dialog=QDialog(self);dialog.setWindowTitle("导入列对应关系与预览");dialog.resize(1050,750)
        layout=QVBoxLayout(dialog)
        mode = QComboBox(); mode.addItem("新增导入（按外部编号 / 内容去重）", "append"); mode.addItem("批量修改已有实验（使用导出文件的身份与版本）", "update")
        mode.setCurrentIndex(1 if requested_mode == "update" or requested_mode is None and "record_token" in headers else 0)
        layout.addWidget(mode)
        hint=QLabel("表头一致时保留自动识别。批量修改请使用同一项目最新导出的记录，保留身份列、完整输入和原始测量列；测量留空将清除原值。新增复测使用独立外部编号。前 30% 输入全空的行仍作为结束标记。")
        hint.setWordWrap(True);layout.addWidget(hint)
        mapping_table=QTableWidget(len(headers),2);mapping_table.setHorizontalHeaderLabels(["文件中的列名","对应的程序字段"]);layout.addWidget(mapping_table)
        choices=[("自动识别",None),("外部实验编号","external_id"),("实验状态","status"),("整组备注","note"), ("自定义实验批次", "experiment_batch"), ("实际实验日期", "performed_at")]
        for f in project.template.parameters+project.template.measurements:
            choices.append((f.get("label",f["name"]),f["name"]))
            for suffix,label in (("_uncertainty","误差大小"),("_uncertainty_kind","误差类型"),("_distribution","误差分布"),("_note","备注"),("_unit","单位"),("_confidence","置信水平"),("_coverage_factor","覆盖因子")):
                choices.append((f.get("label",f["name"])+" · "+label,f["name"]+suffix))
        editors=[]
        for i,header in enumerate(headers):
            item=QTableWidgetItem(str(header));item.setFlags(item.flags()&~Qt.ItemFlag.ItemIsEditable);mapping_table.setItem(i,0,item)
            box=QComboBox()
            for label,value in choices:box.addItem(label,value)
            mapping_table.setCellWidget(i,1,box);editors.append(box)
        mapping_table.resizeColumnsToContents()
        output=QPlainTextEdit();output.setReadOnly(True);layout.addWidget(output)
        buttons=chinese_buttons(QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel))
        buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False);layout.addWidget(buttons)
        preview=None
        def refresh_preview():
            nonlocal preview
            preview=None;buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
            mapping={h:w.currentData() for h,w in zip(headers,editors) if w.currentData()}
            preview=preview_import(self.service,path,mapping,mode=mode.currentData())
            if preview.errors:output.setPlainText("\n".join(f"第 {e['row']} 行：{e['message']}" for e in preview.errors))
            else:
                labels={f["name"]:f.get("label",f["name"]) for f in project.template.fields}
                if preview.mode == "update":
                    changed = [entry for entry in preview.changes if entry["changes"]]
                    lines = [f"校验通过：将修改 {len(changed)} 条实验；{len(preview.records)-len(changed)} 条无变化；不新增实验。派生结果自动重算。"]
                    for entry in changed:
                        lines.append(f"\n实验 {entry['experiment_id']}：")
                        for change in entry["changes"]:
                            words = {"conditions": "实验条件", "observations": "原始测量", "status": "实验状态",
                                     "note": "备注", "field_notes": "参数备注", "experiment_batch": "实验批次",
                                     "performed_at": "实验日期", "value": "数值", "unit": "单位", "uncertainty": "误差",
                                     "amount": "大小", "kind": "类型", "distribution": "分布", "source": "来源",
                                     "coverage_factor": "覆盖因子", "confidence": "置信水平", "lower": "下界", "upper": "上界"}
                            title = " / ".join(labels.get(part, words.get(part, part)) for part in change["field"].split("."))
                            lines.append(f"{title}：{change['before']} → {change['after']}")
                    output.setPlainText("\n".join(lines))
                    if preview.stop_message: output.appendPlainText("\n" + preview.stop_message)
                    buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)
                    return
                lines=[f"校验通过：{len(preview.records)} 条待导入记录（提交时按外部编号 / 内容去重）。"]
                for i,record in enumerate(preview.records,1):
                    lines.append(f"\n第 {i} 条，外部编号：{record.get('external_id') or '未填'}")
                    lines.append("，".join(f"{labels.get(k,k)}={v}" for k,v in record["conditions"].items()))
                    lines.append("，".join(f"{labels.get(k,k)}={v.get('value')}" for k,v in record["observations"].items()))
                output.setPlainText("\n".join(lines))
            if preview.stop_message:output.appendPlainText("\n"+preview.stop_message)
            buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(not preview.errors)
        def commit():
            if preview is None:raise ValidationError("请先校验并预览")
            ids=preview.commit(self.service);self.refresh();dialog.accept()
            message = f"已批量修改 {len(ids)} 条实验；其余无变化，Ctrl+Z 可整批撤销。" if preview.mode == "update" else f"新增 {len(ids)} 条实验；相同编号的相同记录已跳过。"
            QMessageBox.information(self,"导入完成",message + "\n桌面项目需 Ctrl+S 保存。")
        for w in editors:w.currentIndexChanged.connect(lambda _:buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False))
        mode.currentIndexChanged.connect(lambda _:buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False))
        button("校验并预览",lambda:self.guard(refresh_preview),layout)
        buttons.accepted.connect(lambda:self.guard(commit));buttons.rejected.connect(dialog.reject)
        self.guard(refresh_preview);dialog.exec()

    def build_workspace(self):
        self.navigation=QTabWidget()
        self.centralWidget().layout().replaceWidget(self.tabs,self.navigation)
        home=QWidget();layout=QVBoxLayout(home)
        title=QLabel("常用工作台");title.setStyleSheet("font-size:23px;font-weight:600;padding:8px 0;");layout.addWidget(title)
        self.home_summary=QLabel("新建或打开项目后，可在这里完成记录、设置和推荐。");self.home_summary.setWordWrap(True);layout.addWidget(self.home_summary)
        bar=QHBoxLayout();layout.addLayout(bar)
        button("自定义常用功能",self.customize_favorites,bar)
        button("变量与操作详细说明",lambda:show_help("overview",self),bar)
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        from experiment_planner.ui.help import help_path
        button("打开说明文件",lambda:QDesktopServices.openUrl(QUrl.fromLocalFile(str(help_path()))),bar)
        self.favorite_grid=QGridLayout();layout.addLayout(self.favorite_grid);layout.addStretch()
        self.actions={
            "precision":("推荐工艺精度",lambda:self.edit_template("precision"),"设置整数、小数位数与设备步长"),
            "input_uncertainty":("输入不确定度",lambda:self.edit_template("input_uncertainty"),"可选开启流量、功率、温度、时间等输入的执行波动"),
            "priors":("先验关系定义",lambda:self.edit_template("priors"),"选择输入和响应，填写关系与来源"),
            "objectives":("实验优化目标",lambda:self.edit_template("objectives"),"选择单目标、多目标和分母策略"),
            "recommend":("推荐下一批实验",lambda:self.go_to(1),"设置探索强度、专门探索名额及复测"),
            "record":("录入实验 / 复测结果",self.add_record,"允许相同条件保存不同测量结果"),
            "records":("查看与回填实验",lambda:self.go_to(0),"查看历史、选择待做记录回填"),
            "prediction":("预测与趋势图",lambda:self.go_to(3),"通过参数表单输入条件并预测"),
            "importance":("实验条件重要度",lambda:(self.go_to(3),self.prediction_tabs.setCurrentWidget(self.importance)),"根据已有实测数据估算条件相对重要度"),
            "data_weighting":("批次可信度 / 近期权重",self.edit_data_weighting,"设置批次权重与近期实验半衰期"),
            "import":("导入 CSV / Excel",self.import_data,"匹配列、校验预览后保存"),
            "import_template":("下载导入 CSV / Excel 模板",self.download_import_template,"按当前实验模板生成空白导入表"),
            "export":("导出实验记录",self.export_data,"导出完整精度数据"),
            "template":("新建 / 复制 / 修改模板",self.create_template,"从空白、当前模板或本地文件开始"),
            "backup":("备份项目",self.backup,"备份完整数据库和历史"),
        }
        self.preferences=QSettings("ExperimentPlanner","Desktop")
        stored=self.preferences.value("favorites",["precision","priors","objectives","recommend","record","records","import","import_template","prediction"])
        self.favorite_ids=stored if isinstance(stored,list) else [stored]
        self.favorite_ids=list(dict.fromkeys(["precision","priors","objectives",*[k for k in self.favorite_ids if k in self.actions]]))
        # Upgrade existing preferences once; later user removal remains respected.
        if not self.preferences.value("import_favorite_initialized",False,type=bool):
            if "import" not in self.favorite_ids:self.favorite_ids.append("import")
            self.preferences.setValue("favorites",self.favorite_ids)
            self.preferences.setValue("import_favorite_initialized",True)
            self.preferences.sync()
        self.render_favorites()
        home_scroll=QScrollArea();home_scroll.setWidgetResizable(True);home_scroll.setWidget(home)
        self.navigation.addTab(home_scroll,"常用功能");self.navigation.addTab(self.tabs,"更多功能")
        self.navigation.setCurrentIndex(0)
        self.setStyleSheet(self.styleSheet()+" QTabBar::tab {padding:10px 18px;} QGroupBox {font-weight:bold;} QPushButton {min-height:24px;} QHeaderView::section {background:#e9eef7;padding:7px;border:1px solid #d4deed;}")
        # Keep every long form, including prediction and plots, scrollable when
        # the window or available screen is smaller than its content.
        for i in (1,2,3):
            page=self.tabs.widget(i);title=self.tabs.tabText(i)
            self.tabs.removeTab(i);scroll=QScrollArea();scroll.setWidgetResizable(True);scroll.setWidget(page);self.tabs.insertTab(i,scroll,title)

    def render_favorites(self):
        while self.favorite_grid.count():
            item=self.favorite_grid.takeAt(0)
            if item.widget():item.widget().deleteLater()
        for i,key in enumerate(self.favorite_ids):
            title,callback,brief=self.actions[key]
            b=QPushButton(title+"\n"+brief);b.setMinimumHeight(92)
            b.setStyleSheet("text-align:left;padding:16px;background:white;border:1px solid #d7e2ee;border-radius:9px;font-size:14px;")
            b.clicked.connect(lambda checked=False,f=callback:self.guard(f))
            attach_help(b,key if key in ("precision","priors","objectives","prediction","template","import","import_template") else "overview")
            self.favorite_grid.addWidget(b,i//3,i%3)

    def customize_favorites(self):
        dialog=QDialog(self);dialog.setWindowTitle("自定义常用功能");layout=QVBoxLayout(dialog)
        layout.addWidget(QLabel("精度、先验和目标固定保留；其余可自由勾选。"));choices=QListWidget();layout.addWidget(choices)
        for key,(title,_,_) in self.actions.items():
            item=QListWidgetItem(title);item.setData(Qt.ItemDataRole.UserRole,key);item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if key in self.favorite_ids else Qt.CheckState.Unchecked)
            if key in ("precision","priors","objectives"):item.setFlags(item.flags()&~Qt.ItemFlag.ItemIsEnabled)
            choices.addItem(item)
        actions=chinese_buttons(QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel));layout.addWidget(actions)
        actions.accepted.connect(dialog.accept);actions.rejected.connect(dialog.reject)
        if dialog.exec():
            self.favorite_ids=[choices.item(i).data(Qt.ItemDataRole.UserRole) for i in range(choices.count()) if choices.item(i).checkState()==Qt.CheckState.Checked]
            self.preferences.setValue("favorites",self.favorite_ids);self.preferences.sync();self.render_favorites()

    def go_to(self,index):self.navigation.setCurrentIndex(1);self.tabs.setCurrentIndex(index)

    def update_quota_hint(self):
        count=len([x for x in self.repeats.text().split(",") if x.strip()])
        if self.mode.currentData()=="cross":
            layout_count=4 if self.repeat_baseline.isChecked() else 3
            self.quota_hint.setText(f"交叉布局：{layout_count} 组 + 额外复测 {count} 次，需要 {layout_count+count} 个名额；其余名额不自动填充。专门探索应设为 0，探索强度不改变指定布局。")
            return
        remaining=self.n.value()-count-self.exploration_count.value()
        self.quota_hint.setText(f"名额预览：复测 {count} + 专门探索 {self.exploration_count.value()} + 常规新条件 {remaining} = 总数 {self.n.value()}。"+(" 名额超出，请调整。" if remaining<0 else " 数据不足时新条件均使用初始化策略。")+"\n整批优先让各允许变化参数出现不同取值；单/双变量限制每条新实验的变化项数，具体变量可逐条不同。覆盖后按原评分选择；无法覆盖时列出未变化参数。")

    def select_items(self,title,items,selected,*,parent=None):
        dialog=QDialog(parent or self);dialog.setWindowTitle(title);dialog.resize(480,500);layout=QVBoxLayout(dialog);choices=QListWidget();layout.addWidget(choices)
        for label,value in items:
            item=QListWidgetItem(label);item.setData(Qt.ItemDataRole.UserRole,value);item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable);item.setCheckState(Qt.CheckState.Checked if value in selected else Qt.CheckState.Unchecked);choices.addItem(item)
        actions=chinese_buttons(QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel));layout.addWidget(actions);actions.accepted.connect(dialog.accept);actions.rejected.connect(dialog.reject)
        if dialog.exec():return [choices.item(i).data(Qt.ItemDataRole.UserRole) for i in range(choices.count()) if choices.item(i).checkState()==Qt.CheckState.Checked]
        return None

    def choose_variables(self):
        selected=self.select_items("允许变化的工艺参数",[(p.get("label",p["name"]),p["name"]) for p in self.require_project().template.parameters],self.variables.text().split(","))
        if selected is not None:self.variables.setText(",".join(selected))

    def choose_repeats(self):
        rows=self.require_project().experiments()
        selected=self.select_items("选择复测实验",[(f"实验 {r['id']} · {r.get('note','')}",str(r["id"])) for r in rows if r["status"] in ("completed","partial")],self.repeats.text().split(","))
        if selected is not None:self.repeats.setText(",".join(selected))

    def choose_plot(self):
        template=self.require_project().template
        selected=self.select_items("选择趋势图变量（最多两项）",[(p.get("label",p["name"]),p["name"]) for p in template.parameters if p.get("value_type","float") in ("float","int") and "bounds" in p],self.plot_variables.text().split(","))
        if selected is None:return
        if len(selected)>2:raise ValidationError("趋势图最多选择两个变量")
        self.plot_variables.setText(",".join(selected))
        metrics=[f for f in template.fields if f.get("is_response")]
        from PySide6.QtWidgets import QInputDialog
        labels=[f.get("label",f["name"]) for f in metrics]
        label,ok=QInputDialog.getItem(self,"选择趋势图指标","响应 / 指标",labels,0,False)
        if ok:self.plot_metric.setText(metrics[labels.index(label)]["name"])

    def save_batch_defaults(self):
        p=self.require_project();request=self.batch_request()
        if request.baseline_id is not None:request.baseline=p.experiment(request.baseline_id)["actual"]
        request.validate(p.template)
        defaults={**p.template.data.get("batch_defaults",{}),"total_count":request.n,"exploration_strength":request.exploration_strength,"exploration_count":request.exploration_count,"pool_size":request.pool_size,"seed":request.seed,"search_mode":request.mode,"baseline_experiment_id":request.baseline_id,"changed_parameter_names":request.variables,"repeat_ids":request.repeat_ids,"exact_two":request.exact_two,"repeat_baseline":request.repeat_baseline,"cross_values":request.cross_values}
        optimization={**p.template.data["optimization"],"default_model_preset":request.model}
        self.service.update_template(p.template.revised(batch_defaults=defaults,optimization=optimization));self.refresh()

    def create_template(self):
        chooser=QDialog(self);chooser.setWindowTitle("选择模板起点");layout=QVBoxLayout(chooser)
        layout.addWidget(QLabel("全新模板不包含任何默认工艺字段；也可复制或修改已有模板。"))
        source=QComboBox()
        for label,code in (("从空白创建全新模板","blank"),("复制当前项目模板","current"),("打开并修改本地模板文件","file"),("复制内置示例模板","builtin")):
            if code!="current" or self.service:source.addItem(label,code)
        layout.addWidget(source)
        actions=chinese_buttons(QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel))
        actions.accepted.connect(chooser.accept);actions.rejected.connect(chooser.reject);layout.addWidget(actions)
        if not chooser.exec():return
        if source.currentData()=="blank":base=blank_template()
        elif source.currentData()=="current":base=self.require_project().template
        elif source.currentData()=="builtin":base=Template.builtin()
        else:
            path,_=QFileDialog.getOpenFileName(self,"打开模板文件","","模板 (*.json *.xlsx);;Excel 模板 (*.xlsx);;JSON 模板 (*.json)")
            if not path:return
            base=read_template_draft(path)
        dialog=TemplateEditor(base,self,creating=True)
        if not dialog.exec():return
        path,_=QFileDialog.getSaveFileName(self,"保存新模板","新模板.xlsx","Excel 模板 (*.xlsx);;JSON 模板 (*.json)")
        if path:dialog.result_template.write(path)

    def show_details(self,value):
        dialog=QDialog(self);dialog.setWindowTitle("技术详情（含原始字段名和依赖库诊断）");dialog.resize(1000,700);layout=QVBoxLayout(dialog)
        text=QPlainTextEdit();text.setReadOnly(True);text.setPlainText(json.dumps(value,ensure_ascii=False,indent=2));layout.addWidget(text)
        actions=chinese_buttons(QDialogButtonBox(QDialogButtonBox.StandardButton.Close));actions.rejected.connect(dialog.reject);layout.addWidget(actions);dialog.exec()

    def show_batch_details(self):
        batches=self.require_project().batches()
        self.show_details({k:v for k,v in batches[-1].items() if k!="ax_snapshot"} if batches else {})
