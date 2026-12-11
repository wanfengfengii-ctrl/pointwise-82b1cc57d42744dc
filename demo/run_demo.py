"""业务演示入口：可复跑的展馆图册索引场景。

演示内容：
  1. 预置两个展馆目录的图册资料（确定性 32 字节内容）；
  2. 点查 / 列举目录直属资料 / 不存在路径的明确无结果；
  3. 打开只读视图后执行目录交换，视图保持打开时的归属与内容；
  4. 两次交换之间由"另一进程"写入和删除；
  5. 强停已确认交换的写入进程，重开数据目录后交换完整可见；
  6. 后台整理并报告持久体积变化；
  7. 交换后新路径可写、同名两份资料不混杂。

用法：python3 demo/run_demo.py [数据目录] [每目录资料数]
"""

import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog import Catalog, material_digest  # noqa: E402
from catalog.store import persistent_bytes  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER = os.path.join(REPO_ROOT, "tests", "_crash_worker.py")
BUDGET = 512 * 1024


def hr(title: str) -> None:
    print("\n=== %s ===" % title)


def main() -> int:
    data_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        tempfile.gettempdir(), "catalog-demo"
    )
    per_dir = int(sys.argv[2]) if len(sys.argv) > 2 else 2000
    if os.path.exists(data_dir):
        for f in os.listdir(data_dir):
            os.remove(os.path.join(data_dir, f))
    os.makedirs(data_dir, exist_ok=True)

    cat = Catalog(data_dir)

    hr("1. 预置两个展馆目录（各 %d 份 32 字节资料）" % per_dir)
    cat.seed_materials("/hall-a", per_dir)
    cat.seed_materials("/hall-b", per_dir)
    cat.compact()
    base_size = persistent_bytes(data_dir)
    print("统计:", cat.stats())
    print("初始整理后持久体积: %.1f KiB" % (base_size / 1024))

    hr("2. 点查 / 列举 / 无结果")
    sample = "/hall-a/m00000007"
    print("get(%s) -> %s" % (sample, cat.get(sample).hex()[:16] + "..."))
    print("内容核验:", cat.get(sample) == material_digest(sample))
    print("list_dir('/hall-a') 前 3 项:", cat.list_dir("/hall-a")[:3])
    print("get('/missing/path') ->", cat.get("/missing/path"))

    hr("3. 只读视图跨越目录交换保持快照")
    view = cat.open_view()
    view_before = view.get("/hall-a/m00000007")
    cat.swap_directories("/hall-a", "/hall-b")
    name = "m00000007"
    print("交换后实时库 /hall-a/%s 内容来源: hall-b -> %s"
          % (name, cat.get("/hall-a/" + name) == material_digest("/hall-b/" + name)))
    print("只读视图 /hall-a/%s 仍是打开时内容: %s"
          % (name, view.get("/hall-a/" + name) == view_before))
    view.close()

    hr("4. 两次交换之间，另一进程写入/删除")
    other = Catalog(data_dir)
    other.put("/hall-a/external-note", b"posted by curator desk"[:32].ljust(32, b"#"))
    other.delete("/hall-b/m00000001")
    other.close()
    cat.swap_directories("/hall-a", "/hall-b")  # 第二次交换，归属还原
    # 外部写入/删除挂在各自目录子树上，两次交换后随树回到初始对侧。
    print("外部写入仍在:", cat.get("/hall-b/external-note") is not None)
    print("外部删除生效:", cat.get("/hall-a/m00000001") is None)
    print("资料总数:", cat.stats()["files"], "(预期 %d)" % (2 * per_dir))

    hr("5. 强停已确认交换的写入进程后重开")
    marker = os.path.join(data_dir, "swap.marker")
    proc = subprocess.Popen(
        [sys.executable, "-I", WORKER, "swap", data_dir,
         "/hall-a", "/hall-b", marker]
    )
    deadline = time.monotonic() + 30
    while not os.path.exists(marker) and time.monotonic() < deadline:
        time.sleep(0.02)
    proc.kill()
    proc.wait()
    proc.communicate()
    print("工作进程已被 SIGKILL；标记存在 = 交换已确认落盘")
    cat.close()
    cat = Catalog(data_dir)  # 重开同一数据目录
    ok = all(
        cat.get("/hall-a/m%08d" % i) == material_digest("/hall-b/m%08d" % i)
        for i in (0, 7, per_dir - 1)
    )
    print("重开后已确认交换完整可见:", ok)

    hr("6. 后台整理与体积约束")
    cat.compact()
    final_size = persistent_bytes(data_dir)
    print("整理后持久体积: %.1f KiB；初始的 1.2 倍上限: %.1f KiB；达标: %s"
          % (final_size / 1024, base_size * 1.2 / 1024,
             final_size <= base_size * 1.2))

    hr("7. 交换后新路径可写，同名资料不混杂")
    cat.put("/hall-a/cover", b"A" * 32)
    cat.put("/hall-b/cover", b"B" * 32)
    cat.swap_directories("/hall-a", "/hall-b")
    print("交换后 /hall-b/cover = A*32:", cat.get("/hall-b/cover") == b"A" * 32)
    print("交换后 /hall-a/cover = B*32:", cat.get("/hall-a/cover") == b"B" * 32)
    cat.put("/hall-a/new-arrival", b"N" * 32)
    print("新路径写入成功:", cat.get("/hall-a/new-arrival") == b"N" * 32)

    hr("8. 单次交换写入预算抽查")
    before = persistent_bytes(data_dir)
    cat.swap_directories("/hall-a", "/hall-b")
    delta = persistent_bytes(data_dir) - before
    print("本次交换新增持久写入 %d 字节，<= 512 KiB: %s"
          % (delta, delta <= BUDGET))

    cat.close()
    print("\n演示完成，数据目录:", data_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
