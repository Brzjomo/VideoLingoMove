"""Singleton runtime pool managing concurrent Colab instances & idle auto-release."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from core.config_utils import load_key_or

from .colab_api import ColabClient, choose_default_accelerator
from .colab_auth import ColabAuthManager
from .colab_worker import ColabWorkerSlot


class ColabRuntimePool:
    """Manage 1..N reusable Colab GPU workers with keep-alive and idle auto-release."""

    def __init__(self):
        self._lock = threading.RLock()
        self._auth = ColabAuthManager()
        self._client = ColabClient(self._auth)
        self._slots: List[ColabWorkerSlot] = []
        self._busy_count: int = 0
        self._idle_timer: Optional[threading.Timer] = None
        self._idle_deadline: float = 0.0
        self._config_signature: Optional[tuple] = None
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ auth / client sync

    def refresh_client_config(self) -> tuple[ColabAuthManager, ColabClient]:
        auth_mode = str(load_key_or("dubbing.colab.auth_mode", "oauth2") or "oauth2")
        proxy = str(load_key_or("dubbing.colab.proxy", "") or "")
        oauth_cfg = str(load_key_or("dubbing.colab.oauth_client_config", "") or "")
        with self._lock:
            self._auth.configure(
                auth_mode=auth_mode,
                proxy=proxy,
                client_config_path=oauth_cfg,
            )
            self._client.set_proxy(proxy)
            return self._auth, self._client

    @property
    def auth(self) -> ColabAuthManager:
        return self.refresh_client_config()[0]

    @property
    def client(self) -> ColabClient:
        return self.refresh_client_config()[1]

    # ------------------------------------------------------------------ keep-alive loop

    def _ensure_keepalive_thread(self) -> None:
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        self._keepalive_stop.clear()
        thread = threading.Thread(
            target=self._keepalive_loop,
            name="colab-keepalive",
            daemon=True,
        )
        self._keepalive_thread = thread
        thread.start()

    def _keepalive_loop(self) -> None:
        while not self._keepalive_stop.wait(60.0):
            with self._lock:
                slots = [s for s in self._slots if s.runtime is not None and s.status != "released"]
            if not slots:
                continue
            for slot in slots:
                try:
                    slot.keep_alive()
                except Exception:
                    pass

    # ------------------------------------------------------------------ lifecycle & auto-release

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        self._idle_deadline = 0.0

    def mark_busy(self) -> None:
        with self._lock:
            self._busy_count += 1
            self._cancel_idle_timer_locked()

    def mark_idle(
        self,
        idle_minutes: Optional[float] = None,
        *,
        log: Callable[[str], None] = print,
    ) -> None:
        """Called when a queue/redub run ends; schedules auto-release after idle minutes."""
        if idle_minutes is None:
            try:
                idle_minutes = float(load_key_or("dubbing.colab.idle_release_minutes", 5))
            except (TypeError, ValueError):
                idle_minutes = 5.0
        idle_minutes = max(0.0, float(idle_minutes))

        with self._lock:
            self._busy_count = max(0, self._busy_count - 1)
            if self._busy_count > 0:
                return
            active = [s for s in self._slots if s.runtime is not None and s.status != "released"]
            if not active:
                self._cancel_idle_timer_locked()
                return
            self._cancel_idle_timer_locked()
            if idle_minutes <= 0:
                pass
            else:
                delay = idle_minutes * 60.0
                self._idle_deadline = time.time() + delay
                timer = threading.Timer(delay, self._on_idle_timeout, kwargs={"log": log})
                timer.daemon = True
                self._idle_timer = timer
                timer.start()
                log(f"Colab：队列已完成，{len(active)} 个实例将在空闲 {idle_minutes:g} 分钟后自动释放")
                return

        # idle_minutes == 0: release immediately outside lock
        self.release_all(log=log, reason="队列完成（设置为立即释放）")

    def _on_idle_timeout(self, log: Callable[[str], None] = print) -> None:
        with self._lock:
            if self._busy_count > 0:
                return
            self._idle_timer = None
            self._idle_deadline = 0.0
        self.release_all(log=log, reason="空闲超时自动释放")

    def resolve_accelerator(self, configured: str, model_variant: str) -> str:
        choice = str(configured or "auto").strip()
        if choice and choice.lower() != "auto":
            return choice.upper()
        try:
            info = self.client.get_account_info(model_variant=model_variant)
            return choose_default_accelerator(info.eligible_gpus, model_variant=model_variant)
        except Exception:
            return "L4" if str(model_variant).lower() == "tiny" else "L4"

    def acquire_workers(
        self,
        *,
        count: int,
        model_variant: str,
        accelerator: str = "auto",
        shape: str = "standard",
        git_url: str = "https://github.com/inclusionAI/Ming-3.0-tts.git",
        startup_timeout: float = 900.0,
        request_timeout: float = 180.0,
        log: Callable[[str], None] = print,
        cancel_check: Optional[Callable[[], None]] = None,
        on_worker_ready: Optional[Callable[[ColabWorkerSlot], None]] = None,
        on_worker_failed: Optional[Callable[[str, Exception], None]] = None,
    ) -> List[ColabWorkerSlot]:
        """Ensure ``count`` Colab workers are booted concurrently (reusing warm matching slots)."""
        target_count = max(1, min(4, int(count or 1)))
        resolved_acc = self.resolve_accelerator(accelerator, model_variant)
        sig = (model_variant, resolved_acc, str(shape or "standard").lower(), git_url)

        _, client = self.refresh_client_config()
        self._ensure_keepalive_thread()

        to_release: List[ColabWorkerSlot] = []
        with self._lock:
            self._cancel_idle_timer_locked()
            if self._config_signature != sig:
                to_release = list(self._slots)
                self._slots = []
                self._config_signature = sig
            else:
                # Drop errored or released slots, and trim excess if count shrank
                kept: List[ColabWorkerSlot] = []
                for slot in self._slots:
                    if slot.is_ready() and len(kept) < target_count:
                        kept.append(slot)
                    else:
                        to_release.append(slot)
                self._slots = kept

        for old in to_release:
            try:
                old.release()
            except Exception:
                pass

        reused: List[ColabWorkerSlot] = []
        new_slots: List[ColabWorkerSlot] = []
        with self._lock:
            reused = list(self._slots)
            existing_ids = {s.slot_id for s in reused}
            idx = 1
            while len(reused) + len(new_slots) < target_count:
                sid = f"colab-{idx}"
                idx += 1
                if sid in existing_ids:
                    continue
                slot = ColabWorkerSlot(
                    sid,
                    client,
                    model_variant=model_variant,
                    accelerator=resolved_acc,
                    shape=shape,
                    git_url=git_url,
                    startup_timeout=startup_timeout,
                    request_timeout=request_timeout,
                    log=log,
                )
                self._slots.append(slot)
                new_slots.append(slot)

        for slot in reused:
            if on_worker_ready is not None:
                on_worker_ready(slot)

        if not new_slots:
            return reused

        ready_slots: List[ColabWorkerSlot] = list(reused)
        lock = threading.Lock()
        errors: List[tuple[str, Exception]] = []
        cancelled_exc: list[BaseException] = []

        def boot_one(slot: ColabWorkerSlot) -> None:
            try:
                slot.start(cancel_check=cancel_check)
                with lock:
                    ready_slots.append(slot)
                if on_worker_ready is not None:
                    on_worker_ready(slot)
            except BaseException as exc:
                from core.task_runner import StopTask

                if isinstance(exc, StopTask):
                    with lock:
                        cancelled_exc.append(exc)
                    try:
                        slot.release()
                    except Exception:
                        pass
                    return
                if not isinstance(exc, Exception):
                    raise
                with lock:
                    errors.append((slot.slot_id, exc))
                log(f"[{slot.slot_id}] 启动失败：{exc}")
                try:
                    slot.release()
                except Exception:
                    pass
                if on_worker_failed is not None:
                    on_worker_failed(slot.slot_id, exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(new_slots)) as executor:
            futures = [executor.submit(boot_one, slot) for slot in new_slots]
            for fut in concurrent.futures.as_completed(futures):
                fut.result()

        if cancelled_exc:
            raise cancelled_exc[0]
        if not ready_slots and errors:
            raise RuntimeError(f"所有 Colab 实例均启动失败：{errors[0][1]}")
        return ready_slots

    def release_all(
        self,
        *,
        log: Optional[Callable[[str], None]] = None,
        reason: str = "手动释放",
    ) -> int:
        with self._lock:
            self._cancel_idle_timer_locked()
            slots = list(self._slots)
            self._slots = []
            self._config_signature = None
        released = 0
        for slot in slots:
            if slot.runtime is not None:
                released += 1
            try:
                slot.release()
            except Exception:
                pass
        if log and released:
            log(f"已释放 {released} 个 Colab 实例（{reason}）")
        return released

    def idle_remaining_seconds(self) -> float:
        with self._lock:
            if self._idle_deadline <= 0:
                return 0.0
            return max(0.0, self._idle_deadline - time.time())

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            idle_rem = max(0.0, self._idle_deadline - time.time()) if self._idle_deadline > 0 else 0.0
            return [
                {**slot.snapshot(), "idle_remaining_seconds": idle_rem}
                for slot in self._slots
            ]


_GLOBAL_POOL: Optional[ColabRuntimePool] = None
_GLOBAL_POOL_LOCK = threading.Lock()


def get_colab_pool() -> ColabRuntimePool:
    global _GLOBAL_POOL
    with _GLOBAL_POOL_LOCK:
        if _GLOBAL_POOL is None:
            _GLOBAL_POOL = ColabRuntimePool()
        return _GLOBAL_POOL
