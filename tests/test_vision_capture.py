"""Capture/coordinate regressions; every desktop, UIA and OCR operation is mocked.

These tests do not validate native Windows display scaling or pointer input.
"""

from concurrent.futures import ThreadPoolExecutor
import ctypes
import importlib
import importlib.util
import io
from pathlib import Path
import sys
import threading
import types
from unittest.mock import Mock

import numpy as np
from PIL import Image
import pytest

from engine.vision import capture


@pytest.fixture
def vision(monkeypatch):
    # Importing real PyAutoGUI requires an X display on Linux; never do it here.
    desktop = types.ModuleType("pyautogui")
    for method in ("click", "doubleClick", "rightClick", "moveTo", "dragTo", "hotkey", "write", "press", "scroll"):
        setattr(desktop, method, Mock())
    desktop.size = Mock(return_value=(960, 540))  # Deliberately different DPI metrics.
    desktop.position = Mock(return_value=(20, 30))
    monkeypatch.setitem(sys.modules, "pyautogui", desktop)
    spec = importlib.util.spec_from_file_location(
        "vision_service_under_test", Path(__file__).parents[1] / "engine/vision/service.py"
    )
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)
    monkeypatch.setitem(sys.modules, "engine.vision.service", service)
    uia = importlib.import_module("engine.vision.uia")
    monkeypatch.setattr(service, "time", types.SimpleNamespace(sleep=Mock()))
    rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    monkeypatch.setattr(capture, "primary_monitor_rect", Mock(return_value=rect))
    monkeypatch.setattr(service, "snapshot", Mock(return_value=np.zeros((108, 192), dtype=np.uint8)))
    monkeypatch.setattr(service, "screen_changed", Mock(return_value=False))
    return service, uia, desktop


def test_thread_dpi_context_restored_after_exception(monkeypatch):
    user32 = types.SimpleNamespace(SetThreadDpiAwarenessContext=Mock(side_effect=[1234, -4]))
    monkeypatch.setattr(capture, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(capture, "_user32", lambda: user32)
    with pytest.raises(RuntimeError):
        with capture.physical_pixels():
            raise RuntimeError("capture failed")
    calls = user32.SetThreadDpiAwarenessContext.call_args_list
    assert calls[0].args[0].value == ctypes.c_void_p(-4).value
    assert calls[1].args == (1234,)


def test_failed_dpi_context_never_runs_operation(monkeypatch):
    user32 = types.SimpleNamespace(SetThreadDpiAwarenessContext=Mock(return_value=None))
    monkeypatch.setattr(capture, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(capture, "_user32", lambda: user32)
    with pytest.raises(OSError, match="DPI"):
        with capture.physical_pixels():
            pytest.fail("must fail closed")
    assert user32.SetThreadDpiAwarenessContext.call_count == 1


def test_capture_selects_primary_and_preserves_rgb(vision, monkeypatch):
    service, _, _ = vision
    rect = {"left": 0, "top": 0, "width": 2, "height": 1}
    sct = Mock()
    sct.monitors = [{"left": -1920, "top": 0, "width": 3840, "height": 1080}, rect]
    sct.grab.return_value = np.array([[[1, 2, 3, 255], [20, 30, 40, 255]]], dtype=np.uint8)
    context = Mock()
    context.__enter__ = Mock(return_value=sct)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(capture.mss, "mss", lambda: context)
    array, width, height = service.capture_screen_array()
    assert (width, height) == (2, 1)
    assert array.tolist() == [[[3, 2, 1], [40, 30, 20]]]
    assert array.flags.c_contiguous
    png, width, height = service.capture_screen()
    assert np.array_equal(np.array(Image.open(io.BytesIO(png))), array)
    sct.grab.assert_called_with(rect)


def test_missing_primary_monitor_is_explicit(monkeypatch):
    with pytest.raises(RuntimeError, match="primary monitor"):
        capture._primary(types.SimpleNamespace(monitors=[{}]))


def test_click_move_and_drag_use_capture_not_pyautogui_metrics(vision):
    service, _, desktop = vision
    source = {"src_w": 960, "src_h": 540}
    result = service.execute_action({"action": "click", "x": 480, "y": 270, **source})
    assert result["success"]
    desktop.click.assert_called_once_with(960, 540)
    assert result["screen_changed"] is False
    assert service.execute_action({"action": "move", "x": 480, "y": 270, **source})["success"]
    desktop.moveTo.assert_called_with(960, 540, duration=0.15)
    assert service.execute_action({"action": "mouse_drag", "x1": 100, "y1": 100, "x2": 200, "y2": 200, **source})["success"]
    desktop.moveTo.assert_called_with(200, 200, duration=0.1)
    desktop.dragTo.assert_called_once_with(400, 400, duration=0.25, button="left")
    desktop.size.assert_not_called()


def test_screenshot_mapping_includes_monitor_origin(vision, monkeypatch):
    monkeypatch.setattr(capture, "primary_monitor_rect", lambda: {"left": 100, "top": 200, "width": 1920, "height": 1080})
    assert capture.screenshot_point(10, 20) == (110, 220)
    assert capture.screenshot_point(480, 270, 960, 540) == (1060, 740)


@pytest.mark.parametrize("args", [
    {"x": -1, "y": 0}, {"x": 1920, "y": 0}, {"x": 0, "y": 1080},
    {"x": 0, "y": float("nan")}, {"x": float("inf"), "y": 0},
    {"x": True, "y": 0}, {"x": 1, "y": 1, "src_w": 960},
    {"x": 1, "y": 1, "src_w": -1, "src_h": 540},
    {"x": 1, "y": 1, "src_w": 960.5, "src_h": 540},
    {"x": 1}, {"y": 1},
])
def test_invalid_click_does_not_touch_mouse(vision, args):
    service, _, desktop = vision
    assert not service.execute_action({"action": "click", **args})["success"]
    desktop.click.assert_not_called()


def test_drag_validates_both_endpoints_before_moving(vision):
    service, _, desktop = vision
    for action in [
        {"action": "mouse_drag", "x1": 10, "y1": 10},
        {"action": "mouse_drag", "x1": 10, "y1": 10, "x2": 1920, "y2": 20},
    ]:
        assert not service.execute_action(action)["success"]
    desktop.moveTo.assert_not_called()
    desktop.dragTo.assert_not_called()


def test_pointer_input_runs_in_physical_dpi_context(vision, monkeypatch):
    service, _, desktop = vision
    setter = Mock(side_effect=[1234, -4])
    monkeypatch.setattr(capture, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(capture, "_user32", lambda: types.SimpleNamespace(SetThreadDpiAwarenessContext=setter))
    desktop.moveTo.side_effect = lambda *a, **kw: pytest.fail("wrong DPI context") if setter.call_count != 1 else None
    assert service.execute_action({"action": "move", "x": 100, "y": 100})["success"]
    assert setter.call_args.args == (1234,)


def test_ocr_converts_rgb_to_bgr_without_contrast_loss(vision, monkeypatch):
    service, _, _ = vision
    predictor = Mock(return_value=([], None))
    monkeypatch.setattr(service, "_ocr_engine", predictor)
    rgb = np.array([[[255, 0, 12], [0, 220, 40]]], dtype=np.uint8)
    assert service.run_ocr(rgb) == []
    np.testing.assert_array_equal(predictor.call_args.args[0], rgb[:, :, ::-1])
    assert predictor.call_args.args[0].flags.c_contiguous


def box(left, top, right, bottom):
    return [[left, top], [right, top], [right, bottom], [left, bottom]]


def test_ocr_orders_neighbouring_words_across_old_bin_boundary(vision, monkeypatch):
    service, _, _ = vision
    predictor = Mock(return_value=([
        (box(100, 11, 140, 21), "right", 0.9),
        (box(10, 12, 50, 22), "left", 0.9),
        (box(10, 35, 50, 45), "next row", 0.9),
    ], None))
    monkeypatch.setattr(service, "_ocr_engine", predictor)
    assert [item["text"] for item in service.run_ocr(np.zeros((50, 150, 3), dtype=np.uint8))] == ["left", "right", "next row"]


def test_ocr_predictor_calls_are_serialized(vision, monkeypatch):
    service, _, _ = vision
    active = 0
    maximum = 0
    state_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def predict(image):
        nonlocal active, maximum
        with state_lock:
            active += 1
            maximum = max(maximum, active)
        # Event timeout yields the thread while another caller attempts inference.
        threading.Event().wait(0.02)
        with state_lock:
            active -= 1
        return [], None

    monkeypatch.setattr(service, "_ocr_engine", predict)

    def worker(_):
        barrier.wait(timeout=5)
        return service.run_ocr(np.zeros((10, 10, 3), dtype=np.uint8))

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(worker, range(4))) == [[], [], [], []]
    assert maximum == 1


def configure_window(uia, monkeypatch, rect=(100, 200, 500, 600)):
    target = {"hwnd": 42, "title": "Notes", "app": "notepad"}
    monkeypatch.setattr(uia, "resolve_window", Mock(return_value=target))
    monkeypatch.setattr(uia, "get_window_rect", Mock(return_value=rect))
    image = np.zeros((1080, 1920, 3), dtype=np.uint8)
    image[200:600, 100:500] = [10, 20, 30]
    monkeypatch.setattr(uia, "capture_primary_rgb", Mock(return_value=(image, {
        "left": 0, "top": 0, "width": 1920, "height": 1080,
    })))
    return target


def test_read_window_crops_only_its_visible_primary_area(vision, monkeypatch):
    service, uia, _ = vision
    configure_window(uia, monkeypatch)
    predictor = Mock(return_value=[{"text": "notes text"}])
    monkeypatch.setattr(service, "run_ocr", predictor)
    result = uia.read_window("Notes")
    assert result["success"] and result["text"] == "notes text"
    assert result["window"] == "Notes"
    cropped = predictor.call_args.args[0]
    assert cropped.shape == (400, 400, 3)
    assert (cropped == [10, 20, 30]).all()


@pytest.mark.parametrize("rect", [(-1920, 0, 0, 1080), (1920, 0, 3840, 1080)])
def test_off_primary_window_never_reads_primary_as_target(vision, monkeypatch, rect):
    service, uia, _ = vision
    configure_window(uia, monkeypatch, rect=rect)
    predictor = Mock()
    monkeypatch.setattr(service, "run_ocr", predictor)
    result = uia.read_window("Notes")
    assert not result["success"]
    assert "primary monitor" in result["message"]
    predictor.assert_not_called()


def test_missing_window_never_reads_screen_or_searches_desktop(vision, monkeypatch):
    service, uia, desktop = vision
    monkeypatch.setattr(uia, "resolve_window", Mock(return_value=None))
    ps = Mock()
    monkeypatch.setattr(uia, "_run_ps", ps)
    predictor = Mock()
    monkeypatch.setattr(service, "run_ocr", predictor)
    assert not uia.read_window("Missing")["success"]
    assert not service.click_text_on_screen("Save", window="Missing")["success"]
    assert not uia.find_controls("Missing")["success"]
    predictor.assert_not_called()
    ps.assert_not_called()
    desktop.click.assert_not_called()


def test_partly_visible_window_is_clipped_not_expanded(vision, monkeypatch):
    _, uia, _ = vision
    configure_window(uia, monkeypatch, rect=(-100, 100, 100, 300))
    image, origin, _ = uia.capture_window_image("Notes")
    assert image.shape == (200, 100, 3)
    assert origin == (0, 100)


def test_window_crop_accounts_for_capture_origin(vision, monkeypatch):
    _, uia, _ = vision
    configure_window(uia, monkeypatch, rect=(110, 220, 210, 320))
    image = np.zeros((1080, 1920, 3), dtype=np.uint8)
    image[20:120, 10:110] = [2, 3, 4]
    monkeypatch.setattr(uia, "capture_primary_rgb", lambda: (image, {
        "left": 100, "top": 200, "width": 1920, "height": 1080,
    }))
    cropped, origin, _ = uia.capture_window_image("Notes")
    assert origin == (110, 220)
    assert cropped.shape == (100, 100, 3)
    assert (cropped == [2, 3, 4]).all()


def test_ocr_fallback_keeps_window_scope_and_restores_desktop_offset(vision, monkeypatch):
    service, uia, desktop = vision
    target = configure_window(uia, monkeypatch)
    monkeypatch.setattr(uia, "uia_click_text", Mock(return_value=None))
    predictor = Mock(return_value=[{"text": "Save", "center": [10, 20], "box": [0, 10, 20, 30]}])
    monkeypatch.setattr(service, "run_ocr", predictor)
    result = service.click_text_on_screen("Save", window="Notes", exact=True)
    assert result["success"] and result["via"] == "ocr"
    assert result["center"] == [110, 220]
    assert predictor.call_args.args[0].shape == (400, 400, 3)
    desktop.click.assert_called_once_with(110, 220)
    uia.uia_click_text.assert_called_once_with("Save", window="Notes", button="left", double=False, exact=True, target_window=target)
    uia.resolve_window.assert_called_once_with("Notes")


def test_uia_uses_foreground_window_descendants(vision, monkeypatch):
    _, uia, _ = vision
    monkeypatch.setattr(uia, "list_windows", lambda: [
        {"hwnd": 1, "title": "Overlay", "app": "pekka", "active": False},
        {"hwnd": 42, "title": "Notes", "app": "notepad", "active": True},
    ])
    assert uia.resolve_window()["hwnd"] == 42
    ps = Mock(return_value={"items": [], "count": 0})
    monkeypatch.setattr(uia, "_run_ps", ps)
    assert uia.find_controls()["success"]
    assert ps.call_args.args[1]["hwnd"] == 42
    assert "TreeScope]::Descendants" in ps.call_args.args[0]
    assert "TreeScope]::Children" not in ps.call_args.args[0]


def test_uia_pointer_uses_physical_coordinates_without_rescaling(vision, monkeypatch):
    _, uia, desktop = vision
    configure_window(uia, monkeypatch)
    monkeypatch.setattr(uia, "os", types.SimpleNamespace(name="nt"))
    ps = Mock(return_value={"done": "point", "picked": {
        "name": "Save", "type": "Button", "x": 900, "y": 500, "w": 120, "h": 80,
    }})
    monkeypatch.setattr(uia, "_run_ps", ps)
    result = uia.uia_click_text("Save", exact=True)
    assert result["center"] == [960, 540]
    desktop.click.assert_called_once_with(960, 540)
    assert ps.call_args.args[1]["exact"] is True
    desktop.size.assert_not_called()


def test_uia_pointer_rejects_secondary_monitor(vision, monkeypatch):
    _, uia, desktop = vision
    configure_window(uia, monkeypatch)
    monkeypatch.setattr(uia, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(uia, "_run_ps", Mock(return_value={"done": "point", "picked": {
        "name": "Save", "type": "Button", "x": 2000, "y": 500, "w": 120, "h": 80,
    }}))
    with pytest.raises(ValueError, match="primary monitor"):
        uia.uia_click_text("Save")
    desktop.click.assert_not_called()


def test_empty_ocr_target_never_matches_anything(vision, monkeypatch):
    service, _, desktop = vision
    predictor = Mock()
    monkeypatch.setattr(service, "run_ocr", predictor)
    assert service.find_text_on_screen(" ") is None
    assert not service.click_text_on_screen(" ")["success"]
    predictor.assert_not_called()
    desktop.click.assert_not_called()
