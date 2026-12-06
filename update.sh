#!/usr/bin/env bash
# AI 助手 - 更新：用主目录里最新的 ai-producer-update-*.zip 更新程序（不动配置、大脑、资产）
set -e
APP=/opt/ai-producer
HOME_DIR=$(getent passwd "${SUDO_USER:-$USER}" | cut -d: -f6)
PKG=$(ls -t "$HOME_DIR"/ai-producer-update-*.zip ~/ai-producer-update-*.zip 2>/dev/null | head -1)
if [ -z "$PKG" ]; then
  echo "没找到更新包（文件名应为 ai-producer-update-xxx.zip，放在主目录）"; exit 1
fi
echo "==> 使用更新包：$PKG"
BK="$APP/backup/$(date +%Y%m%d_%H%M%S)"
mkdir -p "$BK"
cp "$APP"/*.py "$APP"/*.sh "$APP"/requirements.txt "$APP"/rules.md "$BK"/ 2>/dev/null || true
TMP=$(mktemp -d)
unzip -o -q "$PKG" -d "$TMP"
# 只更新程序文件；config.json、brain/、assets/、outputs/ 永远不动
find "$TMP" -maxdepth 1 -type f \( -name '*.py' -o -name '*.sh' -o -name 'requirements.txt' -o -name 'rules.md' \) -exec cp {} "$APP"/ \;
rm -rf "$TMP"
if ! "$APP/.venv/bin/python" -m py_compile "$APP"/*.py; then
  echo "新代码有错误，已恢复旧版本"; cp "$BK"/* "$APP"/; exit 1
fi
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt" -i https://mirrors.cloud.tencent.com/pypi/simple || "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"
systemctl restart ai-producer
sleep 8
journalctl -u ai-producer -n 8 --no-pager -o cat
echo "更新完成（旧版本备份在 $BK）。去飞书发“状态”看看版本号。"
