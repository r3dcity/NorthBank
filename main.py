import hashlib
import json
import os
import secrets
import threading
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

# Both files can be redirected with env vars (handy for tests, so they don't modify the real data).
DATA_FILE = Path(os.environ.get("BANK_DATA_FILE") or Path(__file__).parent / "accounts.json")
USERS_FILE = Path(os.environ.get("BANK_USERS_FILE") or Path(__file__).parent / "users.json")
LOCAL_TZ = ZoneInfo("Europe/Bucharest")
DATA_LOCK = threading.Lock()  # serializes read-modify-write cycles on DATA_FILE (single-process only)
API_USER = os.environ.get("BANK_API_USER", "admin")
API_PASSWORD = os.environ["BANK_API_PASSWORD"]

BANK_CODE = "NRTH"
BIC = "NRTHROBU"

app = FastAPI(
    title="North Bank API",
    version="1.1.0",
    description=(
        "Mock API of North Bank, a minimalist Romanian bank that lets customers store money and make transfers. "
        "All data is fictional. Every endpoint except `/health` requires HTTP Basic authentication. "
        "The admin account can read every customer (looked up by full name, case-insensitive). "
        "Customers sign in with their own username and password and can only use the `/me` endpoints."
    ),
    openapi_tags=[
        {"name": "Customer", "description": "Self-service endpoints for a signed-in customer (`/me`)."},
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


class AccountListItem(BaseModel):
    name: str
    iban: str
    balance: float
    currency: str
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


class Principal(BaseModel):
    role: str = Field(description="`admin` or `customer`.")
    name: str | None = Field(default=None, description="Account holder name (customers only).")
    iban: str | None = Field(default=None, description="Own IBAN (customers only).")


def load_users() -> dict[str, dict]:
    if not USERS_FILE.exists():
        return {}
    with USERS_FILE.open(encoding="utf-8") as f:
        return json.load(f)


def load_accounts() -> list[dict]:
    with DATA_FILE.open(encoding="utf-8") as f:
        return json.load(f)


def save_accounts(accounts: list[dict]) -> None:
    tmp = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
    tmp.write_text(json.dumps(accounts, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, DATA_FILE)  # atomic: a crash can't leave a half-written file


def authenticate(request: Request, credentials: Annotated[HTTPBasicCredentials, Depends(security)]) -> Principal:
    username, password = credentials.username, credentials.password
    admin_user_ok = secrets.compare_digest(username.encode(), API_USER.encode())
    admin_pass_ok = secrets.compare_digest(password.encode(), API_PASSWORD.encode())
    if admin_user_ok and admin_pass_ok:
        return Principal(role="admin")

    # Always run one PBKDF2 round, even for unknown users, so response time doesn't reveal which usernames exist.
    user = load_users().get(username.casefold())
    salt = bytes.fromhex(user["salt"]) if user else bytes(16)
    iterations = user["iterations"] if user else 100_000
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations).hex()
    if user and secrets.compare_digest(actual.encode(), user["hash"].encode()):
        account = next((a for a in load_accounts() if a["iban"] == user["iban"]), None)
        if account:
            return Principal(role="customer", name=account["name"], iban=account["iban"])

    # The dashboard sends X-Requested-With so a bad login doesn't trigger the browser's native Basic auth popup.
    headers = {} if request.headers.get("x-requested-with") else {"WWW-Authenticate": "Basic"}
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials", headers=headers)


def require_admin(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
    if principal.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return principal


def require_customer(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
    if principal.role != "customer":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This endpoint is for customer accounts")
    return principal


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

unauthorized = {401: {"model": ErrorResponse, "description": "Missing or invalid credentials."}}
forbidden = {403: {"model": ErrorResponse, "description": "Wrong kind of account for this endpoint."}}
secured = APIRouter(dependencies=[Depends(require_admin)], responses={**unauthorized, **forbidden})  # admin only
shared = APIRouter(dependencies=[Depends(authenticate)], responses=unauthorized)  # any signed-in user
me = APIRouter(prefix="/me", tags=["Customer"], responses={**unauthorized, **forbidden})  # customers only
not_found = {404: {"model": ErrorResponse, "description": "No account with that name."}}


# ---- shared logic: used by both the admin (by name) and customer (/me) endpoints ----


def account_details(account: dict) -> AccountDetails:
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


def transaction_page(
    account: dict, limit: int, offset: int, type: TransactionType | None, date_from: date | None, date_to: date | None
) -> TransactionPage:
    matching = [
        t for t in filter_transactions(account, date_from, date_to) if type is None or t["type"] == type.value
    ]
    newest_first = sorted(matching, key=lambda t: (t["date"], t["id"]), reverse=True)
    return TransactionPage(total=len(newest_first), transactions=newest_first[offset : offset + limit])


def transaction_summary(account: dict, date_from: date | None, date_to: date | None) -> TransactionSummary:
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


def check_transfer(balance: float, amount: float, method: TransferMethod) -> tuple[float, float, float, list[str]]:
    """Returns (fee, total_debit, balance_after, reasons the transfer is not allowed)."""
    fee = FEES[method]
    total_debit = round(amount + fee, 2)
    balance_after = round(balance - total_debit, 2)
    reasons = []
    if amount > PER_TRANSFER_LIMIT:
        reasons.append(f"Amount exceeds the per-transfer limit of {PER_TRANSFER_LIMIT:,.0f} RON.")
    if method == TransferMethod.instant and amount > INSTANT_LIMIT:
        reasons.append(f"Amount exceeds the instant transfer limit of {INSTANT_LIMIT:,.0f} RON.")
    if balance_after < 0:
        reasons.append("Insufficient funds to cover the amount and the fee.")
    return fee, total_debit, balance_after, reasons


def add_transaction(
    accounts: list[dict], account: dict, *, type: TransactionType, amount: float, counterparty: str,
    description: str, method: TransferMethod | None, when: str,
) -> dict:
    """Appends a transaction and updates the balance. The caller saves `accounts` afterwards."""
    next_id = max(int(t["id"].split("-")[1]) for a in accounts for t in a["transactions"]) + 1
    amount = round(amount, 2)
    account["balance"] = round(account["balance"] + amount, 2)
    transaction = {
        "id": f"TXN-{next_id:05d}",
        "date": when,
        "type": type.value,
        "amount": amount,
        "currency": account["currency"],
        "counterparty": counterparty,
        "description": description,
        "method": method.value if method else None,
        "balance_after": account["balance"],
    }
    account["transactions"].append(transaction)
    return transaction


def now_local() -> str:
    return datetime.now(LOCAL_TZ).replace(tzinfo=None).isoformat(timespec="seconds")


@app.get("/health", tags=["System"], summary="Health check (no authentication)")
def health() -> Health:
    return Health(status="ok")


@app.get("/dashboard", include_in_schema=False)
def dashboard() -> FileResponse:
    # Static page only; it contains no data and fetches everything through the authenticated endpoints.
    return FileResponse(Path(__file__).parent / "static" / "dashboard.html")


@secured.get("/accounts", tags=["Accounts"], summary="List all accounts (admin overview)")
def list_accounts() -> list[AccountListItem]:
    return [
        AccountListItem(
            name=a["name"],
            iban=a["iban"],
            balance=a["balance"],
            currency=a["currency"],
            transaction_count=len(a["transactions"]),
        )
        for a in load_accounts()
    ]


@secured.get("/balance", tags=["Accounts"], summary="Get an account balance", responses=not_found)
def get_balance(name: Name) -> Balance:
    account = find_account(name)
    return Balance(balance=account["balance"], currency=account["currency"])


@secured.get("/account", tags=["Accounts"], summary="Get account details", responses=not_found)
def get_account(name: Name) -> AccountDetails:
    return account_details(find_account(name))


@secured.get("/transactions", tags=["Transactions"], summary="List transaction history", responses=not_found)
def get_transactions(
    name: Name,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum number of transactions to return.")] = 20,
    offset: Annotated[int, Query(ge=0, description="Number of newest transactions to skip.")] = 0,
    type: Annotated[TransactionType | None, Query(description="Only include this transaction type.")] = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> TransactionPage:
    return transaction_page(find_account(name), limit, offset, type, date_from, date_to)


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
    return transaction_summary(find_account(name), date_from, date_to)


@secured.post(
    "/transfers/quote",
    tags=["Transfers"],
    summary="Check what a transfer would cost and whether it is allowed",
    description="Stateless: nothing is sent or stored. Checks the fee, the per-transfer and instant limits, and the balance.",
    responses=not_found,
)
def quote_transfer(request: QuoteRequest) -> QuoteResponse:
    account = find_account(request.name)
    fee, total_debit, balance_after, reasons = check_transfer(account["balance"], request.amount, request.method)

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


@shared.get("/whoami", tags=["Accounts"], summary="Who am I signed in as (admin or customer)")
def whoami(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
    return principal


@shared.get("/fees", tags=["Bank"], summary="Get the price list, limits and interest terms")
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


class DepositRequest(BaseModel):
    amount: float = Field(ge=0.01, le=100_000, description="Fictional money to add, in RON.", examples=[500.0])


class TransferRequest(BaseModel):
    to_iban: str = Field(min_length=5, max_length=40, description="IBAN of the recipient (spaces allowed).")
    amount: float = Field(ge=0.01, description="Amount to send, in RON.", examples=[150.0])
    method: TransferMethod
    description: str = Field(default="", max_length=140, examples=["Dinner split"])


class TransferResult(BaseModel):
    transaction: Transaction = Field(description="Your outgoing transaction.")
    recipient_name: str
    fee: float
    balance_after: float


def own_account(accounts: list[dict], principal: Principal) -> dict:
    account = next((a for a in accounts if a["iban"] == principal.iban), None)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    return account


@me.get("/account", summary="Your account details")
def my_account(principal: Annotated[Principal, Depends(require_customer)]) -> AccountDetails:
    return account_details(own_account(load_accounts(), principal))


@me.get("/transactions", summary="Your transaction history")
def my_transactions(
    principal: Annotated[Principal, Depends(require_customer)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    type: Annotated[TransactionType | None, Query()] = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> TransactionPage:
    return transaction_page(own_account(load_accounts(), principal), limit, offset, type, date_from, date_to)


@me.get("/transactions-summary", summary="Your money in, out, fees and interest")
def my_summary(
    principal: Annotated[Principal, Depends(require_customer)], date_from: DateFrom = None, date_to: DateTo = None
) -> TransactionSummary:
    return transaction_summary(own_account(load_accounts(), principal), date_from, date_to)


@me.post("/deposit", summary="Add fictional money to your balance (simulated top-up)")
def deposit(request: DepositRequest, principal: Annotated[Principal, Depends(require_customer)]) -> Transaction:
    with DATA_LOCK:
        accounts = load_accounts()
        account = own_account(accounts, principal)
        transaction = add_transaction(
            accounts, account, type=TransactionType.incoming_transfer, amount=request.amount,
            counterparty="Simulated top-up", description="Top-up (simulated)", method=TransferMethod.internal,
            when=now_local(),
        )
        save_accounts(accounts)
    return Transaction(**transaction)


@me.post(
    "/transfers",
    summary="Send money to another North Bank account",
    description="Debits you (amount + fee) and credits the recipient immediately. Recipients are identified by IBAN.",
    responses={
        404: {"model": ErrorResponse, "description": "No account with that IBAN."},
        422: {"model": ErrorResponse, "description": "Transfer not allowed (limits, funds, own account)."},
    },
)
def make_transfer(request: TransferRequest, principal: Annotated[Principal, Depends(require_customer)]) -> TransferResult:
    iban = "".join(request.to_iban.split()).upper()
    amount = round(request.amount, 2)  # check and book the same 2-decimal amount
    if amount < 0.01:
        raise HTTPException(status_code=422, detail="Amount must be at least 0.01.")
    with DATA_LOCK:
        accounts = load_accounts()
        sender = own_account(accounts, principal)
        recipient = next((a for a in accounts if a["iban"] == iban), None)
        if recipient is None:
            raise HTTPException(status_code=404, detail=f"No North Bank account with IBAN '{iban}'")
        if recipient is sender:
            raise HTTPException(status_code=422, detail="You cannot send money to your own account.")
        fee, _, balance_after, reasons = check_transfer(sender["balance"], amount, request.method)
        if reasons:
            raise HTTPException(status_code=422, detail=" ".join(reasons))

        when = now_local()
        note = request.description.strip()
        sent = add_transaction(
            accounts, sender, type=TransactionType.outgoing_transfer, amount=-amount,
            counterparty=recipient["name"], description=note or "Transfer", method=request.method, when=when,
        )
        if fee:
            label = "SWIFT" if request.method == TransferMethod.swift else request.method.value.capitalize()
            add_transaction(
                accounts, sender, type=TransactionType.fee, amount=-fee, counterparty="North Bank",
                description=f"{label} transfer fee", method=None, when=when,
            )
        add_transaction(
            accounts, recipient, type=TransactionType.incoming_transfer, amount=amount,
            counterparty=sender["name"], description=note or "Transfer", method=request.method, when=when,
        )
        save_accounts(accounts)
    return TransferResult(
        transaction=Transaction(**sent), recipient_name=recipient["name"], fee=fee, balance_after=balance_after
    )


app.include_router(shared)
app.include_router(me)
app.include_router(secured)
