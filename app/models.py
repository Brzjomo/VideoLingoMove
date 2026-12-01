"""Qwen3-ASR 模型管理器（命令行入口，GUI 之后复用同一套函数）。

用法（在项目根目录）：

    python -m app.models list                 # 看三个模型的状态与占用
    python -m app.models download all         # 下载缺失的模型（魔搭优先）
    python -m app.models download 1.7b        # 只下 1.7B
    python -m app.models switch 0.6b          # 写回 config.yaml 的 asr.qwen_model
    python -m app.models remove 0.6b          # 删本项目的模型目录
    python -m app.models offline "D:\\models" # 指定离线模型目录（只读使用）
    python -m app.models verify               # 校验能否直接跑 Qwen

`--source modelscope|hf|auto` 控制下载线路；`--json` 输出机器可读结果（给 GUI 用）。
"""

from __future__ import annotations

import argparse
import json
import sys

from core import asr_models


def _human_gb(value: int) -> str:
    return f"{value / 1e9:.2f} GB"


def _display_width(text: str) -> int:
    """CJK 全角字符按 2 列算，保证中文表头对齐。"""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _format_table(rows) -> str:
    if not rows:
        return ""
    widths = [max(_display_width(str(row[i])) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for index, row in enumerate(rows):
        cells = [_pad(str(cell), widths[col]) for col, cell in enumerate(row)]
        lines.append("  ".join(cells).rstrip())
        if index == 0:
            lines.append("  ".join("-" * width for width in widths))
    return "\n".join(lines)


def cmd_list(args) -> int:
    state = asr_models.status()
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0

    rows = [["模型", "状态", "占用", "路径"]]
    for item in state.values():
        rows.append([
            item["label"],
            {"ok": "已就绪", "partial": "未下完", "missing": "未下载"}[item["state"]],
            _human_gb(item["bytes"]),
            item["path"] or "-",
        ])
    print(_format_table(rows))
    print(f"\n模型目录：{asr_models.model_root()}")
    offline = asr_models.offline_root()
    if offline:
        print(f"离线目录：{offline}（优先使用）")
    active = str(asr_models._config("asr.qwen_model", "1.7b"))
    print(f"当前档位：{active}｜Qwen 就绪：{asr_models.ready_for(active)}")
    return 0


def cmd_download(args) -> int:
    keys = list(args.keys)
    if not keys:
        active = str(asr_models._config("asr.qwen_model", "1.7b"))
        keys = [active, "aligner"]
    elif keys == ["all"]:
        keys = [key for key, item in asr_models.status().items() if item["state"] != "ok"]
    failures = []
    for key in keys:
        try:
            path = asr_models.download(key, source=args.source, log=print)
            print(f"✅ {key}：{path}")
        except Exception as error:
            failures.append((key, error))
            print(f"❌ {key}：{error}")
    return 1 if failures else 0


def cmd_switch(args) -> int:
    asr_models.set_active(args.size)
    ready = asr_models.ready_for(args.size)
    print(f"✅ 已切换到 {args.size}（模型就绪：{ready}）")
    if not ready:
        print(f"   下载：python -m app.models download {args.size}")
    return 0


def cmd_remove(args) -> int:
    removed = asr_models.remove(args.key)
    print("✅ 已删除" if removed else "ℹ️ 目录不存在，未删除")
    return 0


def cmd_offline(args) -> int:
    from pathlib import Path

    from core.config_utils import update_key

    path = Path(args.directory).expanduser()
    if not path.is_dir():
        print(f"❌ 目录不存在：{path}")
        return 1
    update_key("asr.offline_dir", str(path), add_missing=True)
    found = [key for key in asr_models.MODELS if asr_models.model_path(asr_models.MODELS[key])]
    print(f"✅ 离线目录已设为 {path}；其中可用模型：{found or '无'}")
    return 0


def cmd_verify(args) -> int:
    if not asr_models.required_ready():
        print("❌ 对齐模型（ForcedAligner）缺失，Qwen 路径不可用。")
        return 1
    active = args.size or str(asr_models._config("asr.qwen_model", "1.7b"))
    if not asr_models.ready_for(active):
        print(f"❌ 档位 {active} 的权重缺失。")
        return 1
    print(f"✅ Qwen 可用：档位 {active}，对齐模型就绪，目录 {asr_models.model_root()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.models", description="Qwen3-ASR 模型管理")
    parser.add_argument("--json", action="store_true", help="机器可读输出（list/verify）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出模型状态").set_defaults(func=cmd_list)

    download = sub.add_parser("download", help="下载/续传模型")
    download.add_argument("keys", nargs="*", help="1.7b / 0.6b / aligner / all")
    download.add_argument("--source", default="auto", choices=["auto", "modelscope", "hf"])
    download.set_defaults(func=cmd_download)

    switch = sub.add_parser("switch", help="切换默认 Qwen 档位")
    switch.add_argument("size", choices=["1.7b", "0.6b"])
    switch.set_defaults(func=cmd_switch)

    remove = sub.add_parser("remove", help="删除本项目内的模型目录")
    remove.add_argument("key", choices=list(asr_models.MODELS))
    remove.set_defaults(func=cmd_remove)

    offline = sub.add_parser("offline", help="指定离线模型目录")
    offline.add_argument("directory")
    offline.set_defaults(func=cmd_offline)

    verify = sub.add_parser("verify", help="校验 Qwen 是否可直接运行")
    verify.add_argument("--size", choices=["1.7b", "0.6b"], default="")
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
