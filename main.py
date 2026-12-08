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


@app.get("/balance", dependencies=[Depends(require_auth)])
def get_balance(name: str = Query(..., min_length=1, description="Full name of the account holder")):
    wanted = " ".join(name.split()).casefold()
    for account in load_accounts():
        if account["name"].casefold() == wanted:
            return {"balance": account["balance"], "currency": account["currency"]}
    raise HTTPException(status_code=404, detail=f"No account found for '{name}'")
