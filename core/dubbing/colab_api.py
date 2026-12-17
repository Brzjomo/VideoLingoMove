"""Windows-native Google Colab REST + Jupyter Kernel WebSocket client."""

from __future__ import annotations

import base64
import json
import re
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import quote, urlparse

import requests

from .colab_auth import (
    ColabAuthError,
    ColabAuthManager,
    build_colab_ssl_context,
    build_requests_session,
    parse_websocket_proxy,
)

COLAB_DOMAIN = "https://colab.research.google.com"
COLAB_PA_API = "https://colab.pa.googleapis.com"
COLAB_PUBLIC_API = "https://colaboratory.googleapis.com"
TUN_ENDPOINT = "/tun/m"
XSSI_PREFIX = ")]}'\n"
CLIENT_AGENT = "colab-cli"

#: GPU 规格静态元数据：围绕 RTX 3080 20GB 等效推理算力进行排序。
GPU_CATALOG: Dict[str, Dict[str, Any]] = {
    "L4": {
        "label": "NVIDIA L4 (24GB)",
        "vram_gb": 24,
        "rtx3080_rank": 1,
        "supports_tiny": True,
        "approx_cu_rate": 2.73,
        "note": "默认推荐（最接近 RTX 3080 20GB 算力，24GB 显存支持 0.5b/tiny）",
    },
    "G4": {
        "label": "NVIDIA G4 (24GB+)",
        "vram_gb": 24,
        "rtx3080_rank": 2,
        "supports_tiny": True,
        "approx_cu_rate": 2.2,
        "note": "高性价比中高端 GPU，支持 0.5b/tiny",
    },
    "A10G": {
        "label": "NVIDIA A10G (24GB)",
        "vram_gb": 24,
        "rtx3080_rank": 3,
        "supports_tiny": True,
        "approx_cu_rate": 2.5,
        "note": "24GB 显存，性能接近 RTX 3080/3090",
    },
    "V100": {
        "label": "NVIDIA V100 (16GB)",
        "vram_gb": 16,
        "rtx3080_rank": 4,
        "supports_tiny": False,
        "approx_cu_rate": 5.0,
        "note": "16GB 显存，适合 0.5b（tiny 显存略紧）",
    },
    "T4": {
        "label": "NVIDIA T4 (16GB)",
        "vram_gb": 16,
        "rtx3080_rank": 5,
        "supports_tiny": False,
        "approx_cu_rate": 1.1,
        "note": "入门省算力（16GB 显存，仅推荐 0.5b）",
    },
    "A100": {
        "label": "NVIDIA A100 (40GB/80GB)",
        "vram_gb": 40,
        "rtx3080_rank": 6,
        "supports_tiny": True,
        "approx_cu_rate": 6.8,
        "note": "高性能大显存（速度极快，单位时间消耗较多计算单元）",
    },
    "H100": {
        "label": "NVIDIA H100 (80GB)",
        "vram_gb": 80,
        "rtx3080_rank": 7,
        "supports_tiny": True,
        "approx_cu_rate": 13.0,
        "note": "旗舰算力（极快但计算单元消耗最高）",
    },
}

DEFAULT_ELIGIBLE_FALLBACK = ("T4", "L4", "A100")
HIGH_MEM_ONLY_ACCELERATORS = frozenset({"L4", "G4", "V5E1", "V6E1"})


_PROXY_TOKEN_RE = re.compile(r"(colab-runtime-proxy-token=)[^&\s'\"]+")


def _sanitize_error_text(exc_or_text: Any) -> str:
    return _PROXY_TOKEN_RE.sub(r"\1***", str(exc_or_text))


def _ssl_proxy_hint(exc: BaseException) -> str:
    msg = str(exc)
    if (
        isinstance(exc, requests.exceptions.SSLError)
        or "UNEXPECTED_EOF_WHILE_READING" in msg
        or "SSLEOFError" in msg
        or "EOF occurred in violation of protocol" in msg
    ):
        return (
            "（提示：*.prod.r.colab.dev 与 colab.research.google.com 域名不同，"
            "若使用 Clash/v2rayN 规则模式，请确认已将 DOMAIN-SUFFIX,colab.dev 加入代理规则且勿直连，"
            "或在 Colab 设置中填写可用代理地址）"
        )
    return ""


def _decode_jupyter_ws_message(raw: Any) -> Optional[Dict[str, Any]]:
    """Decode a Jupyter WebSocket frame (JSON text or legacy binary wire format)."""
    try:
        if isinstance(raw, str):
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        if isinstance(raw, (bytes, bytearray, memoryview)):
            buf = bytes(raw)
            if buf.lstrip().startswith(b"{"):
                parsed = json.loads(buf.decode("utf-8", errors="replace"))
                return parsed if isinstance(parsed, dict) else None
            if len(buf) < 4:
                return None
            nbufs = struct.unpack("!I", buf[:4])[0]
            if nbufs < 4 or len(buf) < 4 * (1 + nbufs):
                return None
            offsets = list(struct.unpack(f"!{nbufs}I", buf[4 : 4 * (1 + nbufs)])) + [len(buf)]
            if any(offsets[i] > offsets[i + 1] or offsets[i + 1] > len(buf) for i in range(4)):
                return None
            header = json.loads(buf[offsets[0]:offsets[1]].decode("utf-8", errors="replace"))
            parent_header = json.loads(buf[offsets[1]:offsets[2]].decode("utf-8", errors="replace"))
            metadata = json.loads(buf[offsets[2]:offsets[3]].decode("utf-8", errors="replace"))
            content = json.loads(buf[offsets[3]:offsets[4]].decode("utf-8", errors="replace"))
            return {
                "header": header if isinstance(header, dict) else {},
                "parent_header": parent_header if isinstance(parent_header, dict) else {},
                "metadata": metadata if isinstance(metadata, dict) else {},
                "content": content if isinstance(content, dict) else {},
            }
    except (struct.error, ValueError, UnicodeDecodeError):
        return None
    return None


class ColabApiError(RuntimeError):
    """Raised when Colab control-plane or Jupyter HTTP/WebSocket calls fail."""

    def __init__(self, message: str, *, status_code: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class ColabTooManyAssignmentsError(ColabApiError):
    """Raised when Colab rejects allocation due to active session limit (HTTP 412)."""


class ColabSessionLostError(ColabApiError):
    """Raised when runtime proxy returns 401/404 or kernel is dead/disconnected."""


class ColabWsDisconnectedError(ColabSessionLostError):
    """Raised when a Kernel WebSocket drops at the transport/socket layer while the VM/kernel may still be alive."""


@dataclass(frozen=True)
class ColabGpuSpec:
    name: str
    label: str
    vram_gb: int
    rtx3080_rank: int
    eligible: bool
    supports_tiny: bool
    approx_cu_rate: float
    note: str = ""


@dataclass
class ColabAccountInfo:
    email: str = ""
    subscription_tier: str = "UNKNOWN"
    current_balance: Optional[float] = None
    consumption_rate_hourly: float = 0.0
    active_assignments: int = 0
    eligible_gpus: List[str] = field(default_factory=list)
    ineligible_gpus: List[str] = field(default_factory=list)
    eligible_tpus: List[str] = field(default_factory=list)
    specs: List[ColabGpuSpec] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ColabRuntime:
    runtime_id: str
    endpoint: str
    nbh: str
    accelerator: str
    shape: str
    variant: str
    proxy_url: str
    proxy_token: str
    token_expires_at: float
    created_at: float = field(default_factory=time.time)
    kernel_id: str = ""


@dataclass
class ExecResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    text_result: str = ""
    error_name: str = ""
    error_value: str = ""
    traceback: List[str] = field(default_factory=list)


@dataclass
class _KernelWsChannel:
    ws: Any = None
    session_id: str = ""
    kernel_id: str = ""
    proxy_token: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)
    retire_after_use: bool = False


def _ws_is_usable(ws: Any) -> bool:
    if ws is None or not getattr(ws, "connected", True):
        return False
    sock = getattr(ws, "sock", None)
    if sock is not None and callable(getattr(sock, "fileno", None)):
        try:
            if sock.fileno() < 0:
                return False
        except Exception:
            return False
    return True


class _PreFrameWsDisconnect(Exception):
    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


def uuid_to_web_safe_base64(uuid_val: uuid.UUID) -> str:
    transformed = str(uuid_val).replace("-", "_")
    padding = "." * max(0, 44 - len(transformed))
    return transformed + padding


def strip_xssi_prefix(text: str) -> str:
    if text.startswith(XSSI_PREFIX):
        return text[len(XSSI_PREFIX):]
    if text.startswith(")]}'"):
        return text[4:].lstrip("\r\n")
    return text


def _normalize_gpu_list(values: Iterable[Any]) -> List[str]:
    seen = set()
    items: List[str] = []
    for raw in values or ():
        if isinstance(raw, dict):
            name = str(raw.get("accelerator") or raw.get("name") or "").strip().upper()
        else:
            name = str(raw or "").strip().upper()
        if not name or name in ("NONE", "CPU") or name in seen:
            continue
        seen.add(name)
        items.append(name)
    return items


def build_gpu_specs(
    eligible_gpus: Iterable[str],
    ineligible_gpus: Iterable[str] = (),
    model_variant: str = "0.5b",
) -> List[ColabGpuSpec]:
    """Build GPU spec list sorted by RTX 3080 equivalence and availability."""
    eligible = _normalize_gpu_list(eligible_gpus)
    ineligible = [g for g in _normalize_gpu_list(ineligible_gpus) if g not in eligible]
    all_names = list(dict.fromkeys([*eligible, *ineligible, *GPU_CATALOG.keys()]))
    specs: List[ColabGpuSpec] = []
    for name in all_names:
        meta = GPU_CATALOG.get(name, {})
        vram = int(meta.get("vram_gb", 16))
        supports_tiny = bool(meta.get("supports_tiny", vram >= 20))
        note = str(meta.get("note", ""))
        if str(model_variant).lower() == "tiny" and not supports_tiny:
            note = (note + "；" if note else "") + "tiny 权重建议 24GB+ 显存"
        specs.append(
            ColabGpuSpec(
                name=name,
                label=str(meta.get("label", f"NVIDIA {name}")),
                vram_gb=vram,
                rtx3080_rank=int(meta.get("rtx3080_rank", 99)),
                eligible=name in eligible,
                supports_tiny=supports_tiny,
                approx_cu_rate=float(meta.get("approx_cu_rate", 0.0)),
                note=note,
            )
        )
    specs.sort(key=lambda s: (0 if s.eligible else 1, s.rtx3080_rank, s.name))
    return specs


def _summarize_error_body(body: str, limit: int = 120) -> str:
    text = re.sub(r"<[^>]+>", " ", str(body or ""))
    text = " ".join(text.split()).strip()
    if not text:
        return ""
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def ordered_accelerators(
    eligible_gpus: Iterable[str],
    model_variant: str = "0.5b",
) -> List[str]:
    """Order eligible GPUs by RTX 3080 equivalence and cost efficiency."""
    eligible = _normalize_gpu_list(eligible_gpus)
    variant = str(model_variant or "0.5b").strip().lower()
    if not eligible:
        return ["L4"] if variant == "tiny" else ["T4"]
    if variant == "tiny":
        preference = ["L4", "G4", "A10G", "A100", "H100", "V100", "T4"]
    else:
        preference = ["L4", "G4", "A10G", "V100", "T4", "A100", "H100"]
    ordered = [candidate for candidate in preference if candidate in eligible]
    for candidate in eligible:
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def choose_default_accelerator(
    eligible_gpus: Iterable[str],
    model_variant: str = "0.5b",
) -> str:
    """Pick the eligible GPU closest to local RTX 3080 20GB compute & cost efficiency."""
    return ordered_accelerators(eligible_gpus, model_variant=model_variant)[0]


def format_subscription_tier(tier: str) -> str:
    mapping = {
        "SUBSCRIPTION_TIER_FREE": "免费版 (Free)",
        "SUBSCRIPTION_TIER_PRO": "Colab Pro",
        "SUBSCRIPTION_TIER_PRO_PLUS": "Colab Pro+",
        "FREE": "免费版 (Free)",
        "PRO": "Colab Pro",
        "PRO_PLUS": "Colab Pro+",
    }
    key = str(tier or "").strip().upper()
    return mapping.get(key, tier or "未知")


class ColabClient:
    """High-level client wrapping Colab Tunnel/Control APIs and Jupyter execution."""

    def __init__(
        self,
        auth: ColabAuthManager,
        *,
        proxy: str = "",
        timeout: float = 30.0,
    ):
        self.auth = auth
        self.proxy = str(proxy or "").strip()
        self.timeout = float(timeout or 30.0)
        self._lock = threading.RLock()
        self._thread_local = threading.local()
        self._session_epoch: int = 0
        self._ws_channels: Dict[str, _KernelWsChannel] = {}
        self._ws_lock = threading.Lock()
        self._token_locks: Dict[str, threading.Lock] = {}
        self._files_endpoint_unsupported: set[str] = set()

    def set_proxy(self, proxy: str) -> None:
        with self._lock:
            self.proxy = str(proxy or "").strip()
            self._session_epoch += 1
        self.auth.configure(proxy=self.proxy)

    def _session(self) -> requests.Session:
        with self._lock:
            proxy_str = self.proxy or self.auth.proxy
            epoch = self._session_epoch
        cached = getattr(self._thread_local, "session_entry", None)
        if cached is not None and cached[0] == epoch and cached[1] == proxy_str:
            return cached[2]
        if cached is not None:
            close_fn = getattr(cached[2], "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        sess = build_requests_session(proxy_str)
        self._thread_local.session_entry = (epoch, proxy_str, sess)
        return sess

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        data: Any = None,
        json_body: Any = None,
        timeout: Optional[float] = None,
        retry_auth: bool = True,
    ) -> Any:
        parsed = urlparse(url)
        req_params = dict(params or {})
        if parsed.hostname == urlparse(COLAB_DOMAIN).hostname:
            req_params.setdefault("authuser", "0")

        token = self.auth.get_access_token()
        req_headers = {
            "Accept": "application/json",
            "X-Colab-Client-Agent": CLIENT_AGENT,
            "Authorization": f"Bearer {token}",
        }
        if headers:
            req_headers.update(headers)

        req_data = data
        if method.upper() == "POST" and req_data is None and json_body is None:
            req_data = b"{}"

        session = self._session()
        delays = (1.0, 2.5)
        resp = None
        for attempt in range(3):
            try:
                resp = session.request(
                    method,
                    url,
                    headers=req_headers,
                    params=req_params,
                    data=req_data,
                    json=json_body,
                    timeout=timeout or self.timeout,
                )
                break
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as exc:
                if attempt >= 2:
                    raise ColabApiError(
                        f"连接 Colab 失败（请检查网络或代理设置）：{_sanitize_error_text(exc)}{_ssl_proxy_hint(exc)}"
                    ) from exc
                time.sleep(delays[attempt])
            except requests.RequestException as exc:
                raise ColabApiError(
                    f"连接 Colab 失败（请检查网络或代理设置）：{_sanitize_error_text(exc)}"
                ) from exc

        assert resp is not None
        if resp.status_code == 401 and retry_auth:
            token = self.auth.get_access_token(force_refresh=True)
            req_headers["Authorization"] = f"Bearer {token}"
            try:
                resp = session.request(
                    method,
                    url,
                    headers=req_headers,
                    params=req_params,
                    data=req_data,
                    json=json_body,
                    timeout=timeout or self.timeout,
                )
            except requests.RequestException as exc:
                raise ColabApiError(
                    f"连接 Colab 失败：{_sanitize_error_text(exc)}{_ssl_proxy_hint(exc)}"
                ) from exc

        if not resp.ok:
            if resp.status_code == 412:
                raise ColabTooManyAssignmentsError(
                    "Colab 活跃实例数量已达上限或当前硬件暂不可用（HTTP 412），"
                    "请先释放旧实例或减少并发实例数。",
                    status_code=412,
                    body=resp.text,
                )
            raise ColabApiError(
                f"Colab API 请求失败（HTTP {resp.status_code} {resp.reason}）：{resp.text[:300]}",
                status_code=resp.status_code,
                body=resp.text,
            )

        text = strip_xssi_prefix(resp.text or "").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {"raw": text}

    # ------------------------------------------------------------------ Account & Specs

    def get_ccu_info(self) -> Dict[str, Any]:
        url = f"{COLAB_DOMAIN}{TUN_ENDPOINT}/ccu-info"
        data = self._request_json(url)
        return data if isinstance(data, dict) else {}

    def get_user_info(self) -> Dict[str, Any]:
        url = f"{COLAB_PA_API}/v1/user-info"
        try:
            data = self._request_json(url)
            if isinstance(data, dict) and data:
                return data
        except ColabApiError:
            pass
        # Fallback to public Colaboratory v1beta API if colab.pa is denied for this credential.
        merged: Dict[str, Any] = {}
        try:
            sub = self._request_json(f"{COLAB_PUBLIC_API}/v1beta/subscription")
            if isinstance(sub, dict) and sub.get("tier"):
                merged["subscriptionTier"] = sub["tier"]
        except ColabApiError:
            pass
        try:
            specs = self._request_json(f"{COLAB_PUBLIC_API}/v1beta/runtimespecs")
            if isinstance(specs, dict):
                eligible: List[str] = []
                ineligible: List[str] = []
                tpus: List[str] = []
                for item in specs.get("runtimeSpecs") or []:
                    key = item.get("key") or {}
                    variant = str(key.get("variant") or "")
                    acc = str(key.get("accelerator") or "").upper()
                    if not acc or acc == "NONE":
                        continue
                    if "TPU" in variant:
                        if item.get("eligible"):
                            tpus.append(acc)
                    elif "GPU" in variant:
                        if item.get("eligible"):
                            eligible.append(acc)
                        else:
                            ineligible.append(acc)
                merged["eligibleGpus"] = eligible
                merged["ineligibleGpus"] = ineligible
                merged["eligibleTpus"] = tpus
        except ColabApiError:
            pass
        return merged

    def get_account_info(self, *, model_variant: str = "0.5b") -> ColabAccountInfo:
        """Query balance (CCU), subscription tier, and eligible GPU specs."""
        ccu = self.get_ccu_info()
        user_info = self.get_user_info()
        auth_state = self.auth.status(probe_email=True)

        balance = ccu.get("currentBalance")
        if balance is None:
            balance = user_info.get("paidComputeUnitsBalance")
        try:
            balance_val = float(balance) if balance is not None else None
        except (TypeError, ValueError):
            balance_val = None

        try:
            rate = float(ccu.get("consumptionRateHourly", 0.0) or 0.0)
        except (TypeError, ValueError):
            rate = 0.0
        try:
            assignments_count = int(ccu.get("assignmentsCount", 0) or 0)
        except (TypeError, ValueError):
            assignments_count = 0

        eligible_gpus = _normalize_gpu_list(
            user_info.get("eligibleGpus")
            or ccu.get("eligibleGpus")
            or user_info.get("eligibleAccelerators")
            or []
        )
        ineligible_gpus = _normalize_gpu_list(
            user_info.get("ineligibleGpus") or ccu.get("ineligibleGpus") or []
        )
        eligible_tpus = _normalize_gpu_list(
            user_info.get("eligibleTpus") or ccu.get("eligibleTpus") or []
        )
        tier = str(user_info.get("subscriptionTier") or ccu.get("subscriptionTier") or "")
        if not eligible_gpus and balance_val is not None and balance_val > 0:
            eligible_gpus = list(DEFAULT_ELIGIBLE_FALLBACK)
        elif not eligible_gpus:
            eligible_gpus = ["T4"]

        specs = build_gpu_specs(eligible_gpus, ineligible_gpus, model_variant=model_variant)
        return ColabAccountInfo(
            email=str(auth_state.get("email") or ""),
            subscription_tier=format_subscription_tier(tier),
            current_balance=balance_val,
            consumption_rate_hourly=rate,
            active_assignments=assignments_count,
            eligible_gpus=eligible_gpus,
            ineligible_gpus=ineligible_gpus,
            eligible_tpus=eligible_tpus,
            specs=specs,
            raw={"ccu": ccu, "user_info": user_info},
        )

    # ------------------------------------------------------------------ Runtime lifecycle

    def list_assignments(self) -> List[Dict[str, Any]]:
        url = f"{COLAB_DOMAIN}{TUN_ENDPOINT}/assignments"
        data = self._request_json(url)
        items = data.get("assignments") if isinstance(data, dict) else None
        return list(items or [])

    @staticmethod
    def runtime_from_assignment(item: Dict[str, Any]) -> Optional[ColabRuntime]:
        if not isinstance(item, dict):
            return None
        endpoint = str(item.get("endpoint") or "").strip()
        proxy_info = item.get("runtimeProxyInfo") or {}
        if not isinstance(proxy_info, dict):
            return None
        proxy_url = str(proxy_info.get("url") or "").strip().rstrip("/")
        proxy_token = str(proxy_info.get("token") or "").strip()
        if not endpoint or not proxy_url or not proxy_token:
            return None
        try:
            expires_in = int(proxy_info.get("tokenExpiresInSeconds") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        acc = str(item.get("accelerator") or "").strip().upper()
        variant_raw = str(item.get("variant") or "").strip().upper()
        if variant_raw:
            variant = variant_raw
        elif acc and acc not in ("NONE", "CPU"):
            variant = "GPU"
        else:
            variant = "DEFAULT"
        shape_raw = str(item.get("machineShape") or item.get("shape") or "").strip().lower()
        shape = "highmem" if ("high" in shape_raw or shape_raw == "hm") else "standard"
        nbh = str(item.get("nbh") or "")
        return ColabRuntime(
            runtime_id=endpoint[:12],
            endpoint=endpoint,
            nbh=nbh,
            accelerator=acc or "GPU",
            shape=shape,
            variant=variant,
            proxy_url=proxy_url,
            proxy_token=proxy_token,
            token_expires_at=time.time() + max(60, expires_in),
        )

    def find_reusable_runtimes(
        self,
        *,
        preferred_accelerators: Iterable[str] = (),
        exclude_endpoints: Iterable[str] = (),
        require_match: bool = False,
    ) -> List[ColabRuntime]:
        """Discover existing active Colab GPU runtimes on the user's account for adoption."""
        preferred = [
            str(acc).strip().upper()
            for acc in (preferred_accelerators or ())
            if str(acc).strip()
        ]
        excluded = {str(ep).strip() for ep in (exclude_endpoints or ()) if str(ep).strip()}
        candidates: List[tuple[int, int, ColabRuntime]] = []
        for idx, item in enumerate(self.list_assignments()):
            rt = self.runtime_from_assignment(item)
            if rt is None or rt.endpoint in excluded:
                continue
            acc = rt.accelerator.upper()
            if acc in ("", "NONE", "CPU") and rt.variant != "GPU":
                continue
            if acc in ("NONE", "CPU"):
                continue
            if require_match and preferred and acc not in preferred:
                continue
            rank = preferred.index(acc) if acc in preferred else len(preferred)
            candidates.append((rank, idx, rt))
        candidates.sort(key=lambda entry: (entry[0], entry[1]))
        return [entry[2] for entry in candidates]

    def assign_runtime(
        self,
        accelerator: str = "L4",
        shape: str = "standard",
        *,
        variant: str = "GPU",
        nbh: Optional[str] = None,
        retries: int = 3,
        backoff: float = 8.0,
    ) -> ColabRuntime:
        """Allocate a new Colab VM runtime with a unique ``nbh`` for multi-instance safety."""
        acc = str(accelerator or "L4").strip().upper()
        if acc in ("NONE", "CPU"):
            variant = "DEFAULT"
            acc = "NONE"
        shape_norm = str(shape or "standard").strip().lower()
        params: Dict[str, str] = {
            "nbh": nbh or uuid_to_web_safe_base64(uuid.uuid4()),
        }
        if variant and variant != "DEFAULT":
            params["variant"] = variant
        if acc and acc != "NONE":
            params["accelerator"] = acc
        if shape_norm in ("highmem", "high_ram", "hm") and acc not in HIGH_MEM_ONLY_ACCELERATORS:
            params["shape"] = "hm"
            shape_label = "highmem"
        else:
            shape_label = "standard"

        assign_url = f"{COLAB_DOMAIN}{TUN_ENDPOINT}/assign"
        first = self._request_json(assign_url, method="GET", params=params, timeout=60.0)
        if isinstance(first, dict) and "runtimeProxyInfo" in first:
            return self._runtime_from_payload(first, params["nbh"], acc, shape_label, variant)

        xsrf_token = str((first or {}).get("token") or "")
        if not xsrf_token:
            raise ColabApiError(f"Colab 分配响应缺少 XSRF token：{first}")

        last_err: Optional[ColabApiError] = None
        for attempt in range(max(1, retries + 1)):
            try:
                res = self._request_json(
                    assign_url,
                    method="POST",
                    params=params,
                    headers={"X-Goog-Colab-Token": xsrf_token},
                    timeout=120.0,
                )
                return self._runtime_from_payload(res, params["nbh"], acc, shape_label, variant)
            except ColabTooManyAssignmentsError:
                raise
            except ColabApiError as exc:
                last_err = exc
                if exc.status_code == 400 and acc != "NONE":
                    raise ColabApiError(
                        f"当前账号无权申请算力规格 {acc}（HTTP 400），请更换其它可用 GPU。",
                        status_code=400,
                        body=exc.body,
                    ) from exc
                if exc.status_code not in (502, 503, 504) or attempt >= retries:
                    if exc.status_code in (502, 503, 504):
                        snippet = _summarize_error_body(exc.body)
                        extra = f"（返回：{snippet}）" if snippet else ""
                        raise ColabApiError(
                            f"Colab 暂无法分配 {acc} 实例（HTTP {exc.status_code}）："
                            "可能是该型号算力暂时紧张，或首次使用需先在浏览器打开 colab.research.google.com 同意服务条款。"
                            f"{extra}",
                            status_code=exc.status_code,
                            body=exc.body,
                        ) from exc
                    raise
                delay = backoff * (2 ** attempt)
                time.sleep(delay)
                reconcile = self._request_json(assign_url, method="GET", params=params, timeout=60.0)
                if isinstance(reconcile, dict) and "runtimeProxyInfo" in reconcile:
                    return self._runtime_from_payload(reconcile, params["nbh"], acc, shape_label, variant)
                xsrf_token = str((reconcile or {}).get("token") or xsrf_token)

        assert last_err is not None
        raise last_err

    @staticmethod
    def _runtime_from_payload(
        payload: Dict[str, Any],
        nbh: str,
        accelerator: str,
        shape: str,
        variant: str,
    ) -> ColabRuntime:
        proxy_info = payload.get("runtimeProxyInfo") or {}
        endpoint = str(payload.get("endpoint") or "")
        proxy_url = str(proxy_info.get("url") or "").rstrip("/")
        proxy_token = str(proxy_info.get("token") or "")
        expires_in = int(proxy_info.get("tokenExpiresInSeconds") or 3600)
        if not endpoint or not proxy_url or not proxy_token:
            raise ColabApiError(f"Colab 运行时返回信息不完整：{payload}")
        acc_actual = str(payload.get("accelerator") or accelerator)
        return ColabRuntime(
            runtime_id=endpoint[:12],
            endpoint=endpoint,
            nbh=nbh,
            accelerator=acc_actual,
            shape=shape,
            variant=variant,
            proxy_url=proxy_url,
            proxy_token=proxy_token,
            token_expires_at=time.time() + max(60, expires_in),
        )

    def _get_token_lock(self, runtime: ColabRuntime) -> threading.Lock:
        key = self._runtime_key(runtime)
        with self._lock:
            lock = self._token_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._token_locks[key] = lock
            return lock

    def _refresh_runtime_token_locked(self, runtime: ColabRuntime) -> ColabRuntime:
        """Refresh the ~1h runtime proxy token via ``/tun/m/assignments``."""
        assignments = self.list_assignments()
        for item in assignments:
            if str(item.get("endpoint") or "") == runtime.endpoint:
                proxy_info = item.get("runtimeProxyInfo") or {}
                token = str(proxy_info.get("token") or "")
                url = str(proxy_info.get("url") or runtime.proxy_url).rstrip("/")
                expires_in = int(proxy_info.get("tokenExpiresInSeconds") or 3600)
                if token:
                    token_changed = (token != runtime.proxy_token) or (url != runtime.proxy_url)
                    runtime.proxy_token = token
                    runtime.proxy_url = url
                    runtime.token_expires_at = time.time() + max(60, expires_in)
                    if token_changed:
                        self.close_kernel_channel(runtime, force=False)
                    return runtime
        raise ColabSessionLostError(
            f"Colab 实例 {runtime.endpoint} 已在远端释放或不存在",
            status_code=404,
        )

    def refresh_runtime_token(self, runtime: ColabRuntime) -> ColabRuntime:
        """Refresh the ~1h runtime proxy token via ``/tun/m/assignments``."""
        with self._get_token_lock(runtime):
            return self._refresh_runtime_token_locked(runtime)

    def ensure_fresh_token(self, runtime: ColabRuntime, *, margin_seconds: float = 300.0) -> None:
        if time.time() < runtime.token_expires_at - margin_seconds:
            return
        with self._get_token_lock(runtime):
            if time.time() >= runtime.token_expires_at - margin_seconds:
                self._refresh_runtime_token_locked(runtime)

    def keep_alive(self, runtime: ColabRuntime) -> None:
        """Ping Colab tunnel keep-alive and Jupyter proxy so the VM stays active."""
        self.ensure_fresh_token(runtime)
        url = f"{COLAB_DOMAIN}{TUN_ENDPOINT}/{runtime.endpoint}/keep-alive/"
        try:
            self._request_json(
                url,
                headers={"X-Colab-Tunnel": "Google"},
                timeout=15.0,
            )
            return
        except ColabApiError:
            pass
        # Fallback: touch Jupyter /api/status through runtime proxy
        self._proxy_request(runtime, "GET", "/api/status", timeout=15.0)

    def unassign_runtime(
        self,
        runtime_or_endpoint: ColabRuntime | str,
        *,
        timeout: float = 20.0,
        skip_delete_kernel: bool = False,
    ) -> None:
        """Release a Colab VM immediately so compute units stop burning."""
        endpoint = (
            runtime_or_endpoint.endpoint
            if isinstance(runtime_or_endpoint, ColabRuntime)
            else str(runtime_or_endpoint)
        )
        if not endpoint:
            return
        self._files_endpoint_unsupported.discard(endpoint)
        if isinstance(runtime_or_endpoint, ColabRuntime):
            self.close_kernel_channel(runtime_or_endpoint)
            if not skip_delete_kernel and runtime_or_endpoint.kernel_id:
                try:
                    self.delete_kernel(
                        runtime_or_endpoint,
                        runtime_or_endpoint.kernel_id,
                        timeout=min(timeout, 5.0),
                    )
                except Exception:
                    pass
                runtime_or_endpoint.kernel_id = ""
        url = f"{COLAB_DOMAIN}{TUN_ENDPOINT}/unassign/{endpoint}"
        try:
            first = self._request_json(url, method="GET", timeout=timeout)
        except ColabApiError as exc:
            if exc.status_code == 404:
                return
            raise
        token = str((first or {}).get("token") or "")
        if not token:
            return
        self._request_json(
            url,
            method="POST",
            headers={"X-Goog-Colab-Token": token},
            timeout=timeout,
        )

    # ------------------------------------------------------------------ Jupyter Proxy HTTP

    def _proxy_request(
        self,
        runtime: ColabRuntime,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        timeout: float = 120.0,
        retry_token: bool = True,
        retries: int = 3,
        retry_backoff: float = 1.5,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> requests.Response:
        self.ensure_fresh_token(runtime)
        url = f"{runtime.proxy_url.rstrip('/')}/{path.lstrip('/')}"
        req_params = {"authuser": "0", "colab-runtime-proxy-token": runtime.proxy_token}
        if params:
            req_params.update(params)
        headers = {
            "X-Colab-Client-Agent": CLIENT_AGENT,
            "X-Colab-Runtime-Proxy-Token": runtime.proxy_token,
        }
        max_attempts = max(1, int(retries) + 1)
        transient_attempt = 0
        session = self._session()
        while True:
            if cancel_check is not None:
                cancel_check()
            try:
                resp = session.request(
                    method,
                    url,
                    params=req_params,
                    headers=headers,
                    json=json_body,
                    timeout=timeout,
                )
            except (
                requests.exceptions.SSLError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as exc:
                if transient_attempt + 1 < max_attempts:
                    delay = retry_backoff * (2 ** transient_attempt)
                    transient_attempt += 1
                    if cancel_check is not None:
                        cancel_check()
                    time.sleep(delay)
                    continue
                raise ColabApiError(
                    f"与 Colab 运行时通信失败：{_sanitize_error_text(exc)}{_ssl_proxy_hint(exc)}"
                ) from exc
            except requests.RequestException as exc:
                raise ColabApiError(
                    f"与 Colab 运行时通信失败：{_sanitize_error_text(exc)}{_ssl_proxy_hint(exc)}"
                ) from exc

            if resp.status_code in (401, 404) and retry_token:
                retry_token = False
                self.refresh_runtime_token(runtime)
                req_params["colab-runtime-proxy-token"] = runtime.proxy_token
                headers["X-Colab-Runtime-Proxy-Token"] = runtime.proxy_token
                continue

            if resp.status_code in (502, 503, 504) and transient_attempt + 1 < max_attempts:
                delay = retry_backoff * (2 ** transient_attempt)
                transient_attempt += 1
                if cancel_check is not None:
                    cancel_check()
                time.sleep(delay)
                continue

            if resp.status_code in (401, 404):
                raise ColabSessionLostError(
                    f"Colab 运行时连接已失效（HTTP {resp.status_code}）",
                    status_code=resp.status_code,
                    body=resp.text,
                )
            if not resp.ok:
                raise ColabApiError(
                    f"Colab Jupyter 请求失败（HTTP {resp.status_code}）：{resp.text[:300]}",
                    status_code=resp.status_code,
                    body=resp.text,
                )
            return resp

    def ensure_remote_dir(self, runtime: ColabRuntime, remote_dir: str) -> None:
        clean = str(remote_dir or "").strip("/")
        if not clean:
            return
        parts = clean.split("/")
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            quoted = quote(current, safe="/")
            try:
                self._proxy_request(runtime, "GET", f"/api/contents/{quoted}", params={"content": "0"}, timeout=30.0)
            except ColabSessionLostError:
                try:
                    self._proxy_request(
                        runtime,
                        "PUT",
                        f"/api/contents/{quoted}",
                        json_body={"type": "directory"},
                        timeout=30.0,
                    )
                except ColabApiError:
                    pass

    def upload_bytes(self, runtime: ColabRuntime, remote_path: str, data: bytes) -> None:
        clean = str(remote_path or "").strip("/")
        if "/" in clean:
            self.ensure_remote_dir(runtime, clean.rsplit("/", 1)[0])
        quoted = quote(clean, safe="/")
        payload = {
            "name": clean.rsplit("/", 1)[-1],
            "path": clean,
            "type": "file",
            "format": "base64",
            "content": base64.b64encode(data).decode("ascii"),
            "chunk": 1,
        }
        self._proxy_request(runtime, "PUT", f"/api/contents/{quoted}", json_body=payload, timeout=180.0)

    def download_bytes(self, runtime: ColabRuntime, remote_path: str) -> bytes:
        clean = str(remote_path or "").strip("/")
        quoted = quote(clean, safe="/")
        ep_key = runtime.endpoint or runtime.proxy_url
        if ep_key not in self._files_endpoint_unsupported:
            try:
                resp = self._proxy_request(
                    runtime,
                    "GET",
                    f"/files/{quoted}",
                    timeout=180.0,
                    retry_token=False,
                    retries=0,
                )
                return resp.content
            except ColabApiError as exc:
                if exc.status_code in (403, 404):
                    self._files_endpoint_unsupported.add(ep_key)
        resp = self._proxy_request(
            runtime, "GET", f"/api/contents/{quoted}", params={"content": "1"}, timeout=180.0
        )
        data = resp.json()
        fmt = data.get("format")
        content = data.get("content", "")
        if fmt == "base64":
            return base64.b64decode(content)
        return str(content).encode("utf-8")

    # ------------------------------------------------------------------ Jupyter Kernels & Execution

    @staticmethod
    def _decode_jupyter_ws_message(raw: Any) -> Optional[Dict[str, Any]]:
        return _decode_jupyter_ws_message(raw)

    def list_kernels(self, runtime: ColabRuntime) -> List[Dict[str, Any]]:
        resp = self._proxy_request(runtime, "GET", "/api/kernels", timeout=20.0, retries=1)
        data = resp.json()
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def create_kernel(
        self,
        runtime: ColabRuntime,
        name: str = "python3",
        *,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> str:
        resp = self._proxy_request(
            runtime,
            "POST",
            "/api/kernels",
            json_body={"name": name},
            timeout=60.0,
            retries=4,
            retry_backoff=2.0,
            cancel_check=cancel_check,
        )
        data = resp.json()
        kernel_id = str(data.get("id") or "")
        if not kernel_id:
            raise ColabApiError(f"创建 Colab Kernel 失败：{data}")
        runtime.kernel_id = kernel_id

        state = str(data.get("execution_state") or "").lower()
        if state == "starting":
            ready_deadline = time.monotonic() + 30.0
            while state == "starting" and time.monotonic() < ready_deadline:
                if cancel_check is not None:
                    cancel_check()
                time.sleep(0.5)
                if cancel_check is not None:
                    cancel_check()
                try:
                    info_resp = self._proxy_request(
                        runtime,
                        "GET",
                        f"/api/kernels/{quote(kernel_id)}",
                        timeout=15.0,
                        retries=0,
                        cancel_check=cancel_check,
                    )
                    info = info_resp.json()
                    if isinstance(info, dict):
                        state = str(info.get("execution_state") or "").lower()
                        if state and state != "starting":
                            break
                except Exception as exc:
                    if type(exc).__name__ == "StopTask":
                        raise
        return kernel_id

    @staticmethod
    def _runtime_key(runtime: ColabRuntime) -> str:
        return runtime.endpoint or runtime.proxy_url

    def close_kernel_channel(self, runtime: ColabRuntime, *, force: bool = True) -> None:
        key = self._runtime_key(runtime)
        ws_to_close = None
        locked_ch: Optional[_KernelWsChannel] = None
        with self._ws_lock:
            if force:
                ch = self._ws_channels.pop(key, None)
                if ch is not None:
                    ch.retire_after_use = True
                    ws_to_close = ch.ws
                    ch.ws = None
            else:
                ch = self._ws_channels.get(key)
                if ch is not None:
                    if ch.lock.acquire(blocking=False):
                        locked_ch = ch
                        self._ws_channels.pop(key, None)
                        ws_to_close = ch.ws
                        ch.ws = None
                        ch.retire_after_use = False
                    else:
                        ch.retire_after_use = True
        if locked_ch is not None:
            try:
                if ws_to_close is not None:
                    try:
                        ws_to_close.close()
                    except Exception:
                        pass
            finally:
                locked_ch.lock.release()
        elif ws_to_close is not None:
            try:
                ws_to_close.close()
            except Exception:
                pass

    def delete_kernel(self, runtime: ColabRuntime, kernel_id: str, *, timeout: float = 20.0) -> None:
        self.close_kernel_channel(runtime)
        if not kernel_id:
            return
        self._proxy_request(runtime, "DELETE", f"/api/kernels/{quote(kernel_id)}", timeout=timeout)

    def _open_kernel_ws(
        self,
        runtime: ColabRuntime,
        kid: str,
        *,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> tuple[Any, str]:
        import websocket

        session_id = uuid.uuid4().hex
        proxy_kwargs = parse_websocket_proxy(self.proxy or self.auth.proxy)
        sslopt = {"context": build_colab_ssl_context()}
        ws = None
        ws_delays = (1.5, 3.0)
        token_refreshed = False
        for attempt in range(3):
            if cancel_check is not None:
                cancel_check()
            parsed = urlparse(runtime.proxy_url)
            ws_scheme = "wss" if parsed.scheme == "https" else "ws"
            base_path = parsed.path.rstrip("/")
            ws_url = (
                f"{ws_scheme}://{parsed.netloc}{base_path}/api/kernels/{quote(kid)}/channels"
                f"?session_id={quote(session_id)}"
                f"&authuser=0"
                f"&colab-runtime-proxy-token={quote(runtime.proxy_token)}"
            )
            headers = [
                f"X-Colab-Client-Agent: {CLIENT_AGENT}",
                f"X-Colab-Runtime-Proxy-Token: {runtime.proxy_token}",
            ]
            try:
                ws = websocket.create_connection(
                    ws_url,
                    header=headers,
                    timeout=30.0,
                    sslopt=sslopt,
                    **proxy_kwargs,
                )
                break
            except Exception as exc:
                msg = str(exc)
                if "401" in msg and not token_refreshed:
                    token_refreshed = True
                    self.refresh_runtime_token(runtime)
                    continue
                if "401" in msg or "404" in msg:
                    raise ColabSessionLostError(
                        f"Kernel WebSocket 握手失败：{_sanitize_error_text(exc)}",
                        status_code=404,
                    ) from exc
                if attempt < 2:
                    if cancel_check is not None:
                        cancel_check()
                    time.sleep(ws_delays[attempt])
                    continue
                raise ColabApiError(
                    f"连接 Colab Kernel WebSocket 失败：{_sanitize_error_text(exc)}{_ssl_proxy_hint(exc)}"
                ) from exc
        assert ws is not None
        return ws, session_id

    @staticmethod
    def _build_execute_request(code: str, session_id: str, msg_id: str) -> Dict[str, Any]:
        return {
            "header": {
                "msg_id": msg_id,
                "username": "videolingo",
                "session": session_id,
                "date": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "msg_type": "execute_request",
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "content": {
                "code": code,
                "silent": False,
                "store_history": False,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            },
            "buffers": [],
            "channel": "shell",
        }

    def execute_code(
        self,
        runtime: ColabRuntime,
        code: str,
        *,
        kernel_id: Optional[str] = None,
        timeout: float = 180.0,
        on_stream: Optional[Callable[[str, str], None]] = None,
        cancel_check: Optional[Callable[[], None]] = None,
        reuse_connection: bool = False,
    ) -> ExecResult:
        """Execute Python code in a Colab Jupyter kernel over WebSocket."""
        try:
            import websocket
        except ImportError as exc:
            raise ColabApiError(
                "缺少 websocket-client 依赖，请先运行 SetupColab.bat 安装依赖。"
            ) from exc

        self.ensure_fresh_token(runtime)
        kid = kernel_id or runtime.kernel_id or self.create_kernel(runtime, cancel_check=cancel_check)
        key = self._runtime_key(runtime)

        if not reuse_connection:
            ws, session_id = self._open_kernel_ws(runtime, kid, cancel_check=cancel_check)
            try:
                res, _ = self._run_ws_execute(
                    ws,
                    code,
                    session_id=session_id,
                    timeout=timeout,
                    on_stream=on_stream,
                    cancel_check=cancel_check,
                    ws_timeout_exc=websocket.WebSocketTimeoutException,
                )
                return res
            finally:
                try:
                    ws.close()
                except Exception:
                    pass

        with self._ws_lock:
            ch = self._ws_channels.get(key)
            if ch is None:
                ch = _KernelWsChannel()
                self._ws_channels[key] = ch

        with ch.lock:
            if ch.ws is not None and (
                ch.retire_after_use
                or ch.kernel_id != kid
                or ch.proxy_token != runtime.proxy_token
                or not _ws_is_usable(ch.ws)
            ):
                old_ws, ch.ws = ch.ws, None
                ch.retire_after_use = False
                try:
                    old_ws.close()
                except Exception:
                    pass

            if ch.ws is None:
                ch.retire_after_use = False
                used_token = runtime.proxy_token
                ws, session_id = self._open_kernel_ws(runtime, kid, cancel_check=cancel_check)
                ch.ws = ws
                ch.session_id = session_id
                ch.kernel_id = kid
                ch.proxy_token = used_token
                with self._ws_lock:
                    existing = self._ws_channels.get(key)
                    if existing is None or existing is ch:
                        self._ws_channels[key] = ch
                reused_cached = False
            else:
                reused_cached = True

            for attempt in range(2):
                try:
                    res, clean = self._run_ws_execute(
                        ch.ws,
                        code,
                        session_id=ch.session_id,
                        timeout=timeout,
                        on_stream=on_stream,
                        cancel_check=cancel_check,
                        ws_timeout_exc=websocket.WebSocketTimeoutException,
                        allow_preframe_retry=(reused_cached and attempt == 0),
                    )
                    should_retire = (
                        not clean
                        or ch.retire_after_use
                        or ch.proxy_token != runtime.proxy_token
                        or ch.kernel_id != kid
                        or not _ws_is_usable(ch.ws)
                    )
                    with self._ws_lock:
                        registered = self._ws_channels.get(key) is ch
                        if should_retire and registered:
                            self._ws_channels.pop(key, None)
                    if should_retire or not registered:
                        old_ws, ch.ws = ch.ws, None
                        ch.retire_after_use = False
                        if old_ws is not None:
                            try:
                                old_ws.close()
                            except Exception:
                                pass
                    return res
                except _PreFrameWsDisconnect as exc:
                    old_ws, ch.ws = ch.ws, None
                    ch.retire_after_use = False
                    if old_ws is not None:
                        try:
                            old_ws.close()
                        except Exception:
                            pass
                    if reused_cached and attempt == 0:
                        reused_cached = False
                        self.ensure_fresh_token(runtime)
                        used_token = runtime.proxy_token
                        ws, session_id = self._open_kernel_ws(runtime, kid, cancel_check=cancel_check)
                        ch.ws = ws
                        ch.session_id = session_id
                        ch.kernel_id = kid
                        ch.proxy_token = used_token
                        with self._ws_lock:
                            existing = self._ws_channels.get(key)
                            if existing is None or existing is ch:
                                self._ws_channels[key] = ch
                        continue
                    with self._ws_lock:
                        if self._ws_channels.get(key) is ch:
                            self._ws_channels.pop(key, None)
                    raise ColabWsDisconnectedError(f"Colab Kernel 连接中断：{exc.cause}") from exc.cause
                except Exception:
                    with self._ws_lock:
                        if self._ws_channels.get(key) is ch:
                            self._ws_channels.pop(key, None)
                    old_ws, ch.ws = ch.ws, None
                    ch.retire_after_use = False
                    if old_ws is not None:
                        try:
                            old_ws.close()
                        except Exception:
                            pass
                    raise
        raise AssertionError("unreachable")

    def _run_ws_execute(
        self,
        ws: Any,
        code: str,
        *,
        session_id: str,
        timeout: float,
        on_stream: Optional[Callable[[str, str], None]],
        cancel_check: Optional[Callable[[], None]],
        ws_timeout_exc: Any,
        allow_preframe_retry: bool = False,
    ) -> tuple[ExecResult, bool]:
        msg_id = uuid.uuid4().hex
        req = self._build_execute_request(code, session_id, msg_id)

        stdout_parts: List[str] = []
        stderr_parts: List[str] = []
        text_parts: List[str] = []
        error_name = ""
        error_value = ""
        traceback_lines: List[str] = []
        seen_idle = False
        seen_reply = False
        reply_ok = True
        frame_count = 0
        seen_types: List[str] = []
        reply_seen_at: Optional[float] = None
        idle_seen_at: Optional[float] = None
        received_own_frame = False

        try:
            ws.settimeout(0.5)
            ws.send(json.dumps(req))
        except Exception as exc:
            if allow_preframe_retry:
                raise _PreFrameWsDisconnect(exc) from exc
            raise ColabWsDisconnectedError(f"Colab Kernel 连接中断：{exc}") from exc

        deadline = (time.monotonic() + float(timeout)) if timeout and timeout > 0 else None
        while not (seen_idle and seen_reply):
            if cancel_check is not None:
                cancel_check()
            now = time.monotonic()
            if reply_seen_at is not None and now - reply_seen_at >= 2.0:
                break
            if idle_seen_at is not None and now - idle_seen_at >= 3.0:
                break
            if deadline is not None and now > deadline:
                raise TimeoutError(
                    f"Colab 代码执行超过 {timeout:.0f}s 未完成"
                    f"（seen_reply={seen_reply}, seen_idle={seen_idle}, "
                    f"frames={frame_count}, types={seen_types[-8:]}）"
                )
            try:
                raw = ws.recv()
            except ws_timeout_exc:
                continue
            except Exception as exc:
                if allow_preframe_retry and not received_own_frame:
                    raise _PreFrameWsDisconnect(exc) from exc
                raise ColabWsDisconnectedError(f"Colab Kernel 连接中断：{exc}") from exc
            if not raw:
                continue
            msg = _decode_jupyter_ws_message(raw)
            if msg is None:
                continue
            frame_count += 1
            msg_type = str(msg.get("msg_type") or (msg.get("header") or {}).get("msg_type") or "")
            if msg_type:
                seen_types.append(msg_type)
            parent_id = (msg.get("parent_header") or {}).get("msg_id")
            content = msg.get("content") or {}

            if msg_type == "status" and content.get("execution_state") in ("dead", "restarting"):
                raise ColabSessionLostError(f"Colab Kernel 状态异常：{content.get('execution_state')}")
            if parent_id != msg_id:
                continue
            received_own_frame = True

            if msg_type == "stream":
                stream_name = str(content.get("name") or "stdout")
                text = str(content.get("text") or "")
                if stream_name == "stderr":
                    stderr_parts.append(text)
                else:
                    stdout_parts.append(text)
                if on_stream and text:
                    on_stream(stream_name, text)
            elif msg_type in ("execute_result", "display_data"):
                data = content.get("data") or {}
                if "text/plain" in data:
                    text_parts.append(str(data["text/plain"]))
            elif msg_type == "error":
                reply_ok = False
                error_name = str(content.get("ename") or "Error")
                error_value = str(content.get("evalue") or "")
                traceback_lines = [str(x) for x in (content.get("traceback") or [])]
            elif msg_type == "status" and content.get("execution_state") == "idle":
                seen_idle = True
                if idle_seen_at is None:
                    idle_seen_at = time.monotonic()
            elif msg_type == "execute_reply":
                seen_reply = True
                if reply_seen_at is None:
                    reply_seen_at = time.monotonic()
                if content.get("status") == "error":
                    reply_ok = False
                    error_name = error_name or str(content.get("ename") or "Error")
                    error_value = error_value or str(content.get("evalue") or "")
                    traceback_lines = traceback_lines or [str(x) for x in (content.get("traceback") or [])]

        return (
            ExecResult(
                ok=reply_ok,
                stdout="".join(stdout_parts),
                stderr="".join(stderr_parts),
                text_result="\n".join(text_parts),
                error_name=error_name,
                error_value=error_value,
                traceback=traceback_lines,
            ),
            bool(seen_idle and seen_reply),
        )
