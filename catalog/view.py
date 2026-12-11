"""只读快照视图。

每个视图使用独立连接并开启一个长读事务。SQLite WAL 模式下，读事务持有
打开时刻的快照：此后其他进程/本进程的写入、删除、目录交换、整理都不会
改变视图看到的归属与内容，直到 :meth:`ReadOnlyView.close`。
"""

from __future__ import annotations

import sqlite3
from typing import List, Optional, Tuple

from .store import split_path

_ROOT_ID = 1


class ReadOnlyView:
    """打开时刻的只读快照。线程间请单独打开视图，不要跨线程共享。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
        self.conn.execute("PRAGMA query_only=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        # 长读事务：固定快照，直到 COMMIT/关闭。
        self.conn.execute("BEGIN")
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.conn.execute("COMMIT")
        except sqlite3.Error:
            pass
        self.conn.close()
        self._closed = True

    def __enter__(self) -> "ReadOnlyView":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _resolve_dir(self, parts: List[str]) -> Optional[int]:
        node = _ROOT_ID
        for seg in parts:
            row = self.conn.execute(
                "SELECT id FROM dirs WHERE parent=? AND name=?", (node, seg)
            ).fetchone()
            if row is None:
                return None
            node = row[0]
        return node

    def get(self, path: str) -> Optional[bytes]:
        """视图内点查；无结果返回 ``None``。"""
        parts = split_path(path)
        if not parts:
            return None
        parent = self._resolve_dir(parts[:-1])
        if parent is None:
            return None
        row = self.conn.execute(
            "SELECT data FROM entries WHERE dir_id=? AND name=?",
            (parent, parts[-1]),
        ).fetchone()
        return None if row is None else bytes(row[0])

    def exists(self, path: str) -> bool:
        parts = split_path(path)
        if not parts:
            return True
        parent = self._resolve_dir(parts[:-1])
        if parent is None:
            return False
        if self.conn.execute(
            "SELECT 1 FROM entries WHERE dir_id=? AND name=?", (parent, parts[-1])
        ).fetchone():
            return True
        return self.conn.execute(
            "SELECT 1 FROM dirs WHERE parent=? AND name=?", (parent, parts[-1])
        ).fetchone() is not None

    def list_dir(self, dir_path: str) -> List[Tuple[str, str, int]]:
        """视图内列举目录直属内容，语义同 :meth:`Catalog.list_dir`。"""
        parts = split_path(dir_path) if dir_path != "/" else []
        node = self._resolve_dir(parts)
        if node is None:
            raise KeyError(dir_path)
        rows = self.conn.execute(
            "SELECT name, type, size FROM ("
            " SELECT name, 'file' AS type, length(data) AS size FROM entries"
            " WHERE dir_id=? "
            " UNION ALL "
            " SELECT name, 'dir' AS type, 0 AS size FROM dirs"
            " WHERE parent=? AND id<>?) ORDER BY name",
            (node, node, _ROOT_ID),
        ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def count_materials(self, dir_path: str) -> int:
        parts = split_path(dir_path) if dir_path != "/" else []
        node = self._resolve_dir(parts)
        if node is None:
            return 0
        row = self.conn.execute(
            "WITH RECURSIVE subtree(id) AS ("
            "  SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN subtree s"
            "  ON d.parent = s.id"
            ") SELECT COUNT(*) FROM entries e JOIN subtree s ON e.dir_id = s.id",
            (node,),
        ).fetchone()
        return int(row[0])
