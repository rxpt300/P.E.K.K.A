"""Local API authentication and action permission boundary regressions."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import httpx

from engine.api.security import (
    ALLOWED_ORIGINS,
    LocalControlMiddleware,
    MIN_CONTROL_TOKEN_LENGTH,
    is_loopback_bind_host,
    load_control_token,
)


TOKEN = "a" * MIN_CONTROL_TOKEN_LENGTH


def security_app(token: str | None = TOKEN):
    app = FastAPI()
    calls = {"count": 0}
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(ALLOWED_ORIGINS),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.add_middleware(LocalControlMiddleware, control_token=token)

    @app.get("/health")
    async def health():
        return {"auth_required": True}

    @app.post("/api/tool")
    async def tool():
        calls["count"] += 1
        return {"executed": True}

    return app, calls


async def request(app, method: str, path: str, *, headers: dict[str, str] | None = None, client=("127.0.0.1", 50001)):
    transport = httpx.ASGITransport(app=app, client=client)
    request_headers = {"host": "127.0.0.1:8000", **(headers or {})}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client_session:
        return await client_session.request(method, path, headers=request_headers)


def load_routes():
    speech = types.ModuleType("engine.speech.stt_service")
    for name in ("InvalidAudioError", "ModelLoadingError", "ModelUnavailableError", "TranscriptionError"):
        setattr(speech, name, type(name, (Exception,), {}))
    speech.OfflineSTTService = Mock
    vision = types.ModuleType("engine.vision.service")
    for name in ("capture_screen", "execute_action", "run_ocr", "screenshot_base64"):
        setattr(vision, name, Mock())
    spec = importlib.util.spec_from_file_location("api_routes_security_test", Path(__file__).parents[1] / "engine/api/routes.py")
    routes = importlib.util.module_from_spec(spec)
    cv2 = types.ModuleType("cv2")
    np = types.ModuleType("numpy")
    with patch.dict(sys.modules, {
        "cv2": cv2,
        "numpy": np,
        "engine.speech.stt_service": speech,
        "engine.vision.service": vision,
    }):
        spec.loader.exec_module(routes)
    return routes


class LocalControlMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_and_wrong_token_never_reach_api_handler(self):
        app, calls = security_app()
        missing = await request(app, "POST", "/api/tool")
        wrong = await request(app, "POST", "/api/tool", headers={"Authorization": "Bearer " + "b" * len(TOKEN)})
        whitespace = await request(app, "POST", "/api/tool", headers={"Authorization": f"Bearer {TOKEN[:16]} {TOKEN[16:]}"})

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(whitespace.status_code, 401)
        self.assertEqual(calls["count"], 0)

    async def test_valid_token_allows_api_handler(self):
        app, calls = security_app()
        response = await request(app, "POST", "/api/tool", headers={"Authorization": f"Bearer {TOKEN}"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"executed": True})
        self.assertEqual(calls["count"], 1)

    async def test_allowed_origins_can_read_auth_failures_without_api_execution(self):
        for origin in ALLOWED_ORIGINS:
            for token, expected_status in ((TOKEN, 401), (None, 503)):
                with self.subTest(origin=origin, status=expected_status):
                    app, calls = security_app(token=token)
                    response = await request(app, "POST", "/api/tool", headers={"Origin": origin})
                    self.assertEqual(response.status_code, expected_status)
                    self.assertEqual(response.headers["access-control-allow-origin"], origin)
                    self.assertEqual(response.headers["vary"], "Origin")
                    self.assertNotIn("access-control-allow-credentials", response.headers)
                    self.assertEqual(calls["count"], 0)

    async def test_forbidden_origin_host_and_peer_never_receive_cors_grants(self):
        app, calls = security_app()
        for headers, client in (
            ({"Origin": "https://evil.example"}, ("127.0.0.1", 50001)),
            ({"Origin": "http://localhost:3000", "host": "evil.example"}, ("127.0.0.1", 50001)),
            ({"Origin": "http://localhost:3000"}, ("192.168.1.5", 50001)),
        ):
            response = await request(app, "POST", "/api/tool", headers=headers, client=client)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("access-control-allow-origin", response.headers)
        self.assertEqual(calls["count"], 0)

    async def test_unconfigured_or_short_token_fails_closed(self):
        self.assertIsNone(load_control_token({}))
        self.assertIsNone(load_control_token({"PEKKA_CONTROL_TOKEN": "short"}))
        self.assertIsNone(load_control_token({"PEKKA_CONTROL_TOKEN": TOKEN[:16] + " " + TOKEN[17:]}))
        app, calls = security_app(token=None)
        response = await request(app, "POST", "/api/tool", headers={"Authorization": f"Bearer {TOKEN}"})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(calls["count"], 0)

    def test_server_binding_rejects_network_addresses(self):
        self.assertTrue(is_loopback_bind_host("127.0.0.1"))
        self.assertTrue(is_loopback_bind_host("::1"))
        self.assertTrue(is_loopback_bind_host("localhost"))
        self.assertFalse(is_loopback_bind_host("0.0.0.0"))
        self.assertFalse(is_loopback_bind_host("192.168.1.10"))

    async def test_invalid_origin_host_or_peer_is_rejected_before_auth(self):
        app, calls = security_app()
        valid_auth = {"Authorization": f"Bearer {TOKEN}"}
        bad_origin = await request(app, "POST", "/api/tool", headers={**valid_auth, "Origin": "https://evil.example"})
        bad_host = await request(app, "POST", "/api/tool", headers={**valid_auth, "host": "evil.example"})
        remote_peer = await request(app, "POST", "/api/tool", headers=valid_auth, client=("10.2.3.4", 50001))

        self.assertEqual([bad_origin.status_code, bad_host.status_code, remote_peer.status_code], [403, 403, 403])
        self.assertEqual(calls["count"], 0)

    async def test_public_health_is_still_limited_to_loopback(self):
        app, _ = security_app(token=None)
        local = await request(app, "GET", "/health")
        remote = await request(app, "GET", "/health", client=("192.168.1.50", 50001))

        self.assertEqual(local.status_code, 200)
        self.assertEqual(local.json(), {"auth_required": True})
        self.assertEqual(remote.status_code, 403)

    async def test_preflight_is_local_only_and_never_reflects_unknown_origins(self):
        app, _ = security_app()
        preflight_headers = {
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        }
        allowed = await request(app, "OPTIONS", "/api/tool", headers=preflight_headers)
        bad_host = await request(app, "OPTIONS", "/api/tool", headers={**preflight_headers, "host": "evil.example"})
        bad_peer = await request(app, "OPTIONS", "/api/tool", headers=preflight_headers, client=("10.2.3.4", 50001))

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.headers["access-control-allow-origin"], "http://localhost:3000")
        self.assertEqual(bad_host.status_code, 403)
        self.assertEqual(bad_peer.status_code, 403)


class ActPermissionRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_keeps_launcher_fields_without_exposing_raw_error(self):
        routes = load_routes()
        speech = types.SimpleNamespace(
            status="unavailable",
            model_name="offline-model",
            ready=False,
            error="C:/private/cache/missing-model.bin",
        )
        request = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(speech_service=speech)))

        response = await routes.get_health(request)

        self.assertEqual(response["model_status"], "unavailable")
        self.assertEqual(response["model"], "offline-model")
        self.assertFalse(response["ready"])
        self.assertTrue(response["auth_required"])
        self.assertEqual(response["error"], "Speech model is unavailable.")
        self.assertNotIn("private", response["error"])

    async def test_act_uses_named_tool_with_approval_forced_off(self):
        routes = load_routes()
        pipeline = types.SimpleNamespace(execute_named_tool=AsyncMock(return_value={"ok": True, "result": {"success": True}}))
        request = types.SimpleNamespace(
            json=AsyncMock(return_value={"action": "click", "approval": True}),
            app=types.SimpleNamespace(state=types.SimpleNamespace(pekka_pipeline=pipeline)),
        )

        response = await routes.act(request)

        self.assertEqual(response, {"success": True})
        pipeline.execute_named_tool.assert_awaited_once_with(
            "pekka_act", {"action": "click"}, approval=False,
        )

    async def test_act_returns_pending_or_blocked_permission_outcome_without_execution(self):
        routes = load_routes()
        for outcome in (
            {"ok": False, "needs_approval": True, "prompt": "Confirm click."},
            {"ok": False, "blocked": True, "error": "Blocked by safety rules."},
        ):
            with self.subTest(outcome=outcome):
                pipeline = types.SimpleNamespace(execute_named_tool=AsyncMock(return_value=outcome))
                request = types.SimpleNamespace(
                    json=AsyncMock(return_value={"action": "click"}),
                    app=types.SimpleNamespace(state=types.SimpleNamespace(pekka_pipeline=pipeline)),
                )

                response = await routes.act(request)

                self.assertEqual(response, outcome)
                pipeline.execute_named_tool.assert_awaited_once_with("pekka_act", {"action": "click"}, approval=False)

    async def test_voice_command_does_not_accept_request_approval_flag(self):
        routes = load_routes()
        result = types.SimpleNamespace(to_dict=Mock(return_value={"ok": True}))
        pipeline = types.SimpleNamespace(run=AsyncMock(return_value=result))
        request = types.SimpleNamespace(
            json=AsyncMock(return_value={"transcript": "yes", "approval": True}),
            app=types.SimpleNamespace(state=types.SimpleNamespace(pekka_pipeline=pipeline)),
        )

        response = await routes.voice_command(request)

        self.assertEqual(response, {"ok": True})
        self.assertFalse(pipeline.run.await_args.kwargs["approval"])


if __name__ == "__main__":
    unittest.main()
