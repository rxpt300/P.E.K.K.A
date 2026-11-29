"""Device-independent approval and cloud replay regressions."""

import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

# Pipeline tests inject a tool executor; do not import desktop drivers here.
vision = types.ModuleType("engine.vision.service")
for name in ("capture_screen_array", "execute_action", "run_ocr", "screenshot_base64"):
    setattr(vision, name, Mock())
with patch.dict(sys.modules, {"engine.vision.service": vision}):
    from engine.voice.pipeline import PekkaPipeline, _response_from_tool
from engine.voice.gemini_llm import GeminiUnavailable
from engine.voice.intent import Intent, is_approval_phrase


class PipelineSafetyTests(unittest.IsolatedAsyncioTestCase):
    def pipeline(self, gemini=None):
        return PekkaPipeline(
            stt=Mock(), llm=None,
            gemini=gemini or types.SimpleNamespace(configured=False),
            tts=Mock(), tools=types.SimpleNamespace(execute=AsyncMock(return_value={"ok": True})),
        )

    def pending(self, pipeline):
        pipeline._pending_intent = Intent(
            intent="tool", tool={"name": "pekka_act", "args": {"action": "type", "text": "hello"}},
            requires_approval=True,
        )

    async def test_unambiguous_approval_executes_pending_action(self):
        pipeline = self.pipeline()
        self.pending(pipeline)
        await pipeline.run(transcript="Yes, go ahead")
        pipeline.tools.execute.assert_awaited_once()
        self.assertIsNone(pipeline.pending_summary())

    async def test_ambiguous_approval_does_not_execute(self):
        pipeline = self.pipeline()
        self.pending(pipeline)
        await pipeline.run(transcript="yes, no, do not do that")
        pipeline.tools.execute.assert_not_awaited()
        self.assertIsNone(pipeline.pending_summary())

    async def test_unrelated_turn_disarms_stale_approval(self):
        pipeline = self.pipeline()
        self.pending(pipeline)
        await pipeline.run(transcript="hello")
        await pipeline.run(transcript="yes")
        pipeline.tools.execute.assert_not_awaited()
        self.assertIsNone(pipeline.pending_summary())

    async def test_cloud_failure_after_tool_does_not_replay_locally(self):
        class FailingCloud:
            configured = True

            async def run_turn(self, **kwargs):
                await kwargs["execute_tool"]("open_app", {"name": "notepad"})
                raise GeminiUnavailable("connection lost after tool")

        pipeline = self.pipeline(FailingCloud())
        result = await pipeline.run(transcript="open notepad")
        pipeline.tools.execute.assert_awaited_once()
        self.assertFalse(result.tool_result["ok"])
        self.assertIn("Check the current app", result.response_text)

    async def test_cloud_failure_before_tools_can_fall_back(self):
        cloud = types.SimpleNamespace(configured=True, run_turn=AsyncMock(side_effect=GeminiUnavailable("offline")))
        pipeline = self.pipeline(cloud)
        await pipeline.run(transcript="open notepad")
        pipeline.tools.execute.assert_awaited_once()

    def test_approval_rejects_suffix_commands(self):
        self.assertTrue(is_approval_phrase("Yes, go ahead."))
        self.assertFalse(is_approval_phrase("yes but cancel"))
        self.assertFalse(is_approval_phrase("go ahead and send everything"))

    def test_nested_tool_failure_keeps_real_reason(self):
        response = _response_from_tool({"ok": False, "result": {"success": False, "message": "Window not found"}})
        self.assertIn("Window not found", response)
