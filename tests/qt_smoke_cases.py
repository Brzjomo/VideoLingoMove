"""Qt 窗口冒烟（独立进程运行，不参与 unittest 收集）。

为什么要独立进程：Windows 上 PySide6 6.12 在 unittest 进程退出阶段会以
0xC0000409 随机 abort（与代码无关）；真实 app.exec() 循环退出 5/5 稳定。
把 Qt 构造放在脚本里、由 tests/test_qt_ui.py 以子进程调用，既保留冒烟覆盖，
又不让偶发 abort 把整套测试搞红。每步打印 `OK <name>` 并 flush。
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _check(name, func) -> bool:
    try:
        func()
    except Exception as error:  # noqa: BLE001 - 冒烟要把失败打印出来
        print(f"FAIL {name}: {type(error).__name__}: {error}", flush=True)
        return False
    print(f"OK {name}", flush=True)
    return True


def main() -> int:
    from PySide6.QtCore import QLockFile
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    ok = True

    def window_case():
        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "queue.json")
            try:
                window = MainWindow()
                assert "本地模型管理" in window.btn_models.text(), window.btn_models.text()
                assert window.table.rowCount() == 0
                root = Path(tmp)
                (root / "one.mp4").write_bytes(b"x")
                nested = root / "episodes"
                nested.mkdir()
                (nested / "02.mkv").write_bytes(b"x")
                (nested / "01.mp4").write_bytes(b"x")
                (nested / "readme.txt").write_text("x", encoding="utf-8")
                window.add_paths([str(root)])
                assert window.table.rowCount() == 3, window.table.rowCount()
                window.add_paths([str(root / "one.mp4")])
                assert window.table.rowCount() == 3, "重复路径不应新增行"
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def skip_srt_case():
        """设置打开后：源目录已有同名 .srt 的视频不入队；关掉则照常入队。"""
        from unittest import mock

        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                for name in ("a.mp4", "b.mp4", "c.mkv"):
                    (videos / name).write_bytes(b"x")
                (videos / "a.srt").write_text("1\n", encoding="utf-8")

                def setting(key, default=None):
                    if key == "subtitle.skip_if_source_has_subtitle":
                        return True
                    return default

                with mock.patch("app.main.load_key_or", side_effect=setting):
                    window.add_paths([str(videos)])
                names = [Path(item.path).name for item in window.items]
                assert names == ["b.mp4", "c.mkv"], names
                assert window.table.rowCount() == 2, window.table.rowCount()

                # 全都已有字幕：不新增，只提示
                with mock.patch("app.main.load_key_or", side_effect=setting), \
                        mock.patch("app.main.QMessageBox.information") as info:
                    window.add_paths([str(videos / "a.mp4")])
                assert info.call_count == 1, info.call_count
                assert window.table.rowCount() == 2, window.table.rowCount()

                # 关掉设置：同一个视频照常入队
                with mock.patch("app.main.load_key_or",
                                side_effect=lambda key, default=None: default):
                    window.add_paths([str(videos / "a.mp4")])
                assert "a.mp4" in [Path(item.path).name for item in window.items]
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def models_case():
        from app.models_dialog import ModelsDialog

        dialog = ModelsDialog()
        assert dialog.table.rowCount() >= 7
        dialog.table.selectRow(0)
        dialog._on_download_progress(1.5e9, 3e9, "model.bin", 10e6)
        assert dialog.progress.value() == 500, dialog.progress.value()
        assert "MB/s" in dialog.download_label.text()
        from unittest import mock

        with mock.patch("app.models_dialog.os.startfile") as start:
            dialog.open_selected_dir()
        assert start.call_count == 1, "打开目录不能静默返回"
        dialog.close()

    def settings_case():
        from unittest import mock
        from PySide6.QtWidgets import QCheckBox
        from app.settings import SettingsDialog

        dialog = SettingsDialog()
        ratio = dialog.width() / max(1, dialog.height())
        assert 1.5 <= ratio <= 2.0, f"期望接近 16:9 横屏，实际 {dialog.width()}x{dialog.height()}"
        assert dialog.nav.count() == 6 and dialog.pages.count() == 6
        dialog.nav.setCurrentRow(dialog.PAGE_LLM)
        assert dialog.pages.currentIndex() == dialog.PAGE_LLM
        assert hasattr(dialog, "api_base_url") and hasattr(dialog, "api_key")
        assert hasattr(dialog, "api_model") and hasattr(dialog, "api_max_tokens")
        assert hasattr(dialog, "api_workers")
        assert hasattr(dialog, "offline_dir")
        assert dialog.backend.currentData() in ("auto", "qwen", "whisper")
        # Qwen GPU 加速选项存在且与后端联动
        assert hasattr(dialog, "qwen_batch_size")
        assert hasattr(dialog, "qwen_cuda_graph") and isinstance(dialog.qwen_cuda_graph, QCheckBox)
        assert hasattr(dialog, "qwen_window_seconds")
        assert hasattr(dialog, "qwen_perf_hint")
        assert dialog.qwen_batch_size.currentData() == "auto" or (
            isinstance(dialog.qwen_batch_size.currentData(), int)
            and 1 <= dialog.qwen_batch_size.currentData() <= 32
        )
        assert 15 <= int(dialog.qwen_window_seconds.currentData()) <= 180
        dialog.backend.setCurrentIndex(dialog.backend.findData("whisper"))
        assert not dialog.qwen_batch_size.isEnabled()
        assert not dialog.qwen_cuda_graph.isEnabled()
        assert not dialog.qwen_window_seconds.isEnabled()
        dialog.backend.setCurrentIndex(dialog.backend.findData("qwen"))
        assert dialog.qwen_batch_size.isEnabled()
        assert dialog.qwen_cuda_graph.isEnabled()
        assert dialog.qwen_window_seconds.isEnabled()

        assert hasattr(dialog, "copy_subtitle") and hasattr(dialog, "copy_which")
        assert hasattr(dialog, "skip_with_subtitle")
        dialog.skip_with_subtitle.setChecked(True)
        assert dialog.skip_with_subtitle.isChecked()
        dialog.skip_with_subtitle.setChecked(False)
        assert hasattr(dialog, "utterance_mode")
        assert hasattr(dialog, "balance_action")
        assert dialog.balance_action.currentData() in ("pause", "asr_only")
        dialog.balance_action.setCurrentIndex(dialog.balance_action.findData("asr_only"))
        assert hasattr(dialog, "dubbing") and hasattr(dialog, "dubbing_panel")
        assert hasattr(dialog, "colab_panel")
        dialog.dubbing.setChecked(True)
        assert dialog.dubbing_panel.enabled.isChecked()
        dialog.dubbing_panel.enabled.setChecked(False)
        assert not dialog.dubbing.isChecked()
        # 配音页与 Colab 算力页的 execution_mode 双向同步
        dialog.dubbing_panel.execution_mode.setCurrentIndex(
            dialog.dubbing_panel.execution_mode.findData("hybrid")
        )
        assert dialog.colab_panel.execution_mode.currentData() == "hybrid"
        dialog.colab_panel.execution_mode.setCurrentIndex(
            dialog.colab_panel.execution_mode.findData("colab_only")
        )
        assert dialog.dubbing_panel.execution_mode.currentData() == "colab_only"
        dialog.copy_subtitle.setChecked(False)
        assert not dialog.copy_which.isEnabled()
        dialog.copy_subtitle.setChecked(True)
        assert dialog.copy_which.isEnabled()

        # 保存路径校验（mock update_key 避免改写工作区 config.yaml）
        saved = {}
        dialog.qwen_batch_size.setCurrentIndex(dialog.qwen_batch_size.findData(8))
        dialog.qwen_cuda_graph.setChecked(False)
        dialog.qwen_window_seconds.setCurrentIndex(dialog.qwen_window_seconds.findData(30))
        with mock.patch("app.settings.update_key",
                        side_effect=lambda k, v, **_kw: saved.update({k: v})), \
             mock.patch("app.dubbing_settings.update_key"), \
             mock.patch("app.colab_settings.update_key"), \
             mock.patch.object(dialog, "_save_prices", return_value=True), \
             mock.patch.object(dialog.dubbing_panel, "validate", return_value=True):
            dialog._save()
        assert saved["asr.qwen_batch_size"] == 8, saved
        assert saved["asr.qwen_cuda_graph"] is False, saved
        assert saved["asr.qwen_window_seconds"] == 30, saved
        assert saved["api.on_insufficient_balance"] == "asr_only", saved
        dialog.close()

    def colab_settings_case():
        """Colab 算力管理弹窗：默认权重跟随本地、默认 GPU auto、并发与空闲释放保存。"""
        from unittest import mock

        from app.colab_settings import ColabManagerDialog

        saved = {}

        with mock.patch("app.colab_settings.load_key_or",
                        side_effect=lambda key, default=None: default), \
                mock.patch("app.colab_settings.update_key",
                           side_effect=lambda key, value, **_kwargs: saved.update({key: value})):
            dialog = ColabManagerDialog()
            assert dialog.execution_mode.currentData() == "local"
            assert dialog.model_variant.currentData() == "follow_local"
            assert dialog.accelerator.currentData() == "auto"
            assert dialog.instance_count.value() == 1
            assert dialog.idle_release_minutes.value() == 5
            assert dialog.prefer_numeric_remote.isChecked()
            dialog.execution_mode.setCurrentIndex(dialog.execution_mode.findData("hybrid"))
            dialog.instance_count.setValue(2)
            dialog.idle_release_minutes.setValue(8)
            dialog._save()
            assert saved.get("dubbing.execution_mode") == "hybrid", saved
            assert saved.get("dubbing.colab.instance_count") == 2, saved
            assert saved.get("dubbing.colab.idle_release_minutes") == 8, saved
            assert saved.get("dubbing.colab.model_variant") == "follow_local", saved
            assert saved.get("dubbing.colab.accelerator") == "auto", saved
            dialog.close()

    def dubbing_settings_case():
        """配音设置窗：响度模式/目标响度存在、联动禁用、保存写对键。"""
        from unittest import mock

        from app.dubbing_settings import DubbingSettingsDialog

        saved = {}

        with mock.patch("app.dubbing_settings.load_key_or",
                        side_effect=lambda key, default=None: default), \
                mock.patch("app.dubbing_settings.update_key",
                           side_effect=lambda key, value, **_kwargs: saved.update({key: value})), \
                mock.patch("app.dubbing_settings.list_voice_presets", return_value=[]):
            dialog = DubbingSettingsDialog()
            assert dialog.local_workers.currentData() == "auto"
            assert dialog.local_dynamic_scale.isChecked()
            assert hasattr(dialog, "low_vram_reserve")
            assert not dialog.low_vram_reserve.isChecked()
            assert dialog.cuda_graph.isChecked()
            assert dialog.loudness_mode.currentData() == "standard"
            assert abs(dialog.loudness_target.value() + 16.0) < 1e-6
            assert dialog.loudness_target.isEnabled()
            dialog.loudness_mode.setCurrentIndex(dialog.loudness_mode.findData("off"))
            assert not dialog.loudness_target.isEnabled(), "不处理时目标响度应禁用"
            dialog.loudness_mode.setCurrentIndex(dialog.loudness_mode.findData("source"))
            assert "原音轨" in dialog.loudness_hint.text()
            dialog.loudness_mode.setCurrentIndex(dialog.loudness_mode.findData("standard"))
            assert dialog.loudness_target.isEnabled()
            dialog.loudness_target.setValue(-18.5)
            dialog.low_vram_reserve.setChecked(True)
            dialog._save()
            assert saved.get("dubbing.local_workers") == "auto", saved
            assert saved.get("dubbing.local_dynamic_scale") is True, saved
            assert saved.get("dubbing.low_vram_reserve") is True, saved
            assert saved.get("dubbing.cuda_graph") is True, saved
            assert saved.get("dubbing.loudness_mode") == "standard", saved
            assert abs(float(saved.get("dubbing.loudness_target", 0)) + 18.5) < 1e-6, saved
            dialog.close()

    def lock_case():
        import gc

        directory = tempfile.mkdtemp()
        path = str(Path(directory) / "instance.lock")
        first = QLockFile(path)
        assert first.tryLock(0)
        second = QLockFile(path)
        assert not second.tryLock(0)
        first.unlock()
        assert second.tryLock(0)
        second.unlock()
        del first, second
        gc.collect()

    def queue_case():
        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                (videos / "a.mp4").write_bytes(b"x")
                (videos / "b.mkv").write_bytes(b"x")
                window.add_paths([str(videos)])
                assert window.table.rowCount() == 2, window.table.rowCount()
                # 多选删除：选中两行后点「删除选中」应一次删掉全部
                from PySide6.QtCore import QItemSelectionModel

                selection = window.table.selectionModel()
                model = window.table.model()
                flags = (QItemSelectionModel.SelectionFlag.Select
                         | QItemSelectionModel.SelectionFlag.Rows)
                selection.select(model.index(0, 0), flags)
                selection.select(model.index(1, 0), flags)
                assert len(selection.selectedRows()) == 2, len(selection.selectedRows())
                window.remove_selected()
                assert window.table.rowCount() == 0, window.table.rowCount()
                # 重新加回，继续原有的单行删除流程
                window.add_paths([str(videos)])
                assert window.table.rowCount() == 2, window.table.rowCount()
                window.table.selectRow(0)
                window.remove_selected()
                assert window.table.rowCount() == 1
                window.items[0].status = queue_mod.FAILED
                window.items[0].error = "boom"
                window.retry_failed()
                assert window.items[0].status == queue_mod.PENDING
                # 真正跑一次队列（engine 打桩），防止 QueueWorker 里的 import 回归
                from unittest import mock
                from app import engine

                fake = engine.TaskResult(source="b.mkv", video="b.mkv", ok=True,
                                         seconds=1.0, amount=0.0)
                with mock.patch("app.engine.run_task", return_value=fake):
                    window.start_queue()
                    deadline = time.time() + 3
                    while time.time() < deadline and window.worker is not None \
                            and window.worker.isRunning():
                        app.processEvents()
                        time.sleep(0.01)
                    app.processEvents()
                assert window.items[0].status == queue_mod.DONE, window.items[0].status
                window.persist_queue()
                second = MainWindow()
                assert second.table.rowCount() == 1, second.table.rowCount()
                second.close()

                # 清空列表：连“已添加但没处理”的任务一起清掉；取消时不动队列
                from PySide6.QtWidgets import QMessageBox

                assert hasattr(window, "btn_clear_all"), "缺少「清空列表」按钮"
                window.add_paths([str(videos)])  # b.mkv 已在队列，这里会补回 a.mp4
                assert window.table.rowCount() == 2, window.table.rowCount()
                with mock.patch("app.main.QMessageBox.question",
                                return_value=QMessageBox.StandardButton.No):
                    window.clear_all()
                assert window.table.rowCount() == 2, "点「否」不应清空"
                with mock.patch("app.main.QMessageBox.question",
                                return_value=QMessageBox.StandardButton.Yes):
                    window.clear_all()
                assert window.table.rowCount() == 0, window.table.rowCount()
                assert window.items == []
                assert queue_mod.load_queue() == [], "清空后队列文件也应为空"
                window.clear_all()  # 空队列再点一次：只提示，不弹窗/不报错
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def done_summary_case():
        """结束后保留最后一次预计完成，并显示实际完成时间与偏差。"""
        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                now = time.time()
                window.items = [queue_mod.QueueItem(
                    path="done.mp4", status=queue_mod.DONE, seconds=600.0,
                    duration=1200.0)]
                window._predicted_finish_at = now - 120.0
                window._actual_finished_at = now
                window.rebuild_table()
                window.update_queue_summary()
                text = window.queue_summary.text()
                assert "完成时间" in text, text
                assert "预计完成 —" not in text, text
                assert "晚 00:02:00" in text, text
                assert "预计完成保留最后一次预测" in window.queue_summary.toolTip()
                window.persist_queue()
                second = MainWindow()
                assert "完成时间" in second.queue_summary.text()
                assert "预计完成 —" not in second.queue_summary.text()
                second.close()
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def skipped_case():
        """纯音乐/音频无人声：QueueWorker 应显示「已跳过」且不进入失败重试。"""
        from unittest import mock

        import app.task_queue as queue_mod
        from app import engine
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                video = videos / "music.mp4"
                video.write_bytes(b"x")
                window.add_paths([str(video)])
                fake = engine.TaskResult(
                    source=str(video), video=video.name, skipped=True,
                    error="未检测到人声/字幕文本（可能是纯音乐或静音）",
                    seconds=2.0)
                with mock.patch("app.engine.run_task", return_value=fake):
                    window.start_queue()
                    assert pump_until(
                        lambda: window.items[0].status == queue_mod.SKIPPED), \
                        window.items[0].status
                    app.processEvents()
                item = window.items[0]
                assert item.status == queue_mod.SKIPPED
                assert window.table.item(0, 2).text() == "已跳过"
                assert window.table.cellWidget(0, 3) is None
                assert window._row_progress(0) == 100
                window.retry_failed()
                assert item.status == queue_mod.SKIPPED, "已跳过不应进入失败重试"

                window.persist_queue()
                second = MainWindow()
                assert second.items[0].status == queue_mod.SKIPPED
                second.close()
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def pump_until(predicate, timeout=5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        app.processEvents()
        return predicate()

    def pause_stop_case():
        """整批暂停/停止：暂停后不再偷偷开下一项；停止后「开始」从中断处续跑。"""
        import threading
        from unittest import mock

        import app.task_queue as queue_mod
        from app import engine
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                for name in ("a.mp4", "b.mp4", "c.mp4"):
                    (videos / name).write_bytes(b"x")
                window.add_paths([str(videos)])
                assert window.table.rowCount() == 3, window.table.rowCount()

                calls = []
                gates = []
                lock = threading.Lock()

                def fake_run_task(path, progress=None, log=None, on_runner=None,
                                  on_text=None):
                    with lock:
                        calls.append(Path(path).name)
                        gate = threading.Event()
                        gates.append(gate)
                    gate.wait(10)
                    return engine.TaskResult(source=str(path), video=Path(path).name,
                                             ok=True, seconds=1.0, amount=0.0)

                with mock.patch("app.engine.run_task", side_effect=fake_run_task):
                    window.start_queue()
                    assert pump_until(lambda: calls == ["a.mp4"]), calls

                    # 暂停：当前项与后面所有排队项都显示「已暂停」
                    window.toggle_pause()
                    assert window.worker.paused
                    assert window.btn_pause.text() == "继续", window.btn_pause.text()
                    statuses = [item.status for item in window.items]
                    assert statuses == [queue_mod.PAUSED] * 3, statuses

                    # 当前项在暂停后才结束：不能再自动开下一项
                    gates[0].set()
                    assert pump_until(lambda: window.items[0].status == queue_mod.DONE), \
                        window.items[0].status
                    time.sleep(0.2)
                    app.processEvents()
                    assert calls == ["a.mp4"], f"暂停期间不应开始其它任务：{calls}"

                    # 继续：从第二项接着跑
                    window.toggle_pause()
                    assert not window.worker.paused
                    assert pump_until(lambda: calls == ["a.mp4", "b.mp4"]), calls

                    # 停止：其余项标成「已停止」，当前项收尾后整批结束
                    window.stop_queue()
                    assert window.items[2].status == queue_mod.STOPPED, window.items[2].status
                    gates[1].set()
                    assert pump_until(
                        lambda: window.worker is not None and not window.worker.isRunning()), \
                        "停止后队列线程应退出"
                    assert window.items[0].status == queue_mod.DONE
                    assert window.items[2].status == queue_mod.STOPPED

                    # 再点「开始」：只从中断的第三项继续，不重跑已完成项
                    window.start_queue()
                    assert pump_until(lambda: calls == ["a.mp4", "b.mp4", "c.mp4"]), calls
                    gates[2].set()
                    assert pump_until(
                        lambda: window.worker is not None and not window.worker.isRunning()
                        and [item.status for item in window.items] == [queue_mod.DONE] * 3,
                    ), [item.status for item in window.items]
                    assert [item.status for item in window.items] == [queue_mod.DONE] * 3, \
                        [item.status for item in window.items]
                window.persist_queue()
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def cost_case():
        """费用明细窗口：读归档台账、按阶段/逐次展示，主窗口右键入口能打开。"""
        import datetime as dt
        import json
        from unittest import mock

        import app.task_queue as queue_mod
        from app.cost_dialog import CostDialog
        from app.main import MainWindow
        from core import pricing

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                root = Path(tmp) / "results" / "demo"
                details = root / "details"
                details.mkdir(parents=True)
                ledger = pricing.Ledger(video="demo.mp4")
                ledger.add("summary", cache_hit=1_000, cache_miss=200, output=300,
                           at=dt.datetime(2026, 3, 4, 3, 0), tier="off_peak")
                ledger.add("utterance_translate", cache_hit=100, cache_miss=2_000, output=400,
                           at=dt.datetime(2026, 3, 4, 3, 5), tier="off_peak")
                (details / "cost_ledger.json").write_text(
                    ledger.to_json(), encoding="utf-8")
                (details / "task.json").write_text(json.dumps({
                    "video": "demo.mp4", "amount": round(ledger.amount, 3),
                    "seconds": 42.0}), encoding="utf-8")
                (details / "cost_report.txt").write_text("报表原文", encoding="utf-8")

                dialog = CostDialog(None, root)
                try:
                    assert dialog.tabs.count() == 3, dialog.tabs.count()
                    assert dialog.tabs.widget(0).rowCount() == 2, dialog.tabs.widget(0).rowCount()
                    assert dialog.tabs.widget(1).rowCount() == 2, dialog.tabs.widget(1).rowCount()
                    assert dialog.tabs.widget(0).item(0, 0).text() == "术语提取"
                    assert dialog.tabs.widget(0).item(1, 0).text() == "整段翻译"
                    text = dialog.as_text()
                    assert "demo.mp4" in text and "总费用" in text
                    assert dialog.tabs.widget(2).toPlainText() == "报表原文"
                finally:
                    dialog.close()

                # 主窗口右键「费用明细…」：把 exec 打桩，避免阻塞冒烟
                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                (videos / "demo.mp4").write_bytes(b"x")
                window.add_paths([str(videos)])
                window.items[0].result_dir = str(root)
                window.items[0].amount = ledger.amount
                window.items[0].seconds = 42.0
                with mock.patch("app.cost_dialog.CostDialog.exec", return_value=0):
                    window.show_row_cost(0)
                assert window._cost_dialog is None
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def estimate_columns_case():
        """列表新增的三列 + 数值格式 + 新增视频自动排估算。"""
        from unittest import mock

        import app.task_queue as queue_mod
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                headers = [window.table.horizontalHeaderItem(index).text()
                           for index in range(window.table.columnCount())]
                assert headers == ["文件", "视频时长", "状态", "进度", "耗时",
                                   "速度(时长/耗时)", "预计耗时", "费用"], headers

                item = queue_mod.QueueItem(path="a.mp4", duration=600.0, seconds=1500.0)
                assert window._speed_text(item) == "0.40×", window._speed_text(item)
                item.estimate = 1800.0
                item.estimate_ready = True
                assert window._estimate_text(item).startswith("≈"), window._estimate_text(item)
                # 实际已超过原预估时，剩余不能归零（否则预计总耗时永远等于总耗时）
                assert window._current_remaining(180, 221, 0.92) > 0
                assert window._current_remaining(180, 300, 0.0) > 0
                assert window._current_remaining(180, 100, 0.5) > 0
                # 配音 291/715 ≈ 40.7%，步骤已用 200s → 剩余约 291s
                dub_remaining = window._current_remaining(
                    180, 600, 0.92, step_elapsed=200, step_progress=0.407,
                    is_last_step=True)
                assert abs(dub_remaining - 200 * 0.593 / 0.407) < 1.0, dub_remaining

                # 分阶段与实时遥测：启动阶段不会炸表；滑动窗口遥测优先使用实时并发速率
                stages = {
                    "asr": 200.0,
                    "translate": 30.0,
                    "dubbing": 800.0,
                    "dubbing_boot": 45.0,
                    "dubbing_synth": 700.0,
                    "dubbing_post": 55.0,
                }
                asr_rem = window._current_remaining(
                    1030, 50, 0.08, step_elapsed=50, step_label="转录（ASR）", stages=stages)
                assert abs(asr_rem - (150.0 + 30.0 + 800.0)) < 1.0, asr_rem
                boot_rem = window._current_remaining(
                    1030, 350, 0.85, step_elapsed=120, step_label="配音（副音轨）",
                    stages=stages, subprogress_meta={"phase": "booting"})
                assert abs(boot_rem - (700.0 + 55.0)) < 1.0, boot_rem
                synth_rem = window._current_remaining(
                    1030, 450, 0.92, step_elapsed=200, step_label="配音（副音轨）",
                    stages=stages, subprogress_meta={
                        "phase": "synthesizing",
                        "pending_done": 10,
                        "remaining_chars": 1000,
                        "total_pending_chars": 2000,
                        "recent_chars_per_sec": 5.0,
                    })
                assert abs(synth_rem - (200.0 + 55.0)) < 1.0, synth_rem

                # open_colab 保存后应触发未完成项重估
                with mock.patch("app.colab_settings.ColabManagerDialog") as colab_dlg, \
                        mock.patch.object(window, "_reestimate_pending") as reest:
                    colab_dlg.return_value.exec.return_value = True
                    window.open_colab()
                assert reest.called, "Colab 设置保存后应重估队列"

                videos = Path(tmp) / "videos"
                videos.mkdir()
                (videos / "new.mp4").write_bytes(b"x")
                with mock.patch.object(window.duration_worker, "schedule") as schedule:
                    window.add_paths([str(videos / "new.mp4")])
                assert schedule.called, "新增视频应自动排入后台估算"
                summary = window.queue_summary.text()
                assert "预计总耗时" in summary and "预计完成" in summary, summary
                assert not window.queue_summary.isHidden(), "有任务时底部总计应显示"

                skipped = queue_mod.QueueItem(
                    path="music.mp4", status=queue_mod.SKIPPED, seconds=12.0,
                    duration=60.0, error="未检测到人声/字幕文本")
                window.items.append(skipped)
                window.rebuild_table()
                row = len(window.items) - 1
                assert window.table.item(row, 2).text() == "已跳过"
                assert window.table.cellWidget(row, 3) is None
                assert window._row_progress(row) == 100
                # 列表下方：视频总数 + 视频总时长（已知时长求和，未知标出数量）
                totals = window.queue_totals.text()
                assert "视频总数 2 个" in totals, totals
                assert "视频总时长 00:01:00" in totals, totals
                assert "（1 项时长待探测）" in totals, totals
                assert not window.queue_totals.isHidden(), "有任务时视频统计应显示"
                # 探测完了但没读到时长（坏文件）：措辞改成「未知，未计入」
                window.items[0].estimate_ready = True
                window.update_queue_summary()
                assert "1 项时长未知，未计入" in window.queue_totals.text(), \
                    window.queue_totals.text()
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def ui_responsiveness_case():
        """大量队列项下 rebuild_table/retry_failed/start_queue 不卡顿，且慢释放时 closeEvent 非阻塞。"""
        from unittest import mock

        import app.task_queue as queue_mod
        from app import engine
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                window = MainWindow()
                for i in range(35):
                    status = queue_mod.FAILED if i % 3 == 0 else (
                        queue_mod.STOPPED if i % 3 == 1 else queue_mod.DONE
                    )
                    window.items.append(
                        queue_mod.QueueItem(
                            path=str(Path(tmp) / f"v_{i:02d}.mp4"),
                            status=status,
                            duration=300.0,
                            estimate=120.0,
                            estimate_ready=True,
                            error="err" if status == queue_mod.FAILED else "",
                        )
                    )

                with mock.patch.object(
                    window, "update_queue_summary", wraps=window.update_queue_summary
                ) as summary_spy:
                    t0 = time.perf_counter()
                    window.rebuild_table()
                    rebuild_dt = time.perf_counter() - t0
                assert summary_spy.call_count == 1, f"rebuild_table 应只刷新一次摘要，实际 {summary_spy.call_count}"
                assert rebuild_dt < 1.0, f"rebuild_table 过慢：{rebuild_dt:.2f}s"

                with mock.patch.object(window, "rebuild_table") as rebuild_spy:
                    t0 = time.perf_counter()
                    window.retry_failed()
                    retry_dt = time.perf_counter() - t0
                assert rebuild_spy.call_count == 0, "retry_failed 不应整表重建"
                assert retry_dt < 1.0, f"retry_failed 过慢：{retry_dt:.2f}s"

                fake = engine.TaskResult(source="x.mp4", video="x.mp4", ok=True, seconds=1.0)
                with mock.patch("app.engine.run_task", return_value=fake), \
                        mock.patch.object(window, "rebuild_table") as rebuild_spy:
                    t0 = time.perf_counter()
                    window.start_queue()
                    start_dt = time.perf_counter() - t0
                    assert pump_until(
                        lambda: window.worker is not None and not window.worker.isRunning(),
                        timeout=5.0,
                    ), "队列线程应在测试内完成"
                assert rebuild_spy.call_count == 0, "start_queue 不应整表重建"
                assert start_dt < 1.0, f"start_queue 过慢：{start_dt:.2f}s"

                # 模拟慢算力释放：closeEvent 必须立即返回并进入后台异步关闭
                from core.dubbing import colab_pool

                class SlowPool:
                    def __init__(self):
                        self.released = False

                    def has_active_slots(self) -> bool:
                        return True

                    def snapshot(self) -> list:
                        return []

                    def release_all(self, **_kwargs) -> int:
                        time.sleep(0.5)
                        self.released = True
                        return 1

                slow_pool = SlowPool()
                with mock.patch.object(colab_pool, "has_colab_pool", return_value=True), \
                        mock.patch.object(colab_pool, "get_colab_pool", return_value=slow_pool):
                    t0 = time.perf_counter()
                    window.close()
                    close_dt = time.perf_counter() - t0
                    assert close_dt < 0.25, f"closeEvent 阻塞了 UI 线程：{close_dt:.2f}s"
                    assert window._closing is True
                    assert pump_until(
                        lambda: slow_pool.released and window._close_ready,
                        timeout=5.0,
                    ), "异步关闭未完成"

                # 700 条大队列：建表、暂停/恢复、批量估算刷新与打开设置窗口均不卡顿
                from app.settings import SettingsDialog

                big_window = MainWindow()
                big_window.summary_timer.stop()
                big_window.items = [
                    queue_mod.QueueItem(
                        path=str(Path(tmp) / f"big_{i:04d}.mp4"),
                        status=queue_mod.PENDING,
                        duration=600.0,
                        estimate=120.0,
                        estimate_ready=True,
                    )
                    for i in range(700)
                ]
                t0 = time.perf_counter()
                big_window.rebuild_table()
                big_rebuild_dt = time.perf_counter() - t0
                assert big_window.table.rowCount() == 700
                assert big_window.table.cellWidget(0, 3) is None, "进度列不应创建 QProgressBar 子控件"
                assert big_rebuild_dt < 0.5, f"700 行 rebuild_table 过慢：{big_rebuild_dt:.3f}s"

                t0 = time.perf_counter()
                big_window._set_queue_paused(True)
                pause_dt = time.perf_counter() - t0
                assert pause_dt < 0.2, f"700 行暂停过慢：{pause_dt:.3f}s"

                t0 = time.perf_counter()
                big_window._set_queue_paused(False)
                resume_dt = time.perf_counter() - t0
                assert resume_dt < 0.2, f"700 行恢复过慢：{resume_dt:.3f}s"

                gen = big_window.duration_worker.generation
                batch = [
                    (
                        item.path,
                        {
                            "generation": gen,
                            "duration": 620.0,
                            "chars": 4200,
                            "chars_source": "duration",
                            "trans_chars": 1800,
                            "estimate": 135.0,
                            "low": 110.0,
                            "high": 160.0,
                            "note": "ok",
                            "stages": {},
                        },
                    )
                    for item in big_window.items
                ]
                t0 = time.perf_counter()
                big_window.on_estimates_batch(batch)
                batch_dt = time.perf_counter() - t0
                assert batch_dt < 0.5, f"700 条批量估算更新过慢：{batch_dt:.3f}s"

                t0 = time.perf_counter()
                dlg = SettingsDialog(big_window)
                settings_dt = time.perf_counter() - t0
                assert settings_dt < 0.5, f"SettingsDialog 打开过慢：{settings_dt:.3f}s"
                dlg.close()
                big_window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def balance_case():
        """余额不足（402）：默认暂停队列、支持「继续」续跑或切换「仅做 ASR」、支持设置默认仅做 ASR。"""
        from unittest import mock

        import app.task_queue as queue_mod
        from app import engine
        from app.main import MainWindow

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                videos = Path(tmp) / "videos"
                videos.mkdir()
                for name in ("a.mp4", "b.mp4"):
                    (videos / name).write_bytes(b"x")

                # 场景 1：pause 模式 → a.mp4 余额不足暂停全部任务 → 点「继续」后恢复并全部完成
                queue_mod.QUEUE_PATH = str(Path(tmp) / "state1" / "queue.json")
                window = MainWindow()
                window.add_paths([str(videos)])
                seen_1 = []
                first_402 = {"triggered": False}

                def fake_task_pause(path, progress=None, log=None, on_runner=None,
                                    on_text=None, asr_only=False):
                    name = Path(path).name
                    seen_1.append((name, asr_only))
                    if name == "a.mp4" and not first_402["triggered"]:
                        first_402["triggered"] = True
                        return engine.TaskResult(
                            source=str(path), video=name,
                            insufficient_balance=True, asr_completed=True,
                            error="LLM API 账户余额不足（HTTP 402: Insufficient Balance）",
                            seconds=1.0,
                        )
                    return engine.TaskResult(
                        source=str(path), video=name, ok=True, seconds=1.0,
                    )

                with mock.patch("app.engine.run_task", side_effect=fake_task_pause), \
                     mock.patch("app.main.load_key_or",
                                side_effect=lambda k, d=None: "pause"
                                if k == "api.on_insufficient_balance" else d):
                    window.start_queue()
                    assert pump_until(
                        lambda: window.items[0].status == queue_mod.WAITING_BALANCE
                        and window.worker is not None and window.worker.paused
                        and window.items[1].status == queue_mod.PAUSED
                        and window._balance_dialog is not None
                    ), ([i.status for i in window.items], getattr(window.worker, "paused", None))
                    assert window.btn_pause.text() == "继续", window.btn_pause.text()
                    assert seen_1 == [("a.mp4", False)], seen_1
                    # 充值/换 Key 后点「继续」：先重试 a.mp4 再跑 b.mp4
                    window.toggle_pause()
                    assert pump_until(
                        lambda: window.worker is not None and not window.worker.isRunning()
                        and [i.status for i in window.items] == [queue_mod.DONE, queue_mod.DONE]
                    ), [i.status for i in window.items]
                    assert seen_1 == [("a.mp4", False), ("a.mp4", False), ("b.mp4", False)], seen_1
                window.close()

                # 场景 2：pause 模式中点「继续仅做 ASR」→ a/b 标为「仅完成ASR」→ 点「开始」续跑完成
                queue_mod.QUEUE_PATH = str(Path(tmp) / "state2" / "queue.json")
                window2 = MainWindow()
                window2.add_paths([str(videos)])
                seen_2 = []

                def fake_task_switch_asr(path, progress=None, log=None, on_runner=None,
                                         on_text=None, asr_only=False):
                    name = Path(path).name
                    seen_2.append((name, asr_only))
                    if name == "a.mp4" and not asr_only and len(seen_2) == 1:
                        return engine.TaskResult(
                            source=str(path), video=name,
                            insufficient_balance=True, asr_completed=True,
                            error="HTTP 402: Insufficient Balance", seconds=1.0,
                        )
                    if asr_only:
                        return engine.TaskResult(
                            source=str(path), video=name,
                            asr_only=True, asr_completed=True,
                            error="仅完成 ASR", seconds=1.0,
                        )
                    return engine.TaskResult(
                        source=str(path), video=name, ok=True, seconds=1.0,
                    )

                with mock.patch("app.engine.run_task", side_effect=fake_task_switch_asr), \
                     mock.patch("app.main.load_key_or",
                                side_effect=lambda k, d=None: "pause"
                                if k == "api.on_insufficient_balance" else d):
                    window2.start_queue()
                    assert pump_until(
                        lambda: window2.items[0].status == queue_mod.WAITING_BALANCE
                        and window2.worker is not None and window2.worker.paused
                        and window2._balance_dialog is not None
                    ), [i.status for i in window2.items]
                    window2._continue_asr_only_from_alert()
                    assert pump_until(
                        lambda: window2.worker is not None and not window2.worker.isRunning()
                        and [i.status for i in window2.items] == [queue_mod.ASR_ONLY, queue_mod.ASR_ONLY]
                    ), [i.status for i in window2.items]
                    assert seen_2 == [("a.mp4", False), ("b.mp4", True)], seen_2

                    # 充值后点「开始」续跑「仅完成ASR」的两项
                    window2.start_queue()
                    assert pump_until(
                        lambda: window2.worker is not None and not window2.worker.isRunning()
                        and [i.status for i in window2.items] == [queue_mod.DONE, queue_mod.DONE]
                    ), [i.status for i in window2.items]
                window2.close()

                # 场景 3：配置为默认 asr_only → 遇 402 不暂停，自动用 asr_only=True 跑完剩余项
                queue_mod.QUEUE_PATH = str(Path(tmp) / "state3" / "queue.json")
                window3 = MainWindow()
                window3.add_paths([str(videos)])
                seen_3 = []

                def fake_task_auto_asr(path, progress=None, log=None, on_runner=None,
                                       on_text=None, asr_only=False):
                    name = Path(path).name
                    seen_3.append((name, asr_only))
                    if name == "a.mp4":
                        return engine.TaskResult(
                            source=str(path), video=name,
                            insufficient_balance=True, asr_completed=True,
                            error="HTTP 402: Insufficient Balance", seconds=1.0,
                        )
                    return engine.TaskResult(
                        source=str(path), video=name,
                        asr_only=asr_only, asr_completed=True,
                        error="仅完成 ASR", seconds=1.0,
                    )

                with mock.patch("app.engine.run_task", side_effect=fake_task_auto_asr), \
                     mock.patch("app.main.load_key_or",
                                side_effect=lambda k, d=None: "asr_only"
                                if k == "api.on_insufficient_balance" else d):
                    window3.start_queue()
                    assert pump_until(
                        lambda: window3.worker is not None and not window3.worker.isRunning()
                        and [i.status for i in window3.items] == [queue_mod.ASR_ONLY, queue_mod.ASR_ONLY]
                    ), [i.status for i in window3.items]
                    assert seen_3 == [("a.mp4", False), ("b.mp4", True)], seen_3
                window3.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def queue_done_log_and_pool_idle_case():
        """队列全部完成时日志输出“任务队列全部完成”，且暂停/继续不会泄漏 _busy_count。"""
        import threading
        import time
        from unittest import mock

        import app.task_queue as queue_mod
        from app import engine
        from app.main import MainWindow
        from core.dubbing import colab_api, colab_pool, colab_worker, local_pool

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_path = queue_mod.QUEUE_PATH
            queue_mod.QUEUE_PATH = str(Path(tmp) / "state" / "queue.json")
            try:
                cpool = colab_pool.ColabRuntimePool(
                    account_cache_path=Path(tmp) / "colab_cache.json"
                )
                slot = colab_worker.ColabWorkerSlot("colab-1", cpool.client, log=lambda _m: None)
                slot.runtime = colab_api.ColabRuntime(
                    runtime_id="ep-q",
                    endpoint="ep-q",
                    nbh="nbh",
                    accelerator="L4",
                    shape="standard",
                    variant="GPU",
                    proxy_url="https://example",
                    proxy_token="tok",
                    token_expires_at=time.time() + 3600,
                )
                slot.status = "ready"
                with cpool._lock:  # noqa: SLF001
                    cpool._slots = [slot]  # noqa: SLF001

                class FakeWarmProvider:
                    def is_alive(self) -> bool:
                        return True

                    def close(self, **_kw) -> None:
                        return None

                lpool = local_pool.LocalRuntimePool()
                lpool.checkin(("sig",), [FakeWarmProvider()])

                def fake_load_key(key, default=None):
                    if key == "dubbing.enabled":
                        return True
                    if key == "dubbing.execution_mode":
                        return "hybrid"
                    if key == "dubbing.colab.idle_release_minutes":
                        return 5
                    if key == "dubbing.local_idle_release_minutes":
                        return 3
                    return default

                window = MainWindow()
                videos = Path(tmp) / "videos"
                videos.mkdir()
                (videos / "a.mp4").write_bytes(b"x")
                (videos / "b.mp4").write_bytes(b"x")
                window.add_paths([str(videos)])

                gates = []
                calls = []
                lock = threading.Lock()

                def fake_task(path, progress=None, log=None, on_runner=None, on_text=None):
                    with lock:
                        calls.append(Path(path).name)
                        g = threading.Event()
                        gates.append(g)
                    g.wait(10)
                    return engine.TaskResult(
                        source=str(path), video=Path(path).name, ok=True, seconds=1.0,
                    )

                with mock.patch("app.engine.run_task", side_effect=fake_task), \
                     mock.patch("app.main.load_key_or", side_effect=fake_load_key), \
                     mock.patch("core.dubbing.colab_pool.load_key_or", side_effect=fake_load_key), \
                     mock.patch("core.dubbing.local_pool.load_key_or", side_effect=fake_load_key), \
                     mock.patch("core.dubbing.colab_pool.has_colab_pool", return_value=True), \
                     mock.patch("core.dubbing.colab_pool.get_colab_pool", return_value=cpool), \
                     mock.patch("core.dubbing.local_pool.has_local_pool", return_value=True), \
                     mock.patch("core.dubbing.local_pool.get_local_pool", return_value=lpool):
                    window.start_queue()
                    assert pump_until(lambda: calls == ["a.mp4"]), calls
                    # 途中手动暂停再继续一次，不应导致 _busy_count 翻倍泄漏
                    window.toggle_pause()
                    assert window.worker.paused
                    window.toggle_pause()
                    assert not window.worker.paused
                    gates[0].set()
                    assert pump_until(lambda: calls == ["a.mp4", "b.mp4"]), calls
                    gates[1].set()
                    assert pump_until(
                        lambda: window.worker is not None and not window.worker.isRunning()
                        and window.btn_start.isEnabled()
                        and [i.status for i in window.items] == [queue_mod.DONE, queue_mod.DONE]
                    ), [i.status for i in window.items]

                log_text = window.log_view.toPlainText()
                assert "任务队列全部完成" in log_text, log_text
                assert "空闲 5 分钟后自动释放" in log_text, log_text
                assert "空闲 3 分钟后自动释放显存" in log_text, log_text
                assert cpool._busy_count == 0, cpool._busy_count  # noqa: SLF001
                assert lpool._busy_count == 0, lpool._busy_count  # noqa: SLF001
                cpool._cancel_idle_timer_locked()  # noqa: SLF001
                lpool._cancel_idle_timer_locked()  # noqa: SLF001
                window.close()
            finally:
                queue_mod.QUEUE_PATH = old_path

    def colab_panel_refresh_and_cleanup_sync_case():
        """Colab 设置面板：点击刷新同步对账表格；清理残留同步归零上方账号活跃实例数。"""
        import time
        from unittest import mock

        from app.colab_settings import ColabSettingsPanel
        from core.dubbing import colab_api, colab_pool, colab_worker

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cpool = colab_pool.ColabRuntimePool(
                account_cache_path=Path(tmp) / "colab_cache.json"
            )
            stale_rt = colab_api.ColabRuntime(
                runtime_id="ep-stale",
                endpoint="ep-stale",
                nbh="nbh",
                accelerator="L4",
                shape="standard",
                variant="GPU",
                proxy_url="https://example",
                proxy_token="tok",
                token_expires_at=time.time() + 3600,
            )
            slot = colab_worker.ColabWorkerSlot("colab-1", cpool.client, log=lambda _m: None)
            slot.runtime = stale_rt
            slot.status = "ready"
            with cpool._lock:  # noqa: SLF001
                cpool._slots = [slot]  # noqa: SLF001

            # 模拟 ccu-info 滞后仍返回 assignmentsCount=1，而 list_assignments 实时返回空
            lagged_info = colab_api.ColabAccountInfo(
                email="user@example.com",
                subscription_tier="Colab Pro",
                current_balance=95.0,
                consumption_rate_hourly=2.73,
                active_assignments=1,
                eligible_gpus=["L4", "T4"],
            )
            with mock.patch("app.colab_settings.get_colab_pool", return_value=cpool), \
                 mock.patch("app.colab_settings.load_key_or",
                            side_effect=lambda key, default=None: default), \
                 mock.patch.object(cpool.auth, "status",
                                   return_value={"signed_in": True, "email": "user@example.com", "source": "oauth2"}), \
                 mock.patch.object(cpool.client, "get_account_info", return_value=lagged_info), \
                 mock.patch.object(cpool.client, "list_assignments", return_value=[]):
                panel = ColabSettingsPanel(embedded=True)
                assert panel.runtime_table.rowCount() == 1, panel.runtime_table.rowCount()
                panel.refresh_account_async()
                assert pump_until(
                    lambda: panel.btn_refresh.isEnabled() and panel.runtime_table.rowCount() == 0
                ), (panel.btn_refresh.isEnabled(), panel.runtime_table.rowCount())
                assert "远端活跃实例：0 个" in panel.balance_label.text(), panel.balance_label.text()

                # 再次模拟有 1 个远端未接管残留实例，点击清理后表格清空且上方状态归零
                remote_item = {
                    "endpoint": "ep-rem-1",
                    "accelerator": "L4",
                    "runtimeProxyInfo": {"url": "https://example", "token": "tok", "tokenExpiresInSeconds": 3600},
                }
                with mock.patch.object(cpool.client, "list_assignments", return_value=[remote_item]):
                    cpool.fetch_account_info(model_variant="0.5b")
                panel.refresh_runtime_table()
                assert panel.runtime_table.rowCount() == 1, panel.runtime_table.rowCount()
                assert "远端活跃实例：1 个" in panel.balance_label.text(), panel.balance_label.text()

                list_calls = {"n": 0}

                def fake_list_assignments():
                    list_calls["n"] += 1
                    return [remote_item] if list_calls["n"] == 1 else []

                with mock.patch.object(cpool.client, "list_assignments", side_effect=fake_list_assignments), \
                     mock.patch.object(cpool.client, "unassign_runtime") as unassign_mock:
                    panel._cleanup_remote_assignments()  # noqa: SLF001
                    assert pump_until(
                        lambda: panel.btn_cleanup_remote.isEnabled()
                        and not panel._refresh_in_flight  # noqa: SLF001
                        and panel.runtime_table.rowCount() == 0
                        and "远端活跃实例：0 个" in panel.balance_label.text()
                    ), (panel.runtime_table.rowCount(), panel.balance_label.text())
                    unassign_mock.assert_called_once_with("ep-rem-1")
                panel.stop_polling()
                panel.close()

    ok &= _check("window", window_case)
    ok &= _check("estimate-columns", estimate_columns_case)
    ok &= _check("queue", queue_case)
    ok &= _check("done-summary", done_summary_case)
    ok &= _check("skipped", skipped_case)
    ok &= _check("pause-stop", pause_stop_case)
    ok &= _check("balance", balance_case)
    ok &= _check("queue-done-log-pool-idle", queue_done_log_and_pool_idle_case)
    ok &= _check("colab-panel-refresh-sync", colab_panel_refresh_and_cleanup_sync_case)
    ok &= _check("cost", cost_case)
    ok &= _check("skip-srt", skip_srt_case)
    ok &= _check("models", models_case)
    ok &= _check("settings", settings_case)
    ok &= _check("dubbing-settings", dubbing_settings_case)
    ok &= _check("colab-settings", colab_settings_case)
    ok &= _check("ui-responsiveness", ui_responsiveness_case)
    ok &= _check("single-instance", lock_case)
    print("DONE", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
