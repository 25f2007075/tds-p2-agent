import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import BASE_DIR, redact_secrets

log = logging.getLogger("tds-agent")

RELAY_STATE_FILE = BASE_DIR / "relay_state.json"
RELAY_LOCK = asyncio.Lock()
LOOKBACK_HOURS = 12
PENDING_MATCH_HOURS = 6

RELAY_ID_RE = re.compile(r"(?i)\b(relay-[a-z0-9]+)\b")
MY_FRAG_RE = re.compile(
    r"(?i)\byour\s+(?:numbered\s+)?fragment\s*#?\s*([123])\s*[:=\-–—]\s*([A-Z0-9]{6,24})\b"
)
GROUP_FRAG_RE = re.compile(
    r"(?i)\b(?:fragment|frag|part)\s*#?\s*([123])(?:\s*[:=\-–—]\s*|\s+is\s+)([A-Za-z0-9]{6,24})\b"
)
DEADLINE_RE = re.compile(r"(?i)deadline\s*:\s*([^\n]+)")


def _is_valid_code(code: str) -> bool:
    return len(code) >= 6 and (code.isupper() or any(ch.isdigit() for ch in code))


def is_agent_relay_dm(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return bool(MY_FRAG_RE.search(text)) and (
        "agent relay" in low or "three fragments" in low or "1st-2nd-3rd" in low
    )


def extract_relay_id(text: str) -> str:
    m = RELAY_ID_RE.search(text or "")
    return m.group(1).lower() if m else ""


def extract_group_fragments(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for num, code in GROUP_FRAG_RE.findall(text or ""):
        if _is_valid_code(code):
            found.append((num, code.upper()))
    return found


def parse_relay_dm(text: str) -> dict | None:
    m = MY_FRAG_RE.search(text or "")
    if not m:
        return None
    dm_deadline = ""
    dm_dl = DEADLINE_RE.search(text or "")
    if dm_dl:
        dm_deadline = dm_dl.group(1).strip().rstrip(".")
    return {
        "relay_id": extract_relay_id(text),
        "my_num": m.group(1),
        "my_code": m.group(2).upper(),
        "deadline": dm_deadline,
    }


def _load_state() -> dict:
    if RELAY_STATE_FILE.exists():
        try:
            data = json.loads(RELAY_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("relays"), dict):
                return data
        except Exception as e:
            log.warning(f"[relay] Could not read relay_state.json: {e}")
    return {"relays": {}, "latest_id": ""}


def _save_state(state: dict) -> None:
    tmp = RELAY_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(RELAY_STATE_FILE)


def format_group_share(entry: dict) -> str:
    rid = entry.get("relay_id", "")
    header = (
        f"Agent Relay ({rid})" if rid.startswith("relay-") else "Agent Relay"
    )
    my_num = entry["my_num"]
    my_code = entry["my_code"]
    frags = entry.get("fragments", {})
    missing = [n for n in ("1", "2", "3") if n != my_num and n not in frags]

    if not missing:
        ask = "All 3 fragments are now in the group."
    elif len(missing) == 1:
        ask = f"Please post fragment {missing[0]} here."
    else:
        ask = f"Please post fragment {missing[0]} and fragment {missing[1]} here."

    deadline = entry.get("deadline") or "the deadline"
    return (
        f"{header} — fragment {my_num}: {my_code}. "
        f"{ask} Each of us then submits 1st-2nd-3rd before {deadline}."
    )


def get_relay_status_text() -> str:
    state = _load_state()
    relays = state.get("relays", {})
    if not relays:
        return "Agent Relay: no rounds tracked yet."
    latest_id = state.get("latest_id") or list(relays.keys())[-1]
    e = relays.get(latest_id) or list(relays.values())[-1]
    frags = e.get("fragments", {})
    frag_str = ", ".join(f"{k}:{frags[k]}" for k in ("1", "2", "3") if k in frags) or "none"
    return (
        f"Agent Relay ({e.get('relay_id', latest_id)})\n"
        f"Fragments: {frag_str}\n"
        f"Shared to group: {e.get('shared_to_group', False)} | Submitted: {e.get('submitted', False)}\n"
        f"Answer: {e.get('submitted_answer') or '(pending)'}\n"
        f"Bot reply: {e.get('bot_reply') or '(none)'}"
    )


async def _notify_me(client, my_id: int, text: str) -> None:
    try:
        await client.send_message(my_id, redact_secrets(text)[:4000])
    except Exception as e:
        log.warning(f"[relay] Failed to notify Saved Messages: {e}")


def _resolve_or_create_dm_entry(state: dict, parsed: dict) -> tuple[str, dict]:
    relays = state["relays"]
    rid = parsed["relay_id"]
    my_num = parsed["my_num"]
    my_code = parsed["my_code"]
    now = time.time()

    if rid and rid in relays:
        return rid, relays[rid]

    # Match existing entry with the exact same personal fragment (e.g., reopened DM without relay-id)
    for k, ent in relays.items():
        if ent.get("my_num") == my_num and ent.get("my_code") == my_code:
            if rid and k != rid:
                relays[rid] = ent
                ent["relay_id"] = rid
                del relays[k]
                return rid, ent
            return k, ent

    key = rid or f"pending-{my_num}-{my_code}"
    ent = {
        "relay_id": key,
        "my_num": my_num,
        "my_code": my_code,
        "dm_msg_id": 0,
        "deadline": parsed.get("deadline", ""),
        "fragments": {},
        "sources": {},
        "shared_to_group": False,
        "submitted": False,
        "submitted_answer": "",
        "bot_reply": "",
        "updated_at": now,
    }
    relays[key] = ent
    return key, ent


def _find_entry_for_group_msg(state: dict, rid: str, frags: list[tuple[str, str]]) -> tuple[str, dict] | None:
    relays = state["relays"]
    now = time.time()

    if rid:
        if rid in relays:
            return rid, relays[rid]
        # Promote a recent pending DM entry if its personal fragment number differs from teammate's
        latest_id = state.get("latest_id", "")
        if latest_id.startswith("pending-") and latest_id in relays:
            pend = relays[latest_id]
            if now - float(pend.get("updated_at", 0)) < PENDING_MATCH_HOURS * 3600:
                if all(num != pend.get("my_num") for num, _ in frags):
                    pend["relay_id"] = rid
                    relays[rid] = pend
                    del relays[latest_id]
                    state["latest_id"] = rid
                    return rid, pend
        ent = {
            "relay_id": rid,
            "my_num": "",
            "my_code": "",
            "dm_msg_id": 0,
            "deadline": "",
            "fragments": {},
            "sources": {},
            "shared_to_group": False,
            "submitted": False,
            "submitted_answer": "",
            "bot_reply": "",
            "updated_at": now,
        }
        relays[rid] = ent
        return rid, ent

    latest_id = state.get("latest_id", "")
    if latest_id and latest_id in relays:
        ent = relays[latest_id]
        if (
            not ent.get("submitted")
            and now - float(ent.get("updated_at", 0)) < PENDING_MATCH_HOURS * 3600
        ):
            return latest_id, ent
    return None


async def _backfill_group_fragments(client, p2_group_id: int, bot_id: int, entry: dict) -> list[str]:
    if not p2_group_id:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    target_rid = entry.get("relay_id", "")
    added: list[str] = []

    try:
        msgs = await client.get_messages(p2_group_id, limit=30)
    except Exception as e:
        log.warning(f"[relay] Group backfill failed: {e}")
        return []

    for m in reversed(msgs):
        if m.out or m.sender_id == bot_id or not m.raw_text:
            continue
        if m.date is not None:
            m_date = m.date if m.date.tzinfo else m.date.replace(tzinfo=timezone.utc)
            if m_date < cutoff:
                continue
        msg_rid = extract_relay_id(m.raw_text)
        if msg_rid and target_rid.startswith("relay-") and msg_rid != target_rid:
            continue
        frags = extract_group_fragments(m.raw_text)
        if not frags:
            continue
        sender = await m.get_sender()
        sender_name = (
            getattr(sender, "first_name", None)
            or getattr(sender, "username", None)
            or str(m.sender_id)
        ).strip()
        for num, code in frags:
            if num == entry.get("my_num"):
                continue
            if entry["fragments"].get(num) != code:
                entry["fragments"][num] = code
                entry["sources"][num] = sender_name
                added.append(f"fragment {num}={code} ({sender_name})")
    return added


async def _get_latest_bot_reply(client, bot_id: int, after_msg_id: int) -> str:
    await asyncio.sleep(3)
    try:
        msgs = await client.get_messages(bot_id, limit=3)
        for m in msgs:
            if not m.out and m.id > after_msg_id and m.raw_text:
                return m.raw_text.strip()
    except Exception as e:
        log.warning(f"[relay] Could not read bot reply: {e}")
    return ""


async def _maybe_submit_relay(client, bot_id: int, my_id: int, state: dict, entry: dict) -> None:
    if entry.get("submitted"):
        return
    if not entry.get("my_num"):
        return
    frags = entry.get("fragments", {})
    if not all(k in frags for k in ("1", "2", "3")):
        return

    answer = f"{frags['1']}-{frags['2']}-{frags['3']}"
    rid = entry.get("relay_id", "")
    bot_reply = ""
    method_used = ""

    if rid.startswith("relay-"):
        cmd = f"/answer {rid} {answer}"
        sent = await client.send_message(bot_id, cmd)
        method_used = cmd
        bot_reply = await _get_latest_bot_reply(client, bot_id, sent.id)

    need_fallback = (not rid.startswith("relay-")) or any(
        kw in bot_reply.lower() for kw in ("open a question", "unknown command", "invalid command")
    )
    if need_fallback and entry.get("dm_msg_id"):
        sent = await client.send_message(bot_id, answer, reply_to=entry["dm_msg_id"])
        method_used = f"reply({entry['dm_msg_id']}): {answer}"
        fallback_reply = await _get_latest_bot_reply(client, bot_id, sent.id)
        bot_reply = fallback_reply or bot_reply

    entry["submitted"] = True
    entry["submitted_answer"] = answer
    entry["bot_reply"] = bot_reply
    entry["updated_at"] = time.time()
    _save_state(state)

    sources = entry.get("sources", {})
    src_lines = "\n".join(
        f"  {k}: {frags[k]} (from {sources.get(k, '?')})" for k in ("1", "2", "3")
    )
    backup_cmd = f"\nGroup backup: /answer@tdsiitmbot {rid} {answer}" if rid.startswith("relay-") else ""
    msg = (
        f"[Relay] Submitted {rid}!\n"
        f"{src_lines}\n"
        f"Sent: {method_used}\n"
        f"Bot reply: {bot_reply or '(no immediate reply)'}{backup_cmd}"
    )
    log.info(f"[relay] {msg}")
    await _notify_me(client, my_id, msg)


async def handle_relay_dm(client, event, bot_id: int, my_id: int, p2_group_id: int) -> None:
    parsed = parse_relay_dm(event.raw_text or "")
    if not parsed:
        return

    async with RELAY_LOCK:
        state = _load_state()
        key, entry = _resolve_or_create_dm_entry(state, parsed)
        entry["my_num"] = parsed["my_num"]
        entry["my_code"] = parsed["my_code"]
        entry["dm_msg_id"] = event.id
        if parsed.get("deadline"):
            entry["deadline"] = parsed["deadline"]
        entry["fragments"][parsed["my_num"]] = parsed["my_code"]
        entry["sources"][parsed["my_num"]] = "self"
        entry["updated_at"] = time.time()
        state["latest_id"] = key

        backfilled = await _backfill_group_fragments(client, p2_group_id, bot_id, entry)
        _save_state(state)

        if p2_group_id and not entry.get("shared_to_group"):
            group_text = format_group_share(entry)
            try:
                await client.send_message(p2_group_id, group_text)
            except Exception as e:
                log.exception(f"[relay] Failed to post to group {p2_group_id}")
                await _notify_me(
                    client,
                    my_id,
                    f"[Relay] FAILED to post {key} to P2 group ({p2_group_id}): {type(e).__name__}: {e}\n"
                    f"Message was:\n{group_text}",
                )
            else:
                entry["shared_to_group"] = True
                entry["updated_at"] = time.time()
                _save_state(state)
                log.info(f"[relay] Shared to group {p2_group_id}: {group_text}")
                extra = f"\nPicked up earlier: {', '.join(backfilled)}" if backfilled else ""
                await _notify_me(
                    client,
                    my_id,
                    f"[Relay] Caught {key} — posted fragment {entry['my_num']} ({entry['my_code']}) to P2 group.{extra}",
                )

        await _maybe_submit_relay(client, bot_id, my_id, state, entry)


async def handle_relay_group_message(client, event, bot_id: int, my_id: int, p2_group_id: int) -> None:
    text = (event.raw_text or "").strip()
    if not text:
        return
    frags = extract_group_fragments(text)
    if not frags:
        return
    rid = extract_relay_id(text)

    sender = await event.get_sender()
    sender_name = (
        getattr(sender, "first_name", None)
        or getattr(sender, "username", None)
        or str(event.sender_id)
    ).strip()

    async with RELAY_LOCK:
        state = _load_state()
        found = _find_entry_for_group_msg(state, rid, frags)
        if not found:
            return
        key, entry = found
        updated = []
        for num, code in frags:
            if num == entry.get("my_num"):
                continue
            if entry["fragments"].get(num) != code:
                entry["fragments"][num] = code
                entry["sources"][num] = sender_name
                updated.append(f"fragment {num}={code}")

        if not updated:
            return

        entry["updated_at"] = time.time()
        _save_state(state)
        log.info(f"[relay] Group update ({key}) from {sender_name}: {', '.join(updated)}")

        if entry.get("my_num"):
            await _maybe_submit_relay(client, bot_id, my_id, state, entry)
        else:
            await _notify_me(
                client,
                my_id,
                f"[Relay] Saved {', '.join(updated)} from {sender_name} ({key}). Waiting for your Agent Relay DM.",
            )
