"""Continuous microphone listener for P.E.K.K.A (WakeWord + SpeechGate + record_utterance + STT).

Listens continuously on the default microphone:
  1. openWakeWord (`hey_pekka_v0.1.onnx` if cached) triggers immediate utterance capture.
  2. SpeechGate (`any_speech=True`, Jarvis-style) cuts overheard utterances, transcribes them
     in-memory via `OfflineSTTService.transcribe_pcm`, and wakes whenever "Hey P.E.K.K.A" /
     "P.E.K.K.A" is spoken—even if custom openWakeWord ONNX files aren't installed yet.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from engine.speech.speech_gate import SpeechGate
from engine.speech.stt_service import OfflineSTTService
from engine.speech.transcript import addressed, clean_transcript
from engine.voice.audio_capture import RATE, record_utterance
from engine.voice.wakeword import (
    CHUNK,
    DEFAULT_WAKE_MODEL,
    EMBEDDING,
    FALLBACK_WAKE_MODEL,
    JARVIS_WAKE_MODEL,
    MELSPECTROGRAM,
    WakeWord,
)

logger = logging.getLogger("pekka.listener")


def _default_wake_dir() -> Path:
    local = Path(__file__).resolve().parent.parent / ".cache" / "wakeword"
    jarvis_dl = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JARVIS" / "voice" / "downloads"
    required = (MELSPECTROGRAM, EMBEDDING)
    wake_models = (os.getenv("PEKKA_WAKE_MODEL", DEFAULT_WAKE_MODEL), FALLBACK_WAKE_MODEL, JARVIS_WAKE_MODEL)
    for folder in (local, jarvis_dl):
        if folder.is_dir() and all((folder / name).is_file() for name in required) and any(
            (folder / name).is_file() for name in wake_models
        ):
            return folder
    return local


class VoiceListener:
    """Continuous offline mic listener mirroring `jarvis_agent.voice.Voice`."""

    def __init__(
        self,
        stt: OfflineSTTService,
        on_transcript: Callable[[str], Any] | None = None,
        *,
        wake_dir: Path | None = None,
        wake_name: str = "P.E.K.K.A",
        any_speech: bool = True,
    ) -> None:
        self.stt = stt
        self.on_transcript = on_transcript
        self.wake_dir = wake_dir or _default_wake_dir()
        self.wake_name = wake_name
        self.any_speech = any_speech

        self.enabled = False
        self.state = "idle"
        self.wakeword_active = False
        self.last_transcript: str = ""
        self.last_wake_at: float = 0.0
        self.last_error: str | None = None
        self.event_id = 0
        self.event: dict[str, Any] = {"id": 0, "phase": "idle", "transcript": "", "response_text": "", "error": None}

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._busy = threading.Lock()
        self._hearing = threading.Lock()
        self._quiet_until = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._capture_requested = threading.Event()
        self._generation = 0
        self._lifecycle_lock = threading.RLock()
        self._busy_generation: int | None = None
        self._turn_generation: ContextVar[int | None] = ContextVar("listener_turn_generation", default=None)

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> dict[str, Any]:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                if not self.enabled:
                    self.state = "stopping"
                    self.last_error = "Previous microphone session is still stopping. Please retry shortly."
                return self.status()
            self._loop = loop
            self._generation += 1
            generation = self._generation
            self._stop = stop = threading.Event()
            self._capture_requested = capture_requested = threading.Event()
            self.enabled = True
            self.state = "listening"
            self.last_error = None
            self._publish("idle", transcript="")
            self._thread = threading.Thread(
                target=self._run_wake_loop, args=(stop, generation, capture_requested), daemon=True,
            )
            self._thread.start()
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._stop.set()
            self.enabled = False
            self._generation += 1
            stopped_generation = self._generation
            self.state = "stopping"
            self._capture_requested.clear()
            if self._busy_generation is not None:
                self._release_busy(self._busy_generation)
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lifecycle_lock:
            if self._generation == stopped_generation:
                if thread is None or not thread.is_alive():
                    self._thread = None
                    self.state = "idle"
                self._publish("idle", transcript="")
        return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "state": self.state,
            "wake_name": self.wake_name,
            "any_speech": self.any_speech,
            "wakeword_active": self.wakeword_active,
            "wake_mode": "openwakeword" if self.wakeword_active else "speech_fallback",
            "last_transcript": self.last_transcript,
            "last_wake_at": self.last_wake_at,
            "last_error": self.last_error,
            "event": dict(self.event),
        }

    def _current(self, generation: int) -> bool:
        return self.enabled and generation == self._generation and not self._stop.is_set()

    def _set_state(self, state: str, generation: int) -> None:
        with self._lifecycle_lock:
            if self._current(generation):
                self.state = state

    def _release_busy(self, generation: int) -> None:
        with self._lifecycle_lock:
            if self._busy_generation == generation:
                self._busy_generation = None
                if self._busy.locked():
                    self._busy.release()

    def _acquire_busy(self, generation: int) -> bool:
        with self._lifecycle_lock:
            if not self._current(generation) or not self._busy.acquire(blocking=False):
                return False
            self._busy_generation = generation
            return True

    def _publish(self, phase: str, *, transcript: str = "", response_text: str = "", error: str | None = None,
                 generation: int | None = None) -> None:
        with self._lifecycle_lock:
            if generation is not None and not self._current(generation):
                return
            self.event_id += 1
            self.event = {
                "id": self.event_id,
                "phase": phase,
                "transcript": transcript,
                "response_text": response_text,
                "error": error,
            }

    def complete_turn(self, result: dict[str, Any] | None = None, error: str | None = None,
                      *, generation: int | None = None) -> None:
        """Publish the completed agent response and release the listener for the next wake."""
        generation = self._turn_generation.get() if generation is None else generation
        if generation is None:
            generation = self._generation
        with self._lifecycle_lock:
            if not self._current(generation):
                return
            response = str((result or {}).get("response_text") or "")
            transcript = str((result or {}).get("transcript") or self.last_transcript or "")
            errors = (result or {}).get("errors") or []
            detail = error or ("; ".join(map(str, errors)) if errors else None)
            permission = (result or {}).get("permission") or {}
            tool_result = (result or {}).get("tool_result") or {}
            pending = permission.get("needs_approval") is True or tool_result.get("needs_approval") is True
            failed = permission.get("blocked") is True or (tool_result.get("ok") is False and not pending)
            if failed and not error:
                detail = response or str(tool_result.get("error") or permission.get("reason") or "Voice command failed.")
            self.last_error = detail
            self.state = "listening"
            self._publish("error" if error or failed else "success", transcript=transcript, response_text=response, error=detail,
                          generation=generation)
            self._release_busy(generation)

    def _dispatch(self, text: str, generation: int) -> None:
        if not self._current(generation):
            self._release_busy(generation)
            return
        with self._lifecycle_lock:
            if not self._current(generation):
                return
            self.last_transcript = text
            self.last_wake_at = time.time()
            self.state = "processing"
            self._publish("processing", transcript=text, generation=generation)
        if self.on_transcript is None:
            self.complete_turn({"transcript": text, "response_text": text}, generation=generation)
            return
        res = self.on_transcript(text)
        if not self._current(generation):
            if asyncio.iscoroutine(res):
                res.close()
            return
        if asyncio.iscoroutine(res) and self._loop is not None:
            async def run_current_turn() -> None:
                token = self._turn_generation.set(generation)
                try:
                    if self._current(generation):
                        await res
                    else:
                        res.close()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Voice command pipeline failed")
                    self.complete_turn(error=str(exc))
                finally:
                    self._turn_generation.reset(token)

            asyncio.run_coroutine_threadsafe(run_current_turn(), self._loop)
        elif asyncio.iscoroutine(res):
            res.close()
            self.complete_turn(error="Voice command event loop is unavailable.", generation=generation)
        elif res is not None:
            self.complete_turn(res if isinstance(res, dict) else {"transcript": text, "response_text": str(res)},
                               generation=generation)
        else:
            self.complete_turn({"transcript": text, "response_text": ""}, generation=generation)

    def _run_wake_loop(self, stop: threading.Event, generation: int, capture_requested: threading.Event) -> None:
        try:
            self._wake_loop(stop, generation, capture_requested)
        finally:
            with self._lifecycle_lock:
                if generation == self._generation:
                    self.enabled = False
                    self.state = "error" if self.last_error else "idle"

    def _wake_loop(self, stop: threading.Event, generation: int, capture_requested: threading.Event) -> None:
        try:
            import sounddevice as sd
        except Exception as exc:  # noqa: BLE001
            if self._current(generation):
                self.last_error = str(exc)
                self._set_state("error", generation)
                self._publish("error", error=f"Audio input unavailable: {exc}", generation=generation)
                logger.exception("Audio input module unavailable")
            return

        detector: WakeWord | None = None
        if self.wake_dir.is_dir():
            try:
                detector = WakeWord(self.wake_dir)
                self.wakeword_active = True
                logger.info("openWakeWord active from %s", self.wake_dir)
            except Exception as exc:  # noqa: BLE001
                self.wakeword_active = False
                logger.info("WakeWord ONNX not loaded (%s); using SpeechGate + 'Hey %s' check", exc, self.wake_name)

        gate = SpeechGate()
        self._set_state("listening", generation)
        logger.info("Continuous listening started (wake_name=%s, any_speech=%s)", self.wake_name, self.any_speech)
        while not stop.is_set():
            try:
                if not self._current(generation):
                    return
                with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=CHUNK) as mic:
                    if self.state == "error":
                        self.state = "listening"
                        self.last_error = None
                        self._publish("idle", transcript="", generation=generation)
                    while not stop.is_set():
                        if capture_requested.is_set():
                            capture_requested.clear()
                            self._listen_utterance(stop, mic, generation)
                            continue
                        data, _ = mic.read(CHUNK)
                        chunk = bytes(data)
                        now = time.monotonic()
                        if self._busy.locked() or now < self._quiet_until:
                            if detector is not None:
                                detector.reset()
                            gate.reset()
                            continue
                        if detector is not None:
                            score = detector.heard(chunk)
                            if score is not None:
                                logger.info("Wake word heard (%.2f)", score)
                                gate.reset()
                                self._quiet_until = now + 3.0
                                self._on_wake(generation)
                                continue
                        if not self.any_speech or self._hearing.locked():
                            continue
                        pcm = gate.feed(chunk)
                        if pcm:
                            threading.Thread(target=self._consider, args=(pcm, generation), daemon=True).start()
            except Exception as exc:  # noqa: BLE001
                if not self._current(generation):
                    return
                self.last_error = str(exc)
                self.state = "error"
                logger.warning("Microphone unavailable (%s); retrying in 3s", exc)
                self._publish("error", error=str(exc), generation=generation)
                stop.wait(3)

    def _consider(self, pcm: bytes, generation: int | None = None) -> None:
        generation = self._generation if generation is None else generation
        if not self._current(generation) or not self._hearing.acquire(blocking=False):
            return
        try:
            if not self.stt.ready:
                return
            self._set_state("transcribing", generation)
            res = self.stt.transcribe_pcm(pcm, strip_name=False)
            if not self._current(generation):
                return
            raw = res.text
            if raw:
                logger.debug("SpeechGate heard: %r", raw)
            if not raw or not addressed(raw, wake_name=self.wake_name):
                if not self._busy.locked():
                    self._set_state("listening", generation)
                return
            if self._busy.locked():
                return
            logger.info("Woken by speech naming %s: %s", self.wake_name, raw)
            self._quiet_until = time.monotonic() + 3.0
            request = clean_transcript(raw, strip_name=True, wake_name=self.wake_name)
            if len(request.split()) >= 2:
                if not self._acquire_busy(generation):
                    self._set_state("listening", generation)
                    return
                self._dispatch(request, generation)
            else:
                self._on_wake(generation)
        except Exception as exc:  # noqa: BLE001
            if self._current(generation):
                self.last_error = str(exc)
                logger.exception("SpeechGate consideration failed")
                self._set_state("listening", generation)
                self._publish("error", error=str(exc), generation=generation)
                self._release_busy(generation)
        finally:
            self._hearing.release()

    def _on_wake(self, generation: int) -> None:
        with self._lifecycle_lock:
            if not self._acquire_busy(generation):
                return
            self.last_transcript = "Listening..."
            self.last_wake_at = time.time()
            self.state = "listening_utterance"
            self._publish("listening", transcript="Listening...", generation=generation)
            self._capture_requested.set()

    def _listen_utterance(self, stop: threading.Event, stream: Any | None, generation: int | None = None) -> None:
        generation = self._generation if generation is None else generation
        try:
            if not self._current(generation):
                return
            self._set_state("listening_utterance", generation)
            pcm = record_utterance(stop, stream=stream, block=CHUNK)
            if not self._current(generation):
                return
            if not pcm:
                self._set_state("listening", generation)
                self._publish("idle", transcript="", generation=generation)
                self._release_busy(generation)
                return
            self._set_state("transcribing", generation)
            self._publish("transcribing", transcript="Transcribing...", generation=generation)
            res = self.stt.transcribe_pcm(pcm, strip_name=True)
            if not self._current(generation):
                return
            if res.text:
                self._dispatch(res.text, generation)
            else:
                self._set_state("listening", generation)
                self._publish("idle", transcript="", generation=generation)
                self._release_busy(generation)
        except Exception as exc:  # noqa: BLE001
            if self._current(generation):
                self.last_error = str(exc)
                logger.exception("Utterance capture failed")
                self._set_state("listening", generation)
                self._publish("error", error=str(exc), generation=generation)
            self._release_busy(generation)
        finally:
            if not self._busy.locked():
                self._set_state("listening", generation)
