import time

import pytest
from openpyxl import load_workbook
from PySide6.QtWidgets import QFileDialog, QPushButton

from experiment_planner.application.service import PlannerService
from experiment_planner.domain.template import Template
from experiment_planner.storage.project import Project
from experiment_planner.ui.desktop import PythonWindow
from experiment_planner.ui.help import HelpDialog
from experiment_planner.ui.transfer import TransferDialog


pytestmark = pytest.mark.gui


def machine_template(high):
    return Template({"schema_version": 2, "template_version": 1,
                     "parameters": [{"name": "power", "unit": "W", "bounds": [0, high]}],
                     "measurements": [{"name": "loss", "unit": "nm", "is_response": True}],
                     "objectives": [{"metric": "loss", "direction": "maximize"}],
                     "optimization": {"mode": "single"}, "ratio_policy": {"mode": "remove"}})


def test_transfer_dialog_real_worker_saves_scores_and_exports(qt_application, monkeypatch, tmp_path):
    source_path = tmp_path / "旧机.sqlite"
    with Project.create(source_path, "旧机", machine_template(10)) as source:
        source_service = PlannerService(source)
        for x in range(11):
            source_service.add_record({"power": x}, {"loss": 5+x})
    window = PythonWindow()
    target = Project.create(tmp_path / "新机.sqlite", "新机", machine_template(20))
    window.set_project(target)
    errors = []
    monkeypatch.setattr(window, "show_failure", lambda *args: errors.append(args))
    window.model.setCurrentIndex(window.model.findData("bayesian_linear_v1"))
    try:
        for x in (2, 5, 8):
            window.service.add_record({"power": 2*x}, {"loss": 7+x})
        eid = window.service.add_record({"power": 12}, {}, status="pending")
        dialog = TransferDialog(window, [eid])
        try:
            help_sections = []

            def capture_help(help_dialog):
                help_sections.append((help_dialog.topics.currentItem().text(),
                                      help_dialog.browser.textCursor().block().text()))
                return 0

            monkeypatch.setattr(HelpDialog, "exec", capture_help)
            help_button = next(button for button in dialog.findChildren(QPushButton)
                               if button.text() == "迁移操作说明")
            help_button.click()
            assert help_sections == [("机台迁移与新机预测", "机台迁移与新机预测")]

            monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(source_path), ""))
            dialog.open_source()
            dialog.inputs.item(0, 6).setText(".5")
            dialog.calibration_ids.setText("1、2、3")
            dialog.responses.item(0, 2).setText(".4")
            dialog.save_setup()
            dialog.predict_records()
            deadline = time.monotonic() + 25
            while dialog.task is not None and time.monotonic() < deadline:
                dialog.poll()
                qt_application.processEvents()
                time.sleep(.02)
            assert dialog.task is None and not errors, errors
            assert dialog.report["predictions"][0]["loss"]["mean"] == pytest.approx(13, abs=.2)
            assert "迁移预测 loss" in dialog.output.toPlainText()
            assert dialog.commit_button.isEnabled()
            dialog.commit()
            window.service.revise_record(eid, {"power": 12}, {"loss": 13}, status="completed")
            dialog.show_scores()
            assert "1 对" in dialog.output.toPlainText()
            exported = tmp_path / "迁移评分.xlsx"
            monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(exported), ""))
            dialog.export()
            workbook = load_workbook(exported)
            assert workbook.sheetnames == ["说明", "匹配汇总", "逐项评分"]
            assert workbook["匹配汇总"].max_row == 2
        finally:
            dialog.reject()
    finally:
        window.close()
