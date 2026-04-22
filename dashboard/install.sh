#!/bin/bash
set -e
echo "Instalando Flask..."
pip install flask --break-system-packages -q
echo "Creando servicio systemd..."
cat > /etc/systemd/system/olas-dashboard.service << 'SVCEOF'
[Unit]
Description=Olas Agent Dashboard
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/omen-resolver
EnvironmentFile=/root/omen-resolver/.env
ExecStart=/usr/bin/python3 /root/omen-resolver/dashboard/app.py
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SVCEOF
systemctl daemon-reload
systemctl enable olas-dashboard
systemctl restart olas-dashboard
sleep 2
STATUS=$(systemctl is-active olas-dashboard)
if [ "$STATUS" = "active" ]; then
  IP=$(curl -s ifconfig.me 2>/dev/null || hostname -I | awk '{print $1}')
  echo "Dashboard activo! Abre: http://${IP}:8080"
else
  echo "Error. Logs:"
  journalctl -u olas-dashboard -n 20 --no-pager
fi
