#!/usr/bin/env bash
# AI 助手 - 从 GitHub 拉最新代码更新（不用再手动上传 zip）
# 用法：sudo bash /opt/ai-producer/update_github.sh            （仓库名写在 /opt/ai-producer/github_repo.txt，如 yourname/ai-assistant）
set -e
APP=/opt/ai-producer
REPO=${1:-$(cat "$APP/github_repo.txt" 2>/dev/null)}
BRANCH=${2:-main}
if [ -z "$REPO" ]; then echo "不知道仓库名：echo 用户名/仓库名 | sudo tee $APP/github_repo.txt"; exit 1; fi
HOME_DIR=$(getent passwd "${SUDO_USER:-$USER}" | cut -d: -f6)
OUT="$HOME_DIR/ai-producer-update-github.zip"
SRC="https://codeload.github.com/$REPO/zip/refs/heads/$BRANCH"
ok=""
for URL in "$SRC" "https://ghfast.top/$SRC" "https://gh-proxy.com/$SRC"; do
  echo "==> 下载 $URL"
  if curl -fsSL --max-time 60 -o "$OUT.tmp" "$URL" && unzip -tq "$OUT.tmp" >/dev/null 2>&1; then ok=1; break; fi
done
[ -n "$ok" ] || { echo "下载失败（GitHub 和镜像都连不上）"; exit 1; }
# GitHub 的 zip 里多一层目录，拍平后再交给 update.sh
T=$(mktemp -d); unzip -q "$OUT.tmp" -d "$T"; rm -f "$OUT.tmp"
D=$(find "$T" -mindepth 1 -maxdepth 1 -type d | head -1)
rm -f "$OUT"
python3 - "$D" "$OUT" <<'PY'
import sys, zipfile, pathlib
src, out = pathlib.Path(sys.argv[1]), sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in src.iterdir():
        if f.is_file():
            z.write(f, f.name)
PY
rm -rf "$T"
chown "${SUDO_USER:-$USER}" "$OUT" 2>/dev/null || true
bash "$APP/update.sh"
