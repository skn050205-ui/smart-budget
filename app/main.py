"""Smart Budget - 한국어 개인 가계부 API (FastAPI + SQLite)."""
import calendar
import hmac
import os
from contextlib import asynccontextmanager
from datetime import date as dt_date, datetime, timedelta
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from . import budget, notify
from .database import BASE_DIR, CARD_NAME, CASH_NAME, KST, get_conn, init_db, is_postgres, now_kst_str

STATIC_DIR = BASE_DIR / "app" / "static"
DUP_WINDOW_SEC = 120  # 같은 알림 원문이 이 시간 안에 다시 오면 중복으로 무시


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Smart Budget", lifespan=lifespan)


# ---------- 스키마 ----------
class AssetUpdate(BaseModel):
    initial_balance: int


class SettingsIn(BaseModel):
    card_limit: int = Field(gt=0, le=1_000_000_000)
    card_cycle_day: int = Field(ge=1, le=28)  # 29~31일은 없는 달이 있어 제외
    card_pay_day: int = Field(ge=1, le=28)


class TransactionIn(BaseModel):
    date: str
    type: Literal["income", "expense", "transfer"]
    asset_id: int
    to_asset_id: int | None = None
    amount: int = Field(gt=0)
    category: str = Field(default="", max_length=50)
    memo: str = Field(default="", max_length=200)

    @field_validator("date")
    @classmethod
    def check_date(cls, v: str) -> str:
        try:
            dt_date.fromisoformat(v)
        except ValueError:
            raise ValueError("날짜 형식은 YYYY-MM-DD 이어야 합니다.")
        return v

    @model_validator(mode="after")
    def check_transfer(self):
        if self.type == "transfer":
            if self.to_asset_id is None:
                raise ValueError("충전(이체)은 입금 자산을 선택해야 합니다.")
            if self.to_asset_id == self.asset_id:
                raise ValueError("출금 자산과 입금 자산이 같습니다.")
        else:
            self.to_asset_id = None
        return self


class NotificationIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


# ---------- 유틸 ----------
def month_range(year: int, month: int) -> tuple[str, str]:
    """[start, end) 형태의 날짜 문자열 범위."""
    start = f"{year:04d}-{month:02d}-01"
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    return start, f"{ny:04d}-{nm:02d}-01"


def _asset_ids(conn) -> dict[str, int]:
    return {r["name"]: int(r["id"]) for r in conn.execute("SELECT id, name FROM assets").fetchall()}


def _validate_assets(conn, body: TransactionIn) -> None:
    ids = _asset_ids(conn)
    for i in (body.asset_id, body.to_asset_id):
        if i is not None and i not in ids.values():
            raise HTTPException(400, "존재하지 않는 자산입니다.")
    if body.type == "transfer" and ids[CARD_NAME] in (body.asset_id, body.to_asset_id):
        raise HTTPException(400, "현대카드 대금은 결제일에 자동 정산되므로 충전(이체)에 사용할 수 없습니다.")


def _insert_tx(conn, b: TransactionIn, source: str = "manual") -> int:
    row = conn.execute(
        """INSERT INTO transactions (date, type, asset_id, to_asset_id, amount, category, memo, created_at, source)
           VALUES (?,?,?,?,?,?,?,?,?) RETURNING id""",
        (b.date, b.type, b.asset_id, b.to_asset_id, b.amount, b.category.strip(), b.memo.strip(), now_kst_str(), source),
    ).fetchone()
    return int(row["id"])


def _settlement_rows(state: dict, ids: dict[str, int], start: str, end: str) -> list[dict]:
    """25일 카드 대금 자동 정산을 화면용 가상 내역으로 변환 (date ∈ [start, end])."""
    rows = []
    for c in state["settlements"]:
        if start <= c["settle_date"] <= end:
            s, e = (dt_date.fromisoformat(x) for x in (c["start"], c["end"]))
            rows.append({
                "id": None, "virtual": True, "date": c["settle_date"], "type": "transfer",
                "asset_id": ids[CASH_NAME], "asset_name": CASH_NAME,
                "to_asset_id": ids[CARD_NAME], "to_asset_name": CARD_NAME,
                "amount": c["settle_amount"], "category": "현대카드 대금 정산",
                "memo": f"{s.month}.{s.day}~{e.month}.{e.day} 사용분 자동 정산", "source": "auto", "card_overflow": 0,
            })
    return rows


# ---------- 자산 ----------
def _get_assets(conn, st: dict | None = None) -> dict:
    rows = [dict(r) for r in conn.execute(
        """
        SELECT a.id, a.name, a.initial_balance,
               a.initial_balance
               + COALESCE((SELECT SUM(CASE WHEN t.type = 'income' THEN t.amount ELSE -t.amount END)
                           FROM transactions t WHERE t.asset_id = a.id), 0)
               + COALESCE((SELECT SUM(t.amount) FROM transactions t
                           WHERE t.type = 'transfer' AND t.to_asset_id = a.id), 0) AS balance
        FROM assets a ORDER BY a.sort_order, a.id
        """
    ).fetchall()]
    st = st or budget.card_state(conn)
    for r in rows:
        r["initial_balance"] = int(r["initial_balance"])
        r["balance"] = int(r["balance"])
        if r["name"] == CARD_NAME:
            r["balance"] += st["settled_total"]
        elif r["name"] == CASH_NAME:
            r["balance"] -= st["settled_total"]
        r["available"] = r["balance"] - (st["pending_overflow"] if r["name"] == CASH_NAME else 0)
    return {
        "assets": rows,
        "card": {
            "current": st["current"],
            "pending_overflow": st["pending_overflow"],
            "unpaid": st["unpaid"],
            "next_settlement": st["next_settlement"],
            "settings": st["settings"],
        },
    }


@app.get("/api/assets")
def list_assets():
    """
    기본 잔액   = 초기 잔액 + 수입 - 지출 - 이체출금 + 이체입금
    현금 실제   = 기본 잔액 - 결제일이 지난 주기의 카드 대금(정산액)
    현금 가용   = 현금 실제 - 아직 정산 전인 주기의 80만 원 초과분 (선반영)
    현대카드    = 기본 잔액 + 정산액  → 음수 = 아직 결제 안 된 카드 대금
    """
    with get_conn() as conn:
        return _get_assets(conn)


@app.put("/api/assets/{asset_id}")
def update_asset(asset_id: int, body: AssetUpdate):
    with get_conn() as conn:
        if asset_id not in _asset_ids(conn).values():
            raise HTTPException(400, "존재하지 않는 자산입니다.")
        conn.execute("UPDATE assets SET initial_balance = ? WHERE id = ?", (body.initial_balance, asset_id))
    return {"ok": True}


# ---------- 설정 ----------
@app.get("/api/settings")
def read_settings():
    with get_conn() as conn:
        return budget.get_settings(conn)


@app.put("/api/settings")
def update_settings(body: SettingsIn):
    with get_conn() as conn:
        budget.save_settings(conn, body.model_dump())
    return {"ok": True}


# ---------- 거래 ----------
def _get_transactions(
    conn,
    date: str | None = None,
    year: int | None = None,
    month: int | None = None,
    st: dict | None = None,
    ids: dict[str, int] | None = None,
) -> list[dict]:
    sql = """SELECT t.*, a.name AS asset_name, b.name AS to_asset_name
             FROM transactions t
             JOIN assets a ON a.id = t.asset_id
             LEFT JOIN assets b ON b.id = t.to_asset_id"""
    params: tuple = ()
    lo, hi = "0000-00-00", "9999-99-99"
    if date:
        sql += " WHERE t.date = ?"
        params, lo, hi = (date,), date, date
    elif year and month:
        sql += " WHERE t.date >= ? AND t.date < ?"
        params = month_range(year, month)
        lo, hi = params[0], f"{year:04d}-{month:02d}-31"
    sql += " ORDER BY t.date, t.id"
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    st = st or budget.card_state(conn)
    ids = ids or _asset_ids(conn)
    for r in rows:
        r["card_overflow"] = st["tx_overflow"].get(r["id"], 0)
        r["virtual"] = False
    return sorted(rows + _settlement_rows(st, ids, lo, hi), key=lambda r: (r["date"], r["id"] or 0))


@app.get("/api/transactions")
def list_transactions(date: str | None = None, year: int | None = None, month: int | None = Query(None, ge=1, le=12)):
    with get_conn() as conn:
        return _get_transactions(conn, date=date, year=year, month=month)


@app.post("/api/transactions", status_code=201)
def create_transaction(body: TransactionIn):
    with get_conn() as conn:
        _validate_assets(conn, body)
        return {"id": _insert_tx(conn, body)}


@app.put("/api/transactions/{tx_id}")
def update_transaction(tx_id: int, body: TransactionIn):
    with get_conn() as conn:
        _validate_assets(conn, body)
        cur = conn.execute(
            "UPDATE transactions SET date=?, type=?, asset_id=?, to_asset_id=?, amount=?, category=?, memo=? WHERE id=?",
            (body.date, body.type, body.asset_id, body.to_asset_id, body.amount, body.category.strip(), body.memo.strip(), tx_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "내역을 찾을 수 없습니다.")
    return {"ok": True}


@app.delete("/api/transactions/{tx_id}")
def delete_transaction(tx_id: int):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "내역을 찾을 수 없습니다.")
    return {"ok": True}


# ---------- 결제 알림 자동 입력 ----------
def _process_notification(text: str, save: bool) -> dict:
    parsed = notify.parse(text, budget.today_kst())
    if not save:
        return {"status": "preview" if parsed["ok"] else "ignored", "parsed": parsed}

    with get_conn() as conn:
        def log(status: str, reason: str = "", tx_id: int | None = None):
            conn.execute(
                "INSERT INTO notifications (received_at, text, status, reason, tx_id) VALUES (?,?,?,?,?)",
                (now_kst_str(), text, status, reason, tx_id),
            )

        if not parsed["ok"]:
            log("ignored", parsed["reason"])
            return {"status": "ignored", "parsed": parsed}

        cutoff = (datetime.now(KST) - timedelta(seconds=DUP_WINDOW_SEC)).strftime("%Y-%m-%d %H:%M:%S")
        dup = conn.execute(
            "SELECT 1 FROM notifications WHERE text = ? AND status = 'created' AND received_at >= ?",
            (text, cutoff),
        ).fetchone()
        if dup:
            log("duplicate", "같은 알림이 방금 처리되어 중복으로 무시했습니다.")
            return {"status": "duplicate", "parsed": parsed}

        ids = _asset_ids(conn)
        body = TransactionIn(
            date=parsed["date"], type=parsed["type"], asset_id=ids[parsed["asset"]],
            to_asset_id=ids[parsed["to_asset"]] if parsed["to_asset"] else None,
            amount=parsed["amount"], category=parsed["category"], memo=parsed["merchant"],
        )
        tx_id = _insert_tx(conn, body, source="notification")
        log("created", "", tx_id)
    return {"status": "created", "transaction_id": tx_id, "parsed": parsed}


@app.post("/webhook/notification")
def webhook_notification(
    body: NotificationIn,
    dry_run: bool = False,
    token: str | None = None,
    x_webhook_token: str | None = Header(default=None),
):
    """스마트폰 자동화 앱용. 환경변수 WEBHOOK_TOKEN 설정 시 헤더 X-Webhook-Token 또는 ?token= 필요."""
    expected = os.getenv("WEBHOOK_TOKEN")
    if expected and not hmac.compare_digest(expected, x_webhook_token or token or ""):
        raise HTTPException(401, "웹훅 토큰이 올바르지 않습니다.")
    return _process_notification(body.text, save=not dry_run)


@app.post("/api/notifications/test")
def test_notification(body: NotificationIn, save: bool = False):
    """웹 화면의 '알림 자동입력 테스트창'용 (save=false면 분석만)."""
    return _process_notification(body.text, save=save)


def _get_notifications(conn, limit: int = 10) -> list[dict]:
    rows = conn.execute(
        """SELECT n.*, t.amount, t.category, t.memo AS merchant, a.name AS asset_name
           FROM notifications n LEFT JOIN transactions t ON t.id = n.tx_id
           LEFT JOIN assets a ON a.id = t.asset_id ORDER BY n.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/notifications")
def recent_notifications(limit: int = Query(10, ge=1, le=100)):
    with get_conn() as conn:
        return _get_notifications(conn, limit=limit)


# ---------- 월 요약 (자동 이월) ----------
def _get_summary(conn, year: int, month: int, st: dict | None = None) -> dict:
    start, end = month_range(year, month)
    initial = int(conn.execute("SELECT COALESCE(SUM(initial_balance),0) AS s FROM assets").fetchone()["s"])
    before = int(conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount ELSE -amount END),0) AS s
           FROM transactions WHERE date < ? AND type IN ('income','expense')""",
        (start,),
    ).fetchone()["s"])
    days = conn.execute(
        """SELECT date,
                  COALESCE(SUM(CASE WHEN type='income' THEN amount END),0) AS income,
                  COALESCE(SUM(CASE WHEN type='expense' THEN amount END),0) AS expense,
                  COALESCE(SUM(CASE WHEN type='transfer' THEN amount END),0) AS transfer
           FROM transactions WHERE date >= ? AND date < ? GROUP BY date""",
        (start, end),
    ).fetchall()
    st = st or budget.card_state(conn)

    daily = {
        d["date"]: {
            "income": int(d["income"]),
            "expense": int(d["expense"]),
            "transfer": int(d["transfer"]),
            "settle": 0,
        }
        for d in days
    }
    for c in st["settlements"]:
        if start <= c["settle_date"] < end:
            daily.setdefault(c["settle_date"], {"income": 0, "expense": 0, "transfer": 0, "settle": 0})["settle"] += c["settle_amount"]

    carryover = initial + before
    income = sum(int(d["income"]) for d in days)
    expense = sum(int(d["expense"]) for d in days)
    return {
        "year": year,
        "month": month,
        "days_in_month": calendar.monthrange(year, month)[1],
        "carryover": carryover,
        "income": income,
        "expense": expense,
        "final": carryover + income - expense,
        "daily": daily,
    }


@app.get("/api/summary")
def month_summary(year: int = Query(ge=1900, le=9999), month: int = Query(ge=1, le=12)):
    """
    전월 이월금 = 모든 자산 초기 잔액 합 + (해당 월 1일 이전 전체 수입 - 전체 지출)
    최종 합계   = 전월 이월금 + 당월 수입 - 당월 지출  (= 다음 달 이월금)
    - 현대카드 지출은 사용일에 총지출로 1회만 반영 (미결제 카드 대금은 부채로 순자산에서 차감된 상태)
    - 25일 카드 대금 정산·충전(이체)은 자산 간 이동이라 수입/지출 합계에서 제외
    """
    with get_conn() as conn:
        return _get_summary(conn, year, month)


# ---------- 통합 부트스트랩 (단일 DB 커넥션 · 왕복 최소화) ----------
def _parse_ym(token: str) -> tuple[int, int] | None:
    parts = token.strip().split("-")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    y, m = int(parts[0]), int(parts[1])
    if 1900 <= y <= 9999 and 1 <= m <= 12:
        return y, m
    return None


@app.get("/api/bootstrap")
def bootstrap(
    year: int = Query(ge=1900, le=9999),
    month: int = Query(ge=1, le=12),
    include_meta: bool = True,
    prefetch_months: str | None = None,
):
    """한 번의 요청·단일 DB 커넥션으로 월 요약, 월 전체 내역, 추가 프리페치 월, 자산·설정·알림을 반환."""
    with get_conn() as conn:
        st = budget.card_state(conn)
        ids = _asset_ids(conn)
        res: dict = {
            "summary": _get_summary(conn, year, month, st=st),
            "transactions": _get_transactions(conn, year=year, month=month, st=st, ids=ids),
        }
        if prefetch_months:
            cur_key = f"{year:04d}-{month:02d}"
            prefetched: dict[str, dict] = {}
            for raw in prefetch_months.split(",")[:6]:
                parsed = _parse_ym(raw)
                if not parsed:
                    continue
                py, pm = parsed
                pkey = f"{py:04d}-{pm:02d}"
                if pkey == cur_key or pkey in prefetched:
                    continue
                prefetched[pkey] = {
                    "summary": _get_summary(conn, py, pm, st=st),
                    "transactions": _get_transactions(conn, year=py, month=pm, st=st, ids=ids),
                }
            res["prefetched"] = prefetched
        if include_meta:
            res["assets"] = _get_assets(conn, st=st)
            res["settings"] = st["settings"]
            res["notifications"] = _get_notifications(conn, limit=8)
            res["db"] = "postgresql" if is_postgres() else "sqlite"
    return res


@app.get("/healthz")
def healthz():
    return {"status": "ok", "db": "postgresql" if is_postgres() else "sqlite"}


# ---------- 프론트엔드 ----------
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
