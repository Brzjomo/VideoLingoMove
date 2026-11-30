"""兼容垫片：TaskRunner 已移到 `core.task_runner`（原生 app 与网页版共用）。

保留本文件是为了不破坏现有 `st_components` / `st.py` 的导入路径；
新代码请直接 `from core.task_runner import TaskRunner, StopTask`。
"""

from core.task_runner import StopTask, TaskRunner  # noqa: F401
