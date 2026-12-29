"""离线检查 Git 可见文档中的本地 Markdown 链接、HTML 图片及页面入口。"""
from __future__ import annotations

import posixpath
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"!?\[[^\]]*\]\((<[^>]+>|[^\s)]+)(?:\s+[^)]*)?\)")
HTML = re.compile(r"""<(?:img|a)\b[^>]*?\b(?:src|href)\s*=\s*["']([^"']+)["']""", re.I)


def main() -> int:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT, capture_output=True, encoding="utf-8", check=True,
    )
    # 用 Git 路径核对大小写，避免本机能打开而仓库页面失效。
    paths = {p for p in result.stdout.split("\0") if p and (ROOT / p).is_file()}
    files = sorted(p for p in paths if p.lower().endswith(".md"))
    if not files:
        print("没有找到可检查的 Markdown 文档，请在完整的 Git 副本中执行。")
        return 1
    paths.update(parent.as_posix() for p in list(paths) for parent in Path(p).parents)
    errors = []
    count = 0
    for name in files:
        path = ROOT / name
        fence = None
        for line_no, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            marker = re.match(r"^\s*(`{3,}|~{3,})", line)
            if marker:
                token = marker[1]
                if fence is None:
                    fence = token
                elif token[0] == fence[0] and len(token) >= len(fence):
                    fence = None
                continue
            if fence:
                continue
            for link in LINK.findall(line) + HTML.findall(line):
                url = urlsplit(link.strip("<>"))
                if url.scheme or url.netloc or not url.path:
                    continue
                target = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(url.path)))
                count += 1
                if target not in paths:
                    errors.append(f"{name}:{line_no}: 路径缺失、未纳入仓库或大小写不符 {url.path}")
    for error in errors:
        print(error)
    print(f"检查了 {len(files)} 份 Markdown 文档中的 {count} 个本地链接，发现 {len(errors)} 处异常。")
    return int(bool(errors))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
