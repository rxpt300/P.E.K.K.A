"""Listener lifecycle regressions without audio hardware or downloaded models."""

import asyncio
import importlib.util
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest.mock import Mock, patch


def load_listener():
    stt = types.ModuleType("engine.speech.stt_service")
    stt.OfflineSTTService = object
    spec = importlib.util.spec_from_file_location(
        "listener_under_test", Path(__file__).parents[1] / "engine/voice/listener.py"
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"engine.speech.stt_service": stt}):
        spec.loader.exec_module(module)
    return module


def arm(listener):
    """Activate a generation without opening a real microphone."""
    listener._generation += 1
    listener._stop = threading.Event()
    listener.enabled = True
    listener.state = "listening"
    return listener._generation


class VoiceListenerTests(unittest.TestCase):
    def setUp(self):
        self.module = load_listener()
        self.stt = types.SimpleNamespace(ready=True, transcribe_pcm=Mock())
        self.callback = Mock(return_value={"response_text": "Opened."})
        self.listener = self.module.VoiceListener(self.stt, self.callback)
        self.generation = arm(self.listener)

    def test_silence_returns_idle_and_releases_capture(self):
        self.listener._on_wake(self.generation)
        with patch.object(self.module, "record_utterance", return_value=None):
            self.listener._listen_utterance(self.listener._stop, None, self.generation)
        self.assertEqual(self.listener.event["phase"], "idle")
        self.assertEqual(self.listener.state, "listening")
        self.assertTrue(self.listener.enabled)
        self.assertFalse(self.listener._busy.locked())

    def test_empty_transcript_returns_idle(self):
        self.listener._on_wake(self.generation)
        self.stt.transcribe_pcm.return_value = types.SimpleNamespace(text="")
        with patch.object(self.module, "record_utterance", return_value=b"pcm"):
            self.listener._listen_utterance(self.listener._stop, None, self.generation)
        self.assertEqual(self.listener.event["phase"], "idle")
        self.assertFalse(self.listener._busy.locked())
        self.callback.assert_not_called()

    def test_capture_error_releases_capture_and_publishes_error(self):
        self.listener._on_wake(self.generation)
        with patch.object(self.module, "record_utterance", side_effect=RuntimeError("device unplugged")):
            self.listener._listen_utterance(self.listener._stop, None, self.generation)
        self.assertEqual(self.listener.event["phase"], "error")
        self.assertEqual(self.listener.event["error"], "device unplugged")
        self.assertFalse(self.listener._busy.locked())

    def test_stop_during_stt_drops_recognized_command_and_events(self):
        entered, release = threading.Event(), threading.Event()

        def transcribe(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return types.SimpleNamespace(text="Pekka open notepad")

        self.stt.transcribe_pcm.side_effect = transcribe
        worker = threading.Thread(target=self.listener._consider, args=(b"pcm", self.generation))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.listener.stop()
            stopped_event = dict(self.listener.event)
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.callback.assert_not_called()
        self.assertEqual(self.listener.event, stopped_event)
        self.assertEqual(self.listener.state, "idle")

    def test_capture_finishing_after_stop_never_transcribes(self):
        self.listener._on_wake(self.generation)

        def stopped_capture(*args, **kwargs):
            self.listener.stop()
            return b"pcm"

        with patch.object(self.module, "record_utterance", side_effect=stopped_capture):
            self.listener._listen_utterance(self.listener._stop, None, self.generation)
        self.stt.transcribe_pcm.assert_not_called()
        self.callback.assert_not_called()
        self.assertEqual(self.listener.event["phase"], "idle")

    def test_start_uses_new_stop_event_and_old_event_stays_set(self):
        self.listener.enabled = False
        with patch.object(self.listener, "_wake_loop", side_effect=lambda stop, *_: stop.wait(2)):
            self.listener.start()
            old_stop = self.listener._stop
            self.assertFalse(self.listener.stop()["thread_alive"])
            self.listener.start()
            try:
                self.assertIsNot(self.listener._stop, old_stop)
                self.assertTrue(old_stop.is_set())
                self.assertFalse(self.listener._stop.is_set())
            finally:
                self.listener.stop()

    def test_start_does_not_claim_success_while_old_mic_thread_is_alive(self):
        self.listener.enabled = False
        self.listener._thread = types.SimpleNamespace(is_alive=lambda: True)
        result = self.listener.start()
        self.assertFalse(result["enabled"])
        self.assertTrue(result["thread_alive"])
        self.assertEqual(result["state"], "stopping")
        self.assertIn("still stopping", result["last_error"])

    def test_missing_audio_module_disables_listener(self):
        with patch.dict(sys.modules, {"sounddevice": None}):
            self.listener._run_wake_loop(self.listener._stop, self.generation, threading.Event())
        self.assertFalse(self.listener.enabled)
        self.assertEqual(self.listener.state, "error")
        self.assertEqual(self.listener.event["phase"], "error")

    def test_current_synchronous_turn_still_completes(self):
        self.stt.transcribe_pcm.return_value = types.SimpleNamespace(text="Pekka open notepad")
        self.listener._consider(b"pcm", self.generation)
        self.callback.assert_called_once_with("open notepad")
        self.assertEqual(self.listener.event["phase"], "success")
        self.assertFalse(self.listener._busy.locked())

    def test_background_stt_does_not_overwrite_an_active_wake_capture(self):
        def transcribe(*args, **kwargs):
            self.listener._on_wake(self.generation)
            return types.SimpleNamespace(text="background conversation")

        self.stt.transcribe_pcm.side_effect = transcribe
        self.listener._consider(b"pcm", self.generation)
        self.assertEqual(self.listener.state, "listening_utterance")
        self.assertEqual(self.listener.event["phase"], "listening")
        self.listener.stop()

    def assert_completed_payload(self, payload, phase):
        self.listener._acquire_busy(self.generation)
        self.listener.complete_turn(payload, generation=self.generation)
        self.assertEqual(self.listener.event["phase"], phase)
        self.assertEqual(self.listener.event["response_text"], payload["response_text"])
        if phase == "error":
            self.assertEqual(self.listener.event["error"], payload["response_text"])
        self.assertFalse(self.listener._busy.locked())

    def test_background_tool_failure_is_error_without_exception(self):
        self.assert_completed_payload({
            "tool_result": {"ok": False, "error": "not found"},
            "response_text": "The target was not found.",
        }, "error")

    def test_background_blocked_action_is_error_without_exception(self):
        self.assert_completed_payload({
            "permission": {"blocked": True, "reason": "denied"},
            "response_text": "This action is blocked.",
        }, "error")

    def test_background_partial_execution_remains_error(self):
        self.assert_completed_payload({
            "tool_result": {"ok": False, "result": {"steps": [{"success": True}]}},
            "response_text": "Stopped after the first step. Check the current app.",
        }, "error")

    def test_background_pending_approval_preserves_prompt(self):
        self.assert_completed_payload({
            "permission": {"needs_approval": True},
            "tool_result": {"ok": False, "needs_approval": True},
            "response_text": "Say yes to confirm or cancel to abort.",
        }, "success")

    def test_background_fallback_warning_is_not_semantic_failure(self):
        self.assert_completed_payload({
            "errors": ["cloud unavailable; local fallback used"],
            "tool_result": {"ok": True},
            "response_text": "Opened locally.",
        }, "success")


class AsyncVoiceListenerTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_async_completion_cannot_replace_or_unlock_new_generation(self):
        module = load_listener()
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        listener = module.VoiceListener(types.SimpleNamespace(ready=True))

        async def run_turn(text):
            entered.set()
            await release.wait()
            listener.complete_turn({"response_text": "Old response"})
            finished.set()

        listener.on_transcript = run_turn
        listener._loop = asyncio.get_running_loop()
        generation = arm(listener)
        listener._acquire_busy(generation)
        listener._dispatch("open notepad", generation)
        await asyncio.wait_for(entered.wait(), 2)
        listener.stop()
        new_generation = arm(listener)
        listener._acquire_busy(new_generation)
        current_event = dict(listener.event)
        release.set()
        await asyncio.wait_for(finished.wait(), 2)
        self.assertEqual(listener.event, current_event)
        self.assertTrue(listener._busy.locked())
        listener.stop()

    async def test_queued_coroutine_is_not_started_after_stop(self):
        module = load_listener()
        called = []

        async def run_turn(text):
            called.append(text)

        listener = module.VoiceListener(types.SimpleNamespace(ready=True), run_turn)
        listener._loop = asyncio.get_running_loop()
        generation = arm(listener)
        listener._acquire_busy(generation)
        listener._dispatch("open notepad", generation)
        listener.stop()
        # Drain callbacks scheduled with run_coroutine_threadsafe, without sleeps.
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
