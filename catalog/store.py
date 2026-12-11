"""册库核心：基于 SQLite WAL 的磁盘资料索引。

存储模型
--------

* ``dirs``    目录树节点（id / parent / name），根目录固定 id=1。
* ``entries`` 资料行，以 ``(dir_id, name)`` 为主键、内联 32 字节 BLOB。

所有资料都挂在某个目录节点下。交换两个不相交目录时，只互换两个目录节点的
``(parent, name)``，目录子树（含全部资料行）整体换挂——单条 SQL、单事务、
零资料字节搬运，因此每次交换新增的持久写入只有几页。

崩溃语义
--------

每个写操作使用一个 ``BEGIN IMMEDIATE`` 事务并配合 ``synchronous=FULL``；
未提交的事务在强停后由 SQLite WAL 原子回滚，已提交的事务完整可见。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from typing import Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class CatalogError(Exception):
    """册库操作的基础异常。"""


class InvalidPathError(CatalogError, ValueError):
    """路径或目录名非法。"""


# ---------------------------------------------------------------------------
# 路径工具
# ---------------------------------------------------------------------------

_ALLOWED_SEP = "/"


def split_path(path: str) -> List[str]:
    """把绝对路径拆成非空段；非法输入抛 :class:`InvalidPathError`。"""
    if not isinstance(path, str):
        raise InvalidPathError("path 必须是字符串: %r" % (path,))
    if path == "" or not path.startswith(_ALLOWED_SEP):
        raise InvalidPathError("路径必须是绝对路径（以 / 开头）: %r" % (path,))
    if "\x00" in path:
        raise InvalidPathError("路径不得包含 NUL 字节: %r" % (path,))
    parts = path.split(_ALLOWED_SEP)[1:]
    out: List[str] = []
    for seg in parts:
        if seg == "" or seg in (".", ".."):
            raise InvalidPathError("路径段非法（空段 / . / ..）: %r" % (path,))
        out.append(seg)
    return out


def material_digest(path: str, size: int = 32) -> bytes:
    """预置资料使用的确定性内容：``SHA-256(path)`` 的前 ``size`` 字节。"""
    return hashlib.sha256(path.encode("utf-8")).digest()[:size]


def _connect(db_path: str) -> sqlite3.Connection:
    """打开一个符合册库约定的连接。"""
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    # page_size 必须在库为空、WAL 建立之前设置才对新库生效。
    conn.execute("PRAGMA page_size=4096")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    # 交换之间关闭自动检查点：把 WAL 归并的写入统一放到 compact()，
    # 这样每次交换新增的持久写入量小且可度量。
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


_SCHEMA = """
CREATE TABLE IF NOT EXISTS dirs (
    id     INTEGER PRIMARY KEY,
    parent INTEGER NOT NULL REFERENCES dirs(id),
    name   TEXT NOT NULL,
    UNIQUE(parent, name)
);

CREATE TABLE IF NOT EXISTS entries (
    dir_id INTEGER NOT NULL REFERENCES dirs(id),
    name   TEXT NOT NULL,
    data   BLOB NOT NULL,
    PRIMARY KEY (dir_id, name)
) WITHOUT ROWID;
"""

_ROOT_ID = 1


# ---------------------------------------------------------------------------
# 册库句柄
# ---------------------------------------------------------------------------


class Catalog:
    """册库。一个实例对应磁盘上的一个数据目录。"""

    def __init__(self, data_dir: str):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "catalog.db")
        self.conn = _connect(self.db_path)
        self.conn.executescript(_SCHEMA)
        cur = self.conn.execute("SELECT id FROM dirs WHERE id = ?", (_ROOT_ID,))
        if cur.fetchone() is None:
            self.conn.execute(
                "INSERT INTO dirs(id, parent, name) VALUES (?, ?, ?)",
                (_ROOT_ID, _ROOT_ID, ""),
            )

    # -- 生命周期 ----------------------------------------------------------

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "Catalog":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def reopen(self) -> None:
        """关闭并重新打开同一数据目录，模拟进程重启后的恢复。"""
        self.close()
        self.conn = _connect(self.db_path)

    # -- 内部工具 ----------------------------------------------------------

    def _resolve_dir(self, parts: Iterable[str]) -> Optional[int]:
        """按路径段解析目录 id；中间目录缺失返回 ``None``。"""
        node = _ROOT_ID
        for seg in parts:
            cur = self.conn.execute(
                "SELECT id FROM dirs WHERE parent=? AND name=?", (node, seg)
            )
            row = cur.fetchone()
            if row is None:
                return None
            node = row[0]
        return node

    def _entry_kind(self, dir_id: int, name: str) -> Optional[str]:
        cur = self.conn.execute(
            "SELECT 1 FROM entries WHERE dir_id=? AND name=?", (dir_id, name)
        )
        if cur.fetchone() is not None:
            return "file"
        cur = self.conn.execute(
            "SELECT 1 FROM dirs WHERE parent=? AND name=?", (dir_id, name)
        )
        if cur.fetchone() is not None:
            return "dir"
        return None

    def _is_ancestor(self, maybe_ancestor: int, node: int) -> bool:
        """``maybe_ancestor`` 是否为 ``node`` 本身或其祖先。"""
        depth = 0
        cur_id = node
        while True:
            if cur_id == maybe_ancestor:
                return True
            row = self.conn.execute(
                "SELECT parent FROM dirs WHERE id=?", (cur_id,)
            ).fetchone()
            if row is None or row[0] == cur_id:  # 到达根
                return False
            cur_id = row[0]
            depth += 1
            if depth > 10000:  # 防御性深度上限
                return False

    # -- 写 ---------------------------------------------------------------

    def put(self, path: str, data: bytes) -> None:
        """写入（或覆盖）一份资料；不存在的父目录自动创建。

        同名目录已存在时抛 :class:`IsADirectoryError`。
        """
        parts = split_path(path)
        if not parts:
            raise InvalidPathError("根目录不是资料路径: %r" % (path,))
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data 必须是 bytes-like 对象")
        data = bytes(data)
        name = parts[-1]

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            parent = _ROOT_ID
            for seg in parts[:-1]:
                row = self.conn.execute(
                    "SELECT id FROM dirs WHERE parent=? AND name=?", (parent, seg)
                ).fetchone()
                if row is None:
                    cur = self.conn.execute(
                        "INSERT INTO dirs(parent, name) VALUES (?, ?)", (parent, seg)
                    )
                    parent = cur.lastrowid
                else:
                    parent = row[0]
            # 同名目录与资料不得互相覆盖。
            row = self.conn.execute(
                "SELECT id FROM dirs WHERE parent=? AND name=?", (parent, name)
            ).fetchone()
            if row is not None:
                raise IsADirectoryError("目标路径是目录，不能写入资料: %r" % (path,))
            self.conn.execute(
                "INSERT INTO entries(dir_id, name, data) VALUES (?, ?, ?) "
                "ON CONFLICT(dir_id, name) DO UPDATE SET data=excluded.data",
                (parent, name, sqlite3.Binary(data)),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def delete(self, path: str) -> None:
        """删除一份资料。

        不存在抛 :class:`KeyError`；路径是目录抛 :class:`IsADirectoryError`。
        """
        parts = split_path(path)
        if not parts:
            raise InvalidPathError("根目录不能删除: %r" % (path,))
        name = parts[-1]
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            parent = self._resolve_dir(parts[:-1])
            if parent is None:
                raise KeyError(path)
            row = self.conn.execute(
                "SELECT id FROM dirs WHERE parent=? AND name=?", (parent, name)
            ).fetchone()
            if row is not None:
                raise IsADirectoryError("目标路径是目录: %r" % (path,))
            cur = self.conn.execute(
                "DELETE FROM entries WHERE dir_id=? AND name=?", (parent, name)
            )
            if cur.rowcount == 0:
                raise KeyError(path)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # -- 读 ---------------------------------------------------------------

    def get(self, path: str) -> Optional[bytes]:
        """点查；不存在（含中间目录缺失）返回 ``None`` 表示明确无结果。"""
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
        """路径（资料或目录）是否存在。"""
        parts = split_path(path)
        if not parts:
            return True
        parent = self._resolve_dir(parts[:-1])
        if parent is None:
            return False
        return self._entry_kind(parent, parts[-1]) is not None

    def list_dir(self, dir_path: str) -> List[Tuple[str, str, int]]:
        """列出目录直属内容。

        返回 ``(名字, 类型, 大小)`` 列表，类型为 ``"file"`` 或 ``"dir"``；
        目录大小记为 0。目录不存在抛 :class:`KeyError`。
        """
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
        """统计目录子树下全部资料数（含深层，供核验与性能测试使用）。"""
        parts = split_path(dir_path) if dir_path != "/" else []
        node = self._resolve_dir(parts)
        if node is None:
            return 0
        # 递归 CTE 收集子树目录，再 COUNT 资料。
        row = self.conn.execute(
            "WITH RECURSIVE subtree(id) AS ("
            "  SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN subtree s"
            "  ON d.parent = s.id"
            ") SELECT COUNT(*) FROM entries e JOIN subtree s ON e.dir_id = s.id",
            (node,),
        ).fetchone()
        return int(row[0])

    # -- 交换 --------------------------------------------------------------

    def swap_directories(self, path_a: str, path_b: str) -> None:
        """原子互换两个**不相交**目录下的全部资料（含整棵子树）。

        资料的相对名称完整保留；非法场景（相同目录、祖孙目录、非法目录名、
        根目录、目录不存在、互换后同名冲突）一律拒绝，两边保持不变。
        """
        parts_a = split_path(path_a)
        parts_b = split_path(path_b)
        if not parts_a or not parts_b:
            raise InvalidPathError("根目录不参与交换: %r / %r" % (path_a, path_b))

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            id_a = self._resolve_dir(parts_a)
            id_b = self._resolve_dir(parts_b)
            if id_a is None or id_b is None:
                raise KeyError("待交换目录不存在: %r / %r" % (path_a, path_b))

            if id_a == id_b:
                raise InvalidPathError(
                    "交换的两个目录相同，拒绝: %r" % (path_a,)
                )
            if self._is_ancestor(id_a, id_b) or self._is_ancestor(id_b, id_a):
                raise InvalidPathError(
                    "交换的两个目录为祖孙关系，拒绝: %r / %r" % (path_a, path_b)
                )

            parent_a, name_a = self.conn.execute(
                "SELECT parent, name FROM dirs WHERE id=?", (id_a,)
            ).fetchone()
            parent_b, name_b = self.conn.execute(
                "SELECT parent, name FROM dirs WHERE id=?", (id_b,)
            ).fetchone()

            # 互换后各自新父目录下不得与既有目录/资料重名。
            self._check_target_name_free(
                parent_b, name_b, (id_a, id_b), path_a
            )
            self._check_target_name_free(
                parent_a, name_a, (id_a, id_b), path_b
            )

            # 同事务内通过临时槽位互换两个目录节点的路径挂点。
            # SQLite 的 UNIQUE 约束按语句逐行校验、不可延迟，因此无法用
            # 单条 CASE 一步对调；三步法每一步都不违反约束，整体一个事务：
            # 要么全生效，要么全不生效。资料行零搬运。
            tmp_a = "\x00swp%d\x00" % id_a
            tmp_b = "\x00swp%d\x00" % id_b
            self.conn.execute(
                "UPDATE dirs SET name=? WHERE id=?", (tmp_a, id_a)
            )
            self.conn.execute(
                "UPDATE dirs SET name=? WHERE id=?", (tmp_b, id_b)
            )
            self.conn.execute(
                "UPDATE dirs SET parent=?, name=? WHERE id=?",
                (parent_b, name_b, id_a),
            )
            self.conn.execute(
                "UPDATE dirs SET parent=?, name=? WHERE id=?",
                (parent_a, name_a, id_b),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _check_target_name_free(
        self,
        new_parent: int,
        name: str,
        moving_ids: Tuple[int, int],
        source_path: str,
    ) -> None:
        # 与目标父目录下的既有目录重名（交换中的两个节点自身除外）。
        row = self.conn.execute(
            "SELECT id FROM dirs WHERE parent=? AND name=? AND id NOT IN (?, ?)",
            (new_parent, name, moving_ids[0], moving_ids[1]),
        ).fetchone()
        if row is not None:
            raise InvalidPathError(
                "交换后目录名冲突（目录 %r 落到已存在的同名目录下）" % (source_path,)
            )
        # 与资料重名。
        row = self.conn.execute(
            "SELECT 1 FROM entries WHERE dir_id=? AND name=?", (new_parent, name)
        ).fetchone()
        if row is not None:
            raise InvalidPathError(
                "交换后目录名冲突（目录 %r 与同名资料冲突）" % (source_path,)
            )

    # -- 整理 --------------------------------------------------------------

    def compact(self) -> None:
        """后台整理：WAL 检查点 + VACUUM 重建，压缩持久文件体积。

        全程不改变任何路径与内容；其他连接占用时等待重试。
        """
        last_err: Optional[Exception] = None
        for _ in range(5):
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.execute("VACUUM")
                return
            except sqlite3.OperationalError as exc:  # 其他进程持有读事务
                last_err = exc
                time.sleep(0.1)
        raise CatalogError("整理失败（库被其他连接长期占用）: %s" % last_err)

    # -- 批量预置与统计 -----------------------------------------------------

    def seed_materials(
        self,
        dir_path: str,
        count: int,
        *,
        size: int = 32,
        name_prefix: str = "m",
    ) -> int:
        """在 ``dir_path`` 下批量预置 ``count`` 份确定性 32 字节资料。

        资料名 ``f"{name_prefix}{i:08d}"``，内容为 :func:`material_digest`
        对完整路径的散列；分块单事务提交，返回写入份数。
        """
        parts = split_path(dir_path) if dir_path != "/" else []
        if not parts:
            raise InvalidPathError("请指定具体目录进行预置，而不是根目录")
        parent = self._resolve_dir(parts)
        if parent is None:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                node = _ROOT_ID
                for seg in parts:
                    row = self.conn.execute(
                        "SELECT id FROM dirs WHERE parent=? AND name=?",
                        (node, seg),
                    ).fetchone()
                    if row is None:
                        node = self.conn.execute(
                            "INSERT INTO dirs(parent, name) VALUES (?, ?)",
                            (node, seg),
                        ).lastrowid
                    else:
                        node = row[0]
                parent = node
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

        chunk = 50_000
        done = 0
        full_prefix = "/" + "/".join(parts) + "/"
        while done < count:
            n = min(chunk, count - done)
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.executemany(
                    "INSERT INTO entries(dir_id, name, data) VALUES (?, ?, ?)",
                    (
                        (
                            parent,
                            "%s%08d" % (name_prefix, done + i),
                            sqlite3.Binary(
                                material_digest(
                                    "%s%s%08d" % (full_prefix, name_prefix, done + i),
                                    size,
                                )
                            ),
                        )
                        for i in range(n)
                    ),
                )
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            done += n
        return done

    def stats(self) -> dict:
        """返回 ``{"files", "dirs", "bytes"}`` 汇总。"""
        files = self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        dirs = self.conn.execute("SELECT COUNT(*) FROM dirs").fetchone()[0]
        total = self.conn.execute(
            "SELECT COALESCE(SUM(length(data)), 0) FROM entries"
        ).fetchone()[0]
        return {"files": int(files), "dirs": int(dirs), "bytes": int(total)}

    # -- 视图 --------------------------------------------------------------

    def open_view(self) -> "ReadOnlyView":
        """打开一个只读快照视图（独立连接、长读事务）。"""
        from .view import ReadOnlyView

        return ReadOnlyView(self.db_path)


def persistent_bytes(data_dir: str) -> int:
    """统计数据目录内册库持久文件（db/wal/shm）的总字节数。"""
    total = 0
    for fname in ("catalog.db", "catalog.db-wal", "catalog.db-shm"):
        fp = os.path.join(data_dir, fname)
        if os.path.exists(fp):
            total += os.path.getsize(fp)
    return total
