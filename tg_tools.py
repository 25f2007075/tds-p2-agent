import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from telethon.errors import FloodWaitError

from config import (
    MAX_GROUP_SENDS_PER_TASK,
    MAX_TASK_WAKES,
    MAX_TG_SENDS_PER_TASK,
    OUTBOUND_GROUP_SECRETS,
    redact_secrets,
)
from state import StateStore

log = logging.getLogger("tds-agent")
IST = timezone(timedelta(hours=5, minutes=30))

TG_TOOL_NAMES = {
    "tg_read_history",
    "tg_send_message",
    "tg_click_button",
    "tg_wait_for_group",
}


@dataclass
class TelegramToolContext:
    client: object
    store: StateStore
    my_id: int
    bot_id: int
    p2_group_id: int
    trigger_chat_id: int
    trigger_msg_id: int
    source_prompt: str
    task_key: str
    max_wakes: int = MAX_TASK_WAKES
    sends_total: int = 0
    sends_group: int = 0
    last_group_send_msg_id: int = 0
    parked_task: bool = False
    sent_to_trigger_chat: bool = False


def scrub_outbound(text: str, for_group_or_bot: bool = True) -> str:
    out = redact_secrets(text or "")
    if for_group_or_bot:
        for secret in OUTBOUND_GROUP_SECRETS:
            if secret and secret in out:
                out = out.replace(secret, "[REDACTED]")
        out = re.sub(r"(?i)(quizSign=)[^&\s\"'<>\\]+", r"\1[REDACTED]", out)
        out = re.sub(
            r"\b(AIza[0-9A-Za-z\-_]{20,}|ghp_[0-9A-Za-z_]{20,}|github_pat_[0-9A-Za-z_]{20,})\b",
            "[REDACTED]",
            out,
        )
    return out


def _fmt_ist(dt: datetime | float | None) -> str:
    if dt is None:
        return "?"
    if isinstance(dt, (int, float)):
        return datetime.fromtimestamp(dt, tz=IST).strftime("%Y-%m-%d %H:%M IST")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")


def _resolve_chat(ctx: TelegramToolContext, alias: str) -> tuple[int, str]:
    key = (alias or "").strip().lower()
    if key == "group":
        return ctx.p2_group_id, "group"
    if key == "bot":
        return ctx.bot_id, "bot"
    if key == "saved":
        return ctx.my_id, "saved"
    raise ValueError(f"Invalid chat '{alias}'. Use one of: group, bot, saved.")


async def _alert_saved(ctx: TelegramToolContext, text: str) -> None:
    try:
        await ctx.client.send_message(ctx.my_id, redact_secrets(text)[:4000])
    except Exception as e:
        log.warning(f"[tg_tools] Failed to send alert to Saved Messages: {e}")


def _format_buttons(msg) -> str:
    if not getattr(msg, "buttons", None):
        return ""
    labels = []
    for row in msg.buttons:
        for btn in row:
            txt = (btn.text or "").strip()
            if txt:
                labels.append(txt)
    return f" [buttons: {', '.join(repr(x) for x in labels)}]" if labels else ""


async def _sender_label(msg, ctx: TelegramToolContext, chat_alias: str) -> str:
    if chat_alias == "saved":
        return "self"
    if msg.out or msg.sender_id == ctx.my_id:
        return "self"
    if msg.sender_id == ctx.bot_id:
        return "@tdsiitmbot"
    try:
        sender = await msg.get_sender()
        return (
            getattr(sender, "first_name", None)
            or getattr(sender, "username", None)
            or str(msg.sender_id)
        ).strip()
    except Exception:
        return str(msg.sender_id)


async def _handle_read_history(args: dict, ctx: TelegramToolContext) -> str:
    chat_id, alias = _resolve_chat(ctx, args.get("chat", ""))
    if not chat_id:
        return "ERROR: P2_GROUP_ID is not configured (0)."
    try:
        limit = int(args.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(50, limit))

    try:
        msgs = await ctx.client.get_messages(chat_id, limit=limit)
    except Exception as e:
        log.exception(f"[tg_tools] read_history({alias}) failed")
        return f"ERROR: Failed to read {alias} history: {type(e).__name__}: {e}"

    if not msgs:
        return f"(no messages found in {alias})"

    lines = []
    for m in reversed(msgs):
        who = await _sender_label(m, ctx, alias)
        reply_tag = f" reply_to={m.reply_to_msg_id}" if getattr(m, "reply_to_msg_id", None) else ""
        btns = _format_buttons(m)
        body = (m.raw_text or "").strip()
        if not body and getattr(m, "media", None):
            body = "[media]"
        elif getattr(m, "media", None):
            body += " [media]"
        body = scrub_outbound(body, for_group_or_bot=False)
        if len(body) > 900:
            body = body[:900] + "...[truncated]"
        lines.append(f"[id={m.id} | {_fmt_ist(m.date)} | {who}{reply_tag}]{btns} {body}")
    return "\n".join(lines)


async def _handle_send_message(args: dict, ctx: TelegramToolContext) -> str:
    chat_id, alias = _resolve_chat(ctx, args.get("chat", ""))
    if not chat_id:
        err = "ERROR: P2_GROUP_ID is not configured (0)."
        await _alert_saved(ctx, f"[tg_send_message failed] {err}")
        return err

    raw_text = (args.get("text") or "").strip()
    if not raw_text:
        return "ERROR: Message text cannot be empty."

    if ctx.sends_total >= MAX_TG_SENDS_PER_TASK:
        return f"ERROR: Per-task send cap reached ({MAX_TG_SENDS_PER_TASK}). Stop sending and finish."
    if alias == "group" and ctx.sends_group >= MAX_GROUP_SENDS_PER_TASK:
        return f"ERROR: Per-task group send cap reached ({MAX_GROUP_SENDS_PER_TASK}). Stop posting to group."

    reply_to = args.get("reply_to")
    if reply_to is not None:
        try:
            reply_to = int(reply_to)
        except (TypeError, ValueError):
            reply_to = None

    clean_text = scrub_outbound(raw_text, for_group_or_bot=(alias != "saved"))[:4000]
    try:
        try:
            sent = await ctx.client.send_message(chat_id, clean_text, reply_to=reply_to)
        except FloodWaitError as fe:
            if fe.seconds <= 30:
                await asyncio.sleep(fe.seconds + 1)
                sent = await ctx.client.send_message(chat_id, clean_text, reply_to=reply_to)
            else:
                raise
    except Exception as e:
        log.exception(f"[tg_tools] send_message({alias}) failed")
        err = f"{type(e).__name__}: {e}"
        await _alert_saved(
            ctx,
            f"[tg_send_message FAILED -> {alias} (id={chat_id})]\n"
            f"Error: {err}\n"
            f"Attempted text: {clean_text[:500]}",
        )
        return f"ERROR: Failed to send message to {alias}: {err}"

    ctx.sends_total += 1
    if alias == "group":
        ctx.sends_group += 1
        ctx.last_group_send_msg_id = sent.id
    if chat_id == ctx.trigger_chat_id:
        ctx.sent_to_trigger_chat = True

    log.info(f"[tg_tools] Sent to {alias} (msg_id={sent.id}): {clean_text[:120]!r}")
    out = f"Sent to {alias} (msg_id={sent.id})."
    if alias == "bot":
        await asyncio.sleep(2.5)
        try:
            recent = await ctx.client.get_messages(ctx.bot_id, limit=3)
            replies = [
                m
                for m in reversed(recent)
                if not m.out and m.id > sent.id and (m.raw_text or "").strip()
            ]
            if replies:
                rep_lines = [
                    f"[bot reply id={m.id}]{_format_buttons(m)} {scrub_outbound(m.raw_text.strip(), False)[:500]}"
                    for m in replies
                ]
                out += "\n" + "\n".join(rep_lines)
        except Exception as e:
            log.warning(f"[tg_tools] Could not fetch bot reply: {e}")

    if chat_id == ctx.trigger_chat_id:
        out += " (Already sent to the active chat; return NO_REPLY if no separate message is needed.)"
    return out


async def _handle_click_button(args: dict, ctx: TelegramToolContext) -> str:
    label = (args.get("label") or "").strip().lower()
    if not label:
        return "ERROR: Button label is required."

    msg_id = args.get("msg_id")
    try:
        if msg_id is not None:
            m = await ctx.client.get_messages(ctx.bot_id, ids=int(msg_id))
            msgs = [m] if m else []
        else:
            msgs = await ctx.client.get_messages(ctx.bot_id, limit=8)
    except Exception as e:
        return f"ERROR: Could not fetch @tdsiitmbot messages: {type(e).__name__}: {e}"

    match = None
    for m in msgs:
        if not getattr(m, "buttons", None):
            continue
        for r_idx, row in enumerate(m.buttons):
            for c_idx, btn in enumerate(row):
                txt = (btn.text or "").strip().lower()
                if txt == label:
                    match = (m, r_idx, c_idx, btn)
                    break
            if match:
                break
        if match:
            break

    if not match:
        for m in msgs:
            if not getattr(m, "buttons", None):
                continue
            for r_idx, row in enumerate(m.buttons):
                for c_idx, btn in enumerate(row):
                    txt = (btn.text or "").strip().lower()
                    if label in txt:
                        match = (m, r_idx, c_idx, btn)
                        break
                if match:
                    break
            if match:
                break

    if not match:
        return f"ERROR: No button matching {label!r} found in recent @tdsiitmbot messages."

    target_msg, r_idx, c_idx, btn = match
    if getattr(btn, "url", None):
        return f"Button '{btn.text}' is a URL button (not clickable callback): {btn.url}"

    try:
        await target_msg.click(r_idx, c_idx)
    except Exception as e:
        log.exception("[tg_tools] click_button failed")
        return f"ERROR: Failed to click '{btn.text}': {type(e).__name__}: {e}"

    await asyncio.sleep(2.5)
    try:
        updated = await ctx.client.get_messages(ctx.bot_id, ids=target_msg.id)
        latest = await ctx.client.get_messages(ctx.bot_id, limit=2)
    except Exception as e:
        return f"Clicked '{btn.text}' on msg_id={target_msg.id}, but failed to read update: {e}"

    lines = [f"Clicked '{btn.text}' on msg_id={target_msg.id}."]
    seen = set()
    for m in [updated, *reversed(latest)]:
        if not m or m.id in seen:
            continue
        seen.add(m.id)
        body = scrub_outbound((m.raw_text or "").strip(), for_group_or_bot=False)
        if len(body) > 800:
            body = body[:800] + "...[truncated]"
        lines.append(f"[id={m.id} | {_fmt_ist(m.date)}]{_format_buttons(m)} {body}")
    return "\n".join(lines)


async def _handle_wait_for_group(args: dict, ctx: TelegramToolContext) -> str:
    if not ctx.p2_group_id:
        return "ERROR: P2_GROUP_ID is not configured (0); cannot wait for group."
    task_note = (args.get("task_note") or "").strip()
    if not task_note:
        return "ERROR: task_note is required so your future self knows what to do when waking up."

    wake_count = ctx.store.get_task_wake_count(ctx.task_key)
    if wake_count >= ctx.max_wakes:
        return (
            f"ERROR: Max wakes ({ctx.max_wakes}) reached for this task. "
            "Do not wait again—finalize, submit what you have, or alert 'saved'."
        )

    try:
        expected_senders = max(1, min(5, int(args.get("expected_senders", 1))))
    except (TypeError, ValueError):
        expected_senders = 1
    try:
        wake_minutes = max(1, min(180, int(args.get("wake_after_minutes", 15))))
    except (TypeError, ValueError):
        wake_minutes = 15

    last_group_msg_id = ctx.last_group_send_msg_id
    if not last_group_msg_id:
        try:
            latest = await ctx.client.get_messages(ctx.p2_group_id, limit=1)
            last_group_msg_id = latest[0].id if latest else 0
        except Exception as e:
            log.warning(f"[tg_tools] Could not fetch latest group msg_id: {e}")
            last_group_msg_id = 0

    wake_at_ts = time.time() + wake_minutes * 60
    task_id = ctx.store.upsert_pending_task(
        task_key=ctx.task_key,
        task_note=task_note,
        source_prompt=ctx.source_prompt,
        trigger_chat_id=ctx.trigger_chat_id,
        trigger_msg_id=ctx.trigger_msg_id,
        last_group_msg_id=last_group_msg_id,
        expected_senders=expected_senders,
        wake_at_ts=wake_at_ts,
        max_wakes=ctx.max_wakes,
    )
    ctx.parked_task = True
    log.info(
        f"[tg_tools] Parked task #{task_id} ({ctx.task_key}) after group msg_id={last_group_msg_id}, "
        f"expected_senders={expected_senders}, wake_at={_fmt_ist(wake_at_ts)}"
    )
    return (
        f"Task #{task_id} parked. Will wake when {expected_senders} distinct teammate(s) reply "
        f"after group msg_id={last_group_msg_id}, or at {_fmt_ist(wake_at_ts)}."
    )


async def exec_tg_tool(name: str, args: dict, ctx: TelegramToolContext | None) -> str:
    if ctx is None:
        return "ERROR: Telegram tools are unavailable in this headless task."
    if name == "tg_read_history":
        return await _handle_read_history(args, ctx)
    if name == "tg_send_message":
        return await _handle_send_message(args, ctx)
    if name == "tg_click_button":
        return await _handle_click_button(args, ctx)
    if name == "tg_wait_for_group":
        return await _handle_wait_for_group(args, ctx)
    return f"ERROR: Unknown Telegram tool {name}"


async def check_group_access(client, p2_group_id: int, send_test: bool = False) -> str:
    if not p2_group_id:
        return "P2_GROUP_ID is 0 (not configured in .env)."
    try:
        entity = await client.get_entity(p2_group_id)
    except Exception as e:
        return f"FAIL: Could not resolve P2_GROUP_ID={p2_group_id}: {type(e).__name__}: {e}"

    title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(p2_group_id)
    etype = type(entity).__name__
    try:
        perms = await client.get_permissions(entity, "me")
        perms_str = (
            f"send_messages={getattr(perms, 'send_messages', 'n/a')}, "
            f"is_admin={getattr(perms, 'is_admin', 'n/a')}, is_creator={getattr(perms, 'is_creator', 'n/a')}"
        )
    except Exception as e:
        perms_str = f"unavailable ({type(e).__name__}: {e})"

    try:
        recent = await client.get_messages(entity, limit=3)
        read_str = f"OK ({len(recent)} recent msg(s))"
    except Exception as e:
        read_str = f"FAIL ({type(e).__name__}: {e})"

    lines = [
        f"Group OK: {title} ({etype}, id={p2_group_id})",
        f"Permissions: {perms_str}",
        f"Read check: {read_str}",
    ]
    if send_test:
        try:
            sent = await client.send_message(
                entity, "[Gigga self-test] Group send permission verified."
            )
            lines.append(f"Send test: OK (msg_id={sent.id})")
        except Exception as e:
            lines.append(f"Send test: FAIL ({type(e).__name__}: {e})")
    else:
        lines.append("Send test: skipped (use `/night_action groupcheck send` to ping the group)")
    return "\n".join(lines)


def get_pending_tasks_text(store: StateStore) -> str:
    tasks = store.get_pending_tasks()
    if not tasks:
        return "Pending group tasks: none."
    lines = [f"Pending group tasks ({len(tasks)}):"]
    for t in tasks:
        lines.append(
            f"- #{t['id']} [{t['task_key']}] wakes={t['wake_count']}/{t['max_wakes']} "
            f"| need={t['expected_senders']} sender(s) after msg_id={t['last_group_msg_id']} "
            f"| check={_fmt_ist(t['wake_at_ts'])}\n  Note: {t['task_note'][:220]}"
        )
    return "\n".join(lines)
