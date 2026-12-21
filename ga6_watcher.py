import asyncio
import json
import logging
import os
import re
import tempfile
import time
import urllib.parse
from pathlib import Path

import requests
from dotenv import load_dotenv

from config import BASE_DIR, redact_secrets
from solver import solve_task

load_dotenv(BASE_DIR / ".env")
log = logging.getLogger("tds-agent")

POLL_INTERVAL = 20
SUBMIT_RETRY_COOLDOWN = 60
MAX_EXTRACT_ATTEMPTS = 3
MAX_TRANSIENT_RETRIES = 30
EXTRACT_RETRY_COOLDOWN = 180
VALIDATION_RETRY_COOLDOWN = 60
TRANSIENT_ERR_MARKERS = (
    "503", "429", "timeout", "timed out", "unavailable", "rate limit",
    "connection", "502", "504", "overloaded",
)
MAX_SUBMIT_RETRIES = 20
EXPECTED_DATES = 12
POLL_FAIL_ALERT_THRESHOLD = 3
STATE_FILE = BASE_DIR / "ga6_state.json"

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _get_ga6_config() -> tuple[str, str, str, str, str]:
    status_url = os.getenv("GA6_STATUS_URL", "").strip()
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    gh_repo = os.getenv("GITHUB_REPO", "").strip()
    parsed = urllib.parse.urlparse(status_url)
    qs = urllib.parse.parse_qs(parsed.query)
    email = qs.get("email", [""])[0]
    quiz_sign = qs.get("quizSign", [""])[0]
    return status_url, email, quiz_sign, gh_token, gh_repo


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("deadlines"), dict):
                return data
        except Exception as e:
            log.warning(f"[ga6] Could not read state file: {e}")
    return {"deadlines": {}}


def _save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _scrub_text(text: str, email: str, quiz_sign: str, gh_token: str) -> str:
    out = redact_secrets(text)
    candidates = [
        quiz_sign,
        urllib.parse.quote(quiz_sign, safe=""),
        urllib.parse.quote_plus(quiz_sign),
        email,
        urllib.parse.quote(email, safe=""),
        urllib.parse.quote_plus(email),
        gh_token,
    ]
    for secret in candidates:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"(?i)(quizSign=)[^&\s\"'<>\\]+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(email=)[^&\s\"'<>\\]+", r"\1[REDACTED]", out)
    out = re.sub(r"\b(ghp_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", "[REDACTED]", out)
    return out


async def _notify(client, my_id: int, text: str, email: str = "", quiz_sign: str = "", gh_token: str = "") -> None:
    clean = _scrub_text(text, email, quiz_sign, gh_token)[:4000]
    try:
        await client.send_message(my_id, clean)
    except Exception as e:
        log.warning(f"[ga6] Failed to send Telegram alert: {e}")


def _fetch_status_sync(status_url: str) -> dict:
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    r = requests.get(status_url, headers=headers, timeout=20)
    if r.status_code == 200 and r.text.lstrip().startswith("{"):
        return r.json()

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(user_agent=BROWSER_UA)
        try:
            page.goto("https://exam.sanand.workers.dev/tds-2026-09-ga6", wait_until="domcontentloaded")
            res = page.evaluate(
                """async (u) => {
                    const r = await fetch(u, {cache: 'no-store'});
                    return {ok: r.ok, status: r.status, text: await r.text()};
                }""",
                status_url,
            )
        finally:
            b.close()

    if not res["ok"]:
        raise RuntimeError(f"Status HTTP {res['status']}: {res['text'][:180]}")
    if not res["text"].lstrip().startswith("{"):
        raise RuntimeError(f"Status returned non-JSON (HTTP {res['status']}): {res['text'][:120]}")
    return json.loads(res["text"])


def _push_commit_sync(
    gh_token: str,
    gh_repo: str,
    files: dict[str, str],
    commit_msg: str,
) -> str:
    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
    }
    api = f"https://api.github.com/repos/{gh_repo}"

    r = requests.get(api, headers=headers, timeout=20)
    r.raise_for_status()
    branch = r.json().get("default_branch", "main")

    r = requests.get(f"{api}/git/ref/heads/{branch}", headers=headers, timeout=20)
    r.raise_for_status()
    base_commit_sha = r.json()["object"]["sha"]

    r = requests.get(f"{api}/git/commits/{base_commit_sha}", headers=headers, timeout=20)
    r.raise_for_status()
    base_tree_sha = r.json()["tree"]["sha"]

    tree_entries = []
    for path, content in files.items():
        br = requests.post(
            f"{api}/git/blobs",
            headers=headers,
            json={"content": content, "encoding": "utf-8"},
            timeout=20,
        )
        br.raise_for_status()
        tree_entries.append(
            {"path": path, "mode": "100644", "type": "blob", "sha": br.json()["sha"]}
        )

    tr = requests.post(
        f"{api}/git/trees",
        headers=headers,
        json={"base_tree": base_tree_sha, "tree": tree_entries},
        timeout=20,
    )
    tr.raise_for_status()

    cr = requests.post(
        f"{api}/git/commits",
        headers=headers,
        json={"message": commit_msg, "tree": tr.json()["sha"], "parents": [base_commit_sha]},
        timeout=20,
    )
    cr.raise_for_status()
    new_sha = cr.json()["sha"]

    upd = requests.patch(
        f"{api}/git/refs/heads/{branch}",
        headers=headers,
        json={"sha": new_sha},
        timeout=20,
    )
    upd.raise_for_status()
    return f"https://github.com/{gh_repo}/blob/{new_sha}/report.json"


def _submit_permalink_sync(email: str, quiz_sign: str, permalink: str) -> dict:
    payload = {"email": email, "quizSign": quiz_sign, "url": permalink}
    headers = {
        "User-Agent": BROWSER_UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    r = requests.post(
        "https://exam.sanand.workers.dev/night-chart-submit",
        headers=headers,
        json=payload,
        timeout=30,
    )
    if r.text.lstrip().startswith("{"):
        data = r.json()
        if not r.ok:
            raise RuntimeError(data.get("error") or f"HTTP {r.status_code}")
        return data

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(user_agent=BROWSER_UA)
        try:
            page.goto("https://exam.sanand.workers.dev/tds-2026-09-ga6", wait_until="domcontentloaded")
            res = page.evaluate(
                """async (body) => {
                    const r = await fetch('/night-chart-submit', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(body)
                    });
                    return {ok: r.ok, status: r.status, text: await r.text()};
                }""",
                payload,
            )
        finally:
            b.close()

    if res["text"].lstrip().startswith("{"):
        data = json.loads(res["text"])
        if not res["ok"]:
            raise RuntimeError(data.get("error") or f"HTTP {res['status']}")
        return data
    raise RuntimeError(f"Submit HTTP {res['status']}: {res['text'][:180]}")


def _validate_report(report_file: Path) -> tuple[dict | None, str]:
    if not report_file.exists():
        return None, "report.json was not created in the working directory."
    try:
        raw = json.loads(report_file.read_text(encoding="utf-8"))
    except Exception as e:
        return None, f"report.json is invalid JSON: {e}"
    if not isinstance(raw, dict):
        return None, "report.json must be a JSON object."
    assignment = str(raw.get("assignment") or "").strip()
    values = raw.get("values")
    if not assignment:
        return None, "report.json is missing a non-empty 'assignment' string."
    if not isinstance(values, dict) or not values:
        return None, "report.json is missing a non-empty 'values' object."

    clean_values: dict[str, int] = {}
    for k, v in values.items():
        if isinstance(v, bool) or v is None:
            return None, f"Value for {k!r} is null/boolean."
        if isinstance(v, str):
            v = v.replace(",", "").replace("$", "").strip()
        try:
            clean_values[str(k).strip()] = int(round(float(v)))
        except Exception as e:
            return None, f"Value for {k!r} is not numeric ({v!r}): {e}"
    return {"assignment": assignment, "values": clean_values}, ""


async def check_ga6_status_text() -> str:
    status_url, _, _, gh_token, gh_repo = _get_ga6_config()
    if not status_url or not gh_token:
        return "GA6 watcher missing GA6_STATUS_URL or GITHUB_TOKEN in .env"
    data = await asyncio.to_thread(_fetch_status_sync, status_url)
    subs = data.get("submissions")
    if isinstance(subs, dict):
        sub_str = f"graded={subs.get('graded', 0)}, pending={subs.get('pending', 0)}, review={subs.get('review', 0)}"
    else:
        sub_str = "unavailable"
    state = _load_state()
    deadlines = state.get("deadlines", {})
    last_info = ""
    if deadlines:
        last_key = list(deadlines.keys())[-1]
        ent = deadlines[last_key]
        retry_in = max(0, int(float(ent.get("next_extract_ts", 0)) - time.time()))
        retry_str = f" | next_retry={retry_in}s" if ent.get("status") == "needs_extract" and retry_in > 0 else ""
        last_info = (
            f"\nLast tracked: {last_key} | status={ent.get('status')} "
            f"| extract={ent.get('extract_attempts', 0)}/{MAX_EXTRACT_ATTEMPTS} "
            f"| transient={ent.get('transient_retries', 0)}/{MAX_TRANSIENT_RETRIES}"
            f"{retry_str} | err={str(ent.get('last_error', ''))[:120]}"
        )
    return (
        f"GA6 Status ({gh_repo}): active={data.get('active')} | score={data.get('score')} | deadline={data.get('deadline')}\n"
        f"Submissions: {sub_str}{last_info}"
    )


async def _try_submit_saved(
    client,
    my_id: int,
    state: dict,
    entry: dict,
    email: str,
    quiz_sign: str,
    gh_token: str,
    deadline_key: str,
) -> str:
    permalink = entry.get("permalink", "")
    entry["submit_attempts"] = int(entry.get("submit_attempts", 0)) + 1
    entry["last_submit_ts"] = time.time()
    _save_state(state)

    try:
        result = await asyncio.to_thread(_submit_permalink_sync, email, quiz_sign, permalink)
    except Exception as e:
        err = str(e)
        entry["status"] = "submit_failed"
        entry["last_error"] = err
        _save_state(state)
        attempt_n = entry["submit_attempts"]
        log.warning(f"[ga6] Submit attempt #{attempt_n} failed ({deadline_key}): {err}")
        if attempt_n == 1 or attempt_n % 3 == 0:
            await _notify(
                client,
                my_id,
                f"GA6 submit failed (retry #{attempt_n}/{MAX_SUBMIT_RETRIES}):\n{err}\n"
                f"Committed report is safe at:\n{permalink}\n"
                f"Will keep retrying submit every {SUBMIT_RETRY_COOLDOWN}s while window is open.",
                email,
                quiz_sign,
                gh_token,
            )
        return "submit_failed"

    entry["last_error"] = ""
    if result.get("pending"):
        entry["status"] = "pending"
        _save_state(state)
        msg = (
            "GA6 report saved (pending course review)!\n"
            if result.get("review")
            else "GA6 report saved (pending automatic grading)!\n"
        ) + f"Permalink: {permalink}"
        log.info(f"[ga6] {msg}")
        await _notify(client, my_id, msg, email, quiz_sign, gh_token)
        return "pending"

    correct = int(result.get("correct") or 0)
    total = int(result.get("total") or 0)
    score = result.get("score", 0)
    entry["correct"] = correct
    entry["total"] = total
    entry["score"] = score

    if total > 0 and correct == total:
        entry["status"] = "solved"
        _save_state(state)
        msg = (
            f"GA6 FULL SCORE!\n"
            f"Result: {correct}/{total} exact values | Best score: {score}\n"
            f"Permalink: {permalink}"
        )
        log.info(f"[ga6] {msg}")
        await _notify(client, my_id, msg, email, quiz_sign, gh_token)
        return "solved"

    entry["status"] = "needs_extract"
    entry["feedback"] = (
        f"Previous submission ({entry.get('assignment', '')}) scored {correct}/{total} exact values. "
        "Re-check every date code and tooltip value carefully for rounding, OCR/glyph mismatch, or missing dates."
    )
    _save_state(state)
    msg = (
        f"GA6 submitted (partial): {correct}/{total} exact values | Best score: {score}\n"
        f"Permalink: {permalink}"
    )
    log.info(f"[ga6] {msg}")
    await _notify(client, my_id, msg, email, quiz_sign, gh_token)
    return "partial"


async def _handle_active_window(client, router, my_id: int, status: dict, state: dict) -> None:
    _, email, quiz_sign, gh_token, gh_repo = _get_ga6_config()
    deadline_key = str(status.get("deadline") or "active")
    entry = state["deadlines"].setdefault(
        deadline_key,
        {
            "status": "needs_extract",
            "extract_attempts": 0,
            "transient_retries": 0,
            "submit_attempts": 0,
            "last_error": "",
        },
    )

    if float(status.get("score") or 0) >= 1.0:
        entry["status"] = "solved"
        _save_state(state)
        return

    if entry["status"] in ("solved", "pending"):
        return

    if entry["status"] == "submit_failed" and entry.get("permalink"):
        if int(entry.get("submit_attempts", 0)) >= MAX_SUBMIT_RETRIES:
            return
        if time.time() - float(entry.get("last_submit_ts", 0)) < SUBMIT_RETRY_COOLDOWN:
            return
        await _try_submit_saved(client, my_id, state, entry, email, quiz_sign, gh_token, deadline_key)
        return

    extract_attempts = int(entry.get("extract_attempts", 0))
    transient_retries = int(entry.get("transient_retries", 0))
    if extract_attempts >= MAX_EXTRACT_ATTEMPTS or transient_retries >= MAX_TRANSIENT_RETRIES:
        return
    if time.time() < float(entry.get("next_extract_ts", 0)):
        return

    if not entry.get("notified_live"):
        entry["notified_live"] = True
        _save_state(state)
        await _notify(
            client,
            my_id,
            f"GA6 Night Chart is LIVE!\nDeadline: {deadline_key}\nExtracting {EXPECTED_DATES} dates and submitting now...",
            email,
            quiz_sign,
            gh_token,
        )

    attempt = extract_attempts + 1
    feedback_note = f"\n{entry['feedback']}" if entry.get("feedback") else ""
    q_params = urllib.parse.urlencode(
        {"email": email, "quizSign": quiz_sign, "questionId": "q-night-chart-server"}
    )
    chart_url = f"https://exam.sanand.workers.dev/questionData?{q_params}"

    try:
        with tempfile.TemporaryDirectory(prefix="ga6_chart_") as workdir:
            wpath = Path(workdir)
            url_file = wpath / ".chart_url"
            url_file.write_text(chart_url, encoding="utf-8")

            prompt = f"""You are solving the live GA6 'The chart without a CSV' challenge.
Environment note: Start bash commands with `export PATH="/home/ubuntu/.local/bin:$PATH"`. `uv`, `playwright` (Chromium), `numpy`, and `PIL` are already installed—do not waste steps checking for them. Do NOT run `sudo`, `apt-get`, or try to install/use `pytesseract` (blocked/not installed); decode bitmap digits directly in Python with `PIL`/`numpy`.

The secret authenticated chart URL is stored in `.chart_url` inside the current working directory.
CRITICAL PRIVACY RULE: NEVER print the contents of `.chart_url`, any email, `quizSign`, or sign-in link to stdout, and NEVER include them in `extract.txt`, `README.md`, or `report.json`. Always load it quietly inside Python (`Path('.chart_url').read_text().strip()`) and represent it as `<CHART_URL>` inside `extract.txt`.

Requirements:
1. Open the URL from `.chart_url` in headless Chromium (`playwright`). If it returns JSON with a launch/chart URL or HTML content, load it so the interactive chart renders completely.
2. Extract the exact `assignment` ID and ALL date codes mapped to exact whole-dollar integers (expect {EXPECTED_DATES} dates, e.g., `D01` through `D12`, unless the page clearly shows another count).
   - Inspect DOM/SVG/canvas JS globals, XHR/fetch payloads, and interactive controls. Note: on earlier charts, clicking `#dates button` updated `#tooltip img` with a base64-encoded bitmap PNG of scaled 5x7 pixel digits—check for that pattern as well as standard hover tooltips/chart libraries.
3. Save a full-page screenshot `chart.png` and call `view_image` on it to visually verify the assignment ID, date count, and approximate y-axis magnitudes against every extracted value.
4. Write three clean files in the current working directory:
   - `report.json`: strictly valid JSON `{{"assignment": "<ID>", "values": {{"D01": 12345, ...}}}}` with whole-dollar Python `int` values only.
   - `extract.txt`: clean reproducible Python/Playwright extraction script using `<CHART_URL>` (no secrets/emails/tokens).
   - `README.md`: short description of your extraction method (no secrets/emails/tokens).
5. Validate `report.json` with Python before finishing and reply briefly.
{feedback_note}"""

            fast_ok = False
            fast_script = Path(__file__).resolve().parent / "ga6_fast.py"
            if attempt == 1 and not entry.get("feedback") and fast_script.exists():
                import os as _os
                import sys as _sys

                fast_env = {
                    k: v
                    for k, v in _os.environ.items()
                    if not any(
                        sub in k.upper()
                        for sub in (
                            "TG_", "LLM_", "API_KEY", "SECRET", "TOKEN",
                            "SESSION", "PASSWORD", "GA6_", "GITHUB_",
                        )
                    )
                }
                proc = None
                try:
                    proc = await asyncio.create_subprocess_exec(
                        _sys.executable,
                        str(fast_script),
                        cwd=workdir,
                        env=fast_env,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=120)
                    if proc.returncode == 0:
                        fast_report, fast_err = _validate_report(wpath / "report.json")
                        if fast_report and len(fast_report["values"]) == EXPECTED_DATES:
                            fast_ok = True
                            log.info(
                                f"[ga6] Fast-path extracted {len(fast_report['values'])} dates "
                                f"(assignment={fast_report['assignment']}) — skipped LLM"
                            )
                        else:
                            detail = fast_err or f"got {len((fast_report or {}).get('values', {}))} dates"
                            log.warning(f"[ga6] Fast-path output invalid ({detail}), falling back to LLM")
                    else:
                        raw_err = (err_b or out_b).decode("utf-8", errors="replace").strip()[-240:]
                        err_snip = _scrub_text(raw_err, email, quiz_sign, gh_token)
                        log.warning(f"[ga6] Fast-path exited {proc.returncode} ({err_snip}), falling back to LLM")
                except asyncio.TimeoutError:
                    if proc is not None and proc.returncode is None:
                        proc.kill()
                        await proc.communicate()
                    log.warning("[ga6] Fast-path timed out (120s), falling back to LLM")
                except Exception as fe:
                    log.warning(f"[ga6] Fast-path error ({fe}), falling back to LLM")

            if not fast_ok:
                for stale in ("report.json", "extract.txt", "README.md"):
                    (wpath / stale).unlink(missing_ok=True)
                await solve_task(router=router, prompt=prompt, workdir=workdir, from_bot=False)
            url_file.unlink(missing_ok=True)

            clean_report, val_err = _validate_report(wpath / "report.json")
            if not clean_report:
                entry["extract_attempts"] = attempt
                entry["feedback"] = f"Attempt {attempt} failed validation: {val_err}"
                entry["last_error"] = val_err
                entry["next_extract_ts"] = time.time() + VALIDATION_RETRY_COOLDOWN
                _save_state(state)
                log.warning(f"[ga6] {entry['feedback']}")
                await _notify(
                    client,
                    my_id,
                    f"GA6 validation failed ({attempt}/{MAX_EXTRACT_ATTEMPTS}):\n{val_err}",
                    email,
                    quiz_sign,
                    gh_token,
                )
                return

            if len(clean_report["values"]) != EXPECTED_DATES and attempt < MAX_EXTRACT_ATTEMPTS:
                msg = (
                    f"Attempt {attempt} found {len(clean_report['values'])} dates instead of {EXPECTED_DATES}. "
                    "Inspect all date buttons/points so none are missed."
                )
                entry["extract_attempts"] = attempt
                entry["feedback"] = msg
                entry["last_error"] = msg
                entry["next_extract_ts"] = time.time() + VALIDATION_RETRY_COOLDOWN
                _save_state(state)
                log.warning(f"[ga6] {msg}")
                await _notify(client, my_id, f"GA6 {msg}", email, quiz_sign, gh_token)
                return

            report_text = json.dumps(clean_report, indent=2)
            extract_text = (
                (wpath / "extract.txt").read_text(encoding="utf-8", errors="replace")
                if (wpath / "extract.txt").exists()
                else "# Playwright chart extraction script\n"
            )
            readme_text = (
                (wpath / "README.md").read_text(encoding="utf-8", errors="replace")
                if (wpath / "README.md").exists()
                else f"# GA6 Night Chart Report ({clean_report['assignment']})\n"
            )

            files = {
                "report.json": _scrub_text(report_text, email, quiz_sign, gh_token),
                "extract.txt": _scrub_text(extract_text, email, quiz_sign, gh_token),
                "README.md": _scrub_text(readme_text, email, quiz_sign, gh_token),
            }

            permalink = await asyncio.to_thread(
                _push_commit_sync,
                gh_token,
                gh_repo,
                files,
                f"Submit GA6 report {clean_report['assignment']} (attempt {attempt})",
            )
            entry["permalink"] = permalink
            entry["assignment"] = clean_report["assignment"]
            entry["extract_attempts"] = attempt
            entry["status"] = "submit_failed"
            entry["submit_attempts"] = 0
            entry["next_extract_ts"] = 0
            _save_state(state)
            log.info(f"[ga6] Pushed commit: {permalink}")

            outcome = await _try_submit_saved(
                client, my_id, state, entry, email, quiz_sign, gh_token, deadline_key
            )
            if outcome == "partial":
                entry["next_extract_ts"] = time.time() + VALIDATION_RETRY_COOLDOWN
                _save_state(state)
    except Exception as e:
        err = str(e)
        entry["last_error"] = err
        is_transient = any(m in err.lower() for m in TRANSIENT_ERR_MARKERS)
        if is_transient:
            transient_retries += 1
            entry["transient_retries"] = transient_retries
            entry["next_extract_ts"] = time.time() + EXTRACT_RETRY_COOLDOWN
            _save_state(state)
            log.warning(
                f"[ga6] Transient error ({transient_retries}/{MAX_TRANSIENT_RETRIES}), "
                f"retrying in {EXTRACT_RETRY_COOLDOWN}s: {err}"
            )
            if (
                transient_retries == 1
                or transient_retries % 5 == 0
                or transient_retries >= MAX_TRANSIENT_RETRIES
            ):
                await _notify(
                    client,
                    my_id,
                    f"GA6 transient LLM error ({transient_retries}/{MAX_TRANSIENT_RETRIES}):\n{err}\n"
                    f"Will retry in {EXTRACT_RETRY_COOLDOWN}s while window stays open.",
                    email,
                    quiz_sign,
                    gh_token,
                )
        else:
            entry["extract_attempts"] = attempt
            entry["feedback"] = f"Attempt {attempt} raised error: {err}"
            entry["next_extract_ts"] = time.time() + VALIDATION_RETRY_COOLDOWN
            _save_state(state)
            log.exception(f"[ga6] Attempt {attempt} failed")
            await _notify(
                client,
                my_id,
                f"GA6 attempt {attempt}/{MAX_EXTRACT_ATTEMPTS} error:\n{err}",
                email,
                quiz_sign,
                gh_token,
            )


async def run_ga6_watcher(client, router, my_id: int) -> None:
    status_url, email, quiz_sign, gh_token, gh_repo = _get_ga6_config()
    if not status_url or not email or not quiz_sign or not gh_token:
        log.warning("[ga6] Watcher disabled: missing GA6_STATUS_URL or GITHUB_TOKEN in .env")
        return

    log.info(f"[ga6] Watcher started (polling every {POLL_INTERVAL}s -> {gh_repo})")
    state = _load_state()
    consecutive_poll_errors = 0
    alerted_poll_error = False

    while True:
        try:
            status = await asyncio.to_thread(_fetch_status_sync, status_url)
            consecutive_poll_errors = 0
            alerted_poll_error = False
            if status.get("active"):
                await _handle_active_window(client, router, my_id, status, state)
        except Exception as e:
            consecutive_poll_errors += 1
            log.warning(f"[ga6] Poll error ({consecutive_poll_errors}): {e}")
            if consecutive_poll_errors >= POLL_FAIL_ALERT_THRESHOLD and not alerted_poll_error:
                alerted_poll_error = True
                await _notify(
                    client,
                    my_id,
                    f"GA6 status poll failed {consecutive_poll_errors} times in a row:\n{e}",
                    email,
                    quiz_sign,
                    gh_token,
                )

        await asyncio.sleep(POLL_INTERVAL)
