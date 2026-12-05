# Deploy AlgoDhruva 24/7 on Oracle Cloud (Always Free Tier)

Oracle Cloud Infrastructure (**OCI Always Free**) gives you a real Linux VM that **never sleeps** and runs 24/7 at **$0/month**:
- **Best Choice:** `VM.Standard.A1.Flex` (Ampere ARM64, up to 4 OCPUs / 24 GB RAM Always Free)
- **Fallback Choice:** `VM.Standard.E2.1.Micro` (AMD64, 1 OCPU / 1 GB RAM Always Free — `setup_oracle.sh` auto-creates a 2 GB swapfile)

---

## Step 1 — Create the Free Oracle VM
1. Sign in to [cloud.oracle.com](https://cloud.oracle.com/) → **Compute → Instances → Create Instance**.
2. **Image:** `Ubuntu 24.04` (or `Ubuntu 22.04`).
3. **Shape:** Select **Always Free Eligible** (`VM.Standard.A1.Flex` with 2 OCPUs / 12 GB RAM, or `VM.Standard.E2.1.Micro`).
4. **Networking:** Assign a **Public IPv4 address** and download your SSH private key (`.key`).

## Step 2 — Open Firewall Ports in OCI Console
1. Open your VM's **Subnet → Security List → Add Ingress Rules**:
   - Source CIDR: `0.0.0.0/0` (or your own IP for extra security), Protocol: `TCP`, Destination Port: **`8501`** (Streamlit UI + 2FA Admin Panel)
   - *(Optional)* Destination Port: **`8000`** (FastAPI health/status API)

## Step 3 — Run One-Command Setup on the Oracle VM
SSH into your VM:
```bash
ssh -i your-oracle-key.key ubuntu@<YOUR_ORACLE_PUBLIC_IP>
```
Run the automated setup script:
```bash
curl -fsSL https://raw.githubusercontent.com/bhardnya/AlgoDhruva/main/deploy/oracle/setup_oracle.sh | bash
```

## Step 4 — Configure Secrets & Google Authenticator 2FA
1. Edit `~/AlgoDhruva/.env` with your Delta Exchange **Trade-Only** API key/secret and WhatsApp/Telegram tokens:
   ```bash
   nano ~/AlgoDhruva/.env
   cd ~/AlgoDhruva && sudo docker compose restart
   ```
2. Open `http://<YOUR_ORACLE_PUBLIC_IP>:8501` in your browser.
3. On the right-side **Admin Panel • Google Authenticator 2FA**, create your Admin password, scan the QR code in **Google Authenticator**, and enter the 6-digit code to lock your controls.

---

## Useful 24/7 Operations Commands
```bash
# View live logs
cd ~/AlgoDhruva && sudo docker compose logs -f

# Check container health
sudo docker compose ps

# Update from GitHub & restart cleanly
cd ~/AlgoDhruva && git pull && sudo docker compose up --build -d
```
