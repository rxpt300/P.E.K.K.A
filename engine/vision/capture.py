"""Primary-monitor capture and physical-pixel coordinates (Windows 11 first).

Public screenshot coordinates are local to the primary monitor. Desktop input
and window rectangles are physical desktop pixels. Keep this conversion here;
PyAutoGUI's size() may use a different DPI context than a captured image.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from functools import lru_cache
import math
import os
from typing import Iterator

import mss
import numpy as np


@lru_cache(maxsize=1)
def _user32():
    dll = ctypes.WinDLL("user32", use_last_error=True)
    dll.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    dll.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    return dll


@contextmanager
def physical_pixels() -> Iterator[None]:
    """Use per-monitor physical pixels on this thread, restoring its old context."""
    if os.name != "nt":
        yield
        return
    user32 = _user32()
    previous = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    if not previous:
        raise OSError("Could not enable per-monitor DPI coordinates on this thread.")
    try:
        yield
    finally:
        user32.SetThreadDpiAwarenessContext(previous)


def _primary(sct) -> dict[str, int]:
    if len(sct.monitors) < 2:
        raise RuntimeError("No primary monitor is available for screen capture.")
    rect = {key: int(sct.monitors[1][key]) for key in ("left", "top", "width", "height")}
    if rect["width"] <= 0 or rect["height"] <= 0:
        raise RuntimeError("The primary monitor has invalid capture dimensions.")
    return rect


def primary_monitor_rect() -> dict[str, int]:
    with physical_pixels(), mss.mss() as sct:
        return _primary(sct)


def capture_primary_rgb() -> tuple[np.ndarray, dict[str, int]]:
    """Capture only the primary monitor; return contiguous RGB and its desktop rect."""
    with physical_pixels(), mss.mss() as sct:
        rect = _primary(sct)
        bgra = np.asarray(sct.grab(rect))
        rgb = np.ascontiguousarray(bgra[:, :, 2::-1])
    return rgb, rect


def screenshot_point(x, y, src_w=0, src_h=0) -> tuple[int, int]:
    """Map screenshot-local coordinates to physical desktop pixels, or reject them."""
    if any(isinstance(value, bool) for value in (x, y, src_w, src_h)):
        raise ValueError("Coordinates and source dimensions must be numbers, not booleans.")
    x, y, src_w, src_h = (float(value) for value in (x, y, src_w, src_h))
    if not all(math.isfinite(value) for value in (x, y, src_w, src_h)):
        raise ValueError("Coordinates and source dimensions must be finite.")
    rect = primary_monitor_rect()
    if src_w == src_h == 0:
        src_w, src_h = rect["width"], rect["height"]
    elif src_w <= 0 or src_h <= 0 or not src_w.is_integer() or not src_h.is_integer():
        raise ValueError("Source width and height must both be positive integers.")
    if not (0 <= x < src_w and 0 <= y < src_h):
        raise ValueError("Point is outside the primary-monitor screenshot.")
    return (
        rect["left"] + min(rect["width"] - 1, int(x * rect["width"] / src_w)),
        rect["top"] + min(rect["height"] - 1, int(y * rect["height"] / src_h)),
    )


def validate_desktop_point(x: int, y: int) -> tuple[int, int]:
    """Reject pointer fallback outside the supported primary monitor."""
    rect = primary_monitor_rect()
    if not (rect["left"] <= x < rect["left"] + rect["width"]
            and rect["top"] <= y < rect["top"] + rect["height"]):
        raise ValueError("Pointer target is outside the primary monitor; secondary monitors are not supported.")
    return x, y
