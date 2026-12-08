import json
import os
import secrets
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

DATA_FILE = Path(__file__).parent / "accounts.json"
API_USER = os.environ.get("BANK_API_USER", "admin")
API_PASSWORD = os.environ["BANK_API_PASSWORD"]

BANK_CODE = "NRTH"
BIC = "NRTHROBU"

app = FastAPI(
    title="North Bank API",
    version="1.1.0",
    description=(
        "Mock API of North Bank, a minimalist Romanian bank that lets customers store money and make transfers. "
        "All data is fictional and read-only. Every endpoint except `/health` requires HTTP Basic authentication. "
        "Customers are looked up by full name (case-insensitive)."
    ),
    openapi_tags=[
        {"name": "Accounts", "description": "Account details and balance."},
        {"name": "Transactions", "description": "Transaction history and summaries."},
        {"name": "Transfers", "description": "Stateless checks of what a transfer would cost and whether it is allowed."},
        {"name": "Bank", "description": "Bank-wide information: fees, limits and interest."},
        {"name": "System", "description": "Service health."},
    ],
)
security = HTTPBasic()


class TransferMethod(str, Enum):
    internal = "internal"
    standard = "standard"
    instant = "instant"
    swift = "swift"


class TransactionType(str, Enum):
    incoming_transfer = "incoming_transfer"
    outgoing_transfer = "outgoing_transfer"
    fee = "fee"
    interest = "interest"


FEES = {
    TransferMethod.internal: 0.0,
    TransferMethod.standard: 0.0,
    TransferMethod.instant: 2.0,
    TransferMethod.swift: 30.0,
}
ARRIVAL = {
    TransferMethod.internal: "Instantly, 24/7.",
    TransferMethod.standard: "Same business day if sent before 16:00, otherwise the next business day.",
    TransferMethod.instant: "Within 10 seconds.",
    TransferMethod.swift: "1 to 3 business days.",
}
PER_TRANSFER_LIMIT = 25_000.0
INSTANT_LIMIT = 10_000.0
SMS_CONFIRMATION_ABOVE = 5_000.0


class ErrorResponse(BaseModel):
    detail: str


class Balance(BaseModel):
    balance: float = Field(examples=[12450.75])
    currency: str = Field(examples=["RON"])


class AccountDetails(BaseModel):
    name: str = Field(examples=["Andrei Popescu"])
    iban: str = Field(examples=["RO49NRTH0000000000000001"])
    bic: str = Field(examples=[BIC])
    balance: float = Field(examples=[12450.75])
    currency: str = Field(examples=["RON"])
    opened_on: date = Field(description="Date of the first transaction on the account.")
    transaction_count: int


class Transaction(BaseModel):
    id: str = Field(examples=["TXN-00002"])
    date: datetime = Field(description="Romania local time.")
    type: TransactionType
    amount: float = Field(description="Signed amount: negative means money left the account.", examples=[-2200.0])
    currency: str = Field(examples=["RON"])
    counterparty: str = Field(examples=["Vasile Sandu"])
    description: str = Field(examples=["Rent"])
    method: TransferMethod | None = Field(description="Null for fees and interest.")
    balance_after: float = Field(description="Account balance right after this transaction.")


class TransactionPage(BaseModel):
    total: int = Field(description="Number of transactions matching the filters, before limit and offset.")
    transactions: list[Transaction] = Field(description="Newest first.")


class TransactionSummary(BaseModel):
    date_from: date | None
    date_to: date | None
    currency: str
    total_in: float = Field(description="Sum of incoming transfers.")
    total_out: float = Field(description="Sum of outgoing transfers, as a positive number.")
    fees: float = Field(description="Sum of fees paid, as a positive number.")
    interest: float = Field(description="Sum of interest received (net of tax).")
    net_change: float = Field(description="total_in + interest - total_out - fees.")
    transaction_count: int


class Limits(BaseModel):
    per_transfer: float
    daily: float
    monthly: float
    instant_per_transfer: float
    sms_confirmation_above: float = Field(description="Transfers above this amount need an extra SMS code.")


class PriceList(BaseModel):
    currency: str
    transfer_fees: dict[TransferMethod, float]
    monthly_maintenance_fee: float
    fx_margin_percent: float = Field(description="Margin added to the BNR reference rate for RON/EUR conversion.")
    interest_rate_percent: float = Field(description="Annual rate, paid monthly.")
    interest_cap: float = Field(description="Interest is paid only on balances up to this amount.")
    interest_tax_percent: float
    limits: Limits


class QuoteRequest(BaseModel):
    name: str = Field(min_length=1, examples=["Maria Ionescu"])
    amount: float = Field(gt=0, description="Amount to send, in RON.", examples=[1500.0])
    method: TransferMethod


class QuoteResponse(BaseModel):
    allowed: bool = Field(description="False when any rule is broken; see `reasons`.")
    amount: float
    fee: float
    total_debit: float = Field(description="amount + fee.")
    balance_after: float = Field(description="Balance after the transfer. May be negative if funds are insufficient.")
    requires_sms_confirmation: bool
    estimated_arrival: str
    reasons: list[str] = Field(description="Why the transfer is not allowed. Empty when allowed.")


class Health(BaseModel):
    status: str = Field(examples=["ok"])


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


def filter_transactions(account: dict, date_from: date | None, date_to: date | None) -> list[dict]:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must not be after date_to")
    return [
        t
        for t in account["transactions"]
        if (not date_from or datetime.fromisoformat(t["date"]).date() >= date_from)
        and (not date_to or datetime.fromisoformat(t["date"]).date() <= date_to)
    ]


Name = Annotated[str, Query(min_length=1, description="Full name of the account holder, case-insensitive.")]
DateFrom = Annotated[date | None, Query(description="Only include transactions on or after this date.")]
DateTo = Annotated[date | None, Query(description="Only include transactions on or before this date.")]

secured = APIRouter(
    dependencies=[Depends(require_auth)],
    responses={401: {"model": ErrorResponse, "description": "Missing or invalid credentials."}},
)
not_found = {404: {"model": ErrorResponse, "description": "No account with that name."}}


@app.get("/health", tags=["System"], summary="Health check (no authentication)")
def health() -> Health:
    return Health(status="ok")


@secured.get("/balance", tags=["Accounts"], summary="Get an account balance", responses=not_found)
def get_balance(name: Name) -> Balance:
    account = find_account(name)
    return Balance(balance=account["balance"], currency=account["currency"])


@secured.get("/account", tags=["Accounts"], summary="Get account details", responses=not_found)
def get_account(name: Name) -> AccountDetails:
    account = find_account(name)
    transactions = account["transactions"]
    return AccountDetails(
        name=account["name"],
        iban=account["iban"],
        bic=BIC,
        balance=account["balance"],
        currency=account["currency"],
        opened_on=min(datetime.fromisoformat(t["date"]).date() for t in transactions),
        transaction_count=len(transactions),
    )


@secured.get("/transactions", tags=["Transactions"], summary="List transaction history", responses=not_found)
def get_transactions(
    name: Name,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum number of transactions to return.")] = 20,
    offset: Annotated[int, Query(ge=0, description="Number of newest transactions to skip.")] = 0,
    type: Annotated[TransactionType | None, Query(description="Only include this transaction type.")] = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> TransactionPage:
    account = find_account(name)
    matching = [
        t for t in filter_transactions(account, date_from, date_to) if type is None or t["type"] == type.value
    ]
    newest_first = sorted(matching, key=lambda t: (t["date"], t["id"]), reverse=True)
    return TransactionPage(total=len(newest_first), transactions=newest_first[offset : offset + limit])


@secured.get(
    "/transactions/{transaction_id}",
    tags=["Transactions"],
    summary="Get one transaction",
    responses={404: {"model": ErrorResponse, "description": "No account or transaction found."}},
)
def get_transaction(transaction_id: str, name: Name) -> Transaction:
    account = find_account(name)
    for t in account["transactions"]:
        if t["id"] == transaction_id:
            return Transaction(**t)
    raise HTTPException(status_code=404, detail=f"No transaction '{transaction_id}' for '{account['name']}'")


@secured.get(
    "/transactions-summary",
    tags=["Transactions"],
    summary="Summarize money in, money out, fees and interest",
    responses=not_found,
)
def get_summary(name: Name, date_from: DateFrom = None, date_to: DateTo = None) -> TransactionSummary:
    account = find_account(name)
    transactions = filter_transactions(account, date_from, date_to)

    def total(kind: TransactionType) -> float:
        return round(sum(t["amount"] for t in transactions if t["type"] == kind.value), 2)

    total_in = total(TransactionType.incoming_transfer)
    total_out = -total(TransactionType.outgoing_transfer)
    fees = -total(TransactionType.fee)
    interest = total(TransactionType.interest)
    return TransactionSummary(
        date_from=date_from,
        date_to=date_to,
        currency=account["currency"],
        total_in=total_in,
        total_out=total_out,
        fees=fees,
        interest=interest,
        net_change=round(total_in + interest - total_out - fees, 2),
        transaction_count=len(transactions),
    )


@secured.post(
    "/transfers/quote",
    tags=["Transfers"],
    summary="Check what a transfer would cost and whether it is allowed",
    description="Stateless: nothing is sent or stored. Checks the fee, the per-transfer and instant limits, and the balance.",
    responses=not_found,
)
def quote_transfer(request: QuoteRequest) -> QuoteResponse:
    account = find_account(request.name)
    fee = FEES[request.method]
    total_debit = round(request.amount + fee, 2)
    balance_after = round(account["balance"] - total_debit, 2)

    reasons = []
    if request.amount > PER_TRANSFER_LIMIT:
        reasons.append(f"Amount exceeds the per-transfer limit of {PER_TRANSFER_LIMIT:,.0f} RON.")
    if request.method == TransferMethod.instant and request.amount > INSTANT_LIMIT:
        reasons.append(f"Amount exceeds the instant transfer limit of {INSTANT_LIMIT:,.0f} RON.")
    if balance_after < 0:
        reasons.append("Insufficient funds to cover the amount and the fee.")

    return QuoteResponse(
        allowed=not reasons,
        amount=request.amount,
        fee=fee,
        total_debit=total_debit,
        balance_after=balance_after,
        requires_sms_confirmation=request.amount > SMS_CONFIRMATION_ABOVE,
        estimated_arrival=ARRIVAL[request.method],
        reasons=reasons,
    )


@secured.get("/fees", tags=["Bank"], summary="Get the price list, limits and interest terms")
def get_fees() -> PriceList:
    return PriceList(
        currency="RON",
        transfer_fees=FEES,
        monthly_maintenance_fee=0.0,
        fx_margin_percent=0.5,
        interest_rate_percent=1.0,
        interest_cap=50_000.0,
        interest_tax_percent=10.0,
        limits=Limits(
            per_transfer=PER_TRANSFER_LIMIT,
            daily=50_000.0,
            monthly=200_000.0,
            instant_per_transfer=INSTANT_LIMIT,
            sms_confirmation_above=SMS_CONFIRMATION_ABOVE,
        ),
    )


app.include_router(secured)
