"""磁盘资料索引（Disk Material Catalog）。

公共接口：

* :class:`Catalog`           册库句柄，支持按路径写入/删除/查询/列举/交换/整理
* :class:`ReadOnlyView`      只读快照视图，打开后不受其他进程写入、删除、交换影响
* :func:`material_digest`    预置资料使用的确定性内容函数，便于核验
"""

from .store import Catalog, material_digest
from .view import ReadOnlyView

__all__ = ["Catalog", "ReadOnlyView", "material_digest"]
