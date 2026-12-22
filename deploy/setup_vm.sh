#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${1:-$HOME/bot_trading}"
USER_NAME="$(whoami)"

echo "=== [1/6] Configurando zona horaria UTC ==="
sudo timedatectl set-timezone UTC || true

echo "=== [2/6] Creando 2 GB de Swap (antes de pip install en e2-micro) ==="
if [ ! -f /swapfile ]; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "=== [3/6] Instalando paquetes base del sistema ==="
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git

echo "=== [4/6] Creando entorno virtual e instalando dependencias ==="
cd "$APP_DIR"
python3 -m venv .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt

echo "=== [5/6] Inicializando state.json en modo PAPER (si no existe) ==="
if [ ! -f "$APP_DIR/state.json" ]; then
  ./.venv/bin/python -c "from bot.state_store import load_state; load_state(create_if_missing=True)"
fi

if [ -f "$APP_DIR/.env" ]; then
  chmod 600 "$APP_DIR/.env"
fi

echo "=== [6/6] Instalando y activando unidades systemd ==="
for unit in "$APP_DIR"/deploy/quant-*.service "$APP_DIR"/deploy/quant-*.timer; do
  name="$(basename "$unit")"
  sed -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__USER__|$USER_NAME|g" "$unit" | sudo tee "/etc/systemd/system/$name" >/dev/null
done

sudo systemctl daemon-reload
sudo systemctl enable --now quant-heartbeat.service quant-dashboard.service
sudo systemctl enable --now quant-scanner.timer quant-news.timer quant-weekly.timer

echo "=== Despliegue completado. Siguiente paso: poblar datos y ejecutar pytest ==="
echo "  cd $APP_DIR && ./.venv/bin/python -m bot.ingest_history"
echo "  ./.venv/bin/python -m bot.news_ingest"
echo "  ./.venv/bin/python -m pytest -q"
