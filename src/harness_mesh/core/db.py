"""Async SQLite database layer for HarnessMesh.

Provides persistent storage for tasks, messages, and agent sessions
using aiosqlite with proper connection management.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from harness_mesh.core.models import Message, TaskCard


class Database:
    """Async SQLite database manager."""

    def __init__(self, db_path: str | Path = ".harness/harness.db") -> None:
        self.db_path = Path(db_path)
        self._connection: aiosqlite.Connection | None = None

    async def init(self) -> None:
        """Initialize database schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = await aiosqlite.connect(self.db_path)
        self._connection.row_factory = aiosqlite.Row

        await self._connection.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;

            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                hop_count INTEGER NOT NULL DEFAULT 0,
                max_hops INTEGER NOT NULL DEFAULT 6,
                paused_reason TEXT,
                assigned_agents TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                sender TEXT NOT NULL,
                recipients TEXT NOT NULL,
                content TEXT NOT NULL,
                hop_count INTEGER NOT NULL DEFAULT 0,
                read_by TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS sessions (
                agent_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_messages_task_id ON messages(task_id);
            CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender);
            CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
        """)
        await self._connection.commit()

    async def close(self) -> None:
        """Close database connection."""
        if self._connection:
            await self._connection.close()
            self._connection = None

    @asynccontextmanager
    async def transaction(self):
        """Context manager for database transactions."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")
        await self._connection.execute("BEGIN")
        try:
            yield
            await self._connection.commit()
        except Exception:
            await self._connection.rollback()
            raise

    # Task operations
    async def create_task(self, task: TaskCard) -> TaskCard:
        """Insert a new task."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        await self._connection.execute(
            """
            INSERT INTO tasks (id, title, description, status, hop_count, max_hops,
                               paused_reason, assigned_agents, created_at, updated_at, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.id,
                task.title,
                task.description,
                task.status,
                task.hop_count,
                task.max_hops,
                task.paused_reason,
                json.dumps(task.assigned_agents),
                task.created_at.isoformat(),
                task.updated_at.isoformat(),
                json.dumps(task.metadata),
            ),
        )
        await self._connection.commit()
        return task

    async def get_task(self, task_id: str) -> TaskCard | None:
        """Retrieve a task by ID."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        cursor = await self._connection.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    async def update_task(self, task: TaskCard) -> TaskCard:
        """Update an existing task."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        task.updated_at = datetime.now(UTC)
        await self._connection.execute(
            """
            UPDATE tasks SET title = ?, description = ?, status = ?, hop_count = ?,
                             max_hops = ?, paused_reason = ?, assigned_agents = ?,
                             updated_at = ?, metadata = ?
            WHERE id = ?
            """,
            (
                task.title,
                task.description,
                task.status,
                task.hop_count,
                task.max_hops,
                task.paused_reason,
                json.dumps(task.assigned_agents),
                task.updated_at.isoformat(),
                json.dumps(task.metadata),
                task.id,
            ),
        )
        await self._connection.commit()
        return task

    async def list_tasks(self, status: str | None = None) -> list[TaskCard]:
        """List tasks, optionally filtered by status."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        if status:
            cursor = await self._connection.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC", (status,)
            )
        else:
            cursor = await self._connection.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC"
            )
        rows = await cursor.fetchall()
        return [self._row_to_task(row) for row in rows]

    async def delete_empty_tasks(self, exclude_task_id: str | None = None) -> int:
        """Delete tasks that have zero messages (optionally keeping one active task)."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        if exclude_task_id:
            cursor = await self._connection.execute(
                """
                DELETE FROM tasks
                WHERE id != ?
                  AND NOT EXISTS (
                      SELECT 1 FROM messages WHERE messages.task_id = tasks.id
                  )
                """,
                (exclude_task_id,),
            )
        else:
            cursor = await self._connection.execute(
                """
                DELETE FROM tasks
                WHERE NOT EXISTS (
                    SELECT 1 FROM messages WHERE messages.task_id = tasks.id
                )
                """
            )
        await self._connection.commit()
        return cursor.rowcount

    async def delete_task(self, task_id: str) -> bool:
        """Delete a task and all of its messages.

        Returns:
            True if the task existed and was deleted, False otherwise.
        """
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        cursor = await self._connection.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (task_id,)
        )
        if await cursor.fetchone() is None:
            return False

        await self._connection.execute(
            "DELETE FROM messages WHERE task_id = ?", (task_id,)
        )
        await self._connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        await self._connection.commit()
        return True

    async def update_task_max_hops(self, task_id: str, max_hops: int) -> TaskCard | None:
        """Update a task's max_hops value.

        Args:
            task_id: The task to update.
            max_hops: New max_hops value (>= 0, 0 means unlimited).

        Returns:
            Updated TaskCard if found, None otherwise.
        """
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        if max_hops < 0:
            raise ValueError("max_hops must be >= 0")

        cursor = await self._connection.execute(
            """
            UPDATE tasks SET max_hops = ?, updated_at = ? WHERE id = ?
            """,
            (max_hops, datetime.now(UTC).isoformat(), task_id),
        )
        await self._connection.commit()
        if cursor.rowcount == 0:
            return None
        return await self.get_task(task_id)

    # Message operations
    async def add_message(self, message: Message) -> Message:
        """Insert a new message."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        await self._connection.execute(
            """
            INSERT INTO messages (id, task_id, sender, recipients, content,
                                  hop_count, read_by, created_at, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.id,
                message.task_id,
                message.sender,
                json.dumps(message.recipients),
                message.content,
                message.hop_count,
                json.dumps(list(message.read_by)),
                message.created_at.isoformat(),
                json.dumps(message.metadata),
            ),
        )
        await self._connection.commit()
        return message

    async def get_unread_messages(self, agent_id: str, task_id: str) -> list[Message]:
        """Get messages unread by agent in a task."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        cursor = await self._connection.execute(
            """
            SELECT * FROM messages
            WHERE task_id = ?
              AND (recipients = '["all"]' OR recipients LIKE ?)
              AND sender != ?
            ORDER BY created_at ASC
            """,
            (task_id, f'%"{agent_id}"%', agent_id),
        )
        rows = await cursor.fetchall()
        messages = [self._row_to_message(row) for row in rows]
        return [m for m in messages if m.is_unread_by(agent_id)]

    async def mark_read(self, message_ids: list[str], agent_id: str) -> int:
        """Mark messages as read by an agent."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")
        if not message_ids:
            return 0

        placeholders = ",".join("?" * len(message_ids))
        cursor = await self._connection.execute(
            f"""
            UPDATE messages
            SET read_by = json_insert(
                COALESCE(read_by, '[]'),
                '$[#]',
                ?
            )
            WHERE id IN ({placeholders})
              AND json_type(read_by) = 'array'
              AND NOT EXISTS (
                  SELECT 1 FROM json_each(messages.read_by)
                  WHERE json_each.value = ?
              )
            """,
            (agent_id, *message_ids, agent_id),
        )
        await self._connection.commit()
        return cursor.rowcount

    async def list_messages(self, task_id: str, limit: int = 100) -> list[Message]:
        """List messages for a task, most recent first."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        cursor = await self._connection.execute(
            """
            SELECT * FROM messages
            WHERE task_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (task_id, limit),
        )
        rows = await cursor.fetchall()
        return [self._row_to_message(row) for row in reversed(rows)]

    async def delete_messages_after(self, task_id: str, message_id: str) -> int:
        """Delete all messages in task_id created strictly AFTER message_id.
        
        Uses rowid ordering (which matches creation order) to delete messages
        with rowid > target message's rowid.
        
        Args:
            task_id: The task containing the messages
            message_id: The message ID to use as cutoff (messages AFTER this are deleted)
            
        Returns:
            Number of messages deleted
            
        Raises:
            ValueError: If message_id not found in task_id
        """
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        # First, find the target message and its rowid
        cursor = await self._connection.execute(
            "SELECT rowid FROM messages WHERE id = ? AND task_id = ?",
            (message_id, task_id),
        )
        row = await cursor.fetchone()
        if not row:
            raise ValueError(f"Message {message_id} not found in task {task_id}")

        target_rowid = row["rowid"]

        # Delete all messages with rowid > target_rowid in the same task
        cursor = await self._connection.execute(
            "DELETE FROM messages WHERE task_id = ? AND rowid > ?",
            (task_id, target_rowid),
        )
        await self._connection.commit()
        return cursor.rowcount

    async def update_message(
        self,
        message_id: str,
        content: str,
        recipients: list[str] | None = None,
    ) -> Message | None:
        """Update a message's content (and optionally recipients) in-place."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        if recipients is not None:
            await self._connection.execute(
                "UPDATE messages SET content = ?, recipients = ? WHERE id = ?",
                (content, json.dumps(recipients), message_id),
            )
        else:
            await self._connection.execute(
                "UPDATE messages SET content = ? WHERE id = ?",
                (content, message_id),
            )
        await self._connection.commit()

        cursor = await self._connection.execute(
            "SELECT * FROM messages WHERE id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return self._row_to_message(row) if row else None

    # Session operations
    async def save_session(self, agent_id: str, session_id: str) -> None:
        """Save or update agent session."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        await self._connection.execute(
            """
            INSERT INTO sessions (agent_id, session_id, created_at, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(agent_id) DO UPDATE SET
                session_id = excluded.session_id,
                updated_at = CURRENT_TIMESTAMP
            """,
            (agent_id, session_id),
        )
        await self._connection.commit()

    async def get_session(self, agent_id: str) -> str | None:
        """Retrieve agent session ID."""
        if not self._connection:
            raise RuntimeError("Database not initialized. Call init() first.")

        cursor = await self._connection.execute(
            "SELECT session_id FROM sessions WHERE agent_id = ?", (agent_id,)
        )
        row = await cursor.fetchone()
        return row["session_id"] if row else None

    # Helpers
    def _row_to_task(self, row: aiosqlite.Row) -> TaskCard:
        """Convert database row to TaskCard."""
        return TaskCard(
            id=row["id"],
            title=row["title"],
            description=row["description"],
            status=row["status"],
            hop_count=row["hop_count"],
            max_hops=row["max_hops"],
            paused_reason=row["paused_reason"],
            assigned_agents=json.loads(row["assigned_agents"]),
            created_at=__import__("datetime").datetime.fromisoformat(row["created_at"]),
            updated_at=__import__("datetime").datetime.fromisoformat(row["updated_at"]),
            metadata=json.loads(row["metadata"]),
        )

    def _row_to_message(self, row: aiosqlite.Row) -> Message:
        """Convert database row to Message."""
        return Message(
            id=row["id"],
            task_id=row["task_id"],
            sender=row["sender"],
            recipients=json.loads(row["recipients"]),
            content=row["content"],
            hop_count=row["hop_count"],
            read_by=set(json.loads(row["read_by"])),
            created_at=__import__("datetime").datetime.fromisoformat(row["created_at"]),
            metadata=json.loads(row["metadata"]),
        )


# Global database instance
_db: Database | None = None


async def get_database(db_path: str | Path = ".harness/harness.db") -> Database:
    """Get or create the global database instance."""
    global _db
    if _db is None:
        _db = Database(db_path)
        await _db.init()
    return _db


async def close_database() -> None:
    """Close the global database instance."""
    global _db
    if _db:
        await _db.close()
        _db = None