"""Screen capture, OCR, desktop-action, and screen-understanding helpers for P.E.K.K.A.

Layers:
  1. Raw screenshot (MSS)
  2. OCR text map (RapidOCR, top-to-bottom reading order)
  3. Click-by-text (Windows UI Automation first via uia.py, RapidOCR fallback)
  4. Change detection (snapshot + screen_changed)
"""

from __future__ import annotations

import base64
import io
import logging
import threading
import time
from typing import Any

import cv2
import numpy as np
import pyautogui
from PIL import Image
from rapidocr_onnxruntime import RapidOCR

from engine.vision.capture import (
    capture_primary_rgb,
    physical_pixels,
    screenshot_point,
    validate_desktop_point,
)

logger = logging.getLogger("pekka.vision")

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05

_ocr_lock = threading.RLock()
_ocr_engine: RapidOCR | None = None


def _get_ocr() -> RapidOCR:
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_lock:
            if _ocr_engine is None:
                logger.info("Initializing RapidOCR engine...")
                _ocr_engine = RapidOCR()
    return _ocr_engine


def warm_vision() -> None:
    """Pre-warm RapidOCR and Start Menu app index at backend startup (Jarvis-style)."""
    try:
        _get_ocr()
    except Exception:  # noqa: BLE001
        pass
    try:
        from engine.vision.desktop_actions import warm_app_index

        warm_app_index()
    except Exception:  # noqa: BLE001
        pass


def capture_screen() -> tuple[bytes, int, int]:
    """Capture the primary monitor and return (PNG bytes, width, height)."""
    rgb, _ = capture_primary_rgb()
    img = Image.fromarray(rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), img.width, img.height


def capture_screen_array() -> tuple[np.ndarray, int, int]:
    """Capture the primary monitor as an RGB numpy array plus dimensions."""
    img, _ = capture_primary_rgb()
    return img, img.shape[1], img.shape[0]


def screenshot_base64() -> tuple[str, int, int]:
    """Return (base64 PNG string, width, height) of the primary monitor."""
    png_bytes, w, h = capture_screen()
    return base64.b64encode(png_bytes).decode("ascii"), w, h


def run_ocr(image: np.ndarray | None = None) -> list[dict[str, Any]]:
    """Run OCR on an RGB image (or capture the screen) and return text + boxes in reading order."""
    if image is None:
        image, _, _ = capture_screen_array()

    if image.ndim != 3 or image.shape[2] != 3 or not image.size:
        raise ValueError("OCR requires a nonempty RGB image.")
    # RapidOCR treats ndarray input as BGR. Preserve colour instead of applying
    # destructive contrast enhancement, and serialize its mutable predictor state.
    bgr = cv2.cvtColor(np.ascontiguousarray(image), cv2.COLOR_RGB2BGR)
    with _ocr_lock:
        result, _ = _get_ocr()(bgr)

    items: list[dict[str, Any]] = []
    if not result:
        return items

    for box, text, score in result:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        x1, y1 = int(min(xs)), int(min(ys))
        x2, y2 = int(max(xs)), int(max(ys))
        items.append(
            {
                "text": str(text).strip(),
                "confidence": round(float(score), 3),
                "box": [x1, y1, x2, y2],
                "center": [int((x1 + x2) / 2), int((y1 + y2) / 2)],
            }
        )
    # Group by relative vertical overlap, not fixed 12px bins which split a
    # single line when neighbouring words straddle a bin boundary.
    rows: list[list[dict[str, Any]]] = []
    for item in sorted(items, key=lambda it: (it["box"][1], it["box"][0])):
        top, bottom = item["box"][1], item["box"][3]
        for row in rows:
            anchor = row[0]["box"]
            overlap = min(bottom, anchor[3]) - max(top, anchor[1])
            if overlap > 0 and overlap >= min(bottom - top, anchor[3] - anchor[1]) * 0.5:
                row.append(item)
                break
        else:
            rows.append([item])
    return [item for row in rows for item in sorted(row, key=lambda it: it["box"][0])]


def read_screen_text(image: np.ndarray | None = None) -> str:
    """Plain reading-order text from the screen."""
    items = run_ocr(image)
    return "\n".join(it["text"] for it in items if it["text"])


def find_text_on_screen(
    query: str,
    image: np.ndarray | None = None,
    exact: bool = False,
) -> dict[str, Any] | None:
    """Find the first visible element whose text matches `query`."""
    q = query.strip().lower()
    if not q:
        return None
    items = run_ocr(image)
    for it in items:
        if it["text"].strip().lower() == q:
            return it
    if not exact:
        for it in items:
            if q in it["text"].strip().lower():
                return it
    return None


def snapshot() -> np.ndarray:
    """Tiny greyscale thumbnail of the screen for before/after comparison."""
    img, _, _ = capture_screen_array()
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
    return cv2.resize(gray, (192, 108), interpolation=cv2.INTER_AREA)


def screen_changed(before: np.ndarray, after: np.ndarray | None = None, threshold: float = 0.6) -> bool:
    """Whether the screen visibly changed between two snapshots."""
    if after is None:
        after = snapshot()
    diff = cv2.absdiff(before, after).astype(np.float32)
    if float(diff.mean()) > threshold:
        return True
    return bool((diff > 40).any())


@physical_pixels()
def click_text_on_screen(
    query: str,
    button: str = "left",
    double: bool = False,
    exact: bool = False,
    window: str = "",
) -> dict[str, Any]:
    """Find text via Windows UI Automation first, then RapidOCR, and click it with change detection."""
    if not query.strip():
        return {"success": False, "message": "A nonempty text target is required."}
    # Resolve once so UIA and OCR cannot silently operate on different windows.
    from engine.vision.uia import capture_window_image, resolve_window

    target = resolve_window(window)
    if target is None:
        return {"success": False, "message": f"Window '{window or 'foreground'}' not found."}
    window = target["title"]
    before = snapshot()
    try:
        from engine.vision.uia import uia_click_text

        uia_hit = uia_click_text(query, window=window, button=button, double=double, exact=exact, target_window=target)
    except Exception:  # noqa: BLE001
        uia_hit = None
    if uia_hit is not None:
        time.sleep(0.35)
        changed = screen_changed(before)
        uia_hit["screen_changed"] = changed
        if not changed:
            uia_hit["note"] = "Nothing visibly changed after the UIA action. Verify with read_screen."
        return uia_hit

    try:
        image, (left, top), _ = capture_window_image(window, target_window=target)
    except (ValueError, RuntimeError) as exc:
        return {"success": False, "message": str(exc)}
    hit = find_text_on_screen(query, image=image, exact=exact)
    if hit is None:
        items = run_ocr(image)
        visible = "; ".join(it["text"] for it in items[:20])
        return {"success": False, "message": f"'{query}' not found on screen. Visible text: {visible}"}
    cx, cy = hit["center"][0] + left, hit["center"][1] + top
    try:
        validate_desktop_point(cx, cy)
        if double:
            pyautogui.doubleClick(cx, cy)
        elif button == "right":
            pyautogui.rightClick(cx, cy)
        else:
            pyautogui.click(cx, cy)
        time.sleep(0.35)
        changed = screen_changed(before)
        result: dict[str, Any] = {
            "success": True,
            "text": hit["text"],
            "center": [cx, cy],
            "via": "ocr",
            "screen_changed": changed,
        }
        if not changed:
            result["note"] = "Nothing visibly changed after the click. Verify with read_screen."
        return result
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "message": str(exc)}


def _scale_point(x: int, y: int, src_w: int, src_h: int) -> tuple[int, int]:
    return screenshot_point(x, y, src_w, src_h)


@physical_pixels()
def execute_action(action: dict[str, Any]) -> dict[str, Any]:
    """Execute a desktop action dict (UIA, OCR, mouse, keyboard, window, or folder control)."""
    kind = str(action.get("action", "")).lower().strip()
    try:
        if kind in {"click", "double_click", "right_click"}:
            if action.get("text"):
                btn = "right" if kind == "right_click" else "left"
                return click_text_on_screen(
                    str(action["text"]),
                    button=btn,
                    double=(kind == "double_click"),
                    window=str(action.get("window", "")),
                )
            if "x" in action and "y" in action:
                rx, ry = _scale_point(action["x"], action["y"], action.get("src_w", 0), action.get("src_h", 0))
            elif "x" in action or "y" in action:
                return {"success": False, "message": "Both x and y are required."}
            else:
                rx, ry = validate_desktop_point(*pyautogui.position())
            before = snapshot()
            if kind == "click":
                pyautogui.click(rx, ry)
            elif kind == "double_click":
                pyautogui.doubleClick(rx, ry)
            else:
                pyautogui.rightClick(rx, ry)
            time.sleep(0.3)
            return {"success": True, "message": f"{kind} at ({rx},{ry})", "screen_changed": screen_changed(before)}

        if kind == "click_text":
            text = str(action.get("text", "")).strip()
            if not text:
                return {"success": False, "message": "click_text requires 'text'"}
            return click_text_on_screen(
                text,
                button=str(action.get("button", "left")),
                double=bool(action.get("double", False)),
                exact=bool(action.get("exact", False)),
                window=str(action.get("window", "")),
            )

        if kind == "read_screen":
            return {"success": True, "text": read_screen_text()}

        if kind == "find_text":
            query = str(action.get("text", "")).strip()
            hit = find_text_on_screen(query, exact=bool(action.get("exact", False)))
            return {"success": True, "found": True, **hit} if hit else {"success": True, "found": False, "message": f"'{query}' not visible on screen"}

        if kind == "list_windows":
            from engine.vision.uia import list_windows

            wins = list_windows()
            return {"success": True, "windows": wins, "count": len(wins)}

        if kind == "window_control":
            from engine.vision.uia import window_control

            return window_control(
                str(action.get("window", "")),
                str(action.get("window_action") or action.get("subaction") or "focus"),
            )

        if kind == "find_controls":
            from engine.vision.uia import find_controls

            return find_controls(
                window=str(action.get("window", "")),
                text=str(action.get("text", "")),
                limit=int(action.get("limit") or 30),
            )

        if kind == "type_into":
            from engine.vision.uia import uia_type_into

            return uia_type_into(
                label=str(action.get("label", "")),
                text=str(action.get("text", "")),
                window=str(action.get("window", "")),
                submit=bool(action.get("submit", False)),
            )

        if kind == "open_folder":
            from engine.vision.uia import open_folder

            return open_folder(str(action.get("path") or action.get("name") or ""))

        if kind == "read_window":
            from engine.vision.uia import read_window

            return read_window(str(action.get("window") or ""))

        if kind == "wait_for_window":
            from engine.vision.uia import wait_for_window

            return wait_for_window(
                title=str(action.get("title") or action.get("window") or ""),
                seconds=float(action.get("seconds") or 5.0),
            )

        if kind == "select_files":
            from engine.vision.uia import select_files

            return select_files(
                str(action.get("folder") or action.get("path") or action.get("name") or ""),
                name_contains=str(action.get("name_contains") or action.get("contains") or ""),
                extension=str(action.get("extension") or ""),
            )

        if kind == "open_app":
            from engine.vision.desktop_actions import open_app

            return open_app(str(action.get("name") or action.get("app") or ""))

        if kind == "find_apps":
            from engine.vision.desktop_actions import find_apps

            return find_apps(str(action.get("query") or action.get("name") or ""))

        if kind == "close_app":
            from engine.vision.desktop_actions import close_app

            return close_app(str(action.get("name") or action.get("app") or ""))

        if kind == "open_url":
            from engine.vision.desktop_actions import open_url

            return open_url(str(action.get("url") or ""))

        if kind == "find_files":
            from engine.vision.desktop_actions import find_files

            return find_files(
                str(action.get("query") or ""),
                folder=str(action.get("folder") or ""),
                extension=str(action.get("extension") or ""),
                limit=int(action.get("limit") or 20),
            )

        if kind == "list_folder":
            from engine.vision.desktop_actions import list_folder

            return list_folder(str(action.get("path") or action.get("folder") or "Desktop"))

        if kind == "open_path":
            from engine.vision.desktop_actions import open_path

            return open_path(str(action.get("path") or ""))

        if kind == "recent_downloads":
            from engine.vision.desktop_actions import recent_downloads

            return recent_downloads(limit=int(action.get("limit") or 10))

        if kind == "read_document":
            from engine.vision.docs import read_document

            return read_document(
                str(action.get("path") or ""),
                query=str(action.get("query") or ""),
                limit=int(action.get("limit") or 6),
            )

        if kind == "clipboard_get":
            from engine.vision.desktop_actions import clipboard_get

            return clipboard_get()

        if kind == "clipboard_set":
            from engine.vision.desktop_actions import clipboard_set

            return clipboard_set(str(action.get("text") or ""))

        if kind == "media":
            from engine.vision.desktop_actions import media_control

            return media_control(str(action.get("command") or action.get("subaction") or "play_pause"))

        if kind == "system_status":
            from engine.vision.desktop_actions import system_status

            return system_status()

        if kind == "mouse_drag":
            if not all(key in action for key in ("x1", "y1", "x2", "y2")):
                return {"success": False, "message": "Drag requires x1, y1, x2 and y2."}
            x1, y1 = _scale_point(action["x1"], action["y1"], action.get("src_w", 0), action.get("src_h", 0))
            x2, y2 = _scale_point(action["x2"], action["y2"], action.get("src_w", 0), action.get("src_h", 0))
            pyautogui.moveTo(x1, y1, duration=0.1)
            pyautogui.dragTo(x2, y2, duration=0.25, button="left")
            return {"success": True, "message": f"dragged from ({x1},{y1}) to ({x2},{y2})"}

        if kind in {"type", "type_text"}:
            text = str(action.get("text", ""))
            if not text:
                return {"success": False, "message": "type requires 'text'"}
            if len(text) > 6 or not text.isascii():
                from engine.vision.desktop_actions import paste_text

                return paste_text(text)
            pyautogui.write(text, interval=0.015)
            return {"success": True, "message": f"typed {len(text)} chars"}

        if kind == "hotkey":
            keys = action.get("keys") or []
            if isinstance(keys, str):
                keys = [keys]
            pyautogui.hotkey(*keys)
            return {"success": True, "message": f"hotkey {keys}"}

        if kind == "scroll":
            amount = int(action.get("amount", 0))
            pyautogui.scroll(amount)
            return {"success": True, "message": f"scrolled {amount}"}

        if kind == "move":
            if "x" in action and "y" in action:
                rx, ry = _scale_point(action["x"], action["y"], action.get("src_w", 0), action.get("src_h", 0))
            elif "x" in action or "y" in action:
                return {"success": False, "message": "Both x and y are required."}
            else:
                rx, ry = validate_desktop_point(*pyautogui.position())
            pyautogui.moveTo(rx, ry, duration=0.15)
            return {"success": True, "message": f"moved to ({rx},{ry})"}

        if kind == "screenshot":
            b64, w, h = screenshot_base64()
            return {"success": True, "image_b64": b64, "width": w, "height": h}

        return {"success": False, "message": f"unknown action '{kind}'"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Action failed: %s", action)
        return {"success": False, "message": str(exc)}
