"""打发布包：`dist/VideoLingo-<版本>.zip` + `SHA256SUMS`。

只打包代码/文档/脚本，排除：
  .git .venv .python _model_cache _downloads output results logs .state .bench
  ffmpeg dist __pycache__ *.pyc *.log *.part
（模型与虚拟环境太大且因机器而异；便携使用=整个项目目录拷贝。）
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_DIRS = {
    ".git", ".venv", ".python", "_model_cache", "_downloads", "output", "results",
    "logs", ".state", ".bench", "ffmpeg", "dist", "__pycache__", ".pytest_cache",
    ".idea", ".vscode",
}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".log", ".part", ".tmp")


def version() -> str:
    text = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else "0.0.0"


def _iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part in EXCLUDE_DIRS for part in relative.parts):
            continue
        # 缓存目录都是点开头的（.cache/.pip-cache/.uv-cache/.mypy_cache…）；
        # 只放行 .github，保留根目录的 .gitignore 等文件。
        if any(part.startswith(".") and part != ".github" for part in relative.parts[:-1]):
            continue
        if path.suffix.lower() in EXCLUDE_SUFFIXES:
            continue
        yield relative


def build(root: Path = ROOT, output: Path | None = None) -> tuple[Path, str]:
    root = Path(root)
    output = Path(output) if output else root / "dist" / f"VideoLingo-{version()}.zip"
    output.parent.mkdir(parents=True, exist_ok=True)
    files = list(_iter_files(root))
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in files:
            archive.write(root / relative, arcname=str(relative).replace("\\", "/"))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    (output.parent / "SHA256SUMS").write_text(
        f"{digest}  {output.name}\n", encoding="utf-8")
    return output, digest


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="打 VideoLingo 发布包")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    path, digest = build(Path(args.root), Path(args.output) if args.output else None)
    print(f"✅ {path}")
    print(f"SHA256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
