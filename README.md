# 磁盘资料索引（Disk Material Catalog）

展馆图册资料库的磁盘索引：资料按字符串绝对路径保存字节内容，支持点查、
目录直属列举，以及**一次提交原子互换两个不相交目录下的全部资料**
（资料换到新目录时相对名称完整保留）。仅依赖 Python 3 标准库（SQLite WAL）。

## 接口

```python
from catalog import Catalog, ReadOnlyView

cat = Catalog("/data/lib")                 # 打开/创建册库（目录自动创建）
cat.put("/hall-a/m0001", b"..." * 32)      # 写入/覆盖；父目录自动创建
cat.get("/hall-a/m0001")                  # 点查，不存在返回 None（明确无结果）
cat.delete("/hall-a/m0001")               # 删除，不存在抛 KeyError
cat.list_dir("/hall-a")                    # 直属内容 -> [(name, "file"|"dir", size)]
cat.exists("/hall-a")                      # 路径是否存在
cat.swap_directories("/hall-a", "/hall-b") # 原子交换两个不相交目录
view = cat.open_view()                     # 只读快照视图（独立连接 + 长读事务）
view.get(...) / view.list_dir(...)         # 视图保持打开时刻的归属与内容
view.close()
cat.compact()                              # 后台整理：WAL 检查点 + VACUUM
cat.stats()                                # {"files", "dirs", "bytes"}
cat.seed_materials("/hall-a", 500_000)     # 批量预置确定性 32 字节资料
cat.close()
```

异常：非法路径抛 `InvalidPathError`；相同目录、祖孙目录、根目录、
互换后同名冲突均拒绝且两边不变；目录当资料写/删抛 `IsADirectoryError`。

## 设计与题设约束的对应关系

| 约束 | 实现方式 |
| --- | --- |
| 交换只换目录归属、保留相对名、零资料搬运 | 资料行挂在目录节点 id 下；交换只在一个事务里改 `dirs` 表两个节点的挂点（临时槽位三步 UPDATE），`entries` 一行不动 |
| 每次交换新增持久写入 ≤ 512 KiB | 实测 100 万资料规模下每次约 **8 KiB**（两个目录节点的几页）；关闭自动 checkpoint，归并写入只发生在 `compact()` |
| 20 次交换 + 整理后总体积 ≤ 初始 1.2 倍 | `compact()` 执行 `wal_checkpoint(TRUNCATE)` + `VACUUM`；实测整理后体积小于初始体积，余量充足 |
| 两次交换之间允许其他进程写/删 | WAL + `BEGIN IMMEDIATE` 短事务、`busy_timeout=30s`，多进程/多连接安全 |
| 只读视图保持打开时的归属和内容 | 视图为独立连接的长读事务，WAL 快照隔离，交换/写入/删除/整理均不改变其快照 |
| 强停写入进程后已确认交换完整可见 | `synchronous=FULL`，每个写操作单事务；未提交事务由 WAL 原子回滚，已提交事务完整可见，两个目录同时生效 |
| 未确认交换恢复后若生效必须两边同时生效 | 交换是单个事务，SQLite 保证原子可见，不存在单边生效 |
| 交换后新路径可写、同名两份不混杂 | 资料随目录节点整体迁移；同相对名的两份资料分属不同 dir id，互不覆盖 |
| 非法场景拒绝且两边不变 | 所有校验在事务内、写入前完成；任何异常 `ROLLBACK` |

## 运行

```bash
python3 -B -m unittest discover -s tests -p 'test_*.py' -v   # 核验（含 50 万×2 规模与强停恢复）
python3 -B demo/run_demo.py                                   # 业务演示（可复跑故障场景）
```

- `tests/test_functional.py`：12 项功能/拒绝规则/快照/多进程交错/SIGKILL 恢复测试
- `tests/test_scale_budget.py`：预置两目录各 50 万份 32 字节资料，
  核验 20 次交换的每次写入预算、整理后 1.2 倍体积上限、总量不变、
  视图钉住快照、新路径可写且同名不混杂
- `tests/_crash_worker.py`：强停测试工作进程（swap / seed / compact 三种模式）

## 数据目录布局

```
<data_dir>/
  catalog.db        主库（dirs 目录树 + entries 无 rowid 资料表，BLOB 内联）
  catalog.db-wal    WAL 日志（compact 后 TRUNCATE）
  catalog.db-shm    共享内存索引
```
