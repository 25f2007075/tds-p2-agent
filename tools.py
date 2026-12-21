import asyncio
import base64
import logging
import mimetypes
import os
import re
import signal
from pathlib import Path
from config import (
    BASE_DIR,
    BLOCKED_PATTERNS,
    CMD_TIMEOUT,
    MAX_IMAGE_BYTES,
    MAX_OUTPUT_CHARS,
    SENSITIVE_ENV_SUBSTRINGS,
    redact_secrets,
)

log = logging.getLogger("tds-agent")


def is_blocked_command(cmd: str) -> str | None:
    for pat in BLOCKED_PATTERNS:
        if re.search(pat, cmd, re.IGNORECASE):
            return f"BLOCKED by security policy (matched pattern: {pat})"
    return None


def safe_resolve_in_workdir(raw_path: str, workdir: str) -> Path | None:
    if not raw_path:
        return None
    root = Path(workdir).resolve()
    p = Path(raw_path)
    if not p.is_absolute():
        p = root / p
    resolved = p.resolve()
    if resolved.is_relative_to(root) and resolved.exists() and resolved.is_file():
        return resolved
    return None


def encode_image_data_url(path: Path) -> str:
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ValueError(f"Image too large ({size // (1024 * 1024)}MB > 10MB limit)")
    mime, _ = mimetypes.guess_type(str(path))
    mime = mime or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("utf-8")
    return f"data:{mime};base64,{b64}"


def truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n\n... [{omitted} chars truncated] ...\n\n{text[-tail:]}"


async def exec_bash(command: str, cwd: str) -> str:
    blocked = is_blocked_command(command)
    if blocked:
        log.warning(f"[security] {blocked} | cmd={command[:120]!r}")
        return f"ERROR: {blocked}"

    env = {
        k: v
        for k, v in os.environ.items()
        if not any(sub in k.upper() for sub in SENSITIVE_ENV_SUBSTRINGS)
    }
    env["UV_PROJECT"] = str(BASE_DIR)

    proc = await asyncio.create_subprocess_exec(
        "bash",
        "-c",
        command,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=CMD_TIMEOUT)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.communicate()
        return f"ERROR: Command timed out after {CMD_TIMEOUT}s (process tree killed)."
    except Exception as e:
        return f"ERROR: {e}"

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    out = stdout + ("\nSTDERR:\n" + stderr if stderr else "")
    out = out.strip() or f"(exit code {proc.returncode}, no output)"
    return redact_secrets(truncate_output(out))
