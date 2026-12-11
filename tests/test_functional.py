"""册库功能与故障语义测试（小规模，快速）。

覆盖：点查/写入/删除/列举、非法路径、交换的拒绝规则、相对名保留、
只读快照隔离、进程间并发交错、强停后的已确认交换与原子恢复。
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog import Catalog, ReadOnlyView, material_digest  # noqa: E402
from catalog.store import persistent_bytes  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER = os.path.join(REPO_ROOT, "tests", "_crash_worker.py")
LIMIT = 512 * 1024


class FunctionalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cat-func-")
        self.cat = Catalog(self.tmp)

    def tearDown(self) -> None:
        self.cat.close()

    # -- 基础点查 / 写入 / 删除 -------------------------------------------

    def test_put_get_delete_and_missing(self) -> None:
        # 明确无结果：不存在的路径返回 None。
        self.assertIsNone(self.cat.get("/no/such/file"))
        self.assertFalse(self.cat.exists("/no/such"))

        payload = bytes(range(32))
        self.cat.put("/alpha/doc1", payload)
        # 父目录自动创建。
        self.assertTrue(self.cat.exists("/alpha"))
        self.assertEqual(self.cat.get("/alpha/doc1"), payload)

        # 覆盖写。
        new_payload = b"Z" * 32
        self.cat.put("/alpha/doc1", new_payload)
        self.assertEqual(self.cat.get("/alpha/doc1"), new_payload)

        self.cat.delete("/alpha/doc1")
        self.assertIsNone(self.cat.get("/alpha/doc1"))
        with self.assertRaises(KeyError):
            self.cat.delete("/alpha/doc1")

        with self.assertRaises(IsADirectoryError):
            self.cat.delete("/alpha")
        with self.assertRaises(IsADirectoryError):
            self.cat.put("/alpha", b"x")

    def test_list_dir_immediate_only(self) -> None:
        self.cat.put("/d/a", b"1")
        self.cat.put("/d/b", b"22")
        self.cat.put("/d/sub/c", b"333")
        listing = self.cat.list_dir("/d")
        self.assertEqual(
            listing,
            [("a", "file", 1), ("b", "file", 2), ("sub", "dir", 0)],
        )
        with self.assertRaises(KeyError):
            self.cat.list_dir("/missing")
        self.assertEqual(self.cat.list_dir("/"), [("d", "dir", 0)])

    def test_invalid_paths_rejected(self) -> None:
        bad = ["", "relative/x", "/a//b", "/a/./b", "/a/../b", "/a/\x00/b"]
        for p in bad:
            with self.assertRaises(Exception):
                self.cat.get(p)
            with self.assertRaises(Exception):
                self.cat.put(p, b"x")
        with self.assertRaises(Exception):
            self.cat.put("/", b"x")

    # -- 交换：语义与拒绝规则 ----------------------------------------------

    def test_swap_keeps_relative_names(self) -> None:
        for d in ("/a", "/b"):
            for i in range(5):
                p = "%s/f%02d" % (d, i)
                self.cat.put(p, material_digest(p))
        self.cat.put("/a/nested/deep", b"deep")

        self.cat.swap_directories("/a", "/b")

        # 资料整体换挂，相对名与内容保留。
        for i in range(5):
            name = "f%02d" % i
            old_a = "/a/%s" % name
            old_b = "/b/%s" % name
            self.assertEqual(self.cat.get(old_a), material_digest(old_b))
            self.assertEqual(self.cat.get(old_b), material_digest(old_a))
        self.assertEqual(self.cat.get("/b/nested/deep"), b"deep")
        self.assertIsNone(self.cat.get("/a/nested/deep"))
        self.assertEqual(self.cat.count_materials("/a"), 5)
        self.assertEqual(self.cat.count_materials("/b"), 6)

        # 再交换一次应还原。
        self.cat.swap_directories("/b", "/a")
        for i in range(5):
            p = "/a/f%02d" % i
            self.assertEqual(self.cat.get(p), material_digest(p))

    def test_swap_reject_rules_leaves_both_untouched(self) -> None:
        self.cat.put("/a/x", b"a")
        self.cat.put("/a/child/y", b"c")
        self.cat.put("/b/x", b"b")

        def reject(fn):
            before = (self.cat.get("/a/x"), self.cat.get("/b/x"))
            with self.assertRaises(Exception):
                fn()
            self.assertEqual(
                (self.cat.get("/a/x"), self.cat.get("/b/x")), before
            )

        # 相同目录。
        reject(lambda: self.cat.swap_directories("/a", "/a"))
        # 祖孙目录。
        reject(lambda: self.cat.swap_directories("/a", "/a/child"))
        reject(lambda: self.cat.swap_directories("/a/child", "/a"))
        # 不存在 / 非法。
        reject(lambda: self.cat.swap_directories("/a", "/nope"))
        reject(lambda: self.cat.swap_directories("/a", "/a/../b"))
        # 互换后目标父目录同名冲突。
        self.cat.put("/p/a", b"pa")
        self.cat.put("/q/a", b"qa")  # /q 下已存在同名目录 a
        reject(lambda: self.cat.swap_directories("/p/a", "/q/a"))

    def test_swap_cross_parents(self) -> None:
        # 槽位互换：两个路径位置的子树整体对调，相对名保留。
        self.cat.put("/g1/a/f", b"from-a")
        self.cat.put("/g2/b/f", b"from-b")
        self.cat.swap_directories("/g1/a", "/g2/b")
        self.assertEqual(self.cat.get("/g1/a/f"), b"from-b")
        self.assertEqual(self.cat.get("/g2/b/f"), b"from-a")
        self.assertEqual(self.cat.list_dir("/g1"), [("a", "dir", 0)])
        self.assertEqual(self.cat.list_dir("/g2"), [("b", "dir", 0)])

    def test_swap_deep_nested_moves_whole_subtree(self) -> None:
        self.cat.put("/x/l1/l2/leaf/a", b"AAA")
        self.cat.put("/x/l1/l2/leaf/deep/q", b"QQQ")
        self.cat.put("/y/other/leaf/a", b"BBB")
        self.cat.swap_directories("/x/l1/l2/leaf", "/y/other/leaf")
        # 槽位互换：子树整体迁移，相对名完整保留。
        self.assertEqual(self.cat.get("/x/l1/l2/leaf/a"), b"BBB")
        self.assertEqual(self.cat.get("/y/other/leaf/a"), b"AAA")
        self.assertEqual(self.cat.get("/y/other/leaf/deep/q"), b"QQQ")
        self.assertIsNone(self.cat.get("/x/l1/l2/leaf/deep/q"))

    def test_swap_same_parent_different_names(self) -> None:
        # 同一父目录下不同名的两个目录：槽位互换，名字随槽位保留。
        self.cat.put("/root/alpha/f", b"alpha-data")
        self.cat.put("/root/beta/f", b"beta-data")
        self.cat.swap_directories("/root/alpha", "/root/beta")
        self.assertEqual(self.cat.get("/root/alpha/f"), b"beta-data")
        self.assertEqual(self.cat.get("/root/beta/f"), b"alpha-data")
        self.assertEqual(
            sorted(n for n, _, _ in self.cat.list_dir("/root")),
            ["alpha", "beta"],
        )

    def test_swap_ancestor_via_descendant_path_rejected(self) -> None:
        self.cat.put("/a/child/grand/f", b"g")
        self.cat.put("/b/f", b"b")
        with self.assertRaises(Exception):
            # /a/child 是 /a/child/grand 的祖先。
            self.cat.swap_directories("/a/child/grand", "/a/child")
        self.assertEqual(self.cat.get("/a/child/grand/f"), b"g")
        self.assertEqual(self.cat.get("/b/f"), b"b")

    # -- 只读视图快照 ------------------------------------------------------

    def test_view_pins_snapshot_through_swaps_and_writes(self) -> None:
        self.cat.put("/a/f", b"v1")
        self.cat.put("/b/f", b"v2")
        view = self.cat.open_view()
        try:
            self.assertEqual(view.get("/a/f"), b"v1")
            self.cat.swap_directories("/a", "/b")
            self.cat.put("/a/new", b"n")
            self.cat.delete("/b/f")
            # 视图保持打开时刻的归属与内容。
            self.assertEqual(view.get("/a/f"), b"v1")
            self.assertEqual(view.get("/b/f"), b"v2")
            self.assertIsNone(view.get("/a/new"))
            self.assertEqual(view.count_materials("/a"), 1)
            self.assertEqual(view.list_dir("/a"), [("f", "file", 2)])
        finally:
            view.close()
        # 关闭后新视图看到当前状态。
        with self.cat.open_view() as fresh:
            self.assertIsNone(fresh.get("/b/f"))
            self.assertTrue(fresh.exists("/a/new"))

    # -- 重开持久化 --------------------------------------------------------

    def test_reopen_sees_committed_state(self) -> None:
        self.cat.put("/persist/x", bytes([7] * 32))
        self.cat.reopen()
        self.assertEqual(self.cat.get("/persist/x"), bytes([7] * 32))

    # -- 并发交错：另一连接在交换之间写/删 ---------------------------------

    def test_other_connection_interleaves_between_swaps(self) -> None:
        self.cat.seed_materials("/a", 20)
        self.cat.seed_materials("/b", 20)
        other = Catalog(self.tmp)
        try:
            self.cat.swap_directories("/a", "/b")
            other.put("/a/external", b"ext")
            other.delete("/b/m00000003")
            self.cat.swap_directories("/a", "/b")
            # 两次交换后归属还原：外部写入/删除随所在目录迁移后回到对侧。
            self.assertEqual(self.cat.get("/b/external"), b"ext")
            self.assertIsNone(self.cat.get("/a/m00000003"))
            stats = self.cat.stats()
            self.assertEqual(stats["files"], 40 + 1 - 1)
        finally:
            other.close()

    # -- 强停：已确认交换完整可见 ------------------------------------------

    def _run_worker(self, *args, marker=None):
        cmd = [sys.executable, "-I", WORKER, *args]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if marker is not None:
            deadline = time.monotonic() + 30
            while not os.path.exists(marker) and time.monotonic() < deadline:
                if proc.poll() is not None:
                    _, err = proc.communicate()
                    self.fail("worker exited early: %s" % err.decode())
                time.sleep(0.02)
            self.assertTrue(os.path.exists(marker))
        return proc

    def _kill(self, proc) -> None:
        proc.kill()
        proc.wait()
        proc.communicate()  # 关闭管道，避免 ResourceWarning

    def test_kill_after_confirmed_swap(self) -> None:
        self.cat.seed_materials("/a", 100)
        self.cat.seed_materials("/b", 100)
        self.cat.close()
        marker = os.path.join(self.tmp, "marker")

        proc = self._run_worker(
            "swap", self.tmp, "/a", "/b", marker, marker=marker
        )
        self._kill(proc)

        recovered = Catalog(self.tmp)
        try:
            # 已确认交换完整可见：两边快照与即时交换结果一致。
            for i in (0, 1, 50, 99):
                name = "m%08d" % i
                self.assertEqual(
                    recovered.get("/a/" + name),
                    material_digest("/b/" + name),
                )
                self.assertEqual(
                    recovered.get("/b/" + name),
                    material_digest("/a/" + name),
                )
            self.assertEqual(recovered.count_materials("/a"), 100)
            self.assertEqual(recovered.count_materials("/b"), 100)
            self.assertEqual(recovered.stats()["files"], 200)
        finally:
            recovered.close()

    def test_kill_during_unconfirmed_bulk_seed(self) -> None:
        marker = os.path.join(self.tmp, "m2")
        proc = self._run_worker("seed", self.tmp, "300000")
        # 不等标记，让它跑一小会儿就强杀。
        time.sleep(0.5)
        self._kill(proc)

        recovered = Catalog(self.tmp)
        try:
            n = recovered.count_materials("/bulk")
            # 只会看到整数个 50000 行分块，绝无半个事务。
            self.assertEqual(n % 50_000, 0)
            for row_name in ("b00000000", "b%08d" % (n - 1)) if n else ():
                p = "/bulk/" + row_name
                self.assertEqual(recovered.get(p), material_digest(p))
        finally:
            recovered.close()

    def test_kill_during_compact_keeps_state(self) -> None:
        self.cat.seed_materials("/a", 500)
        self.cat.put("/keep/me", b"k" * 32)
        self.cat.close()
        marker = os.path.join(self.tmp, "m3")
        proc = self._run_worker("compact", self.tmp, marker, marker=marker)
        time.sleep(0.1)
        self._kill(proc)

        recovered = Catalog(self.tmp)
        try:
            self.assertEqual(recovered.get("/keep/me"), b"k" * 32)
            self.assertEqual(recovered.count_materials("/a"), 500)
            self.assertEqual(recovered.get("/crash/probe"), b"x" * 32)
            # 库未损坏，整理可重跑成功。
            recovered.compact()
            self.assertEqual(recovered.count_materials("/a"), 500)
        finally:
            recovered.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
