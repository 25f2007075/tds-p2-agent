import sqlite3
import time
from pathlib import Path
from config import BASE_DIR, HISTORY_TTL_SECONDS, MAX_HISTORY_TURNS


class StateStore:
    def __init__(self, db_path: Path = BASE_DIR / "state.db") -> None:
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_history(chat_id, ts);

            CREATE TABLE IF NOT EXISTS model_cooldowns (
                key_idx INTEGER NOT NULL,
                model TEXT NOT NULL,
                until_ts REAL NOT NULL,
                PRIMARY KEY (key_idx, model)
            );

            CREATE TABLE IF NOT EXISTS seen_games (
                label TEXT PRIMARY KEY,
                ts REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS group_messages (
                chat_id INTEGER NOT NULL,
                msg_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_name TEXT NOT NULL,
                text TEXT NOT NULL,
                ts REAL NOT NULL,
                PRIMARY KEY (chat_id, msg_id)
            );
            CREATE INDEX IF NOT EXISTS idx_group_ts ON group_messages(chat_id, ts);

            CREATE TABLE IF NOT EXISTS pending_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_key TEXT NOT NULL UNIQUE,
                task_note TEXT NOT NULL,
                source_prompt TEXT NOT NULL,
                trigger_chat_id INTEGER NOT NULL,
                trigger_msg_id INTEGER NOT NULL,
                created_ts REAL NOT NULL,
                last_group_msg_id INTEGER NOT NULL,
                expected_senders INTEGER NOT NULL DEFAULT 1,
                wake_at_ts REAL NOT NULL,
                wake_count INTEGER NOT NULL DEFAULT 0,
                max_wakes INTEGER NOT NULL DEFAULT 6,
                status TEXT NOT NULL DEFAULT 'pending',
                updated_ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_tasks(status, wake_at_ts);
            """
        )
        self.conn.commit()

    def get_history(self, chat_id: int) -> list[dict]:
        cutoff = time.time() - HISTORY_TTL_SECONDS
        self.conn.execute(
            "DELETE FROM chat_history WHERE chat_id = ? AND ts < ?",
            (chat_id, cutoff),
        )
        rows = self.conn.execute(
            """
            SELECT role, content FROM chat_history
            WHERE chat_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (chat_id, MAX_HISTORY_TURNS * 2),
        ).fetchall()
        self.conn.commit()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def append_turn(self, chat_id: int, user_text: str, assistant_text: str) -> None:
        now = time.time()
        self.conn.executemany(
            "INSERT INTO chat_history (chat_id, role, content, ts) VALUES (?, ?, ?, ?)",
            [
                (chat_id, "user", user_text[:2000], now),
                (chat_id, "assistant", assistant_text[:2000], now),
            ],
        )
        self.conn.commit()

    def clear_history(self, chat_id: int) -> None:
        self.conn.execute("DELETE FROM chat_history WHERE chat_id = ?", (chat_id,))
        self.conn.commit()

    def set_cooldown(self, key_idx: int, model: str, until_ts: float) -> None:
        self.conn.execute(
            """
            INSERT INTO model_cooldowns (key_idx, model, until_ts)
            VALUES (?, ?, ?)
            ON CONFLICT(key_idx, model) DO UPDATE SET until_ts = excluded.until_ts
            """,
            (key_idx, model, until_ts),
        )
        self.conn.commit()

    def get_cooldowns(self) -> dict[tuple[int, str], float]:
        now = time.time()
        self.conn.execute("DELETE FROM model_cooldowns WHERE until_ts <= ?", (now,))
        rows = self.conn.execute(
            "SELECT key_idx, model, until_ts FROM model_cooldowns"
        ).fetchall()
        self.conn.commit()
        return {(r["key_idx"], r["model"]): r["until_ts"] for r in rows}

    def has_seen_game(self, label: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM seen_games WHERE label = ?", (label,)
        ).fetchone()
        return row is not None

    def mark_game_seen(self, label: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO seen_games (label, ts) VALUES (?, ?)",
            (label, time.time()),
        )
        self.conn.commit()

    def record_group_message(
        self,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        text: str,
        ts: float | None = None,
    ) -> None:
        now = ts if ts is not None else time.time()
        cutoff = time.time() - 7 * 86400
        self.conn.execute("DELETE FROM group_messages WHERE ts < ?", (cutoff,))
        self.conn.execute(
            """
            INSERT OR REPLACE INTO group_messages
            (chat_id, msg_id, sender_id, sender_name, text, ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (chat_id, msg_id, sender_id, sender_name[:80], text[:2000], now),
        )
        self.conn.commit()

    def count_new_group_senders(
        self, chat_id: int, after_msg_id: int, exclude_ids: set[int]
    ) -> int:
        if exclude_ids:
            placeholders = ",".join("?" for _ in exclude_ids)
            sql = (
                f"SELECT COUNT(DISTINCT sender_id) FROM group_messages "
                f"WHERE chat_id = ? AND msg_id > ? AND sender_id NOT IN ({placeholders})"
            )
            params: tuple = (chat_id, after_msg_id, *exclude_ids)
        else:
            sql = (
                "SELECT COUNT(DISTINCT sender_id) FROM group_messages "
                "WHERE chat_id = ? AND msg_id > ?"
            )
            params = (chat_id, after_msg_id)
        row = self.conn.execute(sql, params).fetchone()
        return int(row[0] or 0)

    def get_task_wake_count(self, task_key: str) -> int:
        row = self.conn.execute(
            "SELECT wake_count FROM pending_tasks WHERE task_key = ?", (task_key,)
        ).fetchone()
        return int(row["wake_count"]) if row else 0

    def upsert_pending_task(
        self,
        task_key: str,
        task_note: str,
        source_prompt: str,
        trigger_chat_id: int,
        trigger_msg_id: int,
        last_group_msg_id: int,
        expected_senders: int,
        wake_at_ts: float,
        max_wakes: int,
    ) -> int:
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO pending_tasks (
                task_key, task_note, source_prompt, trigger_chat_id, trigger_msg_id,
                created_ts, last_group_msg_id, expected_senders, wake_at_ts,
                wake_count, max_wakes, status, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'pending', ?)
            ON CONFLICT(task_key) DO UPDATE SET
                task_note = excluded.task_note,
                last_group_msg_id = excluded.last_group_msg_id,
                expected_senders = excluded.expected_senders,
                wake_at_ts = excluded.wake_at_ts,
                max_wakes = excluded.max_wakes,
                status = 'pending',
                updated_ts = excluded.updated_ts
            """,
            (
                task_key,
                task_note[:4000],
                source_prompt[:4000],
                trigger_chat_id,
                trigger_msg_id,
                now,
                last_group_msg_id,
                expected_senders,
                wake_at_ts,
                max_wakes,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM pending_tasks WHERE task_key = ?", (task_key,)
        ).fetchone()
        return int(row["id"])

    def get_pending_tasks(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM pending_tasks WHERE status = 'pending' ORDER BY wake_at_ts ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def claim_pending_task(self, task_id: int) -> dict | None:
        now = time.time()
        cur = self.conn.execute(
            """
            UPDATE pending_tasks
            SET status = 'running', wake_count = wake_count + 1, updated_ts = ?
            WHERE id = ? AND status = 'pending' AND wake_count < max_wakes
            """,
            (now, task_id),
        )
        self.conn.commit()
        if cur.rowcount != 1:
            return None
        row = self.conn.execute(
            "SELECT * FROM pending_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def requeue_pending_task(self, task_id: int, delay_seconds: int = 120) -> None:
        now = time.time()
        self.conn.execute(
            """
            UPDATE pending_tasks
            SET status = CASE WHEN wake_count < max_wakes THEN 'pending' ELSE 'done' END,
                wake_at_ts = ?,
                updated_ts = ?
            WHERE id = ?
            """,
            (now + delay_seconds, now, task_id),
        )
        self.conn.commit()

    def complete_pending_task(self, task_id: int) -> None:
        self.conn.execute(
            "UPDATE pending_tasks SET status = 'done', updated_ts = ? WHERE id = ?",
            (time.time(), task_id),
        )
        self.conn.commit()

    def reset_running_tasks(self) -> int:
        cur = self.conn.execute(
            "UPDATE pending_tasks SET status = 'pending', updated_ts = ? WHERE status = 'running'",
            (time.time(),),
        )
        self.conn.commit()
        return cur.rowcount

    def expire_exhausted_tasks(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM pending_tasks WHERE status = 'pending' AND wake_count >= max_wakes"
        ).fetchall()
        tasks = [dict(r) for r in rows]
        if tasks:
            self.conn.execute(
                "UPDATE pending_tasks SET status = 'done', updated_ts = ? "
                "WHERE status = 'pending' AND wake_count >= max_wakes",
                (time.time(),),
            )
            self.conn.commit()
        return tasks
