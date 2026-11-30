"""计费对账：用真实 API 发两次极短请求，核对 usage/峰谷/金额。

用法：
    python scripts/verify_billing.py            # 真实调用两次并打印台账
    python scripts/verify_billing.py --dry-run  # 只检查 key 与价目表，不发请求

判读：
* 每行显示 usage（缓存命中/未命中/输出）、峰/谷、单价口径与金额；
* 第二次调用若命中 provider 缓存，`hit` 应大于 0 —— 否则说明接口没返回缓存字段，
  可在 config.yaml 的 pricing.assumed_cache_hit_rate 里给一个保守估计；
* 最后打印与 `output/log/cost_ledger.json` 同口径的人读报表。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import pricing  # noqa: E402
from core.config_utils import load_key, load_key_or  # noqa: E402


def _mask(key: str) -> str:
    key = str(key or "")
    return f"{key[:3]}…{key[-4:]}" if len(key) > 8 else "（未配置）"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="真实 API 计费对账")
    parser.add_argument("--dry-run", action="store_true", help="只检查配置，不发请求")
    args = parser.parse_args(argv)

    key = str(load_key_or("api.key", "") or "")
    base = str(load_key_or("api.base_url", "") or "")
    model = str(load_key_or("api.model", "") or "")
    table = pricing.load_pricing()
    print(f"API: {base}｜模型: {model}｜Key: {_mask(key)}")
    print(f"价目表模型: {sorted(table['models'])}｜币种: {table['currency']}｜"
          f"当前时段: {pricing.tier_at()}")

    if not key or any(marker in key for marker in ("YOUR_", "<", ">")):
        print("❌ 没有可用的 api.key（config.yaml 或 VIDEOLINGO_API_KEY）。")
        return 2
    if args.dry_run:
        print("✅ 配置看起来可用（dry-run，未发请求）。")
        return 0

    try:
        from core.ask_gpt import ask_gpt
    except Exception as error:  # noqa: BLE001
        print(f"❌ 导入 ask_gpt 失败：{error}")
        return 1

    pricing.start_video("billing-check")
    for index in range(2):
        try:
            answer = ask_gpt("只回复 OK 两个字母，不要标点", response_json=False,
                             log_title=f"verify_billing_{index}", use_cache=False)
        except Exception as error:  # noqa: BLE001
            print(f"❌ 第 {index + 1} 次调用失败：{type(error).__name__}: {error}")
            return 1
        entry = pricing.active_ledger().entries[-1]
        tokens = entry["tokens"]
        print(f"#{index + 1} 回复={answer[:20]!r}｜命中={tokens['input_cache_hit']} "
              f"未命中={tokens['input_cache_miss']} 输出={tokens['output']}｜"
              f"{entry['tier']}｜{entry['amount']:.6f} {entry['currency']}")

    ledger = pricing.active_ledger()
    second = ledger.entries[-1]["tokens"]["input_cache_hit"]
    if second == 0:
        print("ℹ️ 第二次调用没有缓存命中。可能是 prompt 太短未达缓存门槛，"
              "也可能接口没返回缓存字段（此时按 assumed_cache_hit_rate 估算）。")
    report = pricing.write_report(video="billing-check", duration="0s")
    print()
    print(report or "（没有台账条目）")
    print(f"台账文件：output/log/cost_ledger.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
