"use client";

import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { useVoiceRecorder } from "@/hooks/useVoiceRecorder";
import {
  checkBackendHealth,
  getVoiceStatus,
  runVoiceAgentBlob,
  startVoiceListener,
  stopVoiceListener,
} from "@/lib/speechApi";

export const PEKKA_STATES = Object.freeze({
  SLEEPING: "SLEEPING",
  LISTENING: "LISTENING",
  EXECUTING: "EXECUTING",
  SUCCESS: "SUCCESS",
  ERROR: "ERROR",
});

export const SUCCESS_HOLD_MS = 2400;

const INITIAL_STATE = {
  status: PEKKA_STATES.SLEEPING,
  transcript: "",
  executionStatus: "",
  errorMessage: "",
  isStartingMic: false,
  sessionId: 0,
};

function pekkaReducer(state, action) {
  switch (action.type) {
    case "ACTIVATE": {
      if (state.status !== PEKKA_STATES.SLEEPING) return state;
      return {
        ...state,
        status: PEKKA_STATES.LISTENING,
        transcript: "",
        executionStatus: "",
        errorMessage: "",
        isStartingMic: true,
        sessionId: action.sessionId,
      };
    }
    case "MIC_READY": {
      if (
        state.status !== PEKKA_STATES.LISTENING ||
        action.sessionId !== state.sessionId
      ) {
        return state;
      }
      return {
        ...state,
        isStartingMic: false,
      };
    }
    case "SET_TRANSCRIPT": {
      if (
        state.status !== PEKKA_STATES.LISTENING ||
        action.sessionId !== state.sessionId
      ) {
        return state;
      }
      return {
        ...state,
        transcript: action.transcript,
      };
    }
    case "START_EXECUTING": {
      if (
        (state.status !== PEKKA_STATES.LISTENING &&
          state.status !== PEKKA_STATES.EXECUTING &&
          state.status !== PEKKA_STATES.ERROR) ||
        action.sessionId !== state.sessionId
      ) {
        return state;
      }
      return {
        ...state,
        status: PEKKA_STATES.EXECUTING,
        isStartingMic: false,
        errorMessage: "",
        executionStatus: action.executionStatus || "Transcribing...",
      };
    }
    case "MARK_SUCCESS": {
      if (
        state.status !== PEKKA_STATES.EXECUTING ||
        action.sessionId !== state.sessionId
      ) {
        return state;
      }
      return {
        ...state,
        status: PEKKA_STATES.SUCCESS,
        transcript: action.transcript ?? state.transcript,
        executionStatus: "",
        errorMessage: "",
      };
    }
    case "SET_ERROR": {
      if (
        state.status === PEKKA_STATES.SLEEPING ||
        action.sessionId !== state.sessionId
      ) {
        return state;
      }
      return {
        ...state,
        status: PEKKA_STATES.ERROR,
        isStartingMic: false,
        executionStatus: "",
        errorMessage: action.message || "Speech recognition failed.",
      };
    }
    case "WAKE_RESULT": {
      if (state.status !== PEKKA_STATES.SLEEPING) return state;
      return {
        ...state,
        status: PEKKA_STATES.SUCCESS,
        transcript: action.transcript || "",
        executionStatus: "",
        errorMessage: "",
        isStartingMic: false,
        sessionId: action.sessionId,
      };
    }
    case "LISTENER_UPDATE": {
      const event = action.event || {};
      if (event.phase === "listening") {
        return { ...state, status: PEKKA_STATES.LISTENING, transcript: event.transcript || "Listening...", executionStatus: "", errorMessage: "", isStartingMic: false, sessionId: action.sessionId };
      }
      if (event.phase === "transcribing" || event.phase === "processing") {
        return { ...state, status: PEKKA_STATES.EXECUTING, transcript: event.transcript || state.transcript, executionStatus: event.phase === "transcribing" ? "Transcribing..." : "Understanding and acting...", errorMessage: "", isStartingMic: false, sessionId: action.sessionId };
      }
      if (event.phase === "success") {
        return { ...state, status: PEKKA_STATES.SUCCESS, transcript: event.response_text || event.transcript || "Done.", executionStatus: "", errorMessage: "", isStartingMic: false, sessionId: action.sessionId };
      }
      if (event.phase === "error") {
        return { ...state, status: PEKKA_STATES.ERROR, transcript: event.transcript || state.transcript, executionStatus: "", errorMessage: event.error || "Voice command failed.", isStartingMic: false, sessionId: action.sessionId };
      }
      if (event.phase === "idle") {
        return { ...state, status: PEKKA_STATES.SLEEPING, transcript: "", executionStatus: "", errorMessage: "", isStartingMic: false };
      }
      return state;
    }
    case "SLEEP": {
      if (state.status === PEKKA_STATES.SLEEPING) return state;
      return {
        ...state,
        status: PEKKA_STATES.SLEEPING,
        transcript: "",
        executionStatus: "",
        errorMessage: "",
        isStartingMic: false,
      };
    }
    default:
      return state;
  }
}

/**
 * Controlled state machine for the PEKKA pill, local mic capture, and optional
 * FastAPI background listening.
 */
export function usePekkaState({
  successHoldMs = SUCCESS_HOLD_MS,
  onStateChange,
  onTranscript,
} = {}) {
  const [state, dispatch] = useReducer(pekkaReducer, INITIAL_STATE);
  const [backendHealth, setBackendHealth] = useState({
    reachable: true,
    ready: false,
    modelStatus: "loading",
    model: null,
    error: null,
  });
  const [voiceDiagnostics, setVoiceDiagnostics] = useState(null);
  const [hasRetryBlob, setHasRetryBlob] = useState(false);

  const timersRef = useRef(new Set());
  const activeSessionIdRef = useRef(0);
  const statusRef = useRef(state.status);
  const isStartingMicRef = useRef(false);
  const isSubmittingRef = useRef(false);
  const lastAudioBlobRef = useRef(null);
  const requestAbortRef = useRef(null);
  const healthPollTimerRef = useRef(null);
  const isMountedRef = useRef(true);
  const onTranscriptRef = useRef(onTranscript);
  const lastListenerEventIdRef = useRef(null);
  const manualSessionRef = useRef(false);
  const listenerSessionRef = useRef(false);
  const statusPollActiveRef = useRef(false);
  const voiceDiagnosticsKeyRef = useRef("");
  const listenerLeaseRef = useRef(null);
  const listenerRestoreRef = useRef(null);
  const activationInFlightRef = useRef(false);

  const restoreVoiceListener = useCallback((lease = listenerLeaseRef.current, knownStatus = null) => {
    if (!lease || lease.restored) return;
    lease.restoreRequested = true;
    if (lease.stopPending || listenerRestoreRef.current) return;
    const pending = (async () => {
      const voiceStatus = knownStatus || await getVoiceStatus();
      if (!isMountedRef.current || listenerLeaseRef.current !== lease) return;
      const listener = voiceStatus?.listener;
      if (!listener || voiceStatus.live?.active || typeof listener.enabled !== "boolean") {
        lease.waitingForRelease = true;
        return;
      }
      if (!listener.enabled) {
        if (listener.thread_alive !== false) {
          lease.waitingForRelease = true;
          return;
        }
        lease.paused = true;
        lease.waitingForRelease = false;
        if (lease.wasEnabled) await startVoiceListener();
      }
      // Either the original listener is already enabled or its verified pause
      // was restored. Keep the obligation until one of those is confirmed.
      lease.restored = true;
      if (listenerLeaseRef.current === lease) listenerLeaseRef.current = null;
    })()
      .catch((error) => {
        lease.waitingForRelease = false;
        if (!isMountedRef.current || manualSessionRef.current) return;
        const sessionId = ++activeSessionIdRef.current;
        dispatch({ type: "LISTENER_UPDATE", sessionId, event: {
          phase: "error", error: error?.message || "Could not resume Pekka listening.",
        } });
      })
      .finally(() => {
        if (listenerRestoreRef.current === pending) listenerRestoreRef.current = null;
      });
    listenerRestoreRef.current = pending;
  }, []);

  useEffect(() => {
    if (!backendHealth.ready) return undefined;
    let active = true;
    const timer = window.setInterval(async () => {
      if (!active || statusPollActiveRef.current) return;
      statusPollActiveRef.current = true;
      const vs = await getVoiceStatus();
      const listener = vs?.listener;
      if (active && vs) {
        const lease = listenerLeaseRef.current;
        if (!manualSessionRef.current && !activationInFlightRef.current &&
            lease?.restoreRequested && lease.waitingForRelease) {
          restoreVoiceListener(lease, vs);
        }
        const diagnosticsKey = JSON.stringify({
          listener: vs.listener && {
            enabled: vs.listener.enabled,
            state: vs.listener.state,
            wake_mode: vs.listener.wake_mode,
            last_error: vs.listener.last_error,
            event: vs.listener.event,
          },
          llm: vs.llm,
          gemini: vs.gemini,
          mode: vs.mode,
          live: vs.live,
          tts: vs.tts,
        });
        if (voiceDiagnosticsKeyRef.current !== diagnosticsKey) {
          voiceDiagnosticsKeyRef.current = diagnosticsKey;
          setVoiceDiagnostics(vs);
        }
      }
      if (active && listener) {
        const event = listener.event;
        const eventId = Number(event?.id || 0);
        if (lastListenerEventIdRef.current === null) {
          lastListenerEventIdRef.current = eventId;
        } else if (eventId !== lastListenerEventIdRef.current) {
          lastListenerEventIdRef.current = eventId;
          // Listener work stopped for a manual turn must not replace that turn's
          // state, even if an old HTTP poll arrives after the handoff.
          if (manualSessionRef.current) {
            statusPollActiveRef.current = false;
            return;
          }
          const armedOnly = !vs.live?.active && event.phase === "listening" && listener.state !== "listening_utterance";
          const currentEvent = armedOnly ? { ...event, phase: "idle" } : event;
          listenerSessionRef.current = Boolean(
            (listener.enabled || vs.live?.active) &&
            ["listening", "transcribing", "processing"].includes(currentEvent.phase)
          );
          const targetSessionId = activeSessionIdRef.current + 1;
          activeSessionIdRef.current = targetSessionId;
          dispatch({ type: "LISTENER_UPDATE", sessionId: targetSessionId, event: currentEvent });
          if (currentEvent.phase === "success") {
            manualSessionRef.current = false;
            window.setTimeout(() => {
              if (activeSessionIdRef.current !== targetSessionId) return;
              dispatch({ type: "SLEEP" });
              listenerSessionRef.current = false;
            }, successHoldMs);
          }
        }
      }
      statusPollActiveRef.current = false;
    }, 350);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [backendHealth.ready, restoreVoiceListener, successHoldMs]);

  useEffect(() => {
    onTranscriptRef.current = onTranscript;
  }, [onTranscript]);

  useEffect(() => {
    statusRef.current = state.status;
    onStateChange?.(state.status);
  }, [state.status, onStateChange]);

  const handleRecorderError = useCallback((message) => {
    if (statusRef.current !== PEKKA_STATES.LISTENING) return;
    isStartingMicRef.current = false;
    dispatch({
      type: "SET_ERROR",
      sessionId: activeSessionIdRef.current,
      message,
    });
  }, []);

  const { audioLevels, startRecording, stopRecording, cleanupAudioResources } =
    useVoiceRecorder({
      onUnexpectedError: handleRecorderError,
    });

  const clearAllTimers = useCallback(() => {
    timersRef.current.forEach((timerId) => {
      window.clearTimeout(timerId);
    });
    timersRef.current.clear();
  }, []);

  const scheduleTimer = useCallback((fn, delayMs) => {
    const timerId = window.setTimeout(() => {
      timersRef.current.delete(timerId);
      fn();
    }, delayMs);
    timersRef.current.add(timerId);
    return timerId;
  }, []);

  const scheduleHealthPoll = useCallback((delayMs) => {
    if (healthPollTimerRef.current !== null) {
      window.clearTimeout(healthPollTimerRef.current);
    }

    const scheduleNext = (nextDelayMs) => {
      healthPollTimerRef.current = window.setTimeout(async () => {
        healthPollTimerRef.current = null;
        const health = await checkBackendHealth();
        if (!isMountedRef.current) return;
        setBackendHealth(health);
        if (!health.ready) {
          scheduleNext(health.reachable ? 2000 : 5000);
        }
      }, nextDelayMs);
    };

    scheduleNext(delayMs);
  }, []);

  useEffect(() => {
    isMountedRef.current = true;

    async function initHealthCheck() {
      const health = await checkBackendHealth();
      if (!isMountedRef.current) return;
      setBackendHealth(health);
      if (!health.ready) {
        scheduleHealthPoll(health.reachable ? 2000 : 5000);
      }
    }

    initHealthCheck();

    return () => {
      isMountedRef.current = false;
      activeSessionIdRef.current += 1;
      clearAllTimers();
      requestAbortRef.current?.abort();
      if (healthPollTimerRef.current !== null) {
        window.clearTimeout(healthPollTimerRef.current);
        healthPollTimerRef.current = null;
      }
    };
  }, [clearAllTimers, scheduleHealthPoll]);

  const scheduleSuccessHold = useCallback(
    (targetSessionId) => {
      scheduleTimer(() => {
        if (activeSessionIdRef.current !== targetSessionId) return;
        dispatch({ type: "SLEEP" });
        manualSessionRef.current = false;
        restoreVoiceListener();
      }, successHoldMs);
    },
    [restoreVoiceListener, scheduleTimer, successHoldMs]
  );

  const submitAudioForTranscription = useCallback(
    async (audioBlob, targetSessionId) => {
      if (!audioBlob || audioBlob.size === 0) {
        lastAudioBlobRef.current = null;
        setHasRetryBlob(false);
        dispatch({
          type: "SET_ERROR",
          sessionId: targetSessionId,
          message: "No audio captured. Try speaking again.",
        });
        return;
      }

      // Once sent to the agent, the recording may have caused side effects even
      // if the response is lost. Do not retain it as an action replay button.
      lastAudioBlobRef.current = null;
      setHasRetryBlob(false);
      dispatch({
        type: "START_EXECUTING",
        sessionId: targetSessionId,
        executionStatus: "Transcribing...",
      });

      requestAbortRef.current?.abort();
      const controller = new AbortController();
      requestAbortRef.current = controller;

      try {
        const result = await runVoiceAgentBlob(audioBlob, {
          signal: controller.signal,
        });

        if (
          controller.signal.aborted ||
          activeSessionIdRef.current !== targetSessionId
        ) {
          return;
        }

        lastAudioBlobRef.current = null;
        setHasRetryBlob(false);
        setBackendHealth((prev) => ({
          ...prev,
          reachable: true,
          ready: true,
          modelStatus: "ready",
          error: null,
        }));

        const finalText = result.responseText || result.text || "No speech detected.";
        if (result.success === false) {
          dispatch({
            type: "SET_ERROR",
            sessionId: targetSessionId,
            message: result.responseText || result.toolResult?.error || result.permission?.reason || "Voice command failed.",
          });
          return;
        }
        dispatch({
          type: "MARK_SUCCESS",
          sessionId: targetSessionId,
          transcript: finalText,
        });
        onTranscriptRef.current?.(result);
        scheduleSuccessHold(targetSessionId);
      } catch (error) {
        if (
          controller.signal.aborted ||
          activeSessionIdRef.current !== targetSessionId
        ) {
          return;
        }
        scheduleHealthPoll(200);
        dispatch({
          type: "SET_ERROR",
          sessionId: targetSessionId,
          message: error?.message || "Failed to transcribe recording.",
        });
      } finally {
        if (requestAbortRef.current === controller) {
          requestAbortRef.current = null;
        }
      }
    },
    [scheduleHealthPoll, scheduleSuccessHold]
  );

  const activate = useCallback(async () => {
    if (
      statusRef.current !== PEKKA_STATES.SLEEPING ||
      isStartingMicRef.current ||
      isSubmittingRef.current ||
      activationInFlightRef.current
    ) {
      return;
    }

    clearAllTimers();
    isStartingMicRef.current = true;
    activationInFlightRef.current = true;
    lastAudioBlobRef.current = null;
    setHasRetryBlob(false);

    const targetSessionId = activeSessionIdRef.current + 1;
    activeSessionIdRef.current = targetSessionId;
    dispatch({ type: "ACTIVATE", sessionId: targetSessionId });
    let lease;

    try {
      manualSessionRef.current = true;
      listenerSessionRef.current = false;
      await listenerRestoreRef.current;
      if (activeSessionIdRef.current !== targetSessionId) return;
      const voiceStatus = await getVoiceStatus({ strict: true });
      if (activeSessionIdRef.current !== targetSessionId) return;
      if (!voiceStatus?.listener) {
        throw new Error("Could not verify microphone listener state. Check the speech engine and retry.");
      }
      if (voiceStatus.live?.active) {
        throw new Error("Gemini Live owns the microphone. Stop Live voice before starting a manual recording.");
      }
      // Reuse an unresolved lease: a failed stop can disable the listener before
      // reporting its still-live thread. A new turn must not erase prior opt-in.
      if (!listenerLeaseRef.current || listenerLeaseRef.current.restored) {
        listenerLeaseRef.current = { wasEnabled: false, paused: false, restored: false };
      }
      listenerLeaseRef.current.wasEnabled ||= Boolean(voiceStatus.listener.enabled);
      listenerLeaseRef.current.restoreRequested = false;
      listenerLeaseRef.current.waitingForRelease = false;
      listenerLeaseRef.current.stopPending = true;
      lease = listenerLeaseRef.current;
      try {
        await stopVoiceListener();
      } finally {
        lease.stopPending = false;
      }
      lease.paused = true;
      if (activeSessionIdRef.current !== targetSessionId || lease.restoreRequested) {
        restoreVoiceListener(lease);
        return;
      }
      const handoff = await getVoiceStatus({ strict: true });
      if (activeSessionIdRef.current !== targetSessionId) return;
      if (!handoff?.listener || handoff.listener.enabled || handoff.listener.thread_alive !== false || handoff.live?.active) {
        throw new Error("Microphone ownership is not released. Stop Live voice or wait for the listener, then retry.");
      }
      const started = await startRecording();
      isStartingMicRef.current = false;

      if (activeSessionIdRef.current !== targetSessionId) {
        cleanupAudioResources();
        return;
      }

      if (!started) {
        dispatch({
          type: "SET_ERROR",
          sessionId: targetSessionId,
          message: "Microphone is busy. Please try again.",
        });
        return;
      }

      dispatch({ type: "MIC_READY", sessionId: targetSessionId });
    } catch (error) {
      isStartingMicRef.current = false;
      if (activeSessionIdRef.current !== targetSessionId) {
        cleanupAudioResources();
        return;
      }
      dispatch({
        type: "SET_ERROR",
        sessionId: targetSessionId,
        message: error?.message || "Unable to start microphone recording.",
      });
    } finally {
      activationInFlightRef.current = false;
      if (lease?.restoreRequested && !manualSessionRef.current) restoreVoiceListener(lease);
    }
  }, [cleanupAudioResources, clearAllTimers, restoreVoiceListener, startRecording]);

  const stopAndTranscribe = useCallback(async () => {
    if (
      statusRef.current !== PEKKA_STATES.LISTENING ||
      isStartingMicRef.current ||
      isSubmittingRef.current
    ) {
      return;
    }

    const targetSessionId = activeSessionIdRef.current;
    isSubmittingRef.current = true;
    dispatch({
      type: "START_EXECUTING",
      sessionId: targetSessionId,
      executionStatus: "Finalizing audio...",
    });

    try {
      const audioBlob = await stopRecording();
      if (activeSessionIdRef.current !== targetSessionId) {
        return;
      }
      await submitAudioForTranscription(audioBlob, targetSessionId);
    } catch (error) {
      if (activeSessionIdRef.current !== targetSessionId) {
        return;
      }
      dispatch({
        type: "SET_ERROR",
        sessionId: targetSessionId,
        message: error?.message || "Could not finalize audio recording.",
      });
    } finally {
      isSubmittingRef.current = false;
    }
  }, [stopRecording, submitAudioForTranscription]);

  const retry = useCallback(async () => {
    if (
      statusRef.current !== PEKKA_STATES.ERROR ||
      !lastAudioBlobRef.current ||
      isSubmittingRef.current
    ) {
      return;
    }

    const targetSessionId = activeSessionIdRef.current;
    isSubmittingRef.current = true;
    try {
      await submitAudioForTranscription(lastAudioBlobRef.current, targetSessionId);
    } finally {
      isSubmittingRef.current = false;
    }
  }, [submitAudioForTranscription]);

  const cancel = useCallback(() => {
    const wasListenerSession = listenerSessionRef.current;
    activeSessionIdRef.current += 1;
    clearAllTimers();
    requestAbortRef.current?.abort();
    requestAbortRef.current = null;
    isStartingMicRef.current = false;
    isSubmittingRef.current = false;
    cleanupAudioResources();
    lastAudioBlobRef.current = null;
    setHasRetryBlob(false);
    dispatch({ type: "SLEEP" });
    listenerSessionRef.current = false;
    manualSessionRef.current = false;
    restoreVoiceListener();
    if (wasListenerSession) {
      stopVoiceListener().catch((error) => {
        if (!isMountedRef.current || manualSessionRef.current) return;
        const sessionId = ++activeSessionIdRef.current;
        dispatch({ type: "LISTENER_UPDATE", sessionId, event: {
          phase: "error", error: error?.message || "Could not stop Pekka listening.",
        } });
      });
    }
  }, [cleanupAudioResources, clearAllTimers, restoreVoiceListener]);

  const handlePillClick = useCallback(() => {
    if (listenerSessionRef.current) return;
    switch (statusRef.current) {
      case PEKKA_STATES.SLEEPING:
        activate();
        break;
      case PEKKA_STATES.LISTENING:
        if (!isStartingMicRef.current) {
          stopAndTranscribe();
        }
        break;
      case PEKKA_STATES.EXECUTING:
      case PEKKA_STATES.SUCCESS:
        cancel();
        break;
      case PEKKA_STATES.ERROR:
        if (lastAudioBlobRef.current) {
          retry();
        } else {
          cancel();
        }
        break;
      default:
        break;
    }
  }, [activate, cancel, retry, stopAndTranscribe]);

  return {
    status: state.status,
    transcript: state.transcript,
    executionStatus: state.executionStatus,
    errorMessage: state.errorMessage,
    isStartingMic: state.isStartingMic,
    sessionId: state.sessionId,
    audioLevels,
    backendHealth,
    voiceDiagnostics,
    hasRetryBlob,
    activate,
    stopAndTranscribe,
    retry,
    cancel,
    handlePillClick,
  };
}
