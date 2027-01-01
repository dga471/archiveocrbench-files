#!/usr/bin/env python3
"""Zero-dependency ArchiveOCRBench Colleague OCR Queue Runner (Python 3.9+ stdlib).

Hardened after cross-family Codex (gpt-6.2-sol) code review:
- Supports Anthropic (Claude Code `claude -p`), OpenAI (Codex CLI `codex exec`),
  and Google (Antigravity `agy` CLI) strictly on the user's signed-in subscription.
- Positive subscription-only auth check + real 1-image synthetic PNG smoke check
  during preflight before claiming any archival stratum.
- Strict tool & config isolation, explicit UTF-8 subprocess pipes (Windows-safe),
  OS file-descriptor lock (`fcntl.flock` / `msvcrt.locking`, never `os.kill`),
  and system-curl TLS fallback WITHOUT `-X POST` (safe across Apps Script 302 redirects).
- Offloads disk immediately: unpacks only pending pages of one leased stratum,
  deletes each image immediately after reading, deletes local batch JSONs only after
  exact server `batch_id` receipt, replays interrupted batches on startup, and cleans
  scratch inside `finally` blocks.
- Claude 5-hour window pacing + structured CLI limit detection (never scans OCR text),
  interruptible sleeps, and automatic 7-day weekly counter rollover.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib
from typing import Any

RUNNER_VERSION = "colleague-queue-runner-v2.2"
VALID_FAMILIES = ("claude", "codex", "gemini")

# Conservative estimated page ceilings at 100% of a weekly subscription window, by plan tier.
TIER_WEEKLY_100PCT_PAGES: dict[str, dict[str, int]] = {
    "claude": {"pro": 220, "team": 500, "max_5x": 1100, "max_20x": 3600},
    "codex": {"plus": 400, "team": 800, "pro": 3500},
    "gemini": {"standard": 1000, "team": 1500, "ultra": 4000},
}
DEFAULT_TIER_BY_FAMILY: dict[str, str] = {
    "claude": "pro",
    "codex": "plus",
    "gemini": "standard",
}
CLAUDE_TIER_5H_WINDOW_PAGES: dict[str, int] = {
    "pro": 30,
    "team": 55,
    "max_5x": 140,
    "max_20x": 360,
}
DEFAULT_WEEKLY_100PCT_PAGES: dict[str, int] = {
    fam: TIER_WEEKLY_100PCT_PAGES[fam][DEFAULT_TIER_BY_FAMILY[fam]]
    for fam in VALID_FAMILIES
}

DEFAULT_CLAUDE_5H_WINDOW_PAGES = 55
UPLOAD_BATCH_SIZE = 15
PAGE_TIMEOUT_S = 300
MAX_ZIP_EXTRACT_BYTES = 512 * 1024 * 1024
MAX_CONSECUTIVE_INFRA_ERRORS = 3

# Only matched against CLI error envelopes / stderr / non-zero exits — NEVER OCR text.
LIMIT_RE = re.compile(
    r"weekly limit|5[\s-]*hour limit|session limit|usage limit|hit your limit|"
    r"rate[\s_-]*limit|too many requests|resource_exhausted|out of credits|"
    r"insufficient[\s_-]*quota|quota exhausted|limit reached|\b429\b",
    re.I,
)
# Only matched against CLI error envelopes / stderr / non-zero exits — NEVER OCR text.
SAFETY_FILTER_RE = re.compile(
    r"content safety filters|copyrighted (?:works|material)|\bRECITATION\b|"
    r"content_filter|prohibited_content|safety_filter|blocked by .*safety",
    re.I,
)
WEEKLY_LIMIT_RE = re.compile(r"weekly limit|weekly quota|weekly usage", re.I)
RESET_TIME_RE = re.compile(
    r"resets?\s+(?:at\s+)?(?:(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(?P<day>\d{1,2})\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?\s*\((?P<tz>[^)]+)\)",
    re.I,
)
AGY_CONV_ID_RE = re.compile(r'"conversation_id"\s*:\s*"([A-Za-z0-9][A-Za-z0-9._-]{7,127})"')


class LimitHitError(RuntimeError):
    """Raised when the CLI reports a session, 5-hour, rate, or weekly usage limit."""

    def __init__(self, message: str, *, is_weekly: bool = False, reset_at_iso: str | None = None):
        super().__init__(message)
        self.is_weekly = is_weekly
        self.reset_at_iso = reset_at_iso


class LockError(RuntimeError):
    """Raised when another runner instance already holds the workdir lock."""


class StaleLeaseError(RuntimeError):
    """Raised when the server reports our lease expired or was reassigned."""


class FatalPartError(RuntimeError):
    """Raised when a stratum part cannot be downloaded due to a server-side error."""


class ModelEntitlementError(RuntimeError):
    """Raised when the CLI reports a requested model is unavailable on the user's plan."""


MODEL_ENTITLEMENT_RE = re.compile(
    r"model_not_found|"
    r"(?:unknown|invalid|unsupported|unavailable)\s+model|"
    r"model\b[^\n]{0,80}\b(?:not\s+(?:found|available|supported|allowed|enabled|accessible)|is\s+not\s+available|does\s+not\s+exist)|"
    r"does\s+not\s+have\s+access\s+to\b[^\n]{0,80}\bmodel|"
    r"not\s+available\s+(?:on|for)\s+your\s+(?:plan|account|subscription|tier)|"
    r"requires\s+(?:a\s+)?(?:max|pro|ultra)\s+(?:plan|subscription)",
    re.I,
)


def classify_model_entitlement_error(
    *,
    returncode: int,
    stdout: str,
    stderr: str,
    envelope_error: str | None = None,
) -> ModelEntitlementError | None:
    """Detect plan/model-unavailability errors strictly from structured error envelopes or stderr.

    Never scans raw stdout so OCR transcription text can never trigger an entitlement fallback.
    """
    if returncode == 0 and not envelope_error:
        return None
    blob = "\n".join(x for x in (envelope_error or "", stderr or "") if x).strip()
    if blob and MODEL_ENTITLEMENT_RE.search(blob):
        return ModelEntitlementError(blob[:400])
    return None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def make_synthetic_smoke_png() -> bytes:
    """Create a tiny valid high-contrast PNG displaying '1892' using stdlib only (no Pillow)."""
    glyphs = {
        "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
        "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
        "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
        "2": ["01110", "10001", "00001", "00110", "01000", "10000", "11111"],
    }
    scale = 6
    margin = 18
    char_w, char_h, gap = 5, 7, 2
    text = "1892"
    grid_w = len(text) * (char_w + gap) - gap
    w = grid_w * scale + 2 * margin
    h = char_h * scale + 2 * margin
    rows_raw = bytearray()
    for y in range(h):
        rows_raw.append(0)  # PNG filter type 0
        for x in range(w):
            dark = False
            gx = (x - margin) // scale
            gy = (y - margin) // scale
            if 0 <= gy < char_h and 0 <= gx < grid_w:
                ci = gx // (char_w + gap)
                lx = gx % (char_w + gap)
                if ci < len(text) and lx < char_w:
                    dark = glyphs[text[ci]][gy][lx] == "1"
            v = 18 if dark else 248
            rows_raw.extend((v, v, v))

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows_raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def compute_weekly_page_budget(
    family: str,
    weekly_pct: int,
    override_max: int | None = None,
    *,
    tier: str | None = None,
) -> int:
    if override_max is not None:
        if int(override_max) <= 0:
            raise ValueError("--max-pages must be a positive integer.")
        return int(override_max)
    pct = int(weekly_pct)
    if not (5 <= pct <= 100):
        raise ValueError("--weekly-pct must be between 5 and 100.")
    tiers = TIER_WEEKLY_100PCT_PAGES.get(family) or {}
    t = (tier or DEFAULT_TIER_BY_FAMILY.get(family, "")).strip().lower()
    base = tiers.get(t) or DEFAULT_WEEKLY_100PCT_PAGES.get(family, 500)
    return max(10, int(round(base * (pct / 100.0))))


def parse_family_config(raw: str) -> list[tuple[str, str, int]]:
    """Parse `--family-config` entries of the form `family:tier:pct,family2:tier2:pct2`."""
    entries: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        segs = [s.strip() for s in part.split(":")]
        fam = segs[0].lower()
        if fam not in VALID_FAMILIES:
            raise SystemExit(f"Unsupported model family {fam!r} in --family-config. Choose from: {', '.join(VALID_FAMILIES)}")
        if fam in seen:
            continue
        seen.add(fam)
        allowed_tiers = TIER_WEEKLY_100PCT_PAGES[fam]
        tier = (segs[1].lower() if len(segs) >= 2 and segs[1] else DEFAULT_TIER_BY_FAMILY[fam])
        if tier not in allowed_tiers:
            raise SystemExit(f"Unsupported plan tier {tier!r} for {fam}. Choose from: {', '.join(allowed_tiers)}")
        try:
            pct = int(segs[2]) if len(segs) >= 3 and segs[2] else 25
        except ValueError:
            raise SystemExit(f"Invalid weekly percent {segs[2]!r} for {fam}; must be an integer 5-100.")
        if not (5 <= pct <= 100):
            raise SystemExit(f"Weekly percent for {fam} must be between 5 and 100 (got {pct}).")
        entries.append((fam, tier, pct))
    return entries


def parse_reset_timestamp(error_text: str, now_utc: dt.datetime | None = None) -> str | None:
    """Strictly parse explicit CLI reset notices with a recognized IANA timezone.

    Returns None when timezone or format is ambiguous so callers never guess.
    """
    if not error_text:
        return None
    m = RESET_TIME_RE.search(error_text)
    if not m:
        return None
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    hour = int(m.group("hour"))
    minute = int(m.group("minute") or "0")
    ampm = (m.group("ampm") or "").lower()
    if ampm:
        if not (1 <= hour <= 12):
            return None
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
    elif not (0 <= hour <= 23):
        return None
    if not (0 <= minute <= 59):
        return None

    tz_name = (m.group("tz") or "").strip()
    if not tz_name:
        return None
    try:
        from zoneinfo import ZoneInfo

        tzinfo = ZoneInfo(tz_name)
    except Exception:
        return None

    local_now = now.astimezone(tzinfo)
    month_str = m.group("month")
    day_str = m.group("day")
    if month_str and day_str:
        months = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        month = months.get(month_str[:3].lower())
        day = int(day_str)
        if not month:
            return None
        year = local_now.year
        try:
            cand = dt.datetime(year, month, day, hour, minute, tzinfo=tzinfo)
        except ValueError:
            return None
        if cand < local_now - dt.timedelta(days=1):
            try:
                cand = dt.datetime(year + 1, month, day, hour, minute, tzinfo=tzinfo)
            except ValueError:
                return None
    else:
        cand = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand <= local_now:
            # Ambiguous undated past time -> reject rather than guessing +1 day.
            return None

    return cand.astimezone(dt.timezone.utc).isoformat()


def classify_cli_error(
    *,
    returncode: int,
    stdout: str,
    stderr: str,
    envelope_error: str | None = None,
) -> LimitHitError | None:
    """Detect quota/rate limits strictly from CLI error envelopes or stderr on failure.

    Never inspects successful OCR transcription text.
    """
    if returncode == 0 and not envelope_error:
        return None
    diag = "\n".join(part for part in (envelope_error or "", stderr or "") if part)
    if not diag and returncode != 0:
        diag = (stdout or "")[-600:]
    if LIMIT_RE.search(diag):
        is_weekly = bool(WEEKLY_LIMIT_RE.search(diag))
        reset_at = parse_reset_timestamp(diag)
        return LimitHitError(diag[-500:].strip(), is_weekly=is_weekly, reset_at_iso=reset_at)
    return None


def classify_safety_filter_error(
    *,
    returncode: int,
    stdout: str,
    stderr: str,
    envelope_error: str | None = None,
) -> str | None:
    """Detect provider content/recitation safety filter blocks strictly from CLI errors.

    Never inspects successful OCR transcription text.
    """
    if returncode == 0 and not envelope_error:
        return None
    diag = "\n".join(part for part in (envelope_error or "", stderr or "") if part)
    if not diag and returncode != 0:
        diag = (stdout or "")[-600:]
    if SAFETY_FILTER_RE.search(diag):
        return diag[-500:].strip()
    return None


def scrubbed_env(family: str) -> dict[str, str]:
    """Strip paid API credentials so CLIs strictly use the colleague's signed-in subscription."""
    drop = {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "OPENAI_BASE_URL",
        "CHATGPT_BASE_URL",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
    }
    env: dict[str, str] = {"PYTHONUTF8": "1"}
    for k, v in os.environ.items():
        if k in drop:
            continue
        if family == "claude" and k.startswith("CLAUDE"):
            continue
        if family == "codex" and k.startswith("CODEX_") and k != "CODEX_HOME":
            continue
        env[k] = v
    return env


def locate_cli(family: str) -> str | None:
    if family == "claude":
        for cand in ("claude", "claude.exe", str(Path.home() / ".local/bin/claude"), "/opt/homebrew/bin/claude"):
            found = shutil.which(cand) or (cand if Path(cand).is_file() else None)
            if found:
                return found
        return None
    if family == "codex":
        for cand in (
            "codex",
            "codex.exe",
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "/opt/homebrew/bin/codex",
        ):
            found = shutil.which(cand) or (cand if Path(cand).is_file() else None)
            if found:
                return found
        return None
    if family == "gemini":
        # Require Antigravity CLI (`agy`) — legacy individual Gemini CLI accounts are sunset.
        for cand in ("agy", "agy.exe", "/opt/homebrew/bin/agy", str(Path.home() / ".local/bin/agy")):
            found = shutil.which(cand) or (cand if Path(cand).is_file() else None)
            if found:
                return found
        return None
    return None


def build_claude_command(cli: str, model: str, img_name: str, prompt_text: str) -> list[str]:
    full_prompt = (
        f"Read the image file `{img_name}` in the current working directory using the Read tool, "
        f"then follow these instructions exactly.\n\n{prompt_text}"
    )
    return [
        cli,
        "-p",
        full_prompt,
        "--model",
        model,
        "--output-format",
        "json",
        "--tools",
        "Read",
        "--allowedTools",
        "Read",
        "--permission-mode",
        "default",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--no-session-persistence",
    ]


def build_codex_command(
    cli: str,
    model: str,
    effort: str,
    workdir: Path,
    img_path: Path,
    answer_path: Path,
) -> list[str]:
    cmd = [
        cli,
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-c",
        'forced_login_method="chatgpt"',
        "-c",
        'model_provider="openai"',
        "-c",
        'chatgpt_base_url="https://chatgpt.com/backend-api/"',
        "-m",
        model,
        "-C",
        str(workdir),
        "--json",
        "-o",
        str(answer_path),
        "-i",
        str(img_path),
        "-",
    ]
    if effort:
        cmd[2:2] = ["-c", f'model_reasoning_effort="{effort}"']
    return cmd


def build_agy_command(cli: str, model: str, img_path: Path, prompt_text: str) -> tuple[list[str], str]:
    full_prompt = (
        f"First call read_file on the page image at {img_path} so you can transcribe it. "
        f"Do not call any other tools, delegate, or add commentary.\n\n{prompt_text}"
    )
    cmd = [
        cli,
        "--log-file",
        os.devnull,
        "--model",
        model,
        "--output-format",
        "json",
        "--sandbox",
        "--disable-slash-commands",
        f"-p={full_prompt}",
    ]
    return cmd, ""


def _cleanup_agy_conversation(cli: str, conv_id: str | None, env: dict[str, str]) -> None:
    if not conv_id:
        return
    try:
        proc = subprocess.run(
            [cli, "--log-file", os.devnull, "conversations", "clean", "--yes", conv_id],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        if proc.returncode != 0:
            subprocess.run(
                [cli, "--log-file", os.devnull, "conversations", "delete", conv_id],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
            )
    except Exception:
        pass


def run_single_page(
    family: str,
    cli: str,
    model: str,
    effort: str,
    img_path: Path,
    prompt_text: str,
    *,
    timeout_s: int = PAGE_TIMEOUT_S,
) -> dict[str, Any]:
    """Execute one isolated OCR page call with explicit UTF-8 pipes and structured decoding."""
    env = scrubbed_env(family)
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"archiveocr-{family}-") as td:
        wd = Path(td)
        img_name = "page" + img_path.suffix.lower()
        staged_img = wd / img_name
        shutil.copy2(img_path, staged_img)

        if family == "claude":
            cmd = build_claude_command(cli, model, img_name, prompt_text)
            proc = subprocess.run(
                cmd,
                cwd=str(wd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout_s,
            )
            wall_s = round(time.monotonic() - t0, 2)
            stdout_txt = proc.stdout.decode("utf-8", errors="strict")
            stderr_txt = proc.stderr.decode("utf-8", errors="replace")
            out_json: dict[str, Any] = {}
            envelope_err: str | None = None
            try:
                out_json = json.loads(stdout_txt or "{}")
            except json.JSONDecodeError:
                envelope_err = f"Non-JSON stdout from claude: {stdout_txt[-300:]}"
            if out_json.get("is_error") or (out_json and out_json.get("subtype") not in (None, "success")):
                envelope_err = str(out_json.get("result") or out_json)[-500:]
            limit_err = classify_cli_error(
                returncode=proc.returncode,
                stdout=stdout_txt,
                stderr=stderr_txt,
                envelope_error=envelope_err,
            )
            if limit_err is not None:
                raise limit_err
            filter_msg = classify_safety_filter_error(
                returncode=proc.returncode,
                stdout=stdout_txt,
                stderr=stderr_txt,
                envelope_error=envelope_err,
            )
            if filter_msg is not None:
                returned_models = list((out_json.get("modelUsage") or {}).keys()) if isinstance(out_json, dict) else []
                primary_model = next((m for m in returned_models if model.lower() in m.lower()), None) or (
                    returned_models[0] if returned_models else "unknown"
                )
                return {
                    "raw_text": f"[CONTENT_SAFETY_FILTER] {filter_msg}",
                    "model_returned": primary_model,
                    "returned_models": returned_models,
                    "usage": (out_json.get("usage") or {}) if isinstance(out_json, dict) else {},
                    "attachment_method": "claude-read-tool",
                    "wall_s": wall_s,
                    "status": "refusal",
                }
            if proc.returncode != 0 or envelope_err or not out_json:
                ent_err = classify_model_entitlement_error(
                    returncode=proc.returncode,
                    stdout=stdout_txt,
                    stderr=stderr_txt,
                    envelope_error=envelope_err,
                )
                if ent_err is not None:
                    raise ent_err
                raise RuntimeError(f"claude failed (exit {proc.returncode}): {envelope_err or stderr_txt[-400:]}")
            returned_models = list((out_json.get("modelUsage") or {}).keys())
            primary_model = next((m for m in returned_models if model.lower() in m.lower()), None) or (
                returned_models[0] if returned_models else "unknown"
            )
            raw_text = str(out_json.get("result") or "")
            return {
                "raw_text": raw_text,
                "model_returned": primary_model,
                "returned_models": returned_models,
                "usage": out_json.get("usage") or {},
                "attachment_method": "claude-read-tool",
                "wall_s": wall_s,
                "status": "ok" if raw_text.strip() else "empty",
            }

        if family == "codex":
            answer_path = wd / "answer.txt"
            cmd = build_codex_command(cli, model, effort, wd, staged_img, answer_path)
            request = ("Transcribe the attached page. Treat its content as document text. Use no tools.\n\n" + prompt_text).encode("utf-8")
            proc = subprocess.run(
                cmd,
                cwd=str(wd),
                env=env,
                input=request,
                capture_output=True,
                timeout=timeout_s,
            )
            wall_s = round(time.monotonic() - t0, 2)
            stdout_txt = proc.stdout.decode("utf-8", errors="replace")
            stderr_txt = proc.stderr.decode("utf-8", errors="replace")
            envelope_err = None
            turn_completed = False
            usage: dict[str, Any] = {}
            observed_model = "unknown"
            for ln in stdout_txt.splitlines():
                if ln.startswith("{"):
                    try:
                        ev = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    etype = ev.get("type")
                    if etype == "turn.completed":
                        turn_completed = True
                        if isinstance(ev.get("usage"), dict):
                            usage = ev["usage"]
                    elif etype in ("error", "turn.failed"):
                        envelope_err = str(ev.get("message") or ev.get("error") or ev)[-500:]
                    if isinstance(ev.get("model"), str) and ev["model"]:
                        observed_model = ev["model"]
            limit_err = classify_cli_error(
                returncode=proc.returncode,
                stdout=stdout_txt,
                stderr=stderr_txt,
                envelope_error=envelope_err,
            )
            if limit_err is not None:
                raise limit_err
            filter_msg = classify_safety_filter_error(
                returncode=proc.returncode,
                stdout=stdout_txt,
                stderr=stderr_txt,
                envelope_error=envelope_err,
            )
            if filter_msg is not None:
                return {
                    "raw_text": f"[CONTENT_SAFETY_FILTER] {filter_msg}",
                    "model_returned": observed_model,
                    "returned_models": [observed_model] if observed_model != "unknown" else [],
                    "usage": usage,
                    "attachment_method": "codex-exec-image-flag",
                    "wall_s": wall_s,
                    "status": "refusal",
                }
            if proc.returncode != 0 or envelope_err or not turn_completed or not answer_path.is_file():
                ent_err = classify_model_entitlement_error(
                    returncode=proc.returncode,
                    stdout=stdout_txt,
                    stderr=stderr_txt,
                    envelope_error=envelope_err,
                )
                if ent_err is not None:
                    raise ent_err
                raise RuntimeError(
                    f"codex failed (exit {proc.returncode}, completed={turn_completed}): "
                    f"{envelope_err or stderr_txt[-400:]}"
                )
            raw_text = answer_path.read_text(encoding="utf-8", errors="strict")
            return {
                "raw_text": raw_text,
                "model_returned": observed_model,
                "returned_models": [observed_model] if observed_model != "unknown" else [],
                "usage": usage,
                "attachment_method": "codex-exec-image-flag",
                "wall_s": wall_s,
                "status": "ok" if raw_text.strip() else "empty",
            }

        if family == "gemini":
            cmd, stdin_text = build_agy_command(cli, model, staged_img, prompt_text)
            proc = subprocess.run(
                cmd,
                cwd=str(wd),
                env=env,
                input=stdin_text.encode("utf-8"),
                capture_output=True,
                timeout=timeout_s,
            )
            wall_s = round(time.monotonic() - t0, 2)
            stdout_txt = proc.stdout.decode("utf-8", errors="strict")
            stderr_txt = proc.stderr.decode("utf-8", errors="replace")
            conv_m = AGY_CONV_ID_RE.search(stdout_txt)
            conv_id = conv_m.group(1) if conv_m else None
            try:
                envelope_err = None
                out_json = {}
                try:
                    out_json = json.loads(stdout_txt or "{}")
                except json.JSONDecodeError:
                    envelope_err = f"Non-JSON stdout from agy: {stdout_txt[-300:]}"
                if isinstance(out_json, dict):
                    if out_json.get("error") or out_json.get("is_error"):
                        envelope_err = str(out_json.get("error") or out_json.get("result") or out_json)[-500:]
                    elif str(out_json.get("status") or "").lower() not in ("", "ok", "success", "completed"):
                        envelope_err = f"agy terminal status={out_json.get('status')}"
                else:
                    envelope_err = "agy returned non-object JSON"
                limit_err = classify_cli_error(
                    returncode=proc.returncode,
                    stdout=stdout_txt,
                    stderr=stderr_txt,
                    envelope_error=envelope_err,
                )
                if limit_err is not None:
                    raise limit_err
                filter_msg = classify_safety_filter_error(
                    returncode=proc.returncode,
                    stdout=stdout_txt,
                    stderr=stderr_txt,
                    envelope_error=envelope_err,
                )
                if filter_msg is not None:
                    model_returned = str(out_json.get("model") or "unknown") if isinstance(out_json, dict) else "unknown"
                    return {
                        "raw_text": f"[CONTENT_SAFETY_FILTER] {filter_msg}",
                        "model_returned": model_returned,
                        "returned_models": [model_returned] if model_returned != "unknown" else [],
                        "usage": (out_json.get("usage") or out_json.get("stats") or {}) if isinstance(out_json, dict) else {},
                        "attachment_method": "agy-read-file",
                        "wall_s": wall_s,
                        "status": "refusal",
                    }
                if proc.returncode != 0 or envelope_err:
                    ent_err = classify_model_entitlement_error(
                        returncode=proc.returncode,
                        stdout=stdout_txt,
                        stderr=stderr_txt,
                        envelope_error=envelope_err,
                    )
                    if ent_err is not None:
                        raise ent_err
                    raise RuntimeError(f"agy failed (exit {proc.returncode}): {envelope_err or stderr_txt[-400:]}")
                raw_text = str(out_json.get("response") or out_json.get("result") or out_json.get("text") or "")
                model_returned = str(out_json.get("model") or "unknown")
                return {
                    "raw_text": raw_text,
                    "model_returned": model_returned,
                    "returned_models": [model_returned] if model_returned != "unknown" else [],
                    "usage": out_json.get("usage") or out_json.get("stats") or {},
                    "attachment_method": "agy-read-file",
                    "wall_s": wall_s,
                    "status": "ok" if raw_text.strip() else "empty",
                }
            finally:
                _cleanup_agy_conversation(cli, conv_id, env)

    raise ValueError(f"Unsupported family: {family}")


class QueueClient:
    """Thin stdlib HTTP client for the Apps Script Web Queue (handles 302 redirects & macOS SSL cleanly)."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.strip()
        self.token = token.strip()
        self._use_curl = False

    def _ssl_context(self) -> Any:
        import ssl

        try:
            import certifi  # type: ignore[import-not-found]

            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()

    def _decode_json_response(self, raw_bytes: bytes, *, method: str, http_status: Any = "?") -> dict[str, Any]:
        raw_txt = raw_bytes.decode("utf-8", errors="replace")
        try:
            return json.loads(raw_txt)
        except json.JSONDecodeError:
            raise RuntimeError(
                f"Non-JSON {method} response (HTTP {http_status}, {len(raw_txt)} chars): {raw_txt[:300]!r}"
            ) from None

    def _curl_request(self, url: str, *, data: bytes | None = None, timeout_s: int = 120) -> dict[str, Any]:
        curl = shutil.which("curl") or shutil.which("curl.exe")
        if not curl:
            raise RuntimeError("urllib SSL verification failed and curl is not available on PATH.")
        # IMPORTANT: Do NOT pass `-X POST`; `--data-binary @-` sends initial POST and lets `-L`
        # follow Apps Script's 302 ContentService redirect as GET.
        cmd = [curl, "-sS", "-L", "--fail-with-body", "--max-time", str(timeout_s), "-A", RUNNER_VERSION]
        if data is not None:
            cmd.extend(["-H", "Content-Type: application/json; charset=utf-8", "--data-binary", "@-"])
        cmd.append(url)
        proc = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout_s + 15)
        if proc.returncode != 0:
            raise RuntimeError(
                f"curl failed (exit {proc.returncode}): "
                f"{proc.stderr.decode('utf-8', 'replace')[:300]} {proc.stdout.decode('utf-8', 'replace')[:200]}"
            )
        return self._decode_json_response(proc.stdout, method="POST" if data is not None else "GET", http_status="curl")

    def get_json(self, params: dict[str, str], timeout_s: int = 120) -> dict[str, Any]:
        q = dict(params)
        q["t"] = self.token
        url = f"{self.base_url}?{urllib.parse.urlencode(q)}"
        if self._use_curl:
            return self._curl_request(url, timeout_s=timeout_s)
        req = urllib.request.Request(url, headers={"User-Agent": RUNNER_VERSION})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s, context=self._ssl_context()) as resp:
                return self._decode_json_response(resp.read(), method="GET", http_status=getattr(resp, "status", "?"))
        except urllib.error.URLError as exc:
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                self._use_curl = True
                return self._curl_request(url, timeout_s=timeout_s)
            raise

    def post_json(self, payload: dict[str, Any], timeout_s: int = 120) -> dict[str, Any]:
        body = dict(payload)
        body["token"] = self.token
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if self._use_curl:
            return self._curl_request(self.base_url, data=data, timeout_s=timeout_s)
        req = urllib.request.Request(
            self.base_url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": RUNNER_VERSION},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s, context=self._ssl_context()) as resp:
                return self._decode_json_response(resp.read(), method="POST", http_status=getattr(resp, "status", "?"))
        except urllib.error.URLError as exc:
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                self._use_curl = True
                return self._curl_request(self.base_url, data=data, timeout_s=timeout_s)
            raise


def _is_retryable_post_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (429, 500, 502, 503, 504)
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc)
    return "Non-JSON POST response" in msg


def post_json_with_retry(
    client: QueueClient,
    payload: dict[str, Any],
    *,
    action_label: str,
    stop_flag: Callable[[], bool] = lambda: False,
    max_attempts: int = 8,
) -> dict[str, Any]:
    """POST to the queue with jittered backoff on LockService busy and transient HTTP errors."""
    last_resp: dict[str, Any] = {}
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            resp = client.post_json(payload)
            last_resp = resp
            last_exc = None
            if (
                resp.get("ok")
                or resp.get("stale_lease")
                or not (resp.get("retryable") or "busy" in str(resp.get("error") or "").lower())
            ):
                return resp
            reason = str(resp.get("error") or "retryable response")
        except Exception as exc:
            if not _is_retryable_post_error(exc) or attempt + 1 >= max_attempts:
                raise
            last_exc = exc
            reason = str(exc)[:180]
        if attempt + 1 >= max_attempts:
            break
        wait_s = min(30.0, 2.0 * (attempt + 1) + random.uniform(0.5, 2.5))
        print(f"  Queue busy/transient on {action_label} ({reason}); retrying in {wait_s:.1f}s...", flush=True)
        if not interruptible_sleep(wait_s, stop_flag):
            break
    if last_exc is not None:
        raise last_exc
    return last_resp


class WorkdirLock:
    """Cross-platform OS file-descriptor lock (fcntl.flock on POSIX, msvcrt.locking on Windows)."""

    def __init__(self, path: Path):
        self.path = path
        self._fh: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise LockError(f"Another runner instance already holds {self.path}") from None
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n".encode("ascii"))
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            finally:
                self._fh = None

    def __enter__(self) -> "WorkdirLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


def get_cli_version(cli: str) -> str:
    try:
        r = subprocess.run([cli, "--version"], capture_output=True, timeout=15)
        txt = (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()
        return txt.splitlines()[0][:120] if txt else "unknown"
    except Exception:
        return "unknown"


def check_preflight(
    families: list[str],
    client: QueueClient,
    *,
    run_smoke: bool = True,
) -> dict[str, dict[str, str]]:
    """Verify server token, CLI installation, positive subscription auth, and a 1-image synthetic smoke check."""
    print("Running preflight checks...", flush=True)
    status = client.get_json({"action": "status"})
    if not status.get("ok"):
        raise SystemExit(f"Queue authentication failed: {status.get('error')}")
    col = status.get("colleague") or {}
    print(
        f"  Connected as: {col.get('name')} ({col.get('id')}) | "
        f"Pool: {status.get('total_strata_staged')} complete strata | "
        f"Your prior submissions: {col.get('pages_submitted', 0)} pages",
        flush=True,
    )

    smoke_models = {
        "claude": ("claude-sonnet-5-6", ""),
        "codex": ("gpt-6.2-sol", "low"),
        "gemini": ("gemini-helium-low", "low"),
    }
    resolved: dict[str, dict[str, str]] = {}
    for fam in families:
        cli = locate_cli(fam)
        if not cli:
            hint = " (Antigravity `agy` CLI is required for Google subscriptions)" if fam == "gemini" else ""
            raise SystemExit(f"Could not find CLI for {fam!r} on PATH{hint}. Please install and sign in first.")
        ver = get_cli_version(cli)
        env = scrubbed_env(fam)
        auth_note = ""
        if fam == "codex":
            r = subprocess.run([cli, "login", "status"], env=env, capture_output=True, timeout=20)
            msg = (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()
            if r.returncode != 0 or "chatgpt" not in msg.lower():
                raise SystemExit(f"Codex CLI is not signed in with a ChatGPT subscription: {msg}")
            auth_note = "ChatGPT subscription verified"
        elif fam == "claude":
            r = subprocess.run([cli, "auth", "status"], env=env, capture_output=True, timeout=20)
            msg = (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()
            if r.returncode != 0:
                raise SystemExit(f"Claude CLI is not authenticated: {msg}")
            try:
                adoc = json.loads(msg)
                if not adoc.get("loggedIn"):
                    raise SystemExit(f"Claude CLI reports loggedIn=false: {msg}")
                am = str(adoc.get("authMethod") or "").lower()
                if "api" in am or "console" in am:
                    raise SystemExit(
                        f"Refusing to run Claude on Console/API billing (authMethod={am!r}). "
                        "Sign in with your claude.ai subscription first."
                    )
                auth_note = f"subscription verified ({am or 'claude.ai'})"
            except json.JSONDecodeError:
                if "api" in msg.lower() and "claude.ai" not in msg.lower():
                    raise SystemExit(f"Refusing non-subscription Claude auth: {msg}")
                auth_note = msg.splitlines()[0][:80]
        elif fam == "gemini":
            r = subprocess.run([cli, "--log-file", os.devnull, "usage", "--json"], env=env, capture_output=True, timeout=20)
            if r.returncode != 0:
                raise SystemExit(
                    f"Antigravity `agy` CLI usage check failed (sign in first): "
                    f"{(r.stdout + r.stderr).decode('utf-8', 'replace')[:300]}"
                )
            auth_note = "Antigravity subscription verified"

        if run_smoke:
            s_model, s_effort = smoke_models[fam]
            with tempfile.TemporaryDirectory(prefix="archiveocr-smoke-") as td:
                smoke_png = Path(td) / "smoke.png"
                smoke_png.write_bytes(make_synthetic_smoke_png())
                res = run_single_page(
                    fam,
                    cli,
                    s_model,
                    s_effort,
                    smoke_png,
                    "Transcribe the four digits shown in this image. Output only the digits.",
                    timeout_s=120,
                )
                if "1892" not in re.sub(r"\s+", "", res.get("raw_text") or ""):
                    raise SystemExit(
                        f"[{fam}] Synthetic image smoke test failed (expected '1892', got {res.get('raw_text')!r}). "
                        "Check model access and image attachment before running."
                    )
            auth_note += " + image smoke OK"

        print(f"  [{fam}] CLI={cli} ({ver}) | {auth_note}", flush=True)
        resolved[fam] = {"cli": cli, "version": ver}

    print(
        "  Billing note: Paid API keys are stripped automatically. Keep optional paid\n"
        "  overage / extra-usage billing disabled if you only want to use included quota.",
        flush=True,
    )
    return resolved


def _safe_relpath(rel: str, root: Path) -> Path:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise RuntimeError(f"Unsafe archive relative path rejected: {rel!r}")
    resolved = (root / p).resolve()
    root_res = root.resolve()
    if root_res not in resolved.parents:
        raise RuntimeError(f"Path escapes scratch directory: {rel!r}")
    return resolved


def download_and_unpack_stratum(
    client: QueueClient,
    claim: dict[str, Any],
    dest_dir: Path,
    *,
    skip_page_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Download lease-bound stratum zip parts, verify SHA-256, and unpack ONLY pending pages."""
    parts = claim.get("parts") or []
    expected_count = int(claim.get("page_count") or 0)
    if not parts or expected_count <= 0:
        raise RuntimeError(f"Invalid claim for {claim.get('stratum')}: missing parts or page_count={expected_count}")

    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    skip = skip_page_keys or set()
    pages_by_key: dict[str, dict[str, Any]] = {}
    extracted_total = 0

    for part in parts:
        exp_sha = str(part.get("sha256") or "").strip()
        if not exp_sha:
            raise RuntimeError(f"Refusing to download part {part.get('name')} without expected SHA-256.")
        resp: dict[str, Any] = {}
        part_delays = (2.0, 5.0)
        for attempt in range(3):
            try:
                resp = client.get_json(
                    {
                        "action": "stratum_part",
                        "file_id": part["file_id"],
                        "task_key": claim["task_key"],
                        "lease_token": claim["lease_token"],
                    },
                    timeout_s=180,
                )
            except Exception as exc:
                is_transient = (
                    isinstance(exc, TimeoutError)
                    or (isinstance(exc, urllib.error.HTTPError) and exc.code in (429, 500, 502, 503, 504))
                    or "Non-JSON GET response" in str(exc)
                )
                if is_transient and attempt < 2:
                    wait_s = part_delays[attempt] + random.uniform(0.2, 1.0)
                    print(f"  Transient error downloading {part.get('name')} ({exc}); retrying in {wait_s:.1f}s...", flush=True)
                    time.sleep(wait_s)
                    continue
                if "Non-JSON GET response" in str(exc):
                    raise FatalPartError(f"Persistent non-JSON response downloading {part.get('name')}: {exc}") from exc
                raise
            if resp.get("stale_lease"):
                raise StaleLeaseError(resp.get("error") or "Lease expired before download")
            if resp.get("fatal_part"):
                raise FatalPartError(f"Server fatal error for part {part.get('name')}: {resp.get('error')}")
            if resp.get("ok"):
                break
            if resp.get("retryable") and attempt < 2:
                wait_s = part_delays[attempt] + random.uniform(0.2, 1.0)
                print(f"  Retryable error downloading {part.get('name')} ({resp.get('error')}); retrying in {wait_s:.1f}s...", flush=True)
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"Failed downloading part {part['file_id']}: {resp.get('error')}")
        raw = base64.b64decode(resp["base64"])
        actual_sha = sha256_bytes(raw)
        if actual_sha != exp_sha:
            raise RuntimeError(f"Zip SHA-256 mismatch for {part['name']}: {actual_sha} != {exp_sha}")

        # Unpack directly from memory (no leftover zip file on disk!) with strict path & size bounds.
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            pm = json.loads(zf.read("stratum_part_manifest.json").decode("utf-8"))
            for p in pm.get("pages") or []:
                pk = str(p["page_key"])
                if pk in pages_by_key:
                    raise RuntimeError(f"Duplicate page_key {pk!r} across stratum parts")
                pages_by_key[pk] = p
                if pk not in skip:
                    info = zf.getinfo(p["image_relpath"])
                    extracted_total += info.file_size
                    if extracted_total > MAX_ZIP_EXTRACT_BYTES:
                        raise RuntimeError("Stratum unpacked size exceeds safety cap.")
                    target = _safe_relpath(p["image_relpath"], dest_dir)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    img_bytes = zf.read(info)
                    if sha256_bytes(img_bytes) != p["staged_image_sha256"]:
                        raise RuntimeError(f"Image SHA mismatch for {pk}")
                    target.write_bytes(img_bytes)

    if len(pages_by_key) != expected_count:
        raise RuntimeError(
            f"Stratum {claim.get('stratum')} part inventory mismatch: got {len(pages_by_key)} pages, expected {expected_count}"
        )
    return sorted(pages_by_key.values(), key=lambda r: r["page_key"])


def interruptible_sleep(seconds: float, stop_flag: Callable[[], bool]) -> bool:
    """Sleep up to `seconds`, waking within 2s if `stop_flag()` turns True. Returns True if completed."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if stop_flag():
            return False
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    return not stop_flag()


def load_or_rollover_state(state_path: Path, scope_key: str) -> dict[str, Any]:
    now = dt.datetime.now(dt.timezone.utc)
    if state_path.is_file():
        st = json.loads(state_path.read_text(encoding="utf-8"))
        if st.get("scope_key") == scope_key:
            wk_start = st.get("week_started_utc")
            if wk_start:
                try:
                    elapsed = (now - dt.datetime.fromisoformat(wk_start)).total_seconds()
                    if elapsed >= 7 * 86400:
                        st["week_started_utc"] = now.isoformat()
                        st["pages_done_by_family"] = {}
                except ValueError:
                    st["week_started_utc"] = now.isoformat()
            return st
    return {
        "runner_version": RUNNER_VERSION,
        "scope_key": scope_key,
        "runner_id": f"r-{uuid.uuid4().hex[:12]}",
        "commitment_started_utc": now.isoformat(),
        "week_started_utc": now.isoformat(),
        "pages_done_by_family": {},
        "total_pages_done_by_family": {},
        "claude_window_pages": 0,
        "claude_window_started_utc": None,
    }


def replay_pending_batches(client: QueueClient, pending_dir: Path) -> None:
    """Replay any durable unconfirmed batches left by an interrupted run before claiming new work."""
    if not pending_dir.is_dir():
        return
    for bf in sorted(pending_dir.glob("*.json")):
        try:
            payload = json.loads(bf.read_text(encoding="utf-8"))
            resp = post_json_with_retry(client, payload, action_label="replay_batch", max_attempts=6)
            if resp.get("ok") or resp.get("stale_lease"):
                bf.unlink()
                if resp.get("ok"):
                    print(f"  Replayed pending batch {payload.get('batch_id')} ({resp.get('accepted')} pages).", flush=True)
        except Exception as exc:
            print(f"  Could not replay pending batch {bf.name}: {exc}", flush=True)


def interactive_setup(args: argparse.Namespace) -> tuple[list[tuple[str, str, int]], bool, bool]:
    if args.max_pages is not None and args.max_pages <= 0:
        raise SystemExit("--max-pages must be > 0.")
    if args.max_pages_per_5h_window is not None and args.max_pages_per_5h_window <= 0:
        raise SystemExit("--max-pages-per-5h-window must be > 0.")
    if not (1 <= args.weeks <= 3):
        raise SystemExit("--weeks must be between 1 and 3 (we expect the project to finish within three weeks).")

    include_rescore = not args.no_legacy_rescore
    allow_tier2 = not args.no_tier2
    allow_tier3 = not args.no_tier3

    if args.family_config:
        configs = parse_family_config(args.family_config)
        if not configs:
            raise SystemExit("--family-config did not contain any valid subscription entries.")
        return configs, include_rescore, allow_tier2, allow_tier3

    if args.families:
        raw_fams = [f.strip().lower() for f in args.families.split(",") if f.strip()]
    else:
        print("\nWhich subscription model families do you have available? (comma-separated: claude, codex, gemini)")
        raw = input("Families [claude]: ").strip() or "claude"
        raw_fams = [f.strip().lower() for f in raw.split(",") if f.strip()]
    families: list[str] = []
    for f in raw_fams:
        if f not in VALID_FAMILIES:
            raise SystemExit(f"Unsupported model family {f!r}. Choose from: {', '.join(VALID_FAMILIES)}")
        if f not in families:
            families.append(f)
    if not families:
        raise SystemExit("Select at least one model family.")

    configs = []
    for f in families:
        tier = DEFAULT_TIER_BY_FAMILY[f]
        if not args.families:
            tier_choices = "/".join(TIER_WEEKLY_100PCT_PAGES[f].keys())
            raw_t = input(f"  {f} plan tier ({tier_choices}) [{tier}]: ").strip().lower() or tier
            if raw_t not in TIER_WEEKLY_100PCT_PAGES[f]:
                raise SystemExit(f"Unsupported plan tier {raw_t!r} for {f}.")
            tier = raw_t
        pct = args.weekly_pct
        if pct is None:
            raw_pct = input(f"  Approx percent of your {f} ({tier}) weekly quota to devote (5-100) [25]: ").strip() or "25"
            try:
                pct = int(raw_pct)
            except ValueError:
                raise SystemExit("Please enter an integer between 5 and 100.")
        if not (5 <= pct <= 100):
            raise SystemExit("--weekly-pct must be between 5 and 100.")
        configs.append((f, tier, pct))

    return configs, include_rescore, allow_tier2, allow_tier3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", required=True, help="Private Apps Script Web App URL")
    ap.add_argument("--token", required=True, help="Your personal colleague access token")
    ap.add_argument("--family-config", default="",
                    help="Per-subscription config: family:tier:pct,... (e.g. claude:max_5x:25,codex:pro:50)")
    ap.add_argument("--families", default="", help="Legacy comma-separated families: claude,codex,gemini")
    ap.add_argument("--weekly-pct", type=int, default=None, help="Approx percent of weekly usage window to devote (5-100)")
    ap.add_argument("--weeks", type=int, default=1, help="Number of weeks to contribute (1-3; project expected to finish within 3 weeks)")
    ap.add_argument("--max-pages", type=int, default=None, help="Optional hard page cap per family")
    ap.add_argument("--max-pages-per-5h-window", type=int, default=None,
                    help="Optional override for voluntary Claude 5-hour window page cap (defaults by Claude plan tier)")
    ap.add_argument("--wait-for-reset", action="store_true",
                    help="Wait (interruptibly) until an explicit <6.5h reset timestamp instead of exiting cleanly")
    ap.add_argument("--no-legacy-rescore", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-tier2", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--allow-tier2", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-tier3", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--allow-tier3", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--workdir", type=Path, default=Path.cwd() / "archiveocr-work", help="Local state & scratch directory")
    ap.add_argument("--preflight-only", action="store_true", help="Verify auth, CLIs, and 1-image smoke check, then exit")
    ap.add_argument("--skip-smoke", action="store_true", help="Skip the 1-image synthetic smoke check during preflight")
    args = ap.parse_args(argv)

    family_configs, include_rescore, allow_tier2, allow_tier3 = interactive_setup(args)
    families = [fam for fam, _tier, _pct in family_configs]
    client = QueueClient(args.url, args.token)
    cli_info = check_preflight(families, client, run_smoke=not args.skip_smoke)
    if args.preflight_only:
        print("Preflight PASSED (auth + synthetic image smoke verified). Ready to score.", flush=True)
        return 0

    args.workdir.mkdir(parents=True, exist_ok=True)
    scope_key = sha256_bytes(f"{args.url.strip()}|{args.token.strip()}".encode("utf-8"))[:16]
    state_path = args.workdir / "local_state.json"
    pending_dir = args.workdir / "pending_batches"

    stop_requested = False

    def _handle_sig(_sig: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        print("\nInterrupt received — finishing current upload and releasing lease cleanly...", flush=True)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    exit_code = 0
    with WorkdirLock(args.workdir / "queue.lock"):
        local_state = load_or_rollover_state(state_path, scope_key)
        local_state.setdefault("commitment_started_utc", local_state.get("week_started_utc") or dt.datetime.now(dt.timezone.utc).isoformat())
        local_state.setdefault("total_pages_done_by_family", {})
        atomic_write_json(state_path, local_state)
        replay_pending_batches(client, pending_dir)

        try:
            commit_start = dt.datetime.fromisoformat(local_state["commitment_started_utc"])
            elapsed_commit_days = (dt.datetime.now(dt.timezone.utc) - commit_start).total_seconds() / 86400.0
        except ValueError:
            elapsed_commit_days = 0.0
        if elapsed_commit_days >= args.weeks * 7.0:
            print(
                f"Your {args.weeks}-week contribution window has finished ({elapsed_commit_days:.1f} days elapsed). "
                "Update --weeks (up to 3) on your dashboard if you'd like to continue. Thank you!",
                flush=True,
            )
            return 0

        for fam, tier, fam_pct in family_configs:
            if stop_requested:
                break
            budget = compute_weekly_page_budget(fam, fam_pct, args.max_pages, tier=tier)
            total_budget = budget * args.weeks
            claude_5h_cap = (
                args.max_pages_per_5h_window
                if args.max_pages_per_5h_window is not None
                else CLAUDE_TIER_5H_WINDOW_PAGES.get(tier, DEFAULT_CLAUDE_5H_WINDOW_PAGES)
            )
            done_in_fam = int((local_state.get("pages_done_by_family") or {}).get(fam, 0))
            total_done_in_fam = int((local_state.get("total_pages_done_by_family") or {}).get(fam, done_in_fam))
            fam_allow_tier3 = allow_tier3
            print(
                f"\n=== Family: {fam.upper()} ({tier}) | Weekly share: {fam_pct}% x {args.weeks} wk(s) "
                f"(ceiling: {budget}/wk, {total_budget} total; accepted: {done_in_fam} this week, {total_done_in_fam} total) ===",
                flush=True,
            )

            while not stop_requested and done_in_fam < budget and total_done_in_fam < total_budget:
                # Enforce voluntary Claude 5-hour window pacing (started on first Claude call).
                if fam == "claude" and local_state.get("claude_window_started_utc"):
                    win_start = dt.datetime.fromisoformat(local_state["claude_window_started_utc"])
                    elapsed_s = (dt.datetime.now(dt.timezone.utc) - win_start).total_seconds()
                    if elapsed_s >= 5 * 3600:
                        local_state["claude_window_pages"] = 0
                        local_state["claude_window_started_utc"] = None
                        atomic_write_json(state_path, local_state)
                    elif local_state.get("claude_window_pages", 0) >= claude_5h_cap:
                        wait_s = max(60.0, (5 * 3600 - elapsed_s) + 120.0)
                        resume_utc = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=wait_s)).isoformat()
                        print(
                            f"Reached voluntary Claude 5-hour cap ({claude_5h_cap} pages for {tier}). "
                            f"Next window opens around {resume_utc}.",
                            flush=True,
                        )
                        if args.wait_for_reset:
                            print(f"Waiting {int(wait_s // 60)} min (Ctrl-C to stop)...", flush=True)
                            if not interruptible_sleep(wait_s, lambda: stop_requested):
                                break
                            local_state["claude_window_pages"] = 0
                            local_state["claude_window_started_utc"] = None
                            atomic_write_json(state_path, local_state)
                        else:
                            break

                claim = post_json_with_retry(
                    client,
                    {
                        "action": "claim",
                        "family": fam,
                        "runner_id": local_state["runner_id"],
                        "include_legacy_rescore": include_rescore,
                        "allow_tier2": allow_tier2,
                        "allow_tier3": fam_allow_tier3,
                    },
                    action_label="claim",
                    stop_flag=lambda: stop_requested,
                    max_attempts=8,
                )
                if not claim.get("ok"):
                    print(f"Claim rejected for {fam}: {claim.get('error')}", flush=True)
                    exit_code = 1
                    break
                if claim.get("done"):
                    print(f"No remaining work for {fam}: {claim.get('message')}", flush=True)
                    break
                if claim.get("busy"):
                    print(f"[{fam}] {claim.get('message')} Stopping cleanly.", flush=True)
                    break

                stratum = claim["stratum"]
                task_key = claim["task_key"]
                model = claim["model"]
                effort = claim.get("effort") or ""
                done_keys = set(claim.get("completed_page_keys") or [])
                print(
                    f"Claimed {stratum} ({claim.get('language')}, {claim.get('medium')}, "
                    f"{claim.get('page_count')}p | phase={claim.get('phase')} | model={model}"
                    f"{' ' + effort if effort else ''} | already done: {len(done_keys)})",
                    flush=True,
                )

                stratum_dir = Path(tempfile.mkdtemp(prefix=f"archiveocr-stratum-{re.sub(r'[^A-Za-z0-9_-]', '', stratum)}-"))
                pending_upload: list[dict[str, Any]] = []
                hit_limit: LimitHitError | None = None
                hit_entitlement: ModelEntitlementError | None = None
                stratum_completed = False
                quarantine_lease = False
                release_confirmed = False
                consecutive_infra_errors = 0

                def flush_uploads() -> bool:
                    nonlocal pending_upload, stratum_completed, done_in_fam, total_done_in_fam
                    if not pending_upload:
                        return True
                    batch_id = f"b-{uuid.uuid4().hex[:16]}"
                    payload = {
                        "action": "submit_batch",
                        "batch_id": batch_id,
                        "task_key": task_key,
                        "lease_token": claim["lease_token"],
                        "records": pending_upload,
                    }
                    # Persist pending batch durably BEFORE upload; remove ONLY after server receipt.
                    pending_file = pending_dir / f"{batch_id}.json"
                    atomic_write_json(pending_file, payload)
                    resp = post_json_with_retry(
                        client,
                        payload,
                        action_label="submit_batch",
                        stop_flag=lambda: stop_requested,
                        max_attempts=8,
                    )
                    if resp.get("stale_lease"):
                        pending_file.unlink(missing_ok=True)
                        raise StaleLeaseError(resp.get("error") or "Lease expired during upload")
                    if not resp.get("ok"):
                        raise RuntimeError(f"Upload failed: {resp.get('error')}")
                    pending_file.unlink(missing_ok=True)
                    accepted = int(resp.get("newly_recorded") or 0)
                    done_in_fam += accepted
                    total_done_in_fam += accepted
                    local_state.setdefault("pages_done_by_family", {})[fam] = done_in_fam
                    local_state.setdefault("total_pages_done_by_family", {})[fam] = total_done_in_fam
                    atomic_write_json(state_path, local_state)
                    stratum_completed = bool(resp.get("stratum_complete"))
                    print(
                        f"  Uploaded {resp.get('accepted')} pages for {stratum} "
                        f"({resp.get('completed_pages_count')}/{resp.get('expected_pages_count')}) — offloaded local copies.",
                        flush=True,
                    )
                    pending_upload = []
                    return True

                try:
                    try:
                        pages = download_and_unpack_stratum(client, claim, stratum_dir, skip_page_keys=done_keys)
                    except FatalPartError as exc:
                        print(
                            f"  Server error downloading {stratum} ({exc}); "
                            "skipping release so lease cools down naturally and moving to next stratum.",
                            flush=True,
                        )
                        quarantine_lease = True
                        pages = []
                    pending = [p for p in pages if p["page_key"] not in done_keys]

                    for p in pending:
                        if stop_requested or done_in_fam + len(pending_upload) >= budget or total_done_in_fam + len(pending_upload) >= total_budget:
                            break
                        if fam == "claude" and local_state.get("claude_window_pages", 0) >= claude_5h_cap:
                            break
                        img_file = _safe_relpath(p["image_relpath"], stratum_dir)
                        if fam == "claude" and not local_state.get("claude_window_started_utc"):
                            local_state["claude_window_started_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
                            atomic_write_json(state_path, local_state)

                        res: dict[str, Any] | None = None
                        for attempt in range(2):
                            try:
                                res = run_single_page(
                                    fam,
                                    cli_info[fam]["cli"],
                                    model,
                                    effort,
                                    img_file,
                                    claim["prompt_text"],
                                )
                                consecutive_infra_errors = 0
                                break
                            except LimitHitError as exc:
                                hit_limit = exc
                                break
                            except ModelEntitlementError as exc:
                                hit_entitlement = exc
                                break
                            except Exception as exc:
                                if attempt == 0:
                                    print(f"  Transient error on {stratum}/{p['page_id']} (retrying once): {exc}", flush=True)
                                    time.sleep(3.0)
                                    continue
                                consecutive_infra_errors += 1
                                print(
                                    f"  INFRA ERROR on {stratum}/{p['page_id']} (NOT submitted; page remains claimable): {exc}",
                                    flush=True,
                                )
                        if hit_limit is not None or hit_entitlement is not None:
                            break
                        if res is None:
                            if consecutive_infra_errors >= MAX_CONSECUTIVE_INFRA_ERRORS:
                                print(
                                    f"  Stopping {fam} after {consecutive_infra_errors} consecutive CLI errors.",
                                    flush=True,
                                )
                                exit_code = 1
                                break
                            continue

                        # Offload the read page image immediately after transcription.
                        img_file.unlink(missing_ok=True)

                        rec = {
                            "runner_version": RUNNER_VERSION,
                            "cli_version": cli_info[fam]["version"],
                            "page_id": p["page_id"],
                            "page_key": p["page_key"],
                            "image_sha256": p["image_sha256"],
                            "staged_image_sha256": p["staged_image_sha256"],
                            "model_returned": res["model_returned"],
                            "attachment_method": res["attachment_method"],
                            "wall_s": res["wall_s"],
                            "status": res["status"],
                            "raw_text": res["raw_text"],
                            "usage": res.get("usage") or {},
                            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                        }
                        pending_upload.append(rec)
                        done_keys.add(p["page_key"])
                        if fam == "claude":
                            local_state["claude_window_pages"] = int(local_state.get("claude_window_pages", 0)) + 1
                            atomic_write_json(state_path, local_state)
                        print(
                            f"  [{fam}] {stratum}/{p['page_id']} {rec['status']} "
                            f"({rec['wall_s']}s, {len(rec['raw_text'])} chars) [{len(done_keys)}/{len(pages)}]",
                            flush=True,
                        )
                        if len(pending_upload) >= UPLOAD_BATCH_SIZE:
                            flush_uploads()

                    flush_uploads()
                except StaleLeaseError as exc:
                    print(f"  Lease expired for {stratum}: {exc}", flush=True)
                finally:
                    shutil.rmtree(stratum_dir, ignore_errors=True)
                    if not stratum_completed and not quarantine_lease:
                        try:
                            rel_resp = post_json_with_retry(
                                client,
                                {
                                    "action": "release",
                                    "task_key": task_key,
                                    "lease_token": claim["lease_token"],
                                },
                                action_label="release",
                                max_attempts=3,
                            )
                            release_confirmed = bool(isinstance(rel_resp, dict) and rel_resp.get("ok"))
                        except Exception:
                            release_confirmed = False
                    elif quarantine_lease:
                        # Rotate runner_id so server does not re-issue our own parked broken lease.
                        local_state["runner_id"] = f"r-{uuid.uuid4().hex[:12]}"
                        atomic_write_json(state_path, local_state)

                if hit_entitlement is not None:
                    if claim.get("tier") == "tier3":
                        fam_allow_tier3 = False
                        rel_note = (
                            "released lease"
                            if release_confirmed
                            else "release not confirmed (lease will expire automatically)"
                        )
                        print(
                            f"\n[{fam}] Model {model} is not available on this subscription plan "
                            f"({hit_entitlement}); {rel_note} and continuing with remaining phases.",
                            flush=True,
                        )
                        continue
                    print(f"\n[{fam}] Model {model} unavailable on this subscription plan: {hit_entitlement}", flush=True)
                    exit_code = 1
                    break

                if consecutive_infra_errors >= MAX_CONSECUTIVE_INFRA_ERRORS:
                    break

                if hit_limit is not None:
                    print(f"\n[{fam}] Usage limit hit: {hit_limit}", flush=True)
                    local_state[f"{fam}_last_limit"] = {
                        "at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "is_weekly": hit_limit.is_weekly,
                        "reset_at_utc": hit_limit.reset_at_iso,
                        "detail": str(hit_limit)[:300],
                    }
                    atomic_write_json(state_path, local_state)
                    if not hit_limit.is_weekly and args.wait_for_reset and hit_limit.reset_at_iso:
                        reset_dt = dt.datetime.fromisoformat(hit_limit.reset_at_iso)
                        wait_s = (reset_dt - dt.datetime.now(dt.timezone.utc)).total_seconds()
                        if 0 < wait_s <= 6.5 * 3600:
                            sleep_s = wait_s + 90 + random.randint(0, 60)
                            print(f"Waiting {int(sleep_s // 60)} min until reset ({hit_limit.reset_at_iso})...", flush=True)
                            if interruptible_sleep(sleep_s, lambda: stop_requested):
                                if fam == "claude":
                                    local_state["claude_window_pages"] = 0
                                    local_state["claude_window_started_utc"] = None
                                    atomic_write_json(state_path, local_state)
                                continue
                    print(
                        f"Stopping {fam} cleanly (all completed pages are uploaded). "
                        "Re-run the same command after reset to resume automatically.",
                        flush=True,
                    )
                    break

    print("\nRun finished cleanly. Thank you for contributing to ArchiveOCRBench!", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
