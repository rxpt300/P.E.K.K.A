"""FastAPI application entrypoint for the P.E.K.K.A offline STT backend."""

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from engine.api.routes import router
from engine.api.security import ALLOWED_ORIGINS, LocalControlMiddleware, is_loopback_bind_host, load_control_token
from engine.config import load_config
from engine.speech.stt_service import OfflineSTTService
from engine.vision.service import warm_vision
from engine.voice.listener import VoiceListener
from engine.voice.live_voice import LiveVoiceSession
from engine.voice.pipeline import JARVIS_SYSTEM, PekkaPipeline
from engine.voice.tools import JARVIS_TOOLS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = app.state.config
    speech_service = OfflineSTTService(config.parakeet, config.whisper)
    pipeline = PekkaPipeline(stt=speech_service)

    async def run_voice_turn(text: str) -> dict:
        result = await pipeline.run(transcript=text, speak=True, play_local=True)
        payload = result.to_dict()
        listener.complete_turn(payload)
        return payload

    listener = VoiceListener(
        stt=speech_service,
        on_transcript=run_voice_turn,
    )

    def _on_live_event(phase: str, data: dict) -> None:
        listener._publish(
            phase,
            transcript=str(data.get("transcript") or ""),
            response_text=str(data.get("response_text") or ""),
            error=data.get("error"),
        )

    def _on_live_turn(user_text: str, reply_text: str) -> None:
        if user_text:
            pipeline.memory.add_turn("user", user_text)
        if reply_text:
            pipeline.memory.add_turn("assistant", reply_text, tool="gemini_live")

    async def _on_live_tool(name: str, args: dict, _heard: str) -> dict:
        return await pipeline.execute_named_tool(name, args)

    live_voice = LiveVoiceSession(
        api_key_fn=lambda: pipeline.gemini.api_key if pipeline.gemini.configured else "",
        system_prompt_fn=lambda: JARVIS_SYSTEM + (
            f"\nContext:\n{pipeline.memory.context_summary(limit=4)}" if pipeline.memory.recent_turns(4) else ""
        ),
        tool_schemas=JARVIS_TOOLS,
        run_tool=_on_live_tool,
        on_event=_on_live_event,
        on_turn=_on_live_turn,
    )
    pipeline.live = live_voice

    app.state.speech_service = speech_service
    app.state.transcription_lock = asyncio.Lock()
    app.state.pekka_pipeline = pipeline
    app.state.voice_listener = listener
    app.state.live_voice = live_voice

    # Pre-warm STT, RapidOCR, Start-Menu app index, TTS worker, and Gemini model list concurrently.
    load_task = asyncio.create_task(asyncio.to_thread(speech_service.load_model))
    warm_vision_task = asyncio.create_task(asyncio.to_thread(warm_vision))
    warm_tts_task = asyncio.create_task(asyncio.to_thread(pipeline.tts.warm))
    warm_gemini_task = asyncio.create_task(asyncio.to_thread(pipeline.gemini.warm))

    if os.getenv("PEKKA_CONTINUOUS_LISTEN", "false").strip().lower() in {"1", "true", "yes", "on"}:
        listener.start(loop=asyncio.get_running_loop())

    try:
        yield
    finally:
        await live_voice.stop()
        listener.stop()
        pipeline.tts.close()
        if pipeline.llm is not None and hasattr(pipeline.llm, "aclose"):
            await pipeline.llm.aclose()
        for t in (load_task, warm_vision_task, warm_tts_task, warm_gemini_task):
            if not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass


def create_app() -> FastAPI:
    config = load_config()
    if not is_loopback_bind_host(config.host):
        raise RuntimeError("P.E.K.K.A backend must bind to localhost or a loopback address.")
    app = FastAPI(
        title="P.E.K.K.A Speech Engine",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.config = config
    # Capture the launcher value once. There is intentionally no HTTP endpoint
    # for reading, rotating, or bootstrapping this local capability token.
    control_token = load_control_token()
    app.state.control_token_configured = control_token is not None

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(ALLOWED_ORIGINS),
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    # Add after CORS so this boundary is outermost and validates preflight
    # requests before CORS can answer them.
    app.add_middleware(LocalControlMiddleware, control_token=control_token)

    app.include_router(router)
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    uvicorn.run(
        "engine.main:app",
        host=cfg.host,
        port=cfg.port,
        reload=False,
    )
