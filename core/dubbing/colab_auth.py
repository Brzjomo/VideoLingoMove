"""Windows-native Google Colab OAuth2 & ADC authentication manager.

Uses the public Google Cloud SDK OAuth2 desktop client + HTTPS copy-paste
landing page (identical to ``google-colab-cli`` 0.8.1) so Windows users do
not need WSL2 or a custom Google Cloud Project, while also supporting ``gcloud``
Application Default Credentials (ADC).
"""

from __future__ import annotations

import json
import os
import ssl
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

import requests
from requests.adapters import HTTPAdapter

#: Public Cloud SDK OAuth2 client config (matches google-colab-cli 0.8.1).
DEFAULT_OAUTH_CLIENT_CONFIG: Dict[str, Any] = {
    "installed": {
        "client_id": "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com",
        "project_id": "colab-cli",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_secret": "d-FL95Q19q7MQmFpd7hHD0Ty",
        "redirect_uris": ["http://localhost"],
    }
}

REMOTE_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"

PUBLIC_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]

KEYRING_SERVICE_NAME = "videolingo-colab"
KEYRING_USERNAME = "oauth_token"
DEFAULT_CREDENTIALS_PATH = Path(".state") / "colab_credentials.json"


class ColabAuthError(RuntimeError):
    """Raised when Colab authentication or token refresh fails."""


@dataclass
class OAuthSession:
    """In-flight OAuth2 browser login session."""

    auth_url: str
    state: str
    flow: Any
    proxy: str = ""
    redirect_uri: str = REMOTE_REDIRECT_URI


@dataclass
class AccountProfile:
    """Authenticated Google account summary."""

    email: str = ""
    auth_mode: str = "oauth2"
    scopes: tuple[str, ...] = ()


def build_colab_ssl_context() -> ssl.SSLContext:
    """Create a verified TLS context that tolerates proxy EOF without close_notify."""
    try:
        import certifi

        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
    return ctx


class _ColabHTTPAdapter(HTTPAdapter):
    """HTTPAdapter applying ``build_colab_ssl_context()`` on HTTPS connections."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._ssl_context = build_colab_ssl_context()
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("ssl_context", self._ssl_context)
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("ssl_context", self._ssl_context)
        return super().proxy_manager_for(*args, **kwargs)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(
            request, verify, cert
        )
        if verify is True and cert is None:
            pool_kwargs["ssl_context"] = self._ssl_context
        return host_params, pool_kwargs


def build_requests_session(proxy: str = "") -> requests.Session:
    """Create a ``requests.Session`` honoring an explicit proxy or env/system proxies."""
    session = requests.Session()
    session.mount("https://", _ColabHTTPAdapter())
    proxy_text = str(proxy or "").strip()
    if proxy_text:
        session.proxies.update({"http": proxy_text, "https": proxy_text})
    return session


def parse_websocket_proxy(proxy: str = "") -> Dict[str, Any]:
    """Convert a proxy URL into kwargs accepted by ``websocket.create_connection``."""
    proxy_text = str(proxy or "").strip()
    if not proxy_text:
        for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            val = os.environ.get(env_key, "").strip()
            if val:
                proxy_text = val
                break
    if not proxy_text:
        sys_proxies = urllib.request.getproxies()
        for key in ("https", "http", "all"):
            val = str(sys_proxies.get(key) or "").strip()
            if val:
                proxy_text = val
                break
    if not proxy_text:
        return {}
    if "://" not in proxy_text:
        proxy_text = f"http://{proxy_text}"
    parsed = urlparse(proxy_text)
    if not parsed.hostname or not parsed.port:
        return {}
    scheme = (parsed.scheme or "http").lower()
    proxy_type = "http"
    if scheme.startswith("socks5"):
        proxy_type = "socks5"
    elif scheme.startswith("socks4"):
        proxy_type = "socks4"
    kwargs: Dict[str, Any] = {
        "http_proxy_host": parsed.hostname,
        "http_proxy_port": int(parsed.port),
        "proxy_type": proxy_type,
    }
    if parsed.username is not None:
        kwargs["http_proxy_auth"] = (parsed.username, parsed.password or "")
    return kwargs


def extract_auth_code(code_or_url: str) -> str:
    """Accept either a raw OAuth authorization code or a full callback URL."""
    raw = str(code_or_url or "").strip()
    if not raw:
        raise ColabAuthError("授权码不能为空")
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        query = parse_qs(parsed.query)
        if "error" in query:
            raise ColabAuthError(f"Google 授权被拒绝：{query['error'][0]}")
        codes = query.get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
        raise ColabAuthError("粘贴的回调 URL 中未找到 code 参数")
    return raw


class ColabAuthManager:
    """Thread-safe manager for Colab OAuth2 & ADC credentials."""

    def __init__(
        self,
        *,
        auth_mode: str = "oauth2",
        client_config_path: str = "",
        credentials_path: Optional[Path] = None,
        proxy: str = "",
        use_keyring: bool = True,
    ):
        self.auth_mode = str(auth_mode or "oauth2").strip().lower()
        self.client_config_path = str(client_config_path or "").strip()
        self.credentials_path = Path(credentials_path or DEFAULT_CREDENTIALS_PATH)
        self.proxy = str(proxy or "").strip()
        self.use_keyring = bool(use_keyring)
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._cached_creds: Any = None
        self._cached_email: str = ""
        self._keyring_checked: bool = False
        self._keyring_token_cache: Optional[str] = None

    def has_cached_credentials(self) -> bool:
        """非阻塞判断本地凭据是否已缓存或存在免 keyring 文件，供 UI 秒开路径使用。"""
        with self._lock:
            if self._cached_creds is not None or self._keyring_checked:
                return True
        return self.credentials_path.is_file() or not self.use_keyring

    def configure(
        self,
        *,
        auth_mode: Optional[str] = None,
        client_config_path: Optional[str] = None,
        proxy: Optional[str] = None,
    ) -> None:
        with self._lock:
            changed = False
            if auth_mode is not None:
                mode = str(auth_mode or "oauth2").strip().lower()
                if mode != self.auth_mode:
                    self.auth_mode = mode
                    changed = True
            if client_config_path is not None:
                path = str(client_config_path or "").strip()
                if path != self.client_config_path:
                    self.client_config_path = path
                    changed = True
            if proxy is not None:
                self.proxy = str(proxy or "").strip()
            if changed:
                self._cached_creds = None
                self._cached_email = ""

    # ------------------------------------------------------------------ config & storage

    def _load_client_config(self) -> Dict[str, Any]:
        if self.client_config_path:
            path = Path(self.client_config_path).expanduser()
            if not path.is_file():
                raise ColabAuthError(f"找不到自定义 OAuth 配置文件：{path}")
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ColabAuthError(f"读取 OAuth 配置文件失败：{exc}") from exc
        return json.loads(json.dumps(DEFAULT_OAUTH_CLIENT_CONFIG))

    def _load_stored_token_json(self) -> Optional[str]:
        if self.use_keyring:
            with self._lock:
                checked = self._keyring_checked
                cached = self._keyring_token_cache
            if not checked:
                data: Optional[str] = None
                try:
                    import keyring

                    data = keyring.get_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
                except Exception:
                    data = None
                with self._lock:
                    self._keyring_checked = True
                    self._keyring_token_cache = data or None
                    cached = self._keyring_token_cache
            if cached:
                return cached
        if self.credentials_path.is_file():
            try:
                return self.credentials_path.read_text(encoding="utf-8")
            except OSError:
                return None
        return None

    def _save_stored_token_json(self, token_json: str) -> str:
        if self.use_keyring:
            try:
                import keyring

                keyring.set_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME, token_json)
                with self._lock:
                    self._keyring_checked = True
                    self._keyring_token_cache = token_json
                if self.credentials_path.is_file():
                    try:
                        self.credentials_path.unlink()
                    except OSError:
                        pass
                return "keyring"
            except Exception:
                pass
        self.credentials_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.credentials_path.with_suffix(".json.tmp")
        tmp.write_text(token_json, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.credentials_path)
        with self._lock:
            self._keyring_checked = True
            self._keyring_token_cache = None
        return "file"

    def _delete_stored_token(self) -> None:
        if self.use_keyring:
            try:
                import keyring

                keyring.delete_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
            except Exception:
                pass
        if self.credentials_path.is_file():
            try:
                self.credentials_path.unlink()
            except OSError:
                pass
        with self._lock:
            self._keyring_checked = True
            self._keyring_token_cache = None

    # ------------------------------------------------------------------ OAuth2 browser flow

    def begin_oauth_login(self, proxy: Optional[str] = None) -> OAuthSession:
        """Build Google OAuth2 consent URL for interactive user login."""
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow
        except ImportError as exc:
            raise ColabAuthError(
                "缺少 google-auth-oauthlib 依赖，请先运行 SetupColab.bat 安装依赖。"
            ) from exc

        effective_proxy = self.proxy if proxy is None else str(proxy or "").strip()
        client_config = self._load_client_config()
        flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
        # Custom client configs might not whitelist sdk.cloud.google.com; use localhost
        # landing fallback if a custom config specifies redirect_uris without sdk landing.
        redirect_uri = REMOTE_REDIRECT_URI
        if self.client_config_path:
            installed = client_config.get("installed") or client_config.get("web") or {}
            uris = installed.get("redirect_uris") or []
            if REMOTE_REDIRECT_URI not in uris and uris:
                redirect_uri = str(uris[0])
        flow.redirect_uri = redirect_uri
        session = build_requests_session(effective_proxy)
        flow.oauth2session.proxies = dict(session.proxies)

        auth_kwargs: Dict[str, Any] = {"prompt": "consent"}
        if redirect_uri == REMOTE_REDIRECT_URI:
            auth_kwargs["token_usage"] = "remote"
        auth_url, state = flow.authorization_url(**auth_kwargs)
        return OAuthSession(
            auth_url=auth_url,
            state=state,
            flow=flow,
            proxy=effective_proxy,
            redirect_uri=redirect_uri,
        )

    def finish_oauth_login(self, oauth_session: OAuthSession, code_or_url: str) -> AccountProfile:
        """Exchange authorization code for OAuth2 tokens and persist securely."""
        code = extract_auth_code(code_or_url)
        flow = oauth_session.flow
        # Clear scopes before exchange so partial user consent won't raise Warning.
        flow.oauth2session.scope = None
        if oauth_session.proxy:
            sess = build_requests_session(oauth_session.proxy)
            flow.oauth2session.proxies = dict(sess.proxies)
        try:
            token = flow.fetch_token(code=code)
        except Exception as exc:
            raise ColabAuthError(f"获取 Google 授权 Token 失败：{exc}") from exc
        flow.oauth2session.scope = token.get("scope")
        creds = flow.credentials
        email = self._fetch_token_email(creds.token, proxy=oauth_session.proxy)
        with self._lock:
            self._cached_creds = creds
            self._cached_email = email
            self._save_stored_token_json(creds.to_json())
        scopes = tuple(str(s) for s in (getattr(creds, "scopes", None) or ()))
        return AccountProfile(email=email, auth_mode="oauth2", scopes=scopes)

    def _fetch_token_email(self, access_token: Optional[str], *, proxy: str = "") -> str:
        if not access_token:
            return ""
        session = build_requests_session(proxy or self.proxy)
        try:
            resp = session.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"access_token": access_token},
                timeout=10,
            )
            if resp.ok:
                data = resp.json()
                return str(data.get("email") or "").strip()
        except Exception:
            pass
        return ""

    # ------------------------------------------------------------------ credentials & token

    def _load_oauth2_credentials(self) -> Any:
        try:
            from google.oauth2.credentials import Credentials
        except ImportError as exc:
            raise ColabAuthError(
                "缺少 google-auth 依赖，请先运行 SetupColab.bat 安装依赖。"
            ) from exc

        token_json = self._load_stored_token_json()
        if not token_json:
            raise ColabAuthError("尚未登录 Google Colab 账号，请先在设置中完成登录。")
        try:
            info = json.loads(token_json)
            return Credentials.from_authorized_user_info(info)
        except Exception as exc:
            raise ColabAuthError(f"本地 Colab 登录凭证已损坏，请重新登录：{exc}") from exc

    def _load_adc_credentials(self) -> Any:
        try:
            import warnings
            from unittest.mock import patch as _patch
            import google.auth
            from google.auth import _cloud_sdk
        except ImportError as exc:
            raise ColabAuthError(
                "缺少 google-auth 依赖，请先运行 SetupColab.bat 安装依赖。"
            ) from exc

        try:
            with (
                warnings.catch_warnings(),
                _patch.object(_cloud_sdk, "get_project_id", return_value="colab-cli"),
            ):
                warnings.filterwarnings(
                    "ignore",
                    message=r"Your application has authenticated using end user credentials.*",
                    category=UserWarning,
                )
                creds, _ = google.auth.default(scopes=list(PUBLIC_SCOPES))
        except Exception as exc:
            raise ColabAuthError(
                "未找到可用的 gcloud ADC 凭证。请先运行：\n"
                "gcloud auth application-default login --scopes=openid,"
                "https://www.googleapis.com/auth/cloud-platform,"
                "https://www.googleapis.com/auth/userinfo.email,"
                "https://www.googleapis.com/auth/colaboratory"
            ) from exc
        if getattr(creds, "requires_scopes", False):
            try:
                creds = creds.with_scopes(list(PUBLIC_SCOPES))
            except Exception:
                pass
        return creds

    def _refresh_creds(self, creds: Any) -> Any:
        from google.auth.exceptions import TransportError
        from google.auth.transport.requests import Request

        delays = (1.0, 2.5)
        transient_types = (
            TransportError,
            requests.exceptions.SSLError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        )
        for attempt in range(3):
            session = build_requests_session(self.proxy)
            try:
                creds.refresh(Request(session=session))
                return creds
            except transient_types as exc:
                if attempt >= len(delays):
                    raise ColabAuthError(
                        f"刷新 Google 授权 Token 失败（请尝试重新登录或检查代理）：{exc}"
                    ) from exc
                time.sleep(delays[attempt])
            except Exception as exc:
                raise ColabAuthError(
                    f"刷新 Google 授权 Token 失败（请尝试重新登录或检查代理）：{exc}"
                ) from exc
            finally:
                try:
                    session.close()
                except Exception:
                    pass
        return creds

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid OAuth2 Bearer access token, refreshing when needed."""
        with self._lock:
            creds = self._cached_creds
            if (
                not force_refresh
                and creds is not None
                and getattr(creds, "valid", False)
                and getattr(creds, "token", None)
            ):
                return str(creds.token)

        with self._refresh_lock:
            with self._lock:
                creds = self._cached_creds
                mode = self.auth_mode
            if creds is None:
                loaded = (
                    self._load_adc_credentials()
                    if mode == "adc"
                    else self._load_oauth2_credentials()
                )
                with self._lock:
                    if self._cached_creds is None and self.auth_mode == mode:
                        self._cached_creds = loaded
                        creds = loaded
                    else:
                        creds = self._cached_creds
                        mode = self.auth_mode

            needs_refresh = (
                force_refresh
                or not getattr(creds, "valid", False)
                or not getattr(creds, "token", None)
            )
            if needs_refresh:
                refreshed = self._refresh_creds(creds)
                with self._lock:
                    if self.auth_mode == mode:
                        self._cached_creds = refreshed
                    creds = refreshed
                if mode == "oauth2" and hasattr(creds, "to_json"):
                    try:
                        self._save_stored_token_json(creds.to_json())
                    except Exception:
                        pass

            token = getattr(creds, "token", None)
            if not token:
                raise ColabAuthError("未能获取有效的 Google Access Token")
            return str(token)

    def status(self, *, probe_email: bool = False) -> Dict[str, Any]:
        """Return current authentication state without launching a browser."""
        with self._lock:
            mode = self.auth_mode
            cached_creds = self._cached_creds
            cached_email = self._cached_email

        if mode == "adc":
            try:
                token = self.get_access_token()
                if probe_email and not cached_email:
                    email = self._fetch_token_email(token)
                    with self._lock:
                        self._cached_email = email
                        cached_email = email
                return {
                    "signed_in": True,
                    "email": cached_email or "gcloud ADC",
                    "auth_mode": "adc",
                    "source": "adc",
                    "error": "",
                }
            except ColabAuthError as exc:
                return {
                    "signed_in": False,
                    "email": "",
                    "auth_mode": "adc",
                    "source": "adc",
                    "error": str(exc),
                }

        if (
            not probe_email
            and cached_creds is not None
            and (getattr(cached_creds, "token", None) or getattr(cached_creds, "refresh_token", None))
        ):
            source = "file" if self.credentials_path.is_file() else "keyring"
            return {
                "signed_in": True,
                "email": cached_email,
                "auth_mode": "oauth2",
                "source": source,
                "error": "",
            }

        raw = self._load_stored_token_json()
        if not raw:
            return {
                "signed_in": False,
                "email": "",
                "auth_mode": "oauth2",
                "source": "none",
                "error": "",
            }
        source = "file" if self.credentials_path.is_file() else "keyring"
        if probe_email and not cached_email:
            try:
                token = self.get_access_token()
                email = self._fetch_token_email(token)
                with self._lock:
                    self._cached_email = email
                    cached_email = email
            except Exception as exc:
                return {
                    "signed_in": False,
                    "email": "",
                    "auth_mode": "oauth2",
                    "source": source,
                    "error": str(exc),
                }
        return {
            "signed_in": True,
            "email": cached_email,
            "auth_mode": "oauth2",
            "source": source,
            "error": "",
        }

    def logout(self) -> None:
        with self._lock:
            self._cached_creds = None
            self._cached_email = ""
            self._delete_stored_token()
