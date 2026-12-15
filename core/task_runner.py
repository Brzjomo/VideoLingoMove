"""带暂停/继续/停止的后台任务执行器（原生窗口与无头编排共用）。

移植自上游 5f0ba8c 的 core/st_utils/task_runner.py，按 dev 的结构放在
core/ 下，`st_components/task_runner.py` 只是兼容垫片。

用法：
    runner = TaskRunner.get(st.session_state)
    runner.start([("转录", step2_asr.transcribe), ...])
    runner.pause() / runner.resume() / runner.stop()
    runner.state  # idle | running | paused | stopped | completed | error | skipped | insufficient_balance

为什么需要它：早期是在界面线程里同步跑整条流程，唯一的
"中止"手段是杀掉服务进程。长视频的 Whisper 识别与多轮翻译动辄十几分钟，
这对用户是不可接受的。
"""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple


class StopTask(Exception):
    """用户请求停止时抛出，用于从 core 里的长循环中脱身。"""


class SkipTask(Exception):
    """任务本身没有可处理内容（例如纯音乐/静音视频没有语音）时抛出。

    与 StopTask/普通异常不同：这不是失败，界面应显示「已跳过」而不是「失败」，
    也不应计入失败重试或估算历史。
    """


class InsufficientBalanceError(Exception):
    """LLM API 账户余额不足或配额耗尽时抛出。

    与普通异常不同：这不是任务自身失败，继续重试只会白白触发更多报错；
    任务执行器应标记为 `insufficient_balance`，由上层提醒用户并暂停队列
    或切换到「仅完成 ASR」模式。
    """


@dataclass
class TaskRunner:
    """在后台线程里顺序执行多个步骤，并支持暂停/停止。"""

    # 对外只读状态
    state: str = "idle"  # idle | running | paused | stopped | completed | error | skipped | insufficient_balance
    current_step: int = -1  # 0 起，-1 表示尚未开始
    total_steps: int = 0
    current_label: str = ""
    error_msg: str = ""
    skip_reason: str = ""
    balance_error: str = ""
    #: 当前步骤内部的进度（0~1）；长步骤（配音）会按 TTS 组数上报，None 表示未知
    subprogress: Optional[float] = None
    subprogress_meta: dict = field(default_factory=dict)
    step_started_at: float = 0.0
    step_paused_total: float = 0.0
    _step_pause_started: float = 0.0
    paused_for_review: bool = False  # 由"等待人工确认"触发的暂停（区分于用户手动暂停）

    # 内部状态
    _pause_event: threading.Event = field(default_factory=threading.Event)
    _stop_event: threading.Event = field(default_factory=threading.Event)
    _thread: Optional[threading.Thread] = None
    _steps: List[Tuple[str, Callable]] = field(default_factory=list)
    _started: bool = False
    _resume_count: int = 0
    _balance_abort_msg: Optional[str] = None

    # 类级指针，让 core 里的长循环无需持有 runner 引用即可调用
    # TaskRunner.check_cancel()。只在 start() 起的后台线程内有意义。
    _current: "Optional[TaskRunner]" = None

    def __post_init__(self):
        self._pause_event.set()  # 初始不暂停

    # ------ 取消钩子（供 core 代码调用）------

    @classmethod
    def check_cancel(cls) -> None:
        """暂停时阻塞，收到停止请求时抛 StopTask。

        任何线程都可安全调用；没有活跃 runner 时（例如直接命令行跑脚本）
        直接返回，等价于空操作。
        """
        runner = cls._current
        if runner is None:
            return
        # 暂停时在这里阻塞，这样"暂停"对内部长循环同样生效
        runner._pause_event.wait()
        if runner._stop_event.is_set():
            raise StopTask()
        if runner._balance_abort_msg:
            raise InsufficientBalanceError(runner._balance_abort_msg)

    @classmethod
    def signal_balance_error(cls, message: str) -> None:
        """通知同一活跃任务内的并发线程：LLM 余额已耗尽，立即熔断后续调用。"""
        runner = cls._current
        if runner is None:
            return
        if not runner._balance_abort_msg:
            runner._balance_abort_msg = str(message or "LLM API 账户余额不足")

    @classmethod
    def check_balance_abort(cls) -> None:
        """若当前任务已触发余额不足熔断，立即抛出 InsufficientBalanceError。"""
        runner = cls._current
        if runner is not None and runner._balance_abort_msg:
            raise InsufficientBalanceError(runner._balance_abort_msg)

    # ------ 每个 session_state 一个单例 ------

    @staticmethod
    def get(session_state, key: str = "_task_runner") -> "TaskRunner":
        if key not in session_state:
            session_state[key] = TaskRunner()
        return session_state[key]

    @classmethod
    def request_review_pause(cls) -> bool:
        """由步骤内部请求"等待人工确认"的暂停。

        与 pause() 的区别只在于打上 paused_for_review 标记，让 UI 知道
        该显示"继续"确认界面而不是普通的暂停条。

        刻意由步骤自己调用（worker 线程内），而不是让步骤去写
        st.session_state —— 从非脚本线程改 session_state 不可靠。
        本方法只触碰 threading.Event 与普通属性，是安全的。
        """
        runner = cls._current
        if runner is None:
            return False
        runner.pause(for_review=True)
        return True

    @classmethod
    def report_subprogress(cls, fraction: float, meta: Optional[dict] = None) -> None:
        """当前步骤内部进度（如配音 291/715）；没有活跃 runner 时静默忽略。"""
        runner = cls._current
        if runner is None or runner.state != "running":
            return
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            return
        runner.subprogress = max(0.0, min(1.0, value))
        if isinstance(meta, dict):
            runner.subprogress_meta = dict(meta)

    @classmethod
    def current_resume_count(cls) -> int:
        """返回当前活跃 runner 的暂停→继续计数；无活跃 runner 时返回 0。"""
        runner = cls._current
        if runner is None:
            return 0
        return int(runner._resume_count)

    # ------ 控制接口 ------

    def start(self, steps: List[Tuple[str, Callable]]):
        """在后台线程里开始执行步骤。

        Args:
            steps: [(标签, 无参可调用对象), ...]

        支持"先 pause() 再 start()"：队列整体暂停时，下一条任务可能是暂停
        状态下才创建的；此时新 runner 必须带着暂停启动，否则它会先跑完第一个
        检查点之后才停住。
        """
        if self._started or self.state == "stopped":
            return  # 已在运行 / 已被停止，不能再启动
        if not steps:
            raise ValueError("TaskRunner.start() 需要一个非空步骤列表")

        start_paused = self.state == "paused"
        self._steps = list(steps)
        self.total_steps = len(self._steps)
        self.current_step = -1
        self.current_label = ""
        self.error_msg = ""
        self.skip_reason = ""
        self.balance_error = ""
        self.subprogress = None
        self.subprogress_meta = {}
        self.step_started_at = 0.0
        self.step_paused_total = 0.0
        self._step_pause_started = 0.0
        self.paused_for_review = False
        self._resume_count = 0
        self._balance_abort_msg = None
        self._stop_event.clear()
        if start_paused:
            self._pause_event.clear()
        else:
            self._pause_event.set()
        self.state = "paused" if start_paused else "running"
        self._started = True

        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def pause(self, for_review: bool = False):
        # idle 也允许：调用方可能想在 start() 之前就带着暂停启动
        if self.state in ("idle", "running"):
            if (self.state == "running" and self.step_started_at > 0
                    and self._step_pause_started <= 0):
                self._step_pause_started = time.time()
            self._pause_event.clear()
            self.paused_for_review = for_review
            self.state = "paused"

    def resume(self):
        if self.state == "paused":
            if self._step_pause_started > 0:
                self.step_paused_total += max(
                    0.0, time.time() - self._step_pause_started)
                self._step_pause_started = 0.0
            self._resume_count += 1
            self._pause_event.set()
            self.paused_for_review = False
            self.state = "running"

    def stop(self):
        """请求停止：任务会在下一个检查点退出。

        idle 也允许：停止请求可能赶在 start() 之前到达（队列正在停止）。
        此时 start() 会保持 stopped，任务一步都不会跑。
        """
        if self.state in ("idle", "running", "paused"):
            self._stop_event.set()
            self._pause_event.set()  # 若正暂停，先解除阻塞让线程能退出
            self.paused_for_review = False
            self.state = "stopped"

    def wait(self, timeout=None) -> bool:
        """等待执行线程结束（True=已退出）。供无头编排/测试使用。"""
        thread = getattr(self, "_thread", None)
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def reset(self):
        """回到 idle（仅在非运行状态下允许）。"""
        if self.state not in ("running", "paused"):
            self.state = "idle"
            self.current_step = -1
            self.total_steps = 0
            self.current_label = ""
            self.error_msg = ""
            self.skip_reason = ""
            self.balance_error = ""
            self.subprogress = None
            self.subprogress_meta = {}
            self.step_started_at = 0.0
            self.step_paused_total = 0.0
            self._step_pause_started = 0.0
            self.paused_for_review = False
            self._steps = []
            self._thread = None
            self._started = False
            self._resume_count = 0
            self._balance_abort_msg = None
            self._stop_event.clear()
            self._pause_event.set()

    # ------ 只读属性 ------

    @property
    def is_active(self) -> bool:
        return self.state in ("running", "paused")

    @property
    def is_done(self) -> bool:
        return self.state in (
            "completed", "stopped", "error", "skipped", "insufficient_balance"
        )

    @property
    def progress(self) -> float:
        """0.0 ~ 1.0；步骤内部有细进度时用细进度，否则按半步估算。"""
        if self.total_steps == 0:
            return 0.0
        if self.state in ("completed", "skipped"):
            return 1.0
        if self.current_step < 0:
            return 0.0
        # 无细进度时按半步；有细进度时从半步平滑走到整步结束，
        # 避免刚进入配音（291/715）时进度条从 91.7% 突然掉到 83%。
        fraction = 0.5 if self.subprogress is None else 0.5 + 0.5 * self.subprogress
        return min((self.current_step + fraction) / self.total_steps, 1.0)

    @property
    def step_elapsed(self) -> float:
        """当前步骤已用时间（扣掉暂停）；未开始/已结束时为 0。"""
        if self.step_started_at <= 0 or self.state not in ("running", "paused"):
            return 0.0
        now = time.time()
        paused = self.step_paused_total
        if self._step_pause_started > 0:
            paused += now - self._step_pause_started
        return max(0.0, now - self.step_started_at - paused)

    # ------ 内部实现 ------

    def _run(self):
        type(self)._current = self
        try:
            for i, (label, func) in enumerate(self._steps):
                if self._stop_event.is_set():
                    self.state = "stopped"
                    return

                self._pause_event.wait()  # 暂停时阻塞于此

                # 恢复后再次确认，避免"暂停中点了停止"被漏掉
                if self._stop_event.is_set():
                    self.state = "stopped"
                    return

                self.current_step = i
                self.current_label = label
                self.subprogress = None
                self.subprogress_meta = {}
                self.step_started_at = time.time()
                self.step_paused_total = 0.0
                self._step_pause_started = 0.0
                func()

            self.state = "completed"
        except StopTask:
            self.state = "stopped"
        except SkipTask as e:
            self.skip_reason = str(e) or "没有可处理的内容"
            self.state = "skipped"
        except InsufficientBalanceError as e:
            self.balance_error = str(e) or "LLM API 账户余额不足"
            self.error_msg = self.balance_error
            self.state = "insufficient_balance"
            print(f"⚠️ {self.balance_error}")
        except Exception as e:
            self.error_msg = f"{type(e).__name__}: {e}"
            self.state = "error"
            traceback.print_exc()
        finally:
            if type(self)._current is self:
                type(self)._current = None
