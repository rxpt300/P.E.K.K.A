"""Jarvis-adapted Google Gemini provider for P.E.K.K.A (fast Flash + native function calling + auto fallback)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import re
import time
from typing import Any, Awaitable, Callable

from .mode import current_mode

logger = logging.getLogger("pekka.gemini")

_SKIP = re.compile(r"tts|image|audio|live|embedding|exp|vision|learnlm|gemma|aqa|robotics|computer-use|transcribe|preview")
_NO_THINKING: set[str] = set()
DEFAULT_MODELS = ("gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.7-flash")
_COOLDOWN_S = 120.0
_GONE_S = 3600.0


class GeminiUnavailable(RuntimeError):
    """Gemini API is disabled, missing key, or unreachable (triggers offline fallback)."""


def _version_key(name: str) -> tuple[float, int]:
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name) or re.search(r"-(\d+(?:\.\d+)?)(?:-|$)", name)
    return (float(m.group(1)) if m else 0.0, 0 if "preview" in name else 1)


@dataclass
class GeminiTurnResult:
    response_text: str
    last_tool_name: str | None = None
    last_tool_args: dict[str, Any] | None = None
    last_tool_result: dict[str, Any] | None = None
    pending_approval: dict[str, Any] | None = None
    model: str = ""
    steps: int = 0


def _thinking_config(types: Any, model: str) -> Any | None:
    if model in _NO_THINKING:
        return None
    if re.search(r"gemini-2\.5", model):
        return types.ThinkingConfig(thinking_budget=0)
    return types.ThinkingConfig(include_thoughts=False, thinking_level=types.ThinkingLevel.LOW)


class GeminiLLM:
    """Fast Jarvis-style Gemini agent with native FunctionDeclaration tool calls and offline fallback."""

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self.explicit_model = (model or os.getenv("PEKKA_GEMINI_MODEL", "")).strip() or None
        self.model = self.explicit_model or DEFAULT_MODELS[0]
        self._models_cache: list[str] | None = None
        self._cooldown: dict[str, float] = {}
        self._client: Any | None = None

    @property
    def configured(self) -> bool:
        return current_mode() == "auto" and bool(self.api_key)

    def _get_client(self) -> Any:
        if not self.configured:
            raise GeminiUnavailable("Gemini is disabled or GEMINI_API_KEY is missing.")
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def warm(self) -> None:
        """Warm Gemini client and model list at startup so the first voice turn pays zero discovery lag."""
        if not self.configured:
            return
        try:
            client = self._get_client()
            raw = list(client.models.list())
            pool = [
                (m.name or "").removeprefix("models/")
                for m in raw
                if "generateContent" in list(m.supported_actions or [])
                and "flash" in (m.name or "")
                and not _SKIP.search(m.name or "")
                and re.search(r"gemini-\d", m.name or "")
            ]
            if pool:
                lite = sorted([n for n in pool if "lite" in n], key=_version_key, reverse=True)
                full = sorted([n for n in pool if "lite" not in n and "3.8" not in n], key=_version_key, reverse=True)
                tail = [n for n in pool if "3.8" in n]
                chosen = (lite[:2] + full[:2] + tail[:1]) or list(DEFAULT_MODELS)
                self._models_cache = chosen
                self.model = chosen[0]
        except Exception:  # noqa: BLE001
            pass

    async def candidate_models(self) -> list[str]:
        if self.explicit_model:
            base = [self.explicit_model, *(m for m in DEFAULT_MODELS if m != self.explicit_model)]
        elif self._models_cache is not None:
            base = list(self._models_cache)
        else:
            await asyncio.to_thread(self.warm)
            base = list(self._models_cache or DEFAULT_MODELS)
        now = time.monotonic()
        ready = [m for m in base if now >= self._cooldown.get(m, 0.0)]
        return ready or base

    async def run_turn(
        self,
        *,
        system: str,
        user_text: str,
        context_summary: str,
        tool_schemas: list[dict[str, Any]],
        execute_tool: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        max_steps: int = 6,
    ) -> GeminiTurnResult:
        """Execute a single conversational turn with Jarvis-style multi-step native tool calling."""
        if not self.configured:
            raise GeminiUnavailable("Gemini disabled or unconfigured.")

        from google.genai import errors, types

        client = self._get_client()
        decls = [
            types.FunctionDeclaration(
                name=t["name"],
                description=t["description"],
                parameters_json_schema=t["parameters"],
            )
            for t in tool_schemas
        ]
        prompt_text = f"{context_summary}\n\n[User says]\n{user_text}" if context_summary else user_text
        contents: list[Any] = [types.Content(role="user", parts=[types.Part(text=prompt_text)])]

        models = await self.candidate_models()
        active_model = models[0]
        last_tool_name: str | None = None
        last_tool_args: dict[str, Any] | None = None
        last_tool_result: dict[str, Any] | None = None

        async def _call_model(model_name: str) -> Any:
            cfg = types.GenerateContentConfig(
                system_instruction=system,
                temperature=0.25,
                tools=[types.Tool(function_declarations=decls)],
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                thinking_config=_thinking_config(types, model_name),
            )
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content(model=model_name, contents=contents, config=cfg),
                    timeout=8.0,
                )
            except errors.APIError as exc:
                if cfg.thinking_config is not None and exc.code in (400, 422) and "think" in str(exc).lower():
                    _NO_THINKING.add(model_name)
                    cfg.thinking_config = None
                    return await asyncio.wait_for(
                        client.aio.models.generate_content(model=model_name, contents=contents, config=cfg),
                        timeout=8.0,
                    )
                raise

        for step_idx in range(1, max_steps + 1):
            resp = None
            last_err: Exception | None = None
            ordered = [active_model, *(m for m in models if m != active_model)]
            for candidate in ordered:
                if time.monotonic() < self._cooldown.get(candidate, 0.0) and candidate != ordered[-1]:
                    continue
                try:
                    resp = await _call_model(candidate)
                    active_model = candidate
                    self.model = candidate
                    self._cooldown.pop(candidate, None)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    code = getattr(exc, "code", None)
                    self._cooldown[candidate] = time.monotonic() + (_GONE_S if code == 404 else _COOLDOWN_S)
                    logger.warning("Gemini model %s failed (%s)", candidate, exc)
            if resp is None:
                raise GeminiUnavailable(f"Gemini unreachable: {last_err}") from last_err

            cand = resp.candidates[0] if resp.candidates else None
            content = cand.content if cand else None
            parts = list((content.parts if content else None) or [])
            if content is not None:
                contents.append(content)

            calls = [p.function_call for p in parts if getattr(p, "function_call", None) is not None]
            texts = [p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False)]
            spoken_text = "".join(texts).strip()

            if not calls:
                return GeminiTurnResult(
                    response_text=spoken_text,
                    last_tool_name=last_tool_name,
                    last_tool_args=last_tool_args,
                    last_tool_result=last_tool_result,
                    model=active_model,
                    steps=step_idx,
                )

            fn_responses = []
            for fc in calls:
                fn_name = fc.name or ""
                fn_args = dict(fc.args or {})
                outcome = await execute_tool(fn_name, fn_args)
                last_tool_name = fn_name
                last_tool_args = fn_args
                last_tool_result = outcome
                if outcome.get("needs_approval"):
                    return GeminiTurnResult(
                        response_text=str(outcome.get("prompt") or f"Approval needed for {fn_name}. Say 'Yes, go ahead' or 'Cancel'."),
                        last_tool_name=fn_name,
                        last_tool_args=fn_args,
                        last_tool_result=outcome,
                        pending_approval=outcome.get("pending"),
                        model=active_model,
                        steps=step_idx,
                    )
                if getattr(fc, "id", None):
                    fn_responses.append(types.Part(function_response=types.FunctionResponse(id=fc.id, name=fn_name, response=outcome)))
                else:
                    fn_responses.append(types.Part(function_response=types.FunctionResponse(name=fn_name, response=outcome)))
            contents.append(types.Content(role="user", parts=fn_responses))

        return GeminiTurnResult(
            response_text="Done.",
            last_tool_name=last_tool_name,
            last_tool_args=last_tool_args,
            last_tool_result=last_tool_result,
            model=active_model,
            steps=max_steps,
        )
