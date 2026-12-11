"""强停测试用工作进程（由测试套件以 subprocess 启动后 kill -9）。

用法::

    python3 -I tests/_crash_worker.py swap   <data_dir> <a> <b> <marker>
    python3 -I tests/_crash_worker.py compact <data_dir> <marker>

swap 模式：执行一次目录交换并 fsync 标记文件，随后在标记存活期间空转，
等待父进程 SIGKILL（模拟"确认后强停写入进程"）。

compact 模式：在 VACUUM 期间被强杀（模拟后台整理中途断电）。

标记文件存在即表示交换已 COMMIT 并 fsync；恢复后交换必须完整可见。
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catalog import Catalog  # noqa: E402


def _touch_marker(marker: str) -> None:
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, b"committed")
        os.fsync(fd)
    finally:
        os.close(fd)


def main(argv: list) -> int:
    mode = argv[1]
    data_dir = argv[2]

    if mode == "swap":
        dir_a, dir_b, marker = argv[3], argv[4], argv[5]
        cat = Catalog(data_dir)
        cat.swap_directories(dir_a, dir_b)
        # COMMIT 已在 synchronous=FULL 下落盘，再 fsync 一个用户态标记。
        _touch_marker(marker)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            time.sleep(0.05)
        cat.close()
        return 0

    if mode == "seed":
        # 大批量预置，预期在某个分块事务中途被强杀；
        # 恢复后只可能看到整数个已提交分块，不会出现半个事务。
        target = int(argv[4])
        cat = Catalog(data_dir)
        cat.seed_materials("/bulk", target, name_prefix="b")
        cat.close()
        return 0

    if mode == "compact":
        marker = argv[3]
        cat = Catalog(data_dir)
        # 先写一点 WAL，再进入整理，给父进程留出 kill 窗口。
        cat.put("/crash/probe", b"x" * 32)
        _touch_marker(marker)
        cat.compact()
        cat.close()
        return 0

    print("unknown mode: %s" % mode, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
