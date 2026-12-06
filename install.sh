#!/usr/bin/env bash
# AI 制片人 - 服务器一键安装（Ubuntu）
set -e
APP=/opt/ai-producer
cd "$APP"

echo "==> [1/4] 安装系统依赖…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null
apt-get install -y python3 python3-venv python3-pip unzip >/dev/null

echo "==> [2/4] 创建运行环境…"
if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
MIRROR=https://mirrors.cloud.tencent.com/pypi/simple
.venv/bin/pip install -q --upgrade pip -i "$MIRROR" || .venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt -i "$MIRROR" || .venv/bin/pip install -q -r requirements.txt

echo "==> [3/4] 填写密钥…"
if [ ! -f config.json ]; then
  .venv/bin/python -c "import bot; bot.first_run_setup()"
else
  echo "已有 config.json，跳过（想重填就删掉它再运行本脚本）"
fi
chmod 600 config.json

echo "==> [4/4] 设置开机自启、崩溃自动重启…"
cat > /etc/systemd/system/ai-producer.service <<EOF
[Unit]
Description=AI Producer Feishu Bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python $APP/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable ai-producer >/dev/null 2>&1
systemctl restart ai-producer
sleep 8
echo
echo "================ 最近日志 ================"
journalctl -u ai-producer -n 15 --no-pager
echo "=========================================="
echo "如果上面出现“机器人已启动”和 connected to wss://，就成功了。"
echo "去飞书给机器人发“状态”试试。"
