#!/usr/bin/env bash
# i-home.life Git hooks 安装入口
#
# 机制：`git config core.hooksPath .githooks`（不依赖 pre-commit 二进制，
# 离线可用；若本机装了 pre-commit，`.githooks/pre-commit` 会叠加运行
# `.pre-commit-config.yaml` 的框架门禁）。
#
# 用法:
#   bash scripts/install-git-hooks.sh          # 安装
#   bash scripts/install-git-hooks.sh --check  # 只检查是否已生效
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ ! -d .git ]; then
    echo "❌ 未在仓库根目录找到 .git（当前: $ROOT）" >&2
    exit 2
fi

if [ "${1:-}" = "--check" ]; then
    current="$(git config --get core.hooksPath || true)"
    if [ "$current" = ".githooks" ]; then
        echo "✅ core.hooksPath=.githooks 已生效"
        exit 0
    fi
    echo "❌ core.hooksPath 未指向 .githooks（当前: ${current:-<未设置>}）" >&2
    echo "   修复: bash scripts/install-git-hooks.sh" >&2
    exit 1
fi

git config core.hooksPath .githooks
for hook in .githooks/*; do
    [ -f "$hook" ] && chmod +x "$hook"
done

echo "✅ 已设置 core.hooksPath=.githooks（$ROOT）"
echo "   提交时生效的钩子:"
for hook in .githooks/*; do
    [ -x "$hook" ] && echo "     - $(basename "$hook")"
done

if command -v pre-commit >/dev/null 2>&1; then
    echo "ℹ️  检测到 pre-commit：提交时叠加运行 .pre-commit-config.yaml"
else
    echo "ℹ️  未安装 pre-commit：仅运行零依赖敏感信息扫描（需要框架门禁请 pip install pre-commit）"
fi

echo "验证: bash scripts/install-git-hooks.sh --check"
