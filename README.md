# North Bank Balance API

`GET /balance?name=<full name>` returns `{"balance": 12450.75, "currency": "RON"}`, or 404 if the name is unknown.
Names are case-insensitive. Mock data lives in `accounts.json`. Interactive docs are at `/docs`.

`GET /transactions?name=<full name>&limit=20&offset=0` returns `{"total": 16, "transactions": [...]}`, newest first
(`limit` 1-100, default 20). Each transaction has `id`, `date`, `type` (`incoming_transfer`, `outgoing_transfer`, `fee`,
`interest`), signed `amount`, `currency`, `counterparty`, `description`, `method` (`internal`, `standard`, `instant`,
`swift`, or null) and `balance_after`. Amounts are signed (negative = money out) and the history always adds up to the
account's current balance.

Both endpoints require HTTP Basic auth. Set the environment variable `BANK_API_PASSWORD` (required; the app won't start
without it) and optionally `BANK_API_USER` (defaults to `admin`). Without credentials the API returns 401.

## Deploy on Vercel

Import the GitHub repo, leave Build Command and Output Directory empty, and add `BANK_API_PASSWORD` (and optionally
`BANK_API_USER`) under Environment Variables. Vercel finds the FastAPI `app` in `main.py` on its own.

## Run on a Google Cloud VM (Debian/Ubuntu e2-micro or e2-small)

1. Copy this folder to the VM, e.g. from your machine:
   `gcloud compute scp --recurse balance_api <vm-name>:~ --zone <zone>`
2. On the VM:
   ```
   sudo apt update && sudo apt install -y python3-venv
   cd ~/balance_api
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   BANK_API_PASSWORD='your-password' .venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
   ```
3. Open port 8000 to the internet (run from anywhere with gcloud):
   ```
   gcloud compute firewall-rules create allow-balance-api \
     --allow tcp:8000 --source-ranges 0.0.0.0/0 --direction INGRESS
   ```
   If the VM has network tags, add `--target-tags <tag>`.
4. Test from anywhere, using the VM's external IP:
   `curl -u 'admin:your-password' "http://<EXTERNAL_IP>:8000/balance?name=Maria%20Ionescu"`

To keep it running after you log out, use a systemd unit:

```
sudo tee /etc/systemd/system/balance-api.service >/dev/null <<EOF
[Unit]
Description=North Bank Balance API
After=network.target

[Service]
WorkingDirectory=$HOME/balance_api
Environment=BANK_API_PASSWORD=your-password
ExecStart=$HOME/balance_api/.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always
User=$USER

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl enable --now balance-api
```

## Notes

- Plain HTTP (the VM setup) sends Basic auth credentials unencrypted. Fine for mock data only; Vercel serves HTTPS.
