# P.E.K.K.A — Jarvis-architecture refit: handover plan

> **Read this first if you are a new agent.** It tracks what's done, what's next, and how to continue.
> Update it in **every** PR. Keep PRs small (owner has a limited credit budget).

## Goal (from owner)
- Keep the current **UI exactly as it is** (Next.js + Tauri pill, `components/pekka/*`).
- Make the **backend architecture/pipeline follow Jarvis** (reference only, never push there:
  https://github.com/Spidey007-Arch/jarvis — `backend/jarvis_backend/permissions.py`, `agent/jarvis_agent/{voice,speech,asr,wakeword,live_audio}.py`).
- Ask for permission **only for risky actions**.
- Fix: "permission required" then the pill closes on its own; bad voice; poor transcription; lag;
  click-to-open + click-to-send (make hands-free, do this **last**).

## Workflow for agents
1. Branch off `main`: `git checkout -b pr<N>-<topic>`.
2. One focused change per PR, update this file (Status + Log), open the PR, merge it into `main` (owner asked for merges).
3. Repo: https://github.com/rxpt300/P.E.K.K.A (token is held by the owner/platform, never commit it).
4. No Windows box in CI/agent env: verify Python with `python -m py_compile engine/**/*.py` and the
   permission unit checks below; JS with a syntax parse. Real voice/desktop testing is done by the owner on Windows (`run.bat`).

## Jarvis architecture → P.E.K.K.A mapping
| Jarvis | P.E.K.K.A | Notes |
|---|---|---|
| `backend/permissions.py` capabilities allow/ask/block | `engine/voice/permissions.py` | **Done in PR1** |
| `agent/asr.py` Parakeet via sherpa-onnx, model kept loaded | `engine/speech/parakeet_service.py` | exists; needs tuning (PR3) |
| `agent/voice.py` SpeechGate: listen until ~1 s silence | `engine/speech/speech_gate.py`, `hooks/useVoiceRecorder.js` | PR4 (hands-free) |
| `agent/speech.py` Piper kept loaded, sentence-by-sentence, British male voice | `engine/voice/piper_tts.py` | PR2 (voice quality) |
| `agent/wakeword.py` openWakeWord onnx | `engine/voice/wakeword.py` | PR4 |
| `backend/live.py` + `agent/live_audio.py` Gemini Live speech-to-speech | `engine/voice/live_voice.py` | PR5 (latency) |

## Status
- [x] **PR1 — Jarvis-style permissions + approval flow** (`pr1-jarvis-permissions`)
  - `engine/voice/permissions.py` rewritten: each tool call → capability or none. Everyday actions
    (open/click/type/scroll/hotkey/clipboard/media/close app) just run. Ask only for risky:
    send/pay/buy/post/delete/confirm clicks (`RISKY_CLICK`), delete files, install, system changes, power,
    risky shell commands. Locked capabilities can never be "allow". Password/card/OTP/UPI fields are refused.
    Env: `PEKKA_FULL_CONTROL` (default `true`), `PEKKA_PERMISSIONS` JSON overrides.
  - The LLM's own `requires_approval` / `needs_approval` flags are now ignored; the code decides (Jarvis rule).
  - Friendly spoken prompt: "This will <action>. Should I go ahead?".
  - Approval words extended: yes/yeah/yep/sure/ok/okay/go ahead/do it… and no/nope/nah/cancel.
  - Offline rule no longer blocks "delete/restart/shutdown" outright (they now go through the layer).
  - UI fix (`hooks/usePekkaState.js`): when the reply needs approval, the pill no longer falls asleep;
    after the question is spoken it reopens the mic automatically for the yes/no answer.
- [ ] **PR2 — Voice quality (TTS)**: follow Jarvis `speech.py`: keep a single long-running Piper
  process (`--output_dir` line mode), auto-download a good voice (e.g. `en_GB-alan-medium` or
  `en_US-ryan-high`) into `engine/.cache/piper`, sentence-by-sentence synth while playing, instant stop.
  Windows SAPI fallback: prefer a "Natural"/"Neural" voice if installed, rate tuned.
- [ ] **PR3 — Transcription accuracy**: Parakeet TDT 0.6b v2 int8 as default (Jarvis asr.py), keep loaded &
  warm at startup; resample to 16 kHz mono, trim silence, normalise gain before decoding; Whisper fallback
  with `small.en` + `initial_prompt` containing "P.E.K.K.A" and app names.
- [ ] **PR4 — Hands-free (do last per owner)**: end-of-speech detection (~1 s silence) in
  `useVoiceRecorder.js` using the existing analyser levels → auto-submit, no second click; optional wake word.
- [ ] **PR5 — Lag**: stream LLM tokens → speak first sentence early; warm STT/TTS/LLM on boot; Gemini Live path parity.

## Permission quick check (run from repo root)
```python
from engine.voice.intent import Intent
from engine.voice.permissions import PermissionLayer
L = PermissionLayer(saved={})
L.check(Intent(intent="tool", tool={"name": "pekka_act", "args": {"action": "click_text", "text": "Settings"}}))  # allowed
L.check(Intent(intent="tool", tool={"name": "pekka_act", "args": {"action": "click_text", "text": "Send"}}))      # needs_approval
```

## Log
- 2026-11-29 PR1 opened & merged: Jarvis-style permission layer + approval follow-up keeps mic open.
