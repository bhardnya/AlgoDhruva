#!/usr/bin/env bash
# ==============================================================================
# AlgoDhruva — Oracle Cloud Always Free VM Setup Script (Ubuntu 22.04 / 24.04)
# Supports both AMD64 (VM.Standard.E2.1.Micro) and ARM64 (VM.Standard.A1.Flex).
# Keeps the bot + FastAPI + Streamlit UI running 24/7 with auto-restart.
# ==============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/AlgoDhruva}"
REPO_URL="${REPO_URL:-https://github.com/bhardnya/AlgoDhruva.git}"

echo "[1/6] Checking swap space (protects 1GB E2.1.Micro VMs during builds)..."
if [ ! -f /swapfile ] && [ "$(free -m | awk '/^Mem:/{print $2}')" -lt 2500 ]; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo "Created 2GB swapfile."
fi

echo "[2/6] Installing Docker & Git..."
sudo apt-get update -y
sudo apt-get install -y ca-certificates curl git ufw iptables-persistent
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
fi

echo "[3/6] Cloning / Updating AlgoDhruva repository..."
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only
else
  git clone "$REPO_URL" "$APP_DIR"
fi

cd "$APP_DIR"
mkdir -p logs data_cache reports db
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example — remember to fill in your Delta API & WhatsApp keys!"
fi

echo "[4/6] Opening Oracle Ubuntu firewall ports (22, 8000, 8501)..."
# Oracle Cloud Ubuntu images block extra ports in iptables by default.
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8501 -j ACCEPT || true
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8000 -j ACCEPT || true
sudo netfilter-persistent save || true

echo "[5/6] Building and starting Docker containers (restart: always)..."
sudo docker compose up --build -d

echo "[6/6] Installing systemd auto-boot & watchdog service..."
sed "s|__APP_DIR__|$APP_DIR|g" "$APP_DIR/deploy/oracle/algodhruva.service" \
  | sudo tee /etc/systemd/system/algodhruva.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable algodhruva.service
sudo systemctl restart algodhruva.service

PUBLIC_IP=$(curl -fsSL https://ifconfig.me || echo "<ORACLE_VM_PUBLIC_IP>")
echo "======================================================================"
echo "AlgoDhruva is now running 24/7 on Oracle Cloud!"
echo "Dashboard UI : http://${PUBLIC_IP}:8501"
echo "API Health   : http://${PUBLIC_IP}:8000/health"
echo "IMPORTANT    : In Oracle Cloud Console -> VCN -> Security Lists,"
echo "               add Ingress Rules for TCP ports 8501 (UI) and 8000 (API)."
echo "======================================================================"
