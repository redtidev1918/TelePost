"""SQLite persistence for confirmed channel posts (``published_posts``).

The row is the canonical "this message exists in the channel" record used by
heat statistics and search. Search indexing itself stays an adapter concern
(see ``telepost.application.posts.record_published_post``).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from database import db_manager


@dataclass
class PublishedPostRecord:
    message_id: int
    user_id: int
    username: str
    title: str
    tags: str
    link: str
    note: str
    content_type: str  # media | document | mixed
    file_ids: str
    caption: str
    filename: str
    related_message_ids: Optional[List[int]] = None
    publish_time: Optional[datetime] = None
    direct_submitter_user_id: Optional[int] = None


class PublishedPostRepository:
    async def insert(self, record: PublishedPostRecord) -> Optional[int]:
        published_at = record.publish_time or datetime.now()
        related_json = None
        if record.related_message_ids and len(record.related_message_ids) > 1:
            others = [mid for mid in record.related_message_ids
                      if mid != record.message_id]
            if others:
                related_json = json.dumps(others)
        try:
            async with db_manager.get_db() as conn:
                cursor = await conn.execute(
                    """
                    INSERT INTO published_posts
                    (message_id, user_id, username, title, tags, link, note,
                     content_type, file_ids, caption, filename, publish_time,
                     last_update, related_message_ids, direct_submitter_user_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO NOTHING
                    """,
                    (
                        record.message_id, record.user_id, record.username,
                        record.title, record.tags, record.link, record.note,
                        record.content_type, record.file_ids, record.caption,
                        record.filename, published_at.timestamp(),
                        published_at.timestamp(), related_json, record.direct_submitter_user_id,
                    ),
                )
                if cursor.rowcount:
                    return cursor.lastrowid
                if record.direct_submitter_user_id:
                    # The channel listener may archive a post before the
                    # publication call returns its confirmed message ID.
                    await conn.execute(
                        "UPDATE published_posts SET direct_submitter_user_id=? "
                        "WHERE message_id=? AND direct_submitter_user_id IS NULL",
                        (record.direct_submitter_user_id, record.message_id),
                    )
                return None
        except Exception as exc:
            # Post recording must never fail the confirmed channel delivery.
            import logging
            logging.getLogger(__name__).error(
                "保存帖子信息到数据库失败: %s", exc
            )
            return None

    async def list_direct_submissions(self, submitter_user_id: int, *, limit: int,
                                      timestamp: Optional[float] = None,
                                      message_id: Optional[int] = None) -> list:
        """Return only confirmed direct publications with verified ownership."""
        sql = """
            WITH notices AS (
                SELECT telegram_user_id, kind,
                       CASE WHEN json_valid(payload) THEN payload ELSE '{}' END AS data
                  FROM submitter_notifications
                 WHERE review_id IS NULL
                   AND (kind = 'manager_accepted'
                        OR (telegram_user_id = ? AND kind IN ('chat_direct', 'miniapp_direct')))
            ),
            legacy AS (
                SELECT json_extract(data, '$.publication_id') AS message_id
                  FROM notices
                 WHERE json_extract(data, '$.submitter_user_id') = ?
                   AND json_extract(data, '$.source') IN ('chat_direct', 'miniapp_direct')
                   AND (kind <> 'manager_accepted' OR json_extract(data, '$.actor_kind') = 'user')
            )
            SELECT p.message_id, p.title, COALESCE(p.publish_time, 0) AS publish_time
              FROM published_posts p
             WHERE p.is_deleted = 0
               AND (p.direct_submitter_user_id = ?
                    OR (p.direct_submitter_user_id IS NULL
                        AND p.message_id IN (SELECT message_id FROM legacy)))
        """
        params = [submitter_user_id, submitter_user_id, submitter_user_id]
        if timestamp is not None and message_id is not None:
            sql += " AND (COALESCE(p.publish_time, 0), p.message_id) < (?, ?)"
            params.extend((timestamp, message_id))
        sql += " ORDER BY publish_time DESC, p.message_id DESC LIMIT ?"
        params.append(limit)
        async with db_manager.get_db() as conn:
            cursor = await conn.execute(sql, params)
            return list(await cursor.fetchall())
