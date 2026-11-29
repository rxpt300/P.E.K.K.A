# NOVA — Offline Voice Agent

Floating desktop voice interface built with **Next.js (JavaScript) + React + Tailwind CSS + Tauri 2** and a local **FastAPI** voice engine. Speech recognition uses NVIDIA Parakeet through sherpa-onnx, with Faster-Whisper as an offline fallback.

## Prerequisites

- **Node.js**
- **Rust / Cargo** (for Tauri 2)
- **Python 3.11+**
- **Internet for first launch**, to install dependencies and download Ollama plus `llama3.2`

## Start Pekka

Run `run.bat`. It installs missing frontend and Python dependencies, installs Ollama if needed, ensures the local `llama3.2` model is present, starts the speech backend, waits for offline STT readiness, and launches the Tauri desktop app. The script reuses an already running Pekka backend and no longer kills processes by port number.

Pekka uses click-to-talk by default: click the pill to start recording, speak, then click again to submit. Successful turns return the pill to sleep automatically. Set `PEKKA_CONTINUOUS_LISTEN=true` only if you want optional background wake listening.

The local LLM endpoint defaults to `http://127.0.0.1:11434/v1`; set `PEKKA_LLM_BASE_URL` or `PEKKA_LLM_MODEL` to use another local model. If no local LLM is reachable at runtime, Pekka falls back to deterministic offline intent rules.

## Privacy and optional Gemini assistance

Cloud assistance is **off by default**, even when `GEMINI_API_KEY` is saved.
Use `PEKKA_LLM_MODE=auto` only when you consent to send transcripts and tool
results, including screen text or screenshots requested by tools, to Gemini.
Set `PEKKA_LLM_MODE=offline` to disable Gemini again. Invalid mode values never
enable Gemini. Gemini Live also requires explicit `auto` mode and a key.

You can change the mode during a session with a local PowerShell request:

```powershell
# Optional cloud mode: sends data to Gemini. Requires a configured key.
Invoke-RestMethod http://127.0.0.1:8000/api/voice/mode -Method Post -ContentType 'application/json' -Body '{"mode":"auto"}'
# Return to local processing.
Invoke-RestMethod http://127.0.0.1:8000/api/voice/mode -Method Post -ContentType 'application/json' -Body '{"mode":"offline"}'
```

Mode changes through the API apply to the current backend process. Set the
environment variable for later launches. First-time package and model downloads
still need internet. Cache the speech, Ollama, OCR, and TTS models before the
offline demonstration. Set `PEKKA_PARAKEET_OFFLINE_ONLY=true` to prevent Parakeet
from attempting a download at runtime. Keep the local LLM URL on loopback.

Keep the backend bound to `127.0.0.1`. Do not expose its desktop-control API to
the network. The API is not a remote-control service with authenticated users.

## Windows 11 screen and interaction checks

- Put the target app on the **primary monitor**. Secondary-monitor capture and
  pointer fallback are not supported. Unsupported window regions now report an
  error instead of silently reading the wrong screen.
- Capture, OCR, and pointer actions use physical pixels. Check Windows display
  scaling at 100%, 125%, 150%, and 200% on the target device.
- Keep the target app visible and unobstructed. Capture reads visible pixels;
  it does not recover covered windows or exclude the assistant overlay.
- Start with `read my screen`, then try a visible button label. OCR reads text;
  it does not provide general visual reasoning about charts or images.
- The rule-based task runner supports explicit actions, not arbitrary natural
  language plans. It now stops at a failed or unsupported step. For example,
  `copy the final table` needs a model and a verified table selection; it must
  not copy an unrelated selection and report success.
- A cloud failure after a tool call does not replay the original command
  locally. Check the app before retrying an interrupted command.
- Cancel stops local capture and waiting. It does not undo a desktop action
  that the backend already dispatched. Check the app before repeating it.
- Unrelated speech clears pending approval. Only a complete approval phrase,
  such as `Yes, go ahead`, confirms the pending action.

The full Physics-folder-to-message scenario is **not yet guaranteed**. It needs
verified document/table extraction, app-specific draft control, and a safe
send-confirmation flow. Explicit send actions remain blocked by the permission
policy. These reliability fixes do not claim full JARVIS feature parity.

Parakeet weights are cached under `engine\.cache\parakeet`; Faster-Whisper is the fallback. Piper TTS is discovered under `engine\.cache\piper` or `%LOCALAPPDATA%\JARVIS\voice`. Otherwise Pekka uses the installed Windows System.Speech voice. Set `PEKKA_PIPER_EXE` and `PEKKA_PIPER_MODEL` to prefer local Piper files.

*(Optional: to run only the Next.js web frontend without Tauri, run `npm run dev` and open `http://localhost:3000`.)*

## 3. Useful Checks

- Health endpoint: `http://127.0.0.1:8000/health`
- Frontend lint: `pnpm lint`
- Device-independent regressions: `python -m pytest -q tests`
- Frontend interaction regressions: `node --test tests/voice_lifecycle.test.cjs`

Install `pytest` in the backend virtual environment before the Python tests.
Mocked regressions do not replace native Windows microphone, WebView2, DPI,
multi-app, or Wi-Fi-off acceptance checks.
