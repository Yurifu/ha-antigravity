#!/usr/bin/env python3
"""Lightweight Home Assistant Ingress web backend for Google Antigravity CLI (agy)."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import termios
import fcntl
import struct
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HOME_DIR = Path(os.environ.get("HOME", "/data"))
WORKSPACE_DIR = os.environ.get("AGY_WORKSPACE_DIR", "/config")
DEFAULT_MODEL = os.environ.get("AGY_MODEL", "").strip()
PERMISSION_MODE = os.environ.get("AGY_PERMISSION_MODE", "default").strip()
MAX_UPLOAD_MB = int(os.environ.get("AGY_MAX_UPLOAD_MB", "15"))
LOG_LEVEL = os.environ.get("AGY_LOG_LEVEL", "info").upper()
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")

UPLOADS_DIR = HOME_DIR / "uploads"
STATE_DIR = HOME_DIR / "state"
SESSIONS_FILE = STATE_DIR / "sessions.json"
UI_SETTINGS_FILE = STATE_DIR / "ui_settings.json"
STATIC_DIR = Path(__file__).parent / "static"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR.mkdir(parents=True, exist_ok=True)

FALLBACK_MODELS = [
    {"id": "gemini-4-neon", "label": "Gemini Neon", "provider": "gemini", "is_new": True, "supports_xhigh": True, "variants": {}},
    {"id": "gemini-4-carbon", "label": "Gemini Carbon", "provider": "gemini", "is_new": False, "supports_xhigh": False, "variants": {}},
    {"id": "gemini-4-helium", "label": "Gemini Helium", "provider": "gemini", "is_new": True, "supports_xhigh": False, "variants": {}},
    {"id": "gemini-4-hydrogen", "label": "Gemini Hydrogen", "provider": "gemini", "is_new": False, "supports_xhigh": False, "variants": {}},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator", "provider": "orchestrator", "is_new": True, "supports_xhigh": False, "variants": {}},
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "provider": "claude", "is_new": False, "supports_xhigh": False, "variants": {}},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "provider": "claude", "is_new": False, "supports_xhigh": False, "variants": {}},
]

EFFORT_LEVELS = ("low", "medium", "high", "xhigh")
EFFORT_SUFFIX_RE = re.compile(r"[-_](low|medium|high|xhigh|extra)$", re.IGNORECASE)
EFFORT_LABEL_RE = re.compile(r"\s*\((low|medium|high|xhigh|extra)\)\s*$", re.IGNORECASE)

_models_cache: dict[str, Any] = {"ts": 0.0, "models": FALLBACK_MODELS}


def load_ui_settings() -> dict[str, Any]:
    defaults = {
        "model": DEFAULT_MODEL,
        "effort": "high",
        "permission_mode": PERMISSION_MODE,
    }
    if UI_SETTINGS_FILE.exists():
        try:
            loaded = json.loads(UI_SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k in ("model", "effort", "permission_mode"):
                    if k in loaded and isinstance(loaded[k], str):
                        defaults[k] = loaded[k]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to load ui_settings.json: %s", exc)
    if defaults["effort"] not in EFFORT_LEVELS:
        defaults["effort"] = "high"
    return defaults


def save_ui_settings(updates: dict[str, Any]) -> dict[str, Any]:
    current = load_ui_settings()
    if "model" in updates and isinstance(updates["model"], str):
        current["model"] = updates["model"].strip()
    if "effort" in updates and str(updates["effort"]).lower() in EFFORT_LEVELS:
        current["effort"] = str(updates["effort"]).lower()
    if "permission_mode" in updates and updates["permission_mode"] in (
        "default",
        "accept-edits",
        "auto-approve",
    ):
        current["permission_mode"] = updates["permission_mode"]
    UI_SETTINGS_FILE.write_text(
        json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return current


def _split_model_effort(mid: str, label: str) -> tuple[str, str, str | None]:
    """Return (base_id, base_label, effort_tier_or_none)."""
    effort: str | None = None
    base_id = mid
    m_id = EFFORT_SUFFIX_RE.search(mid)
    if m_id:
        raw_e = m_id.group(1).lower()
        effort = "xhigh" if raw_e == "extra" else raw_e
        base_id = mid[: m_id.start()]

    base_label = label
    m_lbl = EFFORT_LABEL_RE.search(label)
    if m_lbl:
        if not effort:
            raw_e = m_lbl.group(1).lower()
            effort = "xhigh" if raw_e == "extra" else raw_e
        base_label = label[: m_lbl.start()].strip()

    # Clean duplicate id appended in parentheses if it matches base_id
    if base_label.lower() == base_id.lower() and "-" in base_id:
        base_label = base_id.replace("-", " ").title()
    return base_id, base_label, effort


def _canonical_provider(model_id: str, label: str) -> str:
    low = (model_id + " " + label).lower()
    if "claude" in low or "opus" in low or "sonnet" in low:
        return "claude"
    if "orchestrator" in low:
        return "orchestrator"
    return "gemini"


def _pretty_model_label(base_id: str, label: str) -> str:
    low_id = base_id.lower()
    if label and label.lower() != low_id and not re.match(r"^[a-z0-9._:/-]+$", label):
        return label
    known = {
        "gemini-4-neon": "Gemini Neon",
        "gemini-neon": "Gemini Neon",
        "gemini-4-carbon": "Gemini Carbon",
        "gemini-carbon": "Gemini Carbon",
        "gemini-4-helium": "Gemini Helium",
        "gemini-helium": "Gemini Helium",
        "gemini-4-hydrogen": "Gemini Hydrogen",
        "gemini-hydrogen": "Gemini Hydrogen",
        "gemini-pro-orchestrator": "Orchestrator",
        "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
        "gemini-pro-orchestrator-carbon": "Orchestrator (Carbon)",
        "claude-opus-5-5": "Claude Opus 5.5",
        "claude-sonnet-5-5": "Claude Sonnet 5.5",
    }
    if low_id in known:
        return known[low_id]
    return re.sub(r"[-_]+", " ", base_id).title()


EFFORT_WORDS = {"low", "medium", "high", "xhigh", "extra", "max", "fast", "thinking"}


def _parse_single_model_line(line: str) -> tuple[str, str] | None:
    """Parse lines like:
    - 'gemini-4-neon-high Gemini Neon (High)'
    - 'gemini-4-neon-high   Gemini Neon'
    - 'Gemini Neon (gemini-4-neon-high)'
    - 'gemini-helium-medium'
    """
    # 1) Prefer "<model-id> <optional display name>" first so trailing "(High)" is NOT treated as an ID
    m_ws = re.match(r"^([a-zA-Z0-9][a-zA-Z0-9._:/-]{2,})(?:\s+(.+))?$", line)
    if m_ws:
        mid = m_ws.group(1).strip().strip("`")
        lbl = (m_ws.group(2) or "").strip()
        if "-" in mid or any(ch.isdigit() for ch in mid):
            return mid, lbl or mid

    # 2) Fallback: "Display Name (model-id)" where parenthesized token is a real ID (not an effort tag)
    m_paren = re.match(r"^(.+?)\s*\(([a-zA-Z0-9][a-zA-Z0-9._:/-]{2,})\)\s*$", line)
    if m_paren:
        cand_id = m_paren.group(2).strip()
        if cand_id.lower() not in EFFORT_WORDS and ("-" in cand_id or any(ch.isdigit() for ch in cand_id)):
            return cand_id, m_paren.group(1).strip()

    return None


def parse_models_output(raw: str) -> list[dict[str, Any]]:
    """Parse `agy models` output and deduplicate effort variants into single clean models."""
    groups: dict[str, dict[str, Any]] = {}

    def register(mid: str, label: str) -> None:
        base_id, base_label, effort = _split_model_effort(mid, label)
        if not base_id:
            return
        # Collapse exact orchestrator neon suffix into display name
        pretty = _pretty_model_label(base_id, base_label)
        provider = _canonical_provider(base_id, pretty)
        entry = groups.setdefault(
            base_id,
            {
                "id": base_id,
                "label": pretty,
                "provider": provider,
                "is_new": any(k in base_id.lower() for k in ("neon", "helium", "orchestrator")),
                "supports_xhigh": False,
                "variants": {},
            },
        )
        if pretty and len(pretty) < len(entry["label"]):
            entry["label"] = pretty
        if effort:
            entry["variants"][effort] = mid
            if effort == "xhigh":
                entry["supports_xhigh"] = True
        else:
            entry["supports_xhigh"] = "neon" in base_id.lower() or entry["supports_xhigh"]

    for raw_line in strip_ansi(raw).splitlines():
        line = raw_line.strip().lstrip("•*-→> ").strip()
        if not line or line.lower().startswith(("available", "models", "usage", "note:", "---", "id ")):
            continue
        if line.startswith("{"):
            try:
                item = json.loads(line)
                mid = str(item.get("id") or item.get("name") or "").strip()
                label = str(item.get("label") or item.get("display_name") or mid).strip()
                if mid:
                    register(mid, label)
                continue
            except json.JSONDecodeError:
                pass
        parsed = _parse_single_model_line(line)
        if parsed:
            register(parsed[0], parsed[1])

    # Sort nicely to match Antigravity App order
    order_rank = [
        "neon",
        "carbon",
        "helium",
        "hydrogen",
        "orchestrator",
        "claude-opus",
        "claude-sonnet",
    ]

    def sort_key(item: dict[str, Any]) -> tuple[int, str]:
        low = (item["id"] + " " + item["label"]).lower()
        for idx, token in enumerate(order_rank):
            if token in low and (token != "neon" or "orchestrator" not in low):
                return (idx, item["label"])
        return (len(order_rank), item["label"])

    result = sorted(groups.values(), key=sort_key)
    return result if result else FALLBACK_MODELS


def resolve_model_and_effort(model_id: str, effort: str) -> tuple[str, str | None]:
    """Avoid --effort conflict when agy models publishes pre-scoped effort variants."""
    eff = effort.lower() if effort.lower() in EFFORT_LEVELS else "high"
    if not model_id:
        return "", eff
    # If caller already passed a suffixed model id, don't duplicate --effort
    if EFFORT_SUFFIX_RE.search(model_id):
        return model_id, None
    for m in _models_cache.get("models", []):
        if m.get("id") == model_id:
            variants = m.get("variants") or {}
            if variants:
                # Pick exact variant if available, else nearest fallback
                if eff in variants:
                    return variants[eff], None
                for fb in ("high", "medium", "low"):
                    if fb in variants:
                        return variants[fb], None
                return next(iter(variants.values())), None
    return model_id, eff


def get_available_models(force: bool = False) -> list[dict[str, str]]:
    now = time.time()
    if not force and now - _models_cache["ts"] < 60 and _models_cache["models"]:
        return _models_cache["models"]
    agy = find_agy_bin()
    if not agy:
        return FALLBACK_MODELS
    try:
        res = subprocess.run(
            [agy, "models"],
            capture_output=True,
            text=True,
            timeout=10,
            env=build_env(),
        )
        combined = "\n".join(filter(None, [res.stdout, res.stderr]))
        logger.info("[agy models] rc=%s raw=%s", res.returncode, combined.replace("\n", " | ")[:800])
        models = parse_models_output(combined)
        _models_cache["ts"] = now
        _models_cache["models"] = models
        return models
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not fetch models from agy: %s", exc)
        return FALLBACK_MODELS

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("antigravity_web")

ANSI_RE = re.compile(
    r"\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC sequences (e.g. OSC 8 links, OSC 11 queries)
    r"|\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])"  # CSI and standard ANSI sequences
)
OSC8_RESIDUE_RE = re.compile(r"8;id=[^;]*;([^;\x07\x1B]+?)(?:8;;|→|$)")
URL_RE = re.compile(r"https://[^\s\x00-\x1f<>\"'\\]+")

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def strip_ansi(text: str) -> str:
    cleaned = ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"8;id=[^;]*;", "", cleaned)
    cleaned = cleaned.replace("8;;", "").replace("11;?", "")
    return cleaned


def find_agy_bin() -> str | None:
    return shutil.which("agy")


def get_agy_version() -> str | None:
    agy = find_agy_bin()
    if not agy:
        return None
    try:
        res = subprocess.run(
            [agy, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            env=build_env(),
        )
        out = (res.stdout or res.stderr or "").strip()
        return out.splitlines()[0] if out else "installed"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not check agy version: %s", exc)
        return "unknown"


def build_env() -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(HOME_DIR)
    env["PATH"] = f"/usr/local/bin:{HOME_DIR}/.local/bin:{env.get('PATH', '')}"
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    env["TERM"] = "xterm-256color"
    return env


def has_auth_files() -> bool:
    """Best-effort check for cached Google OAuth credentials under /data/.gemini."""
    gemini_dir = HOME_DIR / ".gemini"
    if not gemini_dir.exists():
        return False
    for path in gemini_dir.rglob("*"):
        if path.is_file():
            name = path.name.lower()
            if any(k in name for k in ("oauth", "cred", "token", "auth", "account")):
                if path.stat().st_size > 10:
                    return True
    return False


# ---------------------------------------------------------------------------
# Session Store
# ---------------------------------------------------------------------------


class SessionStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"sessions": {}}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("sessions"), dict):
                    self.data = loaded
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to load sessions.json: %s", exc)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def list_sessions(self) -> list[dict[str, Any]]:
        sessions = list(self.data["sessions"].values())
        sessions.sort(key=lambda s: s.get("updated_at", 0), reverse=True)
        return [
            {
                "id": s["id"],
                "title": s.get("title", "Nueva conversación"),
                "agy_conversation_id": s.get("agy_conversation_id"),
                "created_at": s.get("created_at", 0),
                "updated_at": s.get("updated_at", 0),
                "message_count": len(s.get("messages", [])),
            }
            for s in sessions
        ]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self.data["sessions"].get(session_id)

    def create_session(self, title: str = "Nueva conversación") -> dict[str, Any]:
        sid = uuid.uuid4().hex[:12]
        now = time.time()
        session = {
            "id": sid,
            "title": title,
            "agy_conversation_id": None,
            "created_at": now,
            "updated_at": now,
            "messages": [],
        }
        self.data["sessions"][sid] = session
        self._save()
        return session

    def delete_session(self, session_id: str) -> bool:
        if session_id in self.data["sessions"]:
            del self.data["sessions"][session_id]
            self._save()
            return True
        return False

    def append_message(self, session_id: str, message: dict[str, Any]) -> None:
        session = self.data["sessions"].get(session_id)
        if not session:
            return
        session.setdefault("messages", []).append(message)
        session["updated_at"] = time.time()
        if session.get("title") == "Nueva conversación" and message.get("role") == "user":
            text = (message.get("text") or "").strip().replace("\n", " ")
            if text:
                session["title"] = (text[:46] + "…") if len(text) > 46 else text
        self._save()

    def set_agy_conversation_id(self, session_id: str, conv_id: str) -> None:
        session = self.data["sessions"].get(session_id)
        if not session:
            return
        session["agy_conversation_id"] = conv_id
        session["updated_at"] = time.time()
        self._save()


store = SessionStore(SESSIONS_FILE)


# ---------------------------------------------------------------------------
# Interactive PTY Auth Flow (Official Google OAuth via agy CLI)
# ---------------------------------------------------------------------------


class AuthFlowManager:
    def __init__(self) -> None:
        self.master_fd: int | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self.running: bool = False
        self.output_buffer: str = ""
        self.detected_url: str | None = None
        self.exit_code: int | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "detected_url": self.detected_url,
            "output": self.output_buffer[-4000:],
            "exit_code": self.exit_code,
            "has_auth_files": has_auth_files(),
        }

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_locked()
            agy = find_agy_bin()
            if not agy:
                return {"error": "agy CLI no está instalado en el contenedor."}

            self.output_buffer = ""
            self.detected_url = None
            self.exit_code = None

            master_fd, slave_fd = pty.openpty()
            # Set very wide terminal dimensions so long OAuth URLs never wrap
            try:
                winsize = struct.pack("HHHH", 50, 1000, 0, 0)
                fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)
            except Exception:  # noqa: BLE001
                pass

            self.master_fd = master_fd
            self.proc = subprocess.Popen(
                [agy],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=WORKSPACE_DIR if Path(WORKSPACE_DIR).exists() else str(HOME_DIR),
                env=build_env(),
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            self.running = True

            loop = asyncio.get_running_loop()
            self._reader_task = loop.create_task(self._read_loop())
            return self.status()

    async def _read_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self.running and self.master_fd is not None:
            try:
                chunk = await loop.run_in_executor(None, self._read_once, self.master_fd)
            except OSError:
                break
            if chunk:
                text = strip_ansi(chunk.decode("utf-8", errors="replace"))
                self.output_buffer += text
                if len(self.output_buffer) > 20000:
                    self.output_buffer = self.output_buffer[-12000:]
                self._detect_url()
            if self.proc is not None and self.proc.poll() is not None:
                self.exit_code = self.proc.returncode
                break
            await asyncio.sleep(0.05)

        self.running = False
        if self.proc is not None and self.exit_code is None:
            self.exit_code = self.proc.poll()

    @staticmethod
    def _read_once(fd: int) -> bytes:
        r, _, _ = select.select([fd], [], [], 0.25)
        if not r:
            return b""
        return os.read(fd, 4096)

    def _detect_url(self) -> None:
        # Remove line breaks that split a long OAuth URL inside the box/terminal
        normalized = self.output_buffer.replace("\r", "")
        matches = URL_RE.findall(normalized)
        if not matches:
            return
        for url in reversed(matches):
            clean = url.rstrip(".,);]")
            for marker in ("8;;", "→", "─"):
                if marker in clean:
                    clean = clean.split(marker, 1)[0]
            if "accounts.google.com" in clean:
                # Only surface the Google OAuth URL when it is complete
                if "response_type=" in clean and "client_id=" in clean and "state=" in clean:
                    self.detected_url = clean
                    return
            elif "oauth" in clean.lower() and "response_type=" in clean:
                self.detected_url = clean
                return

    async def send_input(self, text: str, press_enter: bool = True) -> dict[str, Any]:
        if not self.running or self.master_fd is None:
            return {"error": "No hay una sesión de login activa."}
        payload = text + ("\r" if press_enter else "")
        try:
            os.write(self.master_fd, payload.encode("utf-8"))
        except OSError as exc:
            return {"error": f"No se pudo enviar entrada al proceso: {exc}"}
        await asyncio.sleep(0.15)
        return self.status()

    async def send_key(self, key: str) -> dict[str, Any]:
        if not self.running or self.master_fd is None:
            return {"error": "No hay una sesión de login activa."}
        key_map = {
            "enter": "\r",
            "tab": "\t",
            "shift_tab": "\x1b[Z",
            "up": "\x1b[A",
            "down": "\x1b[B",
            "left": "\x1b[D",
            "right": "\x1b[C",
            "space": " ",
            "esc": "\x1b",
            "ctrl_c": "\x03",
            "ctrl_d": "\x04",
        }
        seq = key_map.get(key.lower())
        if seq is None:
            return {"error": f"Tecla no soportada: {key}"}
        try:
            os.write(self.master_fd, seq.encode("utf-8"))
        except OSError as exc:
            return {"error": f"No se pudo enviar tecla al proceso: {exc}"}
        await asyncio.sleep(0.15)
        return self.status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_locked()
            return self.status()

    async def _stop_locked(self) -> None:
        self.running = False
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                    await asyncio.sleep(0.3)
                if self.proc.poll() is None:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
            self.proc = None
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None


auth_manager = AuthFlowManager()


# ---------------------------------------------------------------------------
# Active Chat Process Registry (allows clean Stop button)
# ---------------------------------------------------------------------------

active_procs: dict[str, asyncio.subprocess.Process] = {}


def extract_stream_event(obj: dict[str, Any]) -> list[tuple[str, Any]]:
    """Normalize diverse agy stream-json event shapes into UI events."""
    events: list[tuple[str, Any]] = []

    conv_id = obj.get("conversation_id") or obj.get("session_id")
    if isinstance(conv_id, str) and conv_id:
        events.append(("conversation_id", conv_id))

    ev_type = str(obj.get("type") or obj.get("event") if not isinstance(obj.get("event"), dict) else obj.get("type") or "").lower()

    # Error events
    if ev_type in ("error", "failed") or (isinstance(obj.get("error"), str) and obj.get("error")):
        msg = obj.get("error") or obj.get("message") or json.dumps(obj, ensure_ascii=False)
        events.append(("error", str(msg)))
        return events

    # Tool / step_update events
    if "tool" in ev_type or ev_type == "step_update":
        tool_name = (
            obj.get("name")
            or obj.get("tool")
            or obj.get("step_type")
            or (obj.get("tool_call", {}) if isinstance(obj.get("tool_call"), dict) else {}).get("name")
            or "herramienta"
        )
        # Some step_update events carry assistant text too
        step_text = obj.get("text") or obj.get("content")
        if isinstance(step_text, str) and step_text and ev_type == "step_update":
            events.append(("delta", step_text))
        else:
            events.append(("status", f"Usando {tool_name}..."))
        return events

    # Final result / turn complete
    if ev_type in ("result", "done", "complete"):
        raw_res = obj.get("result")
        result_text = None
        if isinstance(raw_res, dict):
            result_text = raw_res.get("output") or raw_res.get("response") or raw_res.get("text")
        elif isinstance(raw_res, str):
            result_text = raw_res
        if not result_text:
            result_text = obj.get("response") or obj.get("text") or obj.get("output")
        if isinstance(result_text, str) and result_text:
            events.append(("final_text", result_text))
        elif str(obj.get("status", "")).upper() == "ERROR":
            events.append(("error", json.dumps(obj, ensure_ascii=False)))
        return events

    # Nested stream_event shape: {"type": "stream_event", "event": {"delta": {"text": "..."}}}
    if ev_type == "stream_event" and isinstance(obj.get("event"), dict):
        inner = obj["event"]
        inner_delta = inner.get("delta")
        if isinstance(inner_delta, dict):
            dtext = inner_delta.get("text") or inner_delta.get("content")
            if isinstance(dtext, str) and dtext:
                events.append(("delta", dtext))
                return events
        elif isinstance(inner_delta, str) and inner_delta:
            events.append(("delta", inner_delta))
            return events

    # Flat delta string or dict
    delta = obj.get("delta")
    if isinstance(delta, str) and delta:
        events.append(("delta", delta))
        return events
    if isinstance(delta, dict):
        dtext = delta.get("text") or delta.get("content")
        if isinstance(dtext, str) and dtext:
            events.append(("delta", dtext))
            return events

    # Native agy {"type": "message", "role": "assistant", "content": "...", "delta": true}
    if ev_type == "message" and str(obj.get("role") or "").lower() in ("assistant", "model", ""):
        content = obj.get("content")
        if isinstance(content, str) and content:
            events.append(("delta" if obj.get("delta") is True else "message_text", content))
            return events

    message = obj.get("message")
    if isinstance(message, dict):
        role = str(message.get("role") or "").lower()
        content = message.get("content")
        if role in ("assistant", "model", "") and content:
            if isinstance(content, str):
                events.append(("message_text", content))
            elif isinstance(content, list):
                parts: list[str] = []
                for item in content:
                    if isinstance(item, str):
                        parts.append(item)
                    elif isinstance(item, dict):
                        if item.get("type") == "text" and isinstance(item.get("text"), str):
                            parts.append(item["text"])
                        elif item.get("type") in ("tool_use", "tool_call"):
                            tname = item.get("name") or "herramienta"
                            events.append(("status", f"Usando {tname}..."))
                if parts:
                    events.append(("message_text", "".join(parts)))
        return events

    # Generic text fallback
    text_val = obj.get("text") or obj.get("content") or obj.get("response")
    if isinstance(text_val, str) and text_val and ev_type not in ("user", "system", "init", "start"):
        events.append(("delta", text_val))

    return events


# ---------------------------------------------------------------------------
# HTTP Handlers
# ---------------------------------------------------------------------------


async def handle_index(_request: web.Request) -> web.Response:
    index_path = STATIC_DIR / "index.html"
    return web.FileResponse(index_path)


async def handle_status(_request: web.Request) -> web.Response:
    agy_bin = find_agy_bin()
    ui = load_ui_settings()
    return web.json_response(
        {
            "agy_installed": bool(agy_bin),
            "agy_path": agy_bin,
            "agy_version": get_agy_version() if agy_bin else None,
            "workspace_dir": WORKSPACE_DIR,
            "workspace_exists": Path(WORKSPACE_DIR).exists(),
            "model": ui["model"],
            "effort": ui["effort"],
            "permission_mode": ui["permission_mode"],
            "max_upload_mb": MAX_UPLOAD_MB,
            "ha_api_available": bool(SUPERVISOR_TOKEN),
            "has_auth_files": has_auth_files(),
            "auth_running": auth_manager.running,
        }
    )


async def handle_models(request: web.Request) -> web.Response:
    force = request.query.get("refresh") == "1"
    loop = asyncio.get_running_loop()
    models = await loop.run_in_executor(None, get_available_models, force)
    ui = load_ui_settings()
    return web.json_response(
        {"models": models, "current_model": ui["model"], "current_effort": ui["effort"]}
    )


async def handle_get_settings(_request: web.Request) -> web.Response:
    return web.json_response(load_ui_settings())


async def handle_set_settings(request: web.Request) -> web.Response:
    body = await request.json()
    updated = save_ui_settings(body if isinstance(body, dict) else {})
    return web.json_response(updated)


async def handle_auth_status(_request: web.Request) -> web.Response:
    return web.json_response(auth_manager.status())


async def handle_auth_start(_request: web.Request) -> web.Response:
    result = await auth_manager.start()
    status_code = 400 if "error" in result else 200
    return web.json_response(result, status=status_code)


async def handle_auth_input(request: web.Request) -> web.Response:
    body = await request.json()
    if "key" in body and body["key"]:
        result = await auth_manager.send_key(str(body["key"]))
    else:
        text = str(body.get("text", ""))
        press_enter = bool(body.get("enter", True))
        result = await auth_manager.send_input(text, press_enter=press_enter)
    status_code = 400 if "error" in result else 200
    return web.json_response(result, status=status_code)


async def handle_auth_stop(_request: web.Request) -> web.Response:
    result = await auth_manager.stop()
    return web.json_response(result)


async def handle_auth_logout(_request: web.Request) -> web.Response:
    await auth_manager.stop()
    gemini_dir = HOME_DIR / ".gemini"
    removed = []
    if gemini_dir.exists():
        for path in list(gemini_dir.rglob("*")):
            if path.is_file() and any(
                k in path.name.lower() for k in ("oauth", "cred", "token", "auth", "account")
            ):
                try:
                    path.unlink()
                    removed.append(str(path.name))
                except OSError:
                    pass
    return web.json_response({"ok": True, "removed": removed, "has_auth_files": has_auth_files()})


async def handle_list_sessions(_request: web.Request) -> web.Response:
    return web.json_response({"sessions": store.list_sessions()})


async def handle_create_session(request: web.Request) -> web.Response:
    title = "Nueva conversación"
    try:
        body = await request.json()
        if isinstance(body.get("title"), str) and body["title"].strip():
            title = body["title"].strip()[:60]
    except Exception:  # noqa: BLE001
        pass
    session = store.create_session(title=title)
    return web.json_response(session)


async def handle_get_session(request: web.Request) -> web.Response:
    sid = request.match_info["session_id"]
    session = store.get_session(sid)
    if not session:
        return web.json_response({"error": "Sesión no encontrada"}, status=404)
    return web.json_response(session)


async def handle_delete_session(request: web.Request) -> web.Response:
    sid = request.match_info["session_id"]
    ok = store.delete_session(sid)
    if not ok:
        return web.json_response({"error": "Sesión no encontrada"}, status=404)
    return web.json_response({"ok": True})


async def handle_upload(request: web.Request) -> web.Response:
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    reader = await request.multipart()
    uploaded: list[dict[str, Any]] = []

    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name != "file":
            continue
        raw_name = part.filename or "upload.bin"
        ext = Path(raw_name).suffix.lower()
        safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(raw_name).stem)[:40] or "archivo"
        stored_name = f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{safe_stem}{ext}"
        dest = UPLOADS_DIR / stored_name

        size = 0
        try:
            with dest.open("wb") as fh:
                while True:
                    chunk = await part.read_chunk(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        fh.close()
                        dest.unlink(missing_ok=True)
                        return web.json_response(
                            {"error": f"El archivo supera el límite de {MAX_UPLOAD_MB} MB."},
                            status=413,
                        )
                    fh.write(chunk)
        except Exception as exc:  # noqa: BLE001
            dest.unlink(missing_ok=True)
            return web.json_response({"error": f"Error al guardar archivo: {exc}"}, status=500)

        mime = part.headers.get("Content-Type") or mimetypes.guess_type(raw_name)[0] or "application/octet-stream"
        is_image = ext in IMAGE_EXTENSIONS or mime.startswith("image/")
        uploaded.append(
            {
                "id": uuid.uuid4().hex[:8],
                "name": raw_name,
                "stored_name": stored_name,
                "path": str(dest),
                "size": size,
                "mime": mime,
                "is_image": is_image,
                "url": f"./api/uploads/{stored_name}",
            }
        )

    if not uploaded:
        return web.json_response({"error": "No se recibieron archivos."}, status=400)
    return web.json_response({"files": uploaded})


async def handle_get_upload(request: web.Request) -> web.Response:
    name = Path(request.match_info["filename"]).name
    target = UPLOADS_DIR / name
    if not target.exists() or not target.is_file():
        return web.Response(status=404)
    return web.FileResponse(target)


async def handle_chat_stop(request: web.Request) -> web.Response:
    body = await request.json()
    sid = str(body.get("session_id", ""))
    proc = active_procs.get(sid)
    if not proc:
        return web.json_response({"ok": False, "message": "No hay proceso activo."})
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    return web.json_response({"ok": True})


async def handle_chat_stream(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    sid = str(body.get("session_id") or "").strip()
    user_text = str(body.get("message") or "").strip()
    attachments = body.get("attachments") or []
    ui = load_ui_settings()
    model_req = str(body.get("model") if "model" in body else ui["model"]).strip()
    effort_req = str(body.get("effort") if "effort" in body else ui["effort"]).strip().lower()
    model_override, effort_flag = resolve_model_and_effort(model_req, effort_req)
    active_perm_mode = ui["permission_mode"]

    if not user_text and not attachments:
        return web.json_response({"error": "El mensaje está vacío."}, status=400)

    agy = find_agy_bin()
    if not agy:
        return web.json_response({"error": "agy CLI no está instalado."}, status=500)

    session = store.get_session(sid) if sid else None
    if not session:
        session = store.create_session()
        sid = session["id"]

    # Build prompt including uploaded file paths so agy can inspect them
    prompt_parts: list[str] = []
    if attachments:
        lines = []
        for att in attachments:
            apath = att.get("path")
            if apath and Path(apath).exists():
                kind = "imagen" if att.get("is_image") else "archivo"
                lines.append(f"- {kind}: {apath}")
        if lines:
            prompt_parts.append("Archivos adjuntos por el usuario (léelos si es necesario):\n" + "\n".join(lines))
    if user_text:
        prompt_parts.append(user_text)
    full_prompt = "\n\n".join(prompt_parts)

    user_msg = {
        "id": uuid.uuid4().hex[:8],
        "role": "user",
        "text": user_text,
        "attachments": attachments,
        "timestamp": time.time(),
    }
    store.append_message(sid, user_msg)

    # Prepare SSE response
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    await resp.prepare(request)

    async def send_event(event_type: str, data: dict[str, Any]) -> None:
        payload = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        try:
            await resp.write(payload.encode("utf-8"))
        except ConnectionResetError:
            pass

    await send_event("session", {"session_id": sid, "title": session["title"]})
    await send_event("status", {"text": "Ejecutando Antigravity..."})

    cmd = [agy, "--output-format", "stream-json", "--add-dir", str(UPLOADS_DIR)]
    if session.get("agy_conversation_id"):
        cmd.extend(["--conversation", str(session["agy_conversation_id"])])
    if model_override:
        cmd.extend(["--model", model_override])
    if effort_flag:
        cmd.extend(["--effort", effort_flag])
    if active_perm_mode == "auto-approve":
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(["-p", full_prompt])

    cwd = WORKSPACE_DIR if Path(WORKSPACE_DIR).exists() else str(HOME_DIR)
    logger.info("Running agy in %s for session %s: %s", cwd, sid, " ".join(cmd[:-1]))

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=build_env(),
        start_new_session=True,
    )
    active_procs[sid] = proc

    accumulated = ""
    stderr_lines: list[str] = []
    got_final_text = False

    async def read_stderr() -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            decoded = strip_ansi(line.decode("utf-8", errors="replace")).strip()
            if decoded:
                logger.info("[agy stderr] %s", decoded)
                stderr_lines.append(decoded)
                if len(stderr_lines) > 40:
                    stderr_lines.pop(0)

    stderr_task = asyncio.create_task(read_stderr())

    try:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                clean = strip_ansi(raw)
                accumulated += ("" if not accumulated else "\n") + clean
                await send_event("delta", {"text": ("" if accumulated == clean else "\n") + clean})
                continue

            if not isinstance(obj, dict):
                continue

            logger.info("[agy event] %s", raw[:400])
            for kind, val in extract_stream_event(obj):
                if kind == "conversation_id":
                    store.set_agy_conversation_id(sid, val)
                elif kind == "status":
                    await send_event("status", {"text": val})
                elif kind == "error":
                    await send_event("error", {"text": val})
                elif kind == "delta":
                    accumulated += val
                    await send_event("delta", {"text": val})
                elif kind in ("message_text", "final_text"):
                    if kind == "final_text":
                        got_final_text = True
                    # Avoid duplicating text already streamed as deltas
                    if not accumulated:
                        accumulated = val
                        await send_event("replace", {"text": val})
                    elif val != accumulated and len(val) >= len(accumulated) and val.startswith(accumulated[:40]):
                        accumulated = val
                        await send_event("replace", {"text": val})
                    elif not got_final_text and val not in accumulated:
                        sep = "\n\n" if accumulated else ""
                        accumulated += sep + val
                        await send_event("delta", {"text": sep + val})

        await proc.wait()
        await stderr_task
    except asyncio.CancelledError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        active_procs.pop(sid, None)

    if not accumulated and stderr_lines:
        err_text = "\n".join(stderr_lines[-12:])
        if proc.returncode not in (0, None):
            await send_event("error", {"text": err_text})
        else:
            accumulated = err_text
            await send_event("replace", {"text": accumulated})

    assistant_msg = {
        "id": uuid.uuid4().hex[:8],
        "role": "assistant",
        "text": accumulated or ("(Proceso detenido)" if proc.returncode in (-15, -9) else "(Sin respuesta)"),
        "timestamp": time.time(),
        "exit_code": proc.returncode,
    }
    store.append_message(sid, assistant_msg)

    await send_event("done", {"session_id": sid, "exit_code": proc.returncode})
    await resp.write_eof()
    return resp


def create_app() -> web.Application:
    app = web.Application(client_max_size=max(MAX_UPLOAD_MB, 10) * 1024 * 1024 + 1024 * 1024)
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/models", handle_models)
    app.router.add_get("/api/settings", handle_get_settings)
    app.router.add_post("/api/settings", handle_set_settings)
    app.router.add_get("/api/auth/status", handle_auth_status)
    app.router.add_post("/api/auth/start", handle_auth_start)
    app.router.add_post("/api/auth/input", handle_auth_input)
    app.router.add_post("/api/auth/stop", handle_auth_stop)
    app.router.add_post("/api/auth/logout", handle_auth_logout)
    app.router.add_get("/api/sessions", handle_list_sessions)
    app.router.add_post("/api/sessions", handle_create_session)
    app.router.add_get("/api/sessions/{session_id}", handle_get_session)
    app.router.add_delete("/api/sessions/{session_id}", handle_delete_session)
    app.router.add_post("/api/upload", handle_upload)
    app.router.add_get("/api/uploads/{filename}", handle_get_upload)
    app.router.add_post("/api/chat", handle_chat_stream)
    app.router.add_post("/api/chat/stop", handle_chat_stop)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8099, access_log=logger)
