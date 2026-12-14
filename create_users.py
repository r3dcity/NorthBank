"""Create customer logins for every account in accounts.json that has none yet.

Writes password hashes to users.json and the one-time plain passwords to demo_credentials.txt (git-ignored).
Usage: python create_users.py
"""
import hashlib
import json
import secrets
from pathlib import Path

HERE = Path(__file__).parent
ITERATIONS = 100_000

accounts = json.loads((HERE / "accounts.json").read_text(encoding="utf-8"))
users_file = HERE / "users.json"
users = json.loads(users_file.read_text(encoding="utf-8")) if users_file.exists() else {}
known_ibans = {u["iban"] for u in users.values()}

lines = []
for account in accounts:
    if account["iban"] in known_ibans:
        continue
    username = ".".join(account["name"].casefold().split())
    password = secrets.token_urlsafe(9)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    users[username] = {"iban": account["iban"], "salt": salt.hex(), "iterations": ITERATIONS, "hash": digest.hex()}
    lines.append(f"{username}\t{password}\t({account['name']})")

users_file.write_text(json.dumps(users, indent=2) + "\n", encoding="utf-8")
if lines:
    with (HERE / "demo_credentials.txt").open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
print(f"Created {len(lines)} login(s). Passwords are in demo_credentials.txt")
