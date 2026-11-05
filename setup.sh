#!/bin/bash
set -e

apt update && apt install -y python3-venv python3-pip git

cd /opt/budget-bot
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

cat << 'EOF' > /etc/systemd/system/budget-bot.service
[Unit]
Description=Budget Bot and Web
After=network.target

[Service]
User=root
WorkingDirectory=/opt/budget-bot
ExecStart=/opt/budget-bot/venv/bin/python main.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable budget-bot
systemctl restart budget-bot

echo "✅ Установка завершена! Веб-панель доступна по адресу: http://IP_ВАШЕГО_VPS:8000"
