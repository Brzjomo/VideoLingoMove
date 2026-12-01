"""兼容垫片：模块已改名为 `core.step1_input`（本地媒体发现/清单）。

保留旧导入路径一版；新代码请直接用 `core.step1_input`。
"""

from core import step1_input as _impl
from core.step1_input import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
