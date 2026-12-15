"""Singleton runtime pool managing concurrent Colab instances & idle auto-release."""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.config_utils import load_key_or

from .colab_api import (
    GPU_CATALOG,
    ColabAccountInfo,
    ColabApiError,
    ColabClient,
    build_gpu_specs,
    ordered_accelerators,
)
from .colab_auth import ColabAuthManager
from .colab_worker import ColabWorkerSlot

DEFAULT_ACCOUNT_CACHE_PATH = Path(".state") / "colab_account_cache.json"


class ColabRuntimePool:
    """Manage 1..N reusable Colab GPU workers with keep-alive and idle auto-release."""

    def __init__(self, *, account_cache_path: Optional[Path] = None):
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
        self._account_cache_path = Path(account_cache_path or DEFAULT_ACCOUNT_CACHE_PATH)
        self._cached_account: Optional[ColabAccountInfo] = None
        self._cached_account_at: float = 0.0
        self._remote_assignments: List[Dict[str, Any]] = []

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
        async_release: bool = False,
    ) -> None:
        """Called when a queue/redub run ends; schedules auto-release after idle minutes."""
        if idle_minutes is None:
            try:
                idle_minutes = float(load_key_or("dubbing.colab.idle_release_minutes", 5))
            except (TypeError, ValueError):
                idle_minutes = 5.0
        idle_minutes = max(0.0, float(idle_minutes))

        immediate_slots: List[ColabWorkerSlot] = []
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
                if async_release:
                    immediate_slots = list(self._slots)
                    self._slots = []
                    self._config_signature = None
                    self._remote_assignments = []
                    self._sync_cached_account_assignments_locked(0)
            else:
                delay = idle_minutes * 60.0
                self._idle_deadline = time.time() + delay
                timer = threading.Timer(delay, self._on_idle_timeout, kwargs={"log": log})
                timer.daemon = True
                self._idle_timer = timer
                timer.start()
                log(f"Colab：队列已完成，{len(active)} 个实例将在空闲 {idle_minutes:g} 分钟后自动释放")
                return

        if immediate_slots:
            if log:
                log(f"Colab：队列已完成，正在立即释放 {len(active)} 个实例…")
            t = threading.Thread(
                target=_release_slots,
                args=(immediate_slots,),
                kwargs={"log": log, "reason": "队列完成（设置为立即释放）"},
                name="colab-idle-release",
                daemon=True,
            )
            t.start()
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

    # ------------------------------------------------------------------ account info cache

    @staticmethod
    def _clone_account_with_variant(info: ColabAccountInfo, model_variant: str) -> ColabAccountInfo:
        specs = build_gpu_specs(
            info.eligible_gpus,
            info.ineligible_gpus,
            model_variant=model_variant,
        )
        return ColabAccountInfo(
            email=info.email,
            subscription_tier=info.subscription_tier,
            current_balance=info.current_balance,
            consumption_rate_hourly=info.consumption_rate_hourly,
            active_assignments=info.active_assignments,
            eligible_gpus=list(info.eligible_gpus),
            ineligible_gpus=list(info.ineligible_gpus),
            eligible_tpus=list(info.eligible_tpus),
            specs=specs,
            raw=dict(info.raw),
        )

    def get_cached_account_info(
        self,
        *,
        model_variant: str = "0.5b",
    ) -> Optional[tuple[ColabAccountInfo, float]]:
        with self._lock:
            if self._cached_account is not None:
                return (
                    self._clone_account_with_variant(self._cached_account, model_variant),
                    self._cached_account_at,
                )
            path = self._account_cache_path
            if not path.is_file():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return None
                eligible = [str(g) for g in (data.get("eligible_gpus") or [])]
                ineligible = [str(g) for g in (data.get("ineligible_gpus") or [])]
                tpus = [str(g) for g in (data.get("eligible_tpus") or [])]
                bal = data.get("current_balance")
                info = ColabAccountInfo(
                    email=str(data.get("email") or ""),
                    subscription_tier=str(data.get("subscription_tier") or "UNKNOWN"),
                    current_balance=float(bal) if bal is not None else None,
                    consumption_rate_hourly=float(data.get("consumption_rate_hourly") or 0.0),
                    active_assignments=int(data.get("active_assignments") or 0),
                    eligible_gpus=eligible,
                    ineligible_gpus=ineligible,
                    eligible_tpus=tpus,
                    specs=build_gpu_specs(eligible, ineligible, model_variant=model_variant),
                )
                updated_at = float(data.get("updated_at") or 0.0)
                self._cached_account = info
                self._cached_account_at = updated_at
                return self._clone_account_with_variant(info, model_variant), updated_at
            except (OSError, ValueError, TypeError):
                return None

    def _write_account_cache_locked(self, info: ColabAccountInfo, updated_at: float) -> None:
        payload = {
            "email": info.email,
            "subscription_tier": info.subscription_tier,
            "current_balance": info.current_balance,
            "consumption_rate_hourly": info.consumption_rate_hourly,
            "active_assignments": info.active_assignments,
            "eligible_gpus": list(info.eligible_gpus),
            "ineligible_gpus": list(info.ineligible_gpus),
            "eligible_tpus": list(info.eligible_tpus),
            "updated_at": updated_at,
        }
        path = self._account_cache_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def _sync_cached_account_assignments_locked(self, active_count: Optional[int] = None) -> None:
        if self._cached_account is None:
            return
        if active_count is None:
            owned = {
                s.runtime.endpoint
                for s in self._slots
                if s.runtime is not None and s.runtime.endpoint and s.status != "released"
            }
            remote = {
                str(item.get("endpoint") or "").strip()
                for item in self._remote_assignments
                if isinstance(item, dict) and str(item.get("endpoint") or "").strip()
            }
            count = len(owned | remote)
        else:
            count = max(0, int(active_count))
        self._cached_account.active_assignments = count
        if count == 0:
            self._cached_account.consumption_rate_hourly = 0.0
        self._write_account_cache_locked(self._cached_account, self._cached_account_at)

    def fetch_account_info(self, *, model_variant: str = "0.5b") -> ColabAccountInfo:
        info = self.client.get_account_info(model_variant=model_variant)
        remote_assignments: List[Dict[str, Any]] = []
        assignments_fetched = False
        try:
            remote_assignments = list(self.client.list_assignments() or [])
            assignments_fetched = True
        except Exception:  # noqa: BLE001
            remote_assignments = []
        now = time.time()
        stale_runtimes: List[Any] = []
        with self._lock:
            if assignments_fetched:
                live_assignments = [
                    item
                    for item in remote_assignments
                    if isinstance(item, dict) and str(item.get("endpoint") or "").strip()
                ]
                live_endpoints = {
                    str(item.get("endpoint") or "").strip()
                    for item in live_assignments
                }
                kept_slots: List[ColabWorkerSlot] = []
                for slot in self._slots:
                    ep = slot.runtime.endpoint if slot.runtime is not None else ""
                    if slot.status == "starting" or slot.runtime is None or ep in live_endpoints:
                        kept_slots.append(slot)
                    else:
                        if slot.runtime is not None:
                            stale_runtimes.append(slot.runtime)
                        slot.status = "released"
                        slot.runtime = None
                self._slots = kept_slots
                if not self._slots:
                    self._cancel_idle_timer_locked()
                    self._config_signature = None
                info.active_assignments = len(live_endpoints)
                if info.active_assignments == 0:
                    info.consumption_rate_hourly = 0.0
                self._remote_assignments = live_assignments
            elif info.active_assignments == 0:
                self._remote_assignments = []
            self._cached_account = self._clone_account_with_variant(info, model_variant)
            self._cached_account_at = now
            self._write_account_cache_locked(self._cached_account, now)
        for rt in stale_runtimes:
            try:
                self._client.close_kernel_channel(rt)
            except Exception:
                pass
        return self._clone_account_with_variant(info, model_variant)

    def clear_account_cache(self) -> None:
        with self._lock:
            self._cached_account = None
            self._cached_account_at = 0.0
            self._remote_assignments = []
            try:
                if self._account_cache_path.is_file():
                    self._account_cache_path.unlink()
            except OSError:
                pass

    def clear_remote_assignments_cache(self) -> None:
        with self._lock:
            self._remote_assignments = []
            self._sync_cached_account_assignments_locked()

    def unmanaged_remote_assignments(self) -> List[Dict[str, Any]]:
        """Return active remote Colab assignments not currently managed by a local slot."""
        with self._lock:
            owned = {
                s.runtime.endpoint
                for s in self._slots
                if s.runtime is not None and s.runtime.endpoint and s.status != "released"
            }
            return [
                dict(item)
                for item in self._remote_assignments
                if isinstance(item, dict)
                and str(item.get("endpoint") or "").strip()
                and str(item.get("endpoint") or "").strip() not in owned
            ]

    def resolve_accelerator_candidates(self, configured: str, model_variant: str) -> List[str]:
        choice = str(configured or "auto").strip()
        if choice and choice.lower() != "auto":
            return [choice.upper()]
        info: Optional[ColabAccountInfo] = None
        try:
            info = self.fetch_account_info(model_variant=model_variant)
        except Exception:
            cached = self.get_cached_account_info(model_variant=model_variant)
            info = cached[0] if cached is not None else None
        if info is not None and info.eligible_gpus:
            ordered = ordered_accelerators(info.eligible_gpus, model_variant=model_variant)
        else:
            ordered = ["L4", "T4"]
        if str(model_variant or "0.5b").strip().lower() == "tiny":
            tiny_ok = [g for g in ordered if bool(GPU_CATALOG.get(g, {}).get("supports_tiny", True))]
            if tiny_ok:
                ordered = tiny_ok
        return ordered

    def resolve_accelerator(self, configured: str, model_variant: str) -> str:
        return self.resolve_accelerator_candidates(configured, model_variant)[0]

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
        candidates = self.resolve_accelerator_candidates(accelerator, model_variant)
        resolved_acc = candidates[0]
        fallback_accs = candidates[1:] if str(accelerator or "auto").strip().lower() == "auto" else []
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
        adopted_runtimes: List[Any] = []
        with self._lock:
            reused = list(self._slots)
            owned_endpoints = {
                s.runtime.endpoint for s in reused if s.runtime is not None and s.runtime.endpoint
            }
            need_new = max(0, target_count - len(reused))
        if need_new > 0 and self._auth.status(probe_email=False).get("signed_in"):
            try:
                adopted_runtimes = list(
                    client.find_reusable_runtimes(
                        preferred_accelerators=candidates,
                        exclude_endpoints=owned_endpoints,
                        require_match=(str(accelerator or "auto").strip().lower() != "auto"),
                    )
                )
            except Exception:  # noqa: BLE001
                adopted_runtimes = []

        adopted_endpoints: set[str] = set()
        with self._lock:
            reused = list(self._slots)
            existing_ids = {s.slot_id for s in reused}
            idx = 1
            while len(reused) + len(new_slots) < target_count:
                sid = f"colab-{idx}"
                idx += 1
                if sid in existing_ids:
                    continue
                rt = adopted_runtimes.pop(0) if adopted_runtimes else None
                slot_acc = (rt.accelerator if rt is not None and rt.accelerator else resolved_acc)
                slot_shape = (rt.shape if rt is not None and rt.shape else shape)
                slot = ColabWorkerSlot(
                    sid,
                    client,
                    model_variant=model_variant,
                    accelerator=slot_acc,
                    fallback_accelerators=fallback_accs,
                    shape=slot_shape,
                    git_url=git_url,
                    startup_timeout=startup_timeout,
                    request_timeout=request_timeout,
                    log=log,
                )
                if rt is not None:
                    slot.runtime = rt
                    slot.gpu_name = slot_acc
                    adopted_endpoints.add(rt.endpoint)
                    log(
                        f"[{sid}] 检测到远端已有活跃 Colab 实例"
                        f"（{rt.endpoint[:10]} / {slot_acc}），直接复用接管（无需重新申请）"
                    )
                self._slots.append(slot)
                new_slots.append(slot)
            if adopted_endpoints and self._remote_assignments:
                self._remote_assignments = [
                    item
                    for item in self._remote_assignments
                    if str(item.get("endpoint") or "").strip() not in adopted_endpoints
                ]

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
                with self._lock:
                    self._sync_cached_account_assignments_locked()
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
                    with self._lock:
                        if slot in self._slots:
                            self._slots.remove(slot)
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
                with self._lock:
                    if slot in self._slots:
                        self._slots.remove(slot)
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

    def has_active_slots(self) -> bool:
        with self._lock:
            return bool(self._slots)

    def release_all(
        self,
        *,
        log: Optional[Callable[[str], None]] = None,
        reason: str = "手动释放",
        fast: bool = False,
        timeout: float = 20.0,
    ) -> int:
        with self._lock:
            self._cancel_idle_timer_locked()
            slots = list(self._slots)
            self._slots = []
            self._config_signature = None
            self._remote_assignments = []
            self._sync_cached_account_assignments_locked(0)
        return _release_slots(slots, log=log, reason=reason, fast=fast, timeout=timeout)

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


def _release_one_slot(slot: ColabWorkerSlot, *, fast: bool, timeout: float) -> None:
    try:
        if fast or timeout != 20.0:
            try:
                slot.release(timeout=timeout, fast=fast)
            except TypeError:
                slot.release()
        else:
            slot.release()
    except Exception:
        pass


def _release_slots(
    slots: List[ColabWorkerSlot],
    *,
    log: Optional[Callable[[str], None]] = None,
    reason: str = "手动释放",
    fast: bool = False,
    timeout: float = 20.0,
) -> int:
    released = sum(1 for slot in slots if slot.runtime is not None)
    if len(slots) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(slots)) as executor:
            futures = [
                executor.submit(_release_one_slot, slot, fast=fast, timeout=timeout)
                for slot in slots
            ]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    pass
    elif len(slots) == 1:
        _release_one_slot(slots[0], fast=fast, timeout=timeout)
    if log and released:
        log(f"已释放 {released} 个 Colab 实例（{reason}）")
    return released


_GLOBAL_POOL: Optional[ColabRuntimePool] = None
_GLOBAL_POOL_LOCK = threading.Lock()


def has_colab_pool() -> bool:
    return _GLOBAL_POOL is not None


def get_colab_pool() -> ColabRuntimePool:
    global _GLOBAL_POOL
    with _GLOBAL_POOL_LOCK:
        if _GLOBAL_POOL is None:
            _GLOBAL_POOL = ColabRuntimePool()
        return _GLOBAL_POOL
