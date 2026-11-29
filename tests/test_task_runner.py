"""Task-runner safety regressions with desktop dependencies replaced by fakes."""

import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch


def load_runner():
    desktop = types.ModuleType("pyautogui")
    desktop.scroll = Mock()
    vision = types.ModuleType("engine.vision.service")
    vision.capture_screen_array = Mock(return_value=(None, 1920, 1080))
    vision.execute_action = Mock(return_value={"success": True})
    vision.run_ocr = Mock(return_value=[])
    spec = importlib.util.spec_from_file_location(
        "runner_under_test", Path(__file__).parents[1] / "engine/agent/runner.py"
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"pyautogui": desktop, "engine.vision.service": vision}):
        spec.loader.exec_module(module)
    module.time = types.SimpleNamespace(sleep=Mock())
    return module, desktop


class TaskRunnerTests(unittest.TestCase):
    def setUp(self):
        self.runner, self.desktop = load_runner()

    def test_unknown_step_stops_before_later_click(self):
        result = self.runner.task_multi_step({"command": "compose a draft, click Send"})
        self.assertFalse(result["success"])
        self.assertIn("Unsupported step", result["error"])
        self.runner.execute_action.assert_not_called()

    def test_failed_find_stops_before_paste(self):
        self.runner.execute_action.return_value = {"success": False, "message": "not found"}
        result = self.runner.task_multi_step({"command": "find report, paste"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "not found")
        self.assertEqual(self.runner.execute_action.call_count, 1)

    def test_semantic_copy_does_not_copy_arbitrary_selection(self):
        result = self.runner.task_multi_step({"command": "copy the final table, paste"})
        self.assertFalse(result["success"])
        self.runner.execute_action.assert_not_called()

    def test_real_find_miss_contract_stops_before_paste(self):
        self.runner.execute_action.return_value = {"success": True, "found": False}
        result = self.runner.task_multi_step({"command": "find missing report, paste"})
        self.assertFalse(result["success"])
        self.assertIn("Text not found", result["error"])
        self.assertEqual(self.runner.execute_action.call_count, 1)

    def test_supported_steps_still_run(self):
        result = self.runner.task_multi_step({"command": "copy selected text, then paste clipboard"})
        self.assertTrue(result["success"])
        self.assertEqual(self.runner.execute_action.call_count, 2)

    def test_empty_search_never_matches(self):
        self.assertIsNone(self.runner._find_text([{"text": "report"}], ""))
        self.assertIsNone(self.runner._find_text([{"text": ""}], "report"))
        result = self.runner.task_scroll_to_text({"text": " "})
        self.assertFalse(result["success"])
        self.desktop.scroll.assert_not_called()

    def test_scroll_uses_bounded_wheel_clicks(self):
        result = self.runner.task_scroll_to_text({"text": "missing", "max_attempts": 999, "scroll_amount": -300})
        self.assertFalse(result["success"])
        self.assertEqual(self.desktop.scroll.call_count, 19)
        self.desktop.scroll.assert_called_with(-20)
