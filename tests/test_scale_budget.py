"""规模与预算测试：预置两个目录各 50 万份 32 字节资料。

硬性核验：

1. 20 次交换，每次"交换调用 -> 确认"新增的持久文件写入量 <= 512 KiB；
2. 20 次交换 + 整理完成后，持久文件总大小 <= 初始整理后体积的 1.2 倍；
3. 库内资料总数与总字节数全程不变；
4. 交换期间保持打开的只读视图，始终看到打开时的归属与内容；
5. 交换后新路径可写，同名两份资料内容互不混杂。
"""

import os
import random
import tempfile
import time
import unittest

from catalog import Catalog, material_digest
from catalog.store import persistent_bytes

PER_DIR = 500_000
SWAPS = 20
BUDGET = 512 * 1024
SIZE_FACTOR = 1.2


class ScaleBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="cat-scale-")
        cls.cat = Catalog(cls.tmp)
        t0 = time.monotonic()
        cls.cat.seed_materials("/hall-a", PER_DIR)
        cls.cat.seed_materials("/hall-b", PER_DIR)
        cls.seed_seconds = time.monotonic() - t0
        # 初始整理：检查点 + VACUUM，得到基线体积。
        cls.cat.compact()
        cls.initial_size = persistent_bytes(cls.tmp)
        cls.initial_stats = cls.cat.stats()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cat.close()

    def test_01_seed_shape(self) -> None:
        self.assertEqual(self.initial_stats["files"], 2 * PER_DIR)
        self.assertEqual(self.initial_stats["bytes"], 2 * PER_DIR * 32)
        self.assertEqual(self.cat.count_materials("/hall-a"), PER_DIR)
        self.assertEqual(self.cat.count_materials("/hall-b"), PER_DIR)
        # 抽样内容正确。
        for i in (0, 123, PER_DIR - 1):
            p = "/hall-a/m%08d" % i
            self.assertEqual(self.cat.get(p), material_digest(p))

    def test_02_twenty_swaps_within_write_budget(self) -> None:
        rng = random.Random(20261211)
        sample_idx = [rng.randrange(PER_DIR) for _ in range(200)]
        max_write = 0

        # 交换期间保持打开的只读视图：必须一直钉住打开时刻的归属。
        view = self.cat.open_view()
        try:
            # 视图打开瞬间记录快照期望值，此后视图内容应恒定不变。
            view_expected = {
                i: (
                    view.get("/hall-a/m%08d" % i),
                    view.get("/hall-b/m%08d" % i),
                )
                for i in sample_idx
            }
            for k in range(SWAPS):
                before = persistent_bytes(self.tmp)
                self.cat.swap_directories("/hall-a", "/hall-b")
                after = persistent_bytes(self.tmp)
                delta = after - before
                max_write = max(max_write, delta)
                self.assertLessEqual(
                    delta,
                    BUDGET,
                    "第 %d 次交换新增持久写入 %d 字节超过 512 KiB" % (k + 1, delta),
                )

                # 资料总量不变。
                self.assertEqual(self.cat.stats(), self.initial_stats)
                self.assertEqual(
                    self.cat.count_materials("/hall-a"), PER_DIR
                )
                self.assertEqual(
                    self.cat.count_materials("/hall-b"), PER_DIR
                )

                # 视图始终是打开时的归属与内容。
                i = sample_idx[k % len(sample_idx)]
                exp_a, exp_b = view_expected[i]
                self.assertEqual(view.get("/hall-a/m%08d" % i), exp_a)
                self.assertEqual(view.get("/hall-b/m%08d" % i), exp_b)
        finally:
            view.close()

        # 20 次为偶数，最终归属应与初始一致。
        for i in sample_idx[:20]:
            p = "/hall-a/m%08d" % i
            self.assertEqual(self.cat.get(p), material_digest(p))
        self.assertGreater(BUDGET, max_write)
        print("\n[预算] 单次交换最大新增持久写入: %d 字节 (上限 %d)"
              % (max_write, BUDGET))

    def test_03_final_size_within_factor_after_compact(self) -> None:
        size_before_compact = persistent_bytes(self.tmp)
        self.cat.compact()
        final_size = persistent_bytes(self.tmp)
        cap = int(self.initial_size * SIZE_FACTOR)
        self.assertLessEqual(
            final_size,
            cap,
            "整理后 %d 字节超过初始 %d 的 1.2 倍 (%d)"
            % (final_size, self.initial_size, cap),
        )
        print("[体积] 初始 %d -> 20次交换后 %d -> 整理后 %d (上限 %d)"
              % (self.initial_size, size_before_compact, final_size, cap))
        # 整理不改变任何资料。
        self.assertEqual(self.cat.stats(), self.initial_stats)

    def test_04_new_path_writable_and_no_mixing(self) -> None:
        self.cat.put("/hall-a/extra", b"E" * 32)
        self.cat.put("/hall-b/extra", b"F" * 32)
        self.assertEqual(self.cat.get("/hall-a/extra"), b"E" * 32)
        self.assertEqual(self.cat.get("/hall-b/extra"), b"F" * 32)
        self.cat.swap_directories("/hall-a", "/hall-b")
        # 交换后两份同名资料各自随目录迁移，互不混杂。
        self.assertEqual(self.cat.get("/hall-b/extra"), b"E" * 32)
        self.assertEqual(self.cat.get("/hall-a/extra"), b"F" * 32)
        # 新路径仍可写且不影响既有资料。
        self.cat.put("/hall-a/extra2", b"G" * 32)
        self.assertEqual(self.cat.get("/hall-a/extra2"), b"G" * 32)
        self.assertEqual(self.cat.get("/hall-a/extra"), b"F" * 32)
        self.assertEqual(self.cat.stats()["files"], 2 * PER_DIR + 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
