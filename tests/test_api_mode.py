"""Mode endpoint validation without microphone, model loading, or a live server."""

import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException


def load_routes():
    speech = types.ModuleType("engine.speech.stt_service")
    for name in ("InvalidAudioError", "ModelLoadingError", "ModelUnavailableError", "TranscriptionError"):
        setattr(speech, name, type(name, (Exception,), {}))
    speech.OfflineSTTService = Mock
    vision = types.ModuleType("engine.vision.service")
    for name in ("capture_screen", "execute_action", "run_ocr", "screenshot_base64"):
        setattr(vision, name, Mock())
    spec = importlib.util.spec_from_file_location("api_routes_under_test", Path(__file__).parents[1] / "engine/api/routes.py")
    routes = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "cv2": types.ModuleType("cv2"),
        "numpy": types.ModuleType("numpy"),
        "engine.speech.stt_service": speech,
        "engine.vision.service": vision,
    }):
        spec.loader.exec_module(routes)
    return routes


class ModeEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_modes_never_change_policy(self):
        routes = load_routes()
        for body in [None, [], {}, {"mode": "typo"}, {"mode": []}, {"mode": {}}]:
            with self.subTest(body=body):
                request = types.SimpleNamespace(json=AsyncMock(return_value=body))
                with self.assertRaises(HTTPException) as caught:
                    await routes.voice_mode_set(request)
                self.assertEqual(caught.exception.status_code, 400)

    async def test_offline_live_request_does_not_stop_local_listener(self):
        routes = load_routes()
        listener = types.SimpleNamespace(enabled=True, stop=Mock())
        live = types.SimpleNamespace(start=AsyncMock())
        pipeline = types.SimpleNamespace(gemini=types.SimpleNamespace(configured=False), live=live)
        request = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(
            pekka_pipeline=pipeline, voice_listener=listener, live_voice=live,
        )))
        with self.assertRaises(HTTPException) as caught:
            await routes.voice_live_start(request)
        self.assertEqual(caught.exception.status_code, 403)
        listener.stop.assert_not_called()
        live.start.assert_not_awaited()
