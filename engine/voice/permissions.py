"""Per-action permissions for P.E.K.K.A, ported from the Jarvis reference design.

Every tool call is mapped to a *capability* (or to none, for harmless and read-only steps). The user's policy for
that capability decides whether it runs (allow), asks first (ask) or is refused (block). Everyday desktop actions
(open, click, type, scroll, hotkeys, clipboard, media...) map to no capability and simply run. Only risky actions
ask, and a few locked capabilities can never be silently allowed. Payment / credential fields are refused in code.

Config (env, all optional):
  PEKKA_FULL_CONTROL=true|false  owner's PC: closing apps/windows, file changes and commands run without asking
                                 (default true). Locked capabilities still ask.
  PEKKA_PERMISSIONS='{"run_commands":"ask","close_windows":"allow"}'  per-capability overrides.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
from typing import Any

from .intent import Intent

# id -> (what the user hears, locked to at least Ask)
CAPABILITIES: dict[str, tuple[str, bool]] = {
    "change_files": ("create, edit or move files", False),
    "delete_files": ("delete files", False),
    "run_commands": ("run a command", False),
    "end_processes": ("close an app", False),
    "close_windows": ("close a window", False),
    "install_software": ("install or uninstall software", True),
    "system_changes": ("change system settings", True),
    "power": ("restart, shut down or sleep the PC", True),
    "send_or_pay": ("press send, pay, buy, post, delete or confirm", True),
}
POLICIES = ("allow", "ask", "block")
# What "Full control" (the owner's own PC) allows without asking.
FULL_CONTROL = frozenset({"change_files", "run_commands", "end_processes", "close_windows"})

RISKY_CLICK = re.compile(
    r"\b(send|pay|payment|buy|purchase|order|place order|checkout|check out|delete|remove|uninstall|erase|format|wipe|"
    r"submit|post|publish|tweet|transfer|withdraw|confirm|sign ?out|log ?out|shut ?down|restart|discard|unsubscribe|"
    r"reset|install|forward|reply all|empty trash|clear (all|history|data))\b",
    re.I,
)
# Fields P.E.K.K.A never types into, whatever the policy (Jarvis refuses these in code too).
SECRET_FIELD = re.compile(r"\b(password|passcode|pin|card number|credit card|debit card|cvv|cvc|otp|one[- ]time|upi)\b", re.I)

# What a shell command does, most serious first.
_COMMANDS: list[tuple[str, re.Pattern[str]]] = [
    ("power", re.compile(r"\b(restart-computer|stop-computer|shutdown(\.exe)?|logoff)\b", re.I)),
    ("install_software", re.compile(r"\b(winget|choco|scoop|msiexec|add-appxpackage|remove-appxpackage|install-package|"
                                    r"uninstall-package)\b|\buninstall\b", re.I)),
    ("system_changes", re.compile(r"\breg(\.exe)?\s+(add|delete|import)\b|\b(set-itemproperty|new-itemproperty|"
                                  r"remove-itemproperty|netsh|set-executionpolicy|stop-service|set-service|schtasks|"
                                  r"bcdedit)\b", re.I)),
    ("delete_files", re.compile(r"\b(remove-item|rm|rmdir|rd|del|erase|format-volume)\b|git\s+(reset\s+--hard|clean\s+-[a-z]*f)", re.I)),
    ("end_processes", re.compile(r"\b(stop-process|taskkill|kill)\b", re.I)),
]

_CLICKS = frozenset({"click", "double_click", "right_click", "click_text"})
_TYPING = frozenset({"type", "type_text", "type_into"})
_CHANGE_FILES = frozenset({"write_file", "edit_file", "create_folder", "move_path", "copy_path"})
READ_ONLY_TOOLS = frozenset({"pekka_ocr", "pekka_screen"})
KNOWN_TOOLS = frozenset({"pekka_act", "pekka_run_task", *READ_ONLY_TOOLS})


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    needs_approval: bool
    blocked: bool
    reason: str
    capability: str | None = None

    @property
    def needs_user_approval(self) -> bool:
        return self.needs_approval


def _text(args: dict[str, Any], *keys: str) -> str:
    return " ".join(str(args.get(k) or "") for k in keys).strip()


def capability(tool: str | None, args: dict[str, Any]) -> str | None:
    """The kind of action a tool call is, or None when it needs no permission."""
    if tool is None or tool in READ_ONLY_TOOLS:
        return None
    if tool == "pekka_run_task":
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        what = _text(params, "command", "text", "target") or _text(args, "task")
        return "send_or_pay" if RISKY_CLICK.search(what) else None
    action = str(args.get("action") or "").lower()
    if action in _CLICKS and RISKY_CLICK.search(_text(args, "text", "target", "label")):
        return "send_or_pay"
    if action == "type_into" and args.get("submit") and RISKY_CLICK.search(_text(args, "label")):
        return "send_or_pay"
    if action == "hotkey":
        keys = [str(k).lower() for k in (args.get("keys") or [])]
        if "alt" in keys and "f4" in keys:
            return "close_windows"
        return None
    if action == "window_control":
        sub = str(args.get("window_action") or args.get("subaction") or "focus").lower()
        return "close_windows" if sub == "close" else None
    if action in ("close_app", "kill_process"):
        return "end_processes"
    if action in _CHANGE_FILES:
        return "change_files"
    if action in ("delete_path", "delete", "delete_file"):
        return "delete_files"
    if action in ("power", "shutdown", "restart", "sleep_pc"):
        return "power"
    if action == "run_command":
        cmd = _text(args, "command")
        return next((cap for cap, rx in _COMMANDS if rx.search(cmd)), "run_commands")
    return None  # open/find/read/list/scroll/move/type/hotkey/clipboard/media/status: just do it


def _saved_policies() -> dict[str, str]:
    raw = os.getenv("PEKKA_PERMISSIONS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k): str(v).lower() for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _full_control_default() -> bool:
    return os.getenv("PEKKA_FULL_CONTROL", "true").strip().lower() not in ("0", "false", "no", "off")


def policy(cap: str, saved: dict[str, str] | None, full_control: bool) -> str:
    """allow, ask or block for one capability."""
    _label, locked = CAPABILITIES.get(cap, ("", True))
    chosen = (saved or {}).get(cap)
    if chosen not in POLICIES:
        chosen = "allow" if full_control and cap in FULL_CONTROL else "ask"
    if locked and chosen == "allow":
        return "ask"
    return chosen


def approval_prompt(cap: str | None) -> str:
    label = CAPABILITIES.get(cap or "", ("do that", True))[0]
    return f"This will {label}. Should I go ahead?"


class PermissionLayer:
    def __init__(self, approval: bool = False, *, full_control: bool | None = None,
                 saved: dict[str, str] | None = None) -> None:
        self.approval = approval
        self.full_control = _full_control_default() if full_control is None else full_control
        self.saved = _saved_policies() if saved is None else saved

    def check(self, intent: Intent, *, approval: bool | None = None) -> PermissionDecision:
        approved = self.approval if approval is None else approval
        if intent.intent == "blocked":
            return PermissionDecision(False, False, True, intent.reason or "blocked intent")
        tool = intent.tool_name
        if tool is None:
            return PermissionDecision(True, False, False, "no tool")
        if tool not in KNOWN_TOOLS:
            return PermissionDecision(False, False, True, f"unknown tool {tool}")
        args = intent.tool_args
        action = str(args.get("action") or "").lower()
        # Never type secrets or payment details, whatever the policy.
        if action in _TYPING and SECRET_FIELD.search(_text(args, "label", "window")):
            return PermissionDecision(False, False, True, "payment and password fields stay with you")
        cap = capability(tool, args)
        if cap is None:
            return PermissionDecision(True, False, False, "allowed")
        verdict = policy(cap, self.saved, self.full_control)
        if verdict == "block":
            return PermissionDecision(False, False, True, f"{CAPABILITIES[cap][0]} is blocked", cap)
        if verdict == "allow" or approved:
            return PermissionDecision(True, False, False, "approved" if approved else "allowed", cap)
        return PermissionDecision(False, True, False, CAPABILITIES[cap][0], cap)


def json_safe(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)
