import asyncio
import logging
import re
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

from config import (
    ALLOWED_BOT,
    API_KEYS,
    BASE_DIR,
    GROUP_WAKE_DEBOUNCE,
    IGNORED_BOT_PREFIXES,
    IMAGE_EXTS,
    LLM_MODEL,
    MAX_CONCURRENT_TASKS,
    P2_GROUP_ID,
    PENDING_POLL_INTERVAL,
    TG_API_HASH,
    TG_API_ID,
    TG_SESSION,
    redact_secrets,
)
from ga6_watcher import check_ga6_status_text, run_ga6_watcher
from llm import LLMRouter
from poller import run_poller
from relay_handler import (
    get_relay_status_text,
    handle_relay_dm,
    handle_relay_group_message,
    is_agent_relay_dm,
)
from solver import solve_task
from state import StateStore
from tg_tools import TelegramToolContext, check_group_access, get_pending_tasks_text

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(BASE_DIR / "agent.log", maxBytes=5 * 1024 * 1024, backupCount=3),
    ],
)
log = logging.getLogger("tds-agent")

store = StateStore()
router = LLMRouter(store)
client = TelegramClient(StringSession(TG_SESSION), TG_API_ID, TG_API_HASH)

TASK_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_TASKS)
CHAT_LOCKS: dict[int, asyncio.Lock] = {}
START_TIME = time.time()

MY_ID: int = 0
BOT_ID: int = 0
MY_USERNAME: str = ""

TRANSIENT_ERR_MARKERS = ("503", "429", "timeout", "unavailable", "rate limit", "connection")


async def safe_reply(event, text: str) -> None:
    clean = redact_secrets(text)
    chunks = [clean[i : i + 4000] for i in range(0, len(clean), 4000)] or ["(empty)"]
    for chunk in chunks:
        try:
            await event.reply(chunk)
        except FloodWaitError as e:
            log.warning(f"[telegram] FloodWait {e.seconds}s, sleeping...")
            await asyncio.sleep(e.seconds + 1)
            await event.reply(chunk)


async def notify_self(text: str) -> None:
    try:
        await client.send_message(MY_ID, redact_secrets(text)[:4000])
    except Exception as e:
        log.warning(f"[telegram] Failed to notify Saved Messages: {e}")


async def handle_health_check(event) -> None:
    t0 = time.time()
    async with client.action(event.chat_id, "typing"):
        try:
            _, used_model = await router.complete(
                [{"role": "user", "content": "Reply with OK."}],
                use_tools=False,
                reasoning_effort="low",
            )
            latency = time.time() - t0
            now = time.time()
            cooled = [
                f"{m} ({int(until - now)}s)"
                for (_, m), until in store.get_cooldowns().items()
                if until > now
            ]
            uptime_min = int((now - START_TIME) // 60)
            status = f"Online | Model: {used_model} | {latency:.1f}s | Uptime: {uptime_min}m"
            if cooled:
                status += f"\nCooldown: {', '.join(cooled)}"
            await safe_reply(event, status)
            log.info(f"[health] {status}")
        except Exception as e:
            log.exception("Health check failed")
            await safe_reply(event, f"Agent error: {e}")


async def resume_pending_task(task: dict, reason: str, debounce_s: float = 0.0) -> None:
    if debounce_s > 0:
        await asyncio.sleep(debounce_s)

    lock_key = P2_GROUP_ID or MY_ID
    chat_lock = CHAT_LOCKS.setdefault(lock_key, asyncio.Lock())
    async with chat_lock:
        async with TASK_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="tds_resume_") as workdir:
                prompt = (
                    f"[RESUMED PENDING TASK #{task['id']} — wake {task['wake_count']}/{task['max_wakes']}]\n"
                    f"Wake reason: {reason}\n\n"
                    f"Your saved task note:\n{task['task_note']}\n\n"
                    f"Original triggering prompt:\n{task['source_prompt']}\n\n"
                    "Instructions: First call `tg_read_history(chat='group')` (and `bot` if needed) to inspect updates. "
                    "Your final text reply is NOT auto-sent anywhere—use `tg_send_message` explicitly to answer `bot`, "
                    "message `group`, or alert `saved`. Call `tg_wait_for_group` again only if you still need more replies."
                )
                tg_ctx = TelegramToolContext(
                    client=client,
                    store=store,
                    my_id=MY_ID,
                    bot_id=BOT_ID,
                    p2_group_id=P2_GROUP_ID,
                    trigger_chat_id=task["trigger_chat_id"],
                    trigger_msg_id=task["trigger_msg_id"],
                    source_prompt=task["source_prompt"],
                    task_key=task["task_key"],
                    max_wakes=task["max_wakes"],
                )
                try:
                    answer, _ = await solve_task(
                        router=router,
                        prompt=prompt,
                        workdir=workdir,
                        from_bot=False,
                        tg_ctx=tg_ctx,
                    )
                    if not tg_ctx.parked_task:
                        store.complete_pending_task(task["id"])
                        log.info(f"[pending #{task['id']}] Completed (final={answer[:100]!r})")
                        if answer and answer.strip().upper() != "NO_REPLY":
                            await notify_self(f"[Pending task #{task['id']} finished]\n{answer}")
                except Exception as e:
                    log.exception(f"[pending #{task['id']}] Resume failed")
                    store.requeue_pending_task(task["id"], delay_seconds=120)
                    await notify_self(
                        f"[Pending task #{task['id']} error — requeued if wakes remain]\nError: {e}"
                    )


async def maybe_wake_pending_tasks() -> None:
    if not P2_GROUP_ID:
        return
    for task in store.get_pending_tasks():
        new_senders = store.count_new_group_senders(
            P2_GROUP_ID, task["last_group_msg_id"], {MY_ID, BOT_ID}
        )
        if new_senders >= int(task["expected_senders"]):
            claimed = store.claim_pending_task(task["id"])
            if claimed:
                log.info(
                    f"[pending #{claimed['id']}] Waking on {new_senders} new teammate reply(ies)"
                )
                asyncio.create_task(
                    resume_pending_task(
                        claimed,
                        f"{new_senders} teammate(s) replied in P2 group",
                        debounce_s=GROUP_WAKE_DEBOUNCE,
                    )
                )


async def run_pending_task_watcher() -> None:
    log.info(f"[pending] Watcher started (interval={PENDING_POLL_INTERVAL}s)")
    while True:
        await asyncio.sleep(PENDING_POLL_INTERVAL)
        try:
            for expired in store.expire_exhausted_tasks():
                await notify_self(
                    f"[Pending task #{expired['id']} stopped after max wakes ({expired['max_wakes']})]\n"
                    f"Note: {expired['task_note'][:500]}"
                )
            now = time.time()
            for task in store.get_pending_tasks():
                if now >= float(task["wake_at_ts"]):
                    claimed = store.claim_pending_task(task["id"])
                    if claimed:
                        log.info(f"[pending #{claimed['id']}] Waking on scheduled timer")
                        asyncio.create_task(
                            resume_pending_task(
                                claimed,
                                "Scheduled check-in timer expired",
                            )
                        )
        except Exception:
            log.exception("[pending] Watcher cycle failed")


async def process_event(event, is_self_test: bool) -> None:
    text = (event.raw_text or "").strip()
    prompt = text.replace("/night_action", "", 1).strip() if is_self_test else text
    low_prompt = prompt.lower()

    if is_self_test and low_prompt == "ga6":
        await safe_reply(event, await check_ga6_status_text())
        return

    if is_self_test and low_prompt == "relay":
        await safe_reply(event, get_relay_status_text())
        return

    if is_self_test and low_prompt == "tasks":
        await safe_reply(event, get_pending_tasks_text(store))
        return

    if is_self_test and low_prompt in ("groupcheck", "groupcheck send"):
        send_test = low_prompt.endswith("send")
        await safe_reply(event, await check_group_access(client, P2_GROUP_ID, send_test=send_test))
        return

    if is_self_test and low_prompt == "reset":
        store.clear_history(event.chat_id)
        await safe_reply(event, "Context cleared.")
        return

    if is_self_test and not prompt and not event.media:
        await handle_health_check(event)
        return

    # Fast triage for @tdsiitmbot messages before acquiring solver resources
    if not is_self_test:
        should_reply = await router.triage_bot_message(prompt, bool(event.media))
        if not should_reply:
            log.info(f"[triage ignored] chat={event.chat_id} text={prompt[:80]!r}")
            return

    chat_lock = CHAT_LOCKS.setdefault(event.chat_id, asyncio.Lock())
    async with chat_lock:
        async with TASK_SEMAPHORE:
            with tempfile.TemporaryDirectory(prefix="tds_task_") as workdir:
                initial_image = None
                if event.media:
                    file_path = await event.download_media(file=workdir)
                    if file_path:
                        p = Path(file_path)
                        prompt += f"\n\n[Attached file downloaded to: {p}]"
                        if p.suffix.lower() in IMAGE_EXTS:
                            initial_image = p

                tg_ctx = TelegramToolContext(
                    client=client,
                    store=store,
                    my_id=MY_ID,
                    bot_id=BOT_ID,
                    p2_group_id=P2_GROUP_ID,
                    trigger_chat_id=event.chat_id,
                    trigger_msg_id=event.id,
                    source_prompt=prompt,
                    task_key=f"{event.chat_id}:{event.id}",
                )

                async with client.action(event.chat_id, "typing"):
                    answer = ""
                    files_to_send = []
                    last_err = None
                    max_tries = 1 if is_self_test else 2

                    for attempt in range(1, max_tries + 1):
                        try:
                            history = store.get_history(event.chat_id)
                            answer, files_to_send = await solve_task(
                                router=router,
                                prompt=prompt,
                                workdir=workdir,
                                initial_image=initial_image,
                                history=history,
                                from_bot=not is_self_test,
                                tg_ctx=tg_ctx,
                            )
                            last_err = None
                            break
                        except Exception as e:
                            last_err = e
                            log.exception(f"Task failed (attempt {attempt}/{max_tries})")
                            is_transient = any(
                                m in str(e).lower() for m in TRANSIENT_ERR_MARKERS
                            )
                            if attempt < max_tries and is_transient:
                                await asyncio.sleep(15)
                                continue
                            break

                    if last_err is not None:
                        if is_self_test:
                            await safe_reply(event, f"Agent error: {last_err}")
                        else:
                            await notify_self(
                                f"[Agent error — NOT sent to bot/group]\n"
                                f"Chat: {event.chat_id}\n"
                                f"Prompt: {prompt[:240]}\n"
                                f"Error: {last_err}"
                            )
                        return

                    if tg_ctx.parked_task:
                        log.info(f"[task parked] {tg_ctx.task_key}")
                        return

                    for fpath, caption in files_to_send:
                        if fpath.exists():
                            await client.send_file(
                                event.chat_id,
                                str(fpath),
                                caption=redact_secrets(caption),
                                reply_to=event.id,
                            )

                    if answer and answer.strip().upper() != "NO_REPLY":
                        store.append_turn(event.chat_id, prompt, answer)
                        await safe_reply(event, answer)
                        log.info(f"[replied] {answer[:120]!r}")
                    else:
                        log.warning(f"[skipped reply] answer={answer!r}")
                        if is_self_test and not tg_ctx.sent_to_trigger_chat:
                            await safe_reply(event, f"Online (model returned {answer!r})")


async def _record_peer_group_msg(event) -> None:
    try:
        sender = await event.get_sender()
        sender_name = (
            getattr(sender, "first_name", None)
            or getattr(sender, "username", None)
            or str(event.sender_id)
        ).strip()
        store.record_group_message(
            chat_id=event.chat_id,
            msg_id=event.id,
            sender_id=event.sender_id or 0,
            sender_name=sender_name,
            text=(event.raw_text or "").strip(),
        )
    except Exception as e:
        log.warning(f"[group buffer] Failed to record msg_id={event.id}: {e}")
        return
    await maybe_wake_pending_tasks()


async def handler(event) -> None:
    text = (event.raw_text or "").strip()

    is_self_test = event.chat_id == MY_ID and text.startswith("/night_action")
    is_tds_bot = event.chat_id == BOT_ID and not event.out
    is_p2_group_bot = P2_GROUP_ID != 0 and event.chat_id == P2_GROUP_ID and event.sender_id == BOT_ID
    is_p2_group_peer = (
        P2_GROUP_ID != 0
        and event.chat_id == P2_GROUP_ID
        and not event.out
        and event.sender_id != BOT_ID
    )

    if is_p2_group_peer:
        asyncio.create_task(_record_peer_group_msg(event))
        asyncio.create_task(handle_relay_group_message(client, event, BOT_ID, MY_ID, P2_GROUP_ID))
        return

    if not (is_self_test or is_tds_bot or is_p2_group_bot):
        return

    if is_p2_group_bot:
        if event.is_reply:
            reply_msg = await event.get_reply_message()
            if reply_msg and reply_msg.sender_id != MY_ID:
                log.info(f"[ignored group reply to other] {text[:60]!r}")
                return
        mentions = [
            m
            for m in re.findall(r"(?<!\w)@([a-zA-Z0-9_]{3,})", text.lower())
            if m != ALLOWED_BOT.lower()
        ]
        if mentions and (not MY_USERNAME or MY_USERNAME not in mentions):
            log.info(f"[ignored group mention {mentions}] {text[:60]!r}")
            return

    lower = text.lower()
    if (is_tds_bot or is_p2_group_bot) and lower.startswith(IGNORED_BOT_PREFIXES):
        log.info(f"[ignored status] {text[:80]!r}")
        return

    if (is_tds_bot or is_p2_group_bot) and "total marks earned:" in lower and "p2 group:" in lower:
        log.info(f"[ignored menu] {text[:80]!r}")
        return

    # Deterministic fast-path for repeat Agent Relay DMs (zero LLM tokens)
    if is_tds_bot and is_agent_relay_dm(text):
        log.info(f"[relay] Incoming Agent Relay DM (msg_id={event.id})")
        asyncio.create_task(handle_relay_dm(client, event, BOT_ID, MY_ID, P2_GROUP_ID))
        return

    log.info(f"[incoming] chat={event.chat_id} sender={event.sender_id} text={text[:80]!r}")
    asyncio.create_task(process_event(event, is_self_test))


async def main() -> None:
    global MY_ID, BOT_ID, MY_USERNAME
    await client.start()
    me = await client.get_me()
    bot = await client.get_entity(ALLOWED_BOT)
    MY_ID = me.id
    BOT_ID = bot.id
    MY_USERNAME = (me.username or "").lower()

    allowed_chats = [MY_ID, BOT_ID]
    if P2_GROUP_ID != 0:
        allowed_chats.append(P2_GROUP_ID)

    await client.get_dialogs(limit=50)
    if P2_GROUP_ID != 0:
        log.info(f"[startup] {await check_group_access(client, P2_GROUP_ID, send_test=False)}")

    reset_n = store.reset_running_tasks()
    if reset_n:
        log.info(f"[pending] Reset {reset_n} interrupted task(s) back to pending")

    client.add_event_handler(handler, events.NewMessage())
    log.info(
        f"Agent online as {me.first_name} | Allowlisted chats: {allowed_chats} "
        f"| Primary: {LLM_MODEL} | Keys: {len(API_KEYS)}"
    )
    asyncio.create_task(run_pending_task_watcher())
    asyncio.create_task(run_poller(client, store, BOT_ID, MY_ID))
    asyncio.create_task(run_ga6_watcher(client, router, MY_ID))
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
