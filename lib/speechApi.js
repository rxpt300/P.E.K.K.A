import { getControlHeaders } from "@/lib/controlAuth";

const DEFAULT_SPEECH_API_URL = "http://127.0.0.1:8000";

export function getSpeechApiBaseUrl() {
  const configured = process.env.NEXT_PUBLIC_SPEECH_API_URL;
  const base =
    configured && configured.trim()
      ? configured.trim()
      : DEFAULT_SPEECH_API_URL;
  const url = new URL(base);
  if (url.protocol !== "http:" || !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname) ||
      url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("The speech backend must use a local loopback HTTP URL.");
  }
  return url.origin;
}

function extensionForMimeType(mimeType = "") {
  const clean = mimeType.split(";")[0].trim().toLowerCase();
  const map = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/flac": "flac",
  };
  return map[clean] || "webm";
}

function createTimeoutSignal(timeoutMs, externalSignal) {
  const controller = new AbortController();
  const timerId = window.setTimeout(() => controller.abort(), timeoutMs);

  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort();
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  return {
    signal: controller.signal,
    cleanup: () => {
      window.clearTimeout(timerId);
      if (externalSignal) {
        externalSignal.removeEventListener("abort", onExternalAbort);
      }
    },
  };
}

export async function getVoiceStatus({ timeoutMs = 5000, signal, strict = false } = {}) {
  let requestTimeout;
  try {
    const baseUrl = getSpeechApiBaseUrl();
    // Key acquisition can show a browser prompt or invoke the native bridge.
    // Do not consume the listener HTTP deadline while that completes.
    const headers = await getControlHeaders();
    requestTimeout = createTimeoutSignal(timeoutMs, signal);
    const response = await fetch(`${baseUrl}/api/voice/status`, {
      method: "GET",
      headers,
      signal: requestTimeout.signal,
      cache: "no-store",
    });
    let payload;
    try {
      payload = await response.json();
    } catch (error) {
      if (error?.name !== "SyntaxError") throw error;
      payload = null;
    }
    if (!response.ok) {
      if (response.status === 401) {
        throw new Error("Desktop authentication failed. Close the app and its backend, then restart with run.bat so both use the same key.");
      }
      if (response.status === 503 && payload?.detail === "API control token is not configured.") {
        throw new Error("Backend authentication is not configured. Close the old backend, then start the updated app with run.bat.");
      }
      if (response.status === 403) {
        throw new Error("The speech backend rejected this app origin. Use the desktop launcher or a localhost:3000 browser tab.");
      }
      throw new Error(`Listener status failed (HTTP ${response.status}). Check the speech engine and retry.`);
    }
    if (!payload?.listener || typeof payload.listener.enabled !== "boolean" ||
        typeof payload.listener.thread_alive !== "boolean") {
      throw new Error("The speech engine returned an invalid listener status. Restart the backend from the updated source.");
    }
    return payload;
  } catch (error) {
    if (!strict) return null;
    if (error?.name === "AbortError") {
      throw new Error("Listener status timed out or was cancelled. Wait for engine startup and retry.");
    }
    if (error instanceof TypeError) {
      throw new Error("Cannot reach the local speech engine. Start the app with run.bat and check the backend terminal.");
    }
    throw error instanceof Error ? error : new Error(String(error || "Could not check the speech engine."));
  } finally {
    requestTimeout?.cleanup();
  }
}

async function setVoiceListener(enabled, { timeoutMs = 2500, signal } = {}) {
  const baseUrl = getSpeechApiBaseUrl();
  const { signal: combinedSignal, cleanup } = createTimeoutSignal(timeoutMs, signal);
  try {
    const response = await fetch(`${baseUrl}/api/voice/listen/${enabled ? "start" : "stop"}`, {
      method: "POST",
      headers: await getControlHeaders(),
      cache: "no-store",
      signal: combinedSignal,
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(payload?.detail || `Could not ${enabled ? "start" : "stop"} Pekka listening.`);
    }
    if (!payload || Boolean(payload.enabled) !== enabled || (!enabled && payload.thread_alive)) {
      const error = new Error(payload?.last_error || "The microphone listener is still stopping. Please retry shortly.");
      // A failed handoff may still have disabled the listener. Preserve the
      // observed state so callers do not mistake an error for an unchanged mic.
      error.listenerState = payload;
      throw error;
    }
    return payload;
  } catch (error) {
    if (error?.name === "AbortError") {
      throw new Error("Microphone listener request timed out or was cancelled. Please try again.");
    }
    throw error;
  } finally {
    cleanup();
  }
}

export const startVoiceListener = (options) => setVoiceListener(true, options);
export const stopVoiceListener = (options) => setVoiceListener(false, options);

/**
 * Checks whether the local FastAPI speech backend is reachable and ready.
 */
export async function checkBackendHealth({ timeoutMs = 4000, signal } = {}) {
  const baseUrl = getSpeechApiBaseUrl();
  const { signal: combinedSignal, cleanup } = createTimeoutSignal(
    timeoutMs,
    signal
  );

  try {
    const response = await fetch(`${baseUrl}/health`, {
      method: "GET",
      signal: combinedSignal,
      cache: "no-store",
    });

    if (!response.ok) {
      return {
        reachable: true,
        ready: false,
        modelStatus: "error",
        model: null,
        error: `Speech backend returned HTTP ${response.status}.`,
      };
    }

    const data = await response.json();
    return {
      reachable: true,
      ready: Boolean(data.ready),
      modelStatus: data.model_status || "unknown",
      model: data.model || null,
      error: data.error || null,
    };
  } catch (error) {
    if (error?.name === "AbortError") {
      return {
        reachable: false,
        ready: false,
        modelStatus: "offline",
        model: null,
        error: "Timed out connecting to speech backend.",
      };
    }

    return {
      reachable: false,
      ready: false,
      modelStatus: "offline",
      model: null,
      error: `Cannot reach speech backend at ${baseUrl}.`,
    };
  } finally {
    cleanup();
  }
}

export async function runVoiceAgentBlob(
  blob,
  { filename, timeoutMs = 120000, signal } = {}
) {
  if (!blob || blob.size === 0) {
    throw new Error("Recorded audio is empty. Please try speaking again.");
  }
  const baseUrl = getSpeechApiBaseUrl();
  const ext = extensionForMimeType(blob.type);
  const uploadName = filename || `pekka_recording.${ext}`;
  const formData = new FormData();
  formData.append("file", blob, uploadName);
  formData.append("speak", "true");
  formData.append("play_local", "true");

  const { signal: combinedSignal, cleanup } = createTimeoutSignal(timeoutMs, signal);
  try {
    const response = await fetch(`${baseUrl}/api/voice/agent`, {
      method: "POST",
      headers: await getControlHeaders(),
      body: formData,
      signal: combinedSignal,
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(payload?.detail || `Voice agent failed (HTTP ${response.status}).`);
    }
    const pendingApproval = payload?.permission?.needs_approval === true || payload?.tool_result?.needs_approval === true;
    const failed = payload?.permission?.blocked === true ||
      (payload?.tool_result?.ok === false && !pendingApproval);
    return {
      success: !failed,
      pendingApproval: pendingApproval && !failed,
      // Even an HTTP error/timeout can follow partial execution. Replaying the
      // uploaded action is unsafe without a server-side idempotency contract.
      retryable: false,
      text: typeof payload?.transcript === "string" ? payload.transcript.trim() : "",
      responseText: typeof payload?.response_text === "string" ? payload.response_text.trim() : "",
      intent: payload?.intent || null,
      permission: payload?.permission || null,
      toolResult: payload?.tool_result || null,
    };
  } finally {
    cleanup();
  }
}

/**
 * Uploads a recorded audio Blob to POST /api/transcribe and returns the transcript payload.
 */
export async function transcribeAudioBlob(
  blob,
  { filename, timeoutMs = 120000, signal } = {}
) {
  if (!blob || blob.size === 0) {
    throw new Error("Recorded audio is empty. Please try speaking again.");
  }

  const baseUrl = getSpeechApiBaseUrl();
  const ext = extensionForMimeType(blob.type);
  const uploadName = filename || `nova_recording.${ext}`;

  const formData = new FormData();
  formData.append("file", blob, uploadName);

  const { signal: combinedSignal, cleanup } = createTimeoutSignal(
    timeoutMs,
    signal
  );

  try {
    const response = await fetch(`${baseUrl}/api/transcribe`, {
      method: "POST",
      headers: await getControlHeaders(),
      body: formData,
      signal: combinedSignal,
    });

    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }

    if (!response.ok) {
      const detail =
        payload?.detail ||
        payload?.error ||
        `Transcription failed (HTTP ${response.status}).`;
      throw new Error(detail);
    }

    return {
      success: Boolean(payload?.success ?? true),
      text: typeof payload?.text === "string" ? payload.text.trim() : "",
      language: payload?.language || null,
      duration: typeof payload?.duration === "number" ? payload.duration : 0,
    };
  } catch (error) {
    if (error?.name === "AbortError") {
      throw new Error("Transcription request timed out or was cancelled.");
    }
    if (error instanceof TypeError) {
      throw new Error(
        `Cannot connect to speech backend at ${baseUrl}. Start the Python engine and retry.`
      );
    }
    throw error;
  } finally {
    cleanup();
  }
}
