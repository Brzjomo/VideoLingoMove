"""兼容垫片：模块已改名为 `core.step2_asr`（转录编排）。

保留旧导入路径一版；新代码请直接用 `core.step2_asr`。
"""

from core import step2_asr as _impl
from core.step2_asr import *  # noqa: F401,F403


def __getattr__(name):
    return getattr(_impl, name)
