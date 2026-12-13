"""Windows Google Colab TTS 依赖安装、连通性体检与终端登录脚本。

用法：
    python scripts/setup_colab.py --install   # 安装缺失依赖并体检（默认）
    python scripts/setup_colab.py --check     # 仅检查依赖、网络连通性与余额
    python scripts/setup_colab.py --login     # 终端内完成 Google OAuth2 登录
    python scripts/setup_colab.py --logout    # 清除本地保存的 Colab 凭证
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_PACKAGES = [
    ("google.auth", "google-auth>=2.29.0"),
    ("google_auth_oauthlib", "google-auth-oauthlib>=1.2.0"),
    ("websocket", "websocket-client>=1.7.0"),
    ("keyring", "keyring>=25.0.0"),
    ("requests", "requests>=2.31.0"),
]


def _configure_console() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def missing_packages() -> list[str]:
    missing: list[str] = []
    for mod, spec in REQUIRED_PACKAGES:
        if importlib.util.find_spec(mod) is None:
            missing.append(spec)
    return missing


def install_dependencies() -> bool:
    missing = missing_packages()
    if not missing:
        print("[OK] 所有 Colab 客户端依赖均已安装。")
        return True
    print(f"[INFO] 检测到缺失依赖：{', '.join(missing)}")
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", sys.executable, *missing]
    else:
        cmd = [sys.executable, "-m", "pip", "install", *missing]
    print(f"[RUN] {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(ROOT))
    if proc.returncode != 0:
        print("[FAIL] 依赖安装失败，请检查网络或代理设置后重试。")
        return False
    still_missing = missing_packages()
    if still_missing:
        print(f"[FAIL] 仍有缺失依赖：{', '.join(still_missing)}")
        return False
    print("[OK] Colab 客户端依赖安装完成。")
    return True


def check_environment(proxy: str = "") -> int:
    print(f"Python：{sys.executable} ({sys.version.split()[0]})")
    missing = missing_packages()
    for mod, spec in REQUIRED_PACKAGES:
        ok = importlib.util.find_spec(mod) is not None
        print(f"  [{'OK' if ok else 'MISSING'}] {spec}")
    if missing:
        print("\n提示：运行 `SetupColab.bat` 或 `python scripts/setup_colab.py --install` 可自动补齐缺失依赖。")
        return 1

    from core.config_utils import load_key_or
    from core.dubbing.colab_api import ColabClient, choose_default_accelerator
    from core.dubbing.colab_auth import ColabAuthManager, build_requests_session
    from core.dubbing.reference import infer_local_model_variant, resolve_colab_model_variant

    effective_proxy = proxy or str(load_key_or("dubbing.colab.proxy", "") or "")
    auth_mode = str(load_key_or("dubbing.colab.auth_mode", "oauth2") or "oauth2")
    local_model = str(load_key_or("dubbing.model", "") or "")
    variant = resolve_colab_model_variant(
        local_model, str(load_key_or("dubbing.colab.model_variant", "follow_local") or "follow_local")
    )
    print(f"本地推断 Ming 权重：{infer_local_model_variant(local_model)}  |  Colab 部署权重：{variant}")
    print(f"认证模式：{auth_mode}  |  代理：{effective_proxy or '跟随系统/环境变量'}")

    try:
        sess = build_requests_session(effective_proxy)
        resp = sess.get("https://colab.research.google.com/", timeout=10)
        print(f"[OK] Colab 连通性正常（HTTP {resp.status_code}）")
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 无法访问 colab.research.google.com：{exc}")
        print("       如在国内网络环境，请在设置「Colab 算力（TTS）」填写代理，或传入 --proxy http://127.0.0.1:端口")

    auth = ColabAuthManager(auth_mode=auth_mode, proxy=effective_proxy)
    st = auth.status(probe_email=False)
    if not st.get("signed_in"):
        print("[INFO] 当前尚未登录 Google Colab 账号。可打开主界面「Colab 算力…」或运行 --login 登录。")
        return 0

    print(f"[OK] 已找到本地凭证（来源：{st.get('source')}）")
    client = ColabClient(auth, proxy=effective_proxy)
    try:
        info = client.get_account_info(model_variant=variant)
        bal = f"{info.current_balance:.2f}" if info.current_balance is not None else "未知"
        rec = choose_default_accelerator(info.eligible_gpus, model_variant=variant)
        print(f"账号：{info.email or '未知'}（{info.subscription_tier}）")
        print(f"算力单元余额：{bal}  |  当前消耗速率：{info.consumption_rate_hourly:.2f}/h  |  远端实例：{info.active_assignments}")
        print(f"可用 GPU：{', '.join(info.eligible_gpus) or '无'}（默认推荐：{rec}）")
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 查询余额失败：{exc}")
    return 0


def terminal_login(proxy: str = "") -> int:
    if missing_packages():
        if not install_dependencies():
            return 1
    from core.config_utils import load_key_or
    from core.dubbing.colab_auth import ColabAuthManager

    effective_proxy = proxy or str(load_key_or("dubbing.colab.proxy", "") or "")
    auth = ColabAuthManager(auth_mode="oauth2", proxy=effective_proxy)
    session = auth.begin_oauth_login(proxy=effective_proxy)
    print("\n请在浏览器打开以下链接完成 Google 账号授权：\n")
    print(session.auth_url + "\n")
    try:
        webbrowser.open(session.auth_url)
    except Exception:
        pass
    code = input("请粘贴 Google 页面给出的授权码（或完整回调 URL）：").strip()
    profile = auth.finish_oauth_login(session, code)
    print(f"[OK] 登录成功：{profile.email or 'Google 账号'}")
    return 0


def terminal_logout() -> int:
    from core.dubbing.colab_auth import ColabAuthManager

    ColabAuthManager().logout()
    print("[OK] 已清除本地 Google Colab 登录凭证。")
    return 0


def main(argv=None) -> int:
    _configure_console()
    parser = argparse.ArgumentParser(description="VideoLingo Google Colab 环境安装与体检")
    parser.add_argument("--install", action="store_true", help="安装缺失依赖并体检")
    parser.add_argument("--check", action="store_true", help="仅检查依赖、连通性与余额")
    parser.add_argument("--login", action="store_true", help="终端完成 OAuth2 登录")
    parser.add_argument("--logout", action="store_true", help="清除本地登录凭证")
    parser.add_argument("--proxy", default="", help="临时指定代理，如 http://127.0.0.1:7890")
    args = parser.parse_args(argv)

    if args.logout:
        return terminal_logout()
    if args.login:
        return terminal_login(proxy=args.proxy)
    if args.check and not args.install:
        return check_environment(proxy=args.proxy)
    if not install_dependencies():
        return 1
    return check_environment(proxy=args.proxy)


if __name__ == "__main__":
    raise SystemExit(main())
