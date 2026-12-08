import json
import os
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

DATA_FILE = Path(__file__).parent / "accounts.json"
API_USER = os.environ.get("BANK_API_USER", "admin")
API_PASSWORD = os.environ["BANK_API_PASSWORD"]

app = FastAPI(title="North Bank Balance API")
security = HTTPBasic()


def require_auth(credentials: Annotated[HTTPBasicCredentials, Depends(security)]) -> None:
    user_ok = secrets.compare_digest(credentials.username.encode(), API_USER.encode())
    password_ok = secrets.compare_digest(credentials.password.encode(), API_PASSWORD.encode())
    if not (user_ok and password_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )


def load_accounts() -> list[dict]:
    with DATA_FILE.open(encoding="utf-8") as f:
        return json.load(f)


def find_account(name: str) -> dict:
    wanted = " ".join(name.split()).casefold()
    for account in load_accounts():
        if account["name"].casefold() == wanted:
            return account
    raise HTTPException(status_code=404, detail=f"No account found for '{name}'")


@app.get("/balance", dependencies=[Depends(require_auth)])
def get_balance(name: str = Query(..., min_length=1, description="Full name of the account holder")):
    account = find_account(name)
    return {"balance": account["balance"], "currency": account["currency"]}


@app.get("/transactions", dependencies=[Depends(require_auth)])
def get_transactions(
    name: str = Query(..., min_length=1, description="Full name of the account holder"),
    limit: int = Query(20, ge=1, le=100, description="Maximum number of transactions to return"),
    offset: int = Query(0, ge=0, description="Number of newest transactions to skip"),
):
    account = find_account(name)
    newest_first = sorted(account["transactions"], key=lambda t: (t["date"], t["id"]), reverse=True)
    return {
        "total": len(newest_first),
        "transactions": newest_first[offset : offset + limit],
    }
