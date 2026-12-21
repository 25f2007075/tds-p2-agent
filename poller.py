import asyncio
import logging
from telethon import TelegramClient
from state import StateStore

log = logging.getLogger("tds-agent")

POLL_INTERVAL_SECONDS = 3600  # 1 hour
STATIC_BUTTONS = {
    "refresh games",
    "open attendance",
    "open form a group",
}


def is_new_game_button(label: str) -> bool:
    low = label.strip().lower()
    if not low or low in STATIC_BUTTONS:
        return False
    if low.startswith("view ") and low.endswith(" result"):
        return False
    return True


async def check_games_once(client: TelegramClient, store: StateStore, bot_id: int, my_id: int) -> None:
    msgs = await client.get_messages(bot_id, limit=5)
    menu_msg = None

    for m in msgs:
        if m.buttons:
            for row in m.buttons:
                for btn in row:
                    if btn.text.strip().lower() == "refresh games":
                        menu_msg = m
                        break
        if menu_msg:
            break

    if menu_msg:
        try:
            await menu_msg.click(text="Refresh games")
            await asyncio.sleep(3)
            menu_msg = await client.get_messages(bot_id, ids=menu_msg.id)
        except Exception as e:
            log.warning(f"[poller] Click 'Refresh games' failed ({e}), sending /games instead")
            menu_msg = None

    if not menu_msg:
        await client.send_message(bot_id, "/games")
        await asyncio.sleep(3)
        latest = await client.get_messages(bot_id, limit=1)
        menu_msg = latest[0] if latest else None

    if not menu_msg or not menu_msg.buttons:
        log.info("[poller] No menu buttons found.")
        return

    found_any = False
    for row in menu_msg.buttons:
        for btn in row:
            label = btn.text.strip()
            if not is_new_game_button(label):
                continue
            if store.has_seen_game(label):
                continue

            found_any = True
            store.mark_game_seen(label)
            log.info(f"[poller] New game detected: {label!r} — alerting and opening")
            await client.send_message(my_id, f"[Poller] New game detected: {label}")
            try:
                await menu_msg.click(text=label)
                await asyncio.sleep(2)
            except Exception as e:
                log.warning(f"[poller] Failed to click {label!r}: {e}")

    if not found_any:
        log.info("[poller] Refreshed games — no new games.")


async def run_poller(client: TelegramClient, store: StateStore, bot_id: int, my_id: int) -> None:
    log.info(f"[poller] Started (interval={POLL_INTERVAL_SECONDS}s)")
    while True:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        try:
            await check_games_once(client, store, bot_id, my_id)
        except Exception:
            log.exception("[poller] Cycle failed")
