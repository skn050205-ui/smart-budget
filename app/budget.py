"""현대카드(신용카드) 주기 한도 · 25일 정산 규칙.

용어
- 주기: 매월 card_cycle_day(15)일 ~ 다음 달 (card_cycle_day-1)(14)일. 키는 시작 월 'YYYY-MM'.
- 사용액: 주기 내 현대카드 지출 합계 - 현대카드 수입(환불) 합계.
- 한도(card_limit=800,000): 주기마다 리셋되는 '게이지'일 뿐, 수입으로 잡지 않음.
- 초과분: max(0, 사용액 - 한도). 아직 정산 전인 주기의 초과분은 현금(카카오뱅크) '가용 잔액'에서 미리 차감해 보여줌.
- 정산: 주기 종료 후 첫 card_pay_day(25)일에 그 주기 사용액 전체를 현금 '실제 잔액'에서 차감.
  (현금 → 현대카드 이체로 취급: 카드 지출은 사용일에 이미 총지출에 포함됐으므로 수입/지출 합계에는 넣지 않음)

모든 값은 저장하지 않고 거래 내역에서 매번 계산 → 과거 내역 수정/삭제 시 자동으로 다시 맞춰짐.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

from .database import CARD_NAME, KST

DEFAULTS = {"card_limit": 800_000, "card_cycle_day": 15, "card_pay_day": 25}


def today_kst() -> date:
    return datetime.now(KST).date()


def _add_month(y: int, m: int, n: int = 1) -> tuple[int, int]:
    idx = y * 12 + (m - 1) + n
    return idx // 12, idx % 12 + 1


def cycle_key(d: date, day: int) -> str:
    y, m = (d.year, d.month) if d.day >= day else _add_month(d.year, d.month, -1)
    return f"{y:04d}-{m:02d}"


def cycle_range(key: str, day: int) -> tuple[date, date]:
    """주기의 [시작일, 종료일] (종료일 포함)."""
    y, m = map(int, key.split("-"))
    ny, nm = _add_month(y, m)
    return date(y, m, day), date(ny, nm, day) - timedelta(days=1)


def settle_date(key: str, cycle_day: int, pay_day: int) -> date:
    """주기 종료일 이후 처음 오는 결제일."""
    _, end = cycle_range(key, cycle_day)
    d = date(end.year, end.month, pay_day)
    if d <= end:
        y, m = _add_month(end.year, end.month)
        d = date(y, m, pay_day)
    return d


def get_settings(conn) -> dict:
    raw = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
    return {k: int(raw.get(k, v)) for k, v in DEFAULTS.items()}


def save_settings(conn, values: dict) -> None:
    for k, v in values.items():
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (k, str(v)),
        )


def card_state(conn, today: date | None = None) -> dict:
    today = today or today_kst()
    s = get_settings(conn)
    day, pay, limit = s["card_cycle_day"], s["card_pay_day"], s["card_limit"]

    rows = conn.execute(
        """SELECT t.id, t.date, t.type, t.amount FROM transactions t JOIN assets a ON a.id = t.asset_id
           WHERE a.name = ? AND t.type IN ('income', 'expense') ORDER BY t.date, t.id""",
        (CARD_NAME,),
    ).fetchall()

    used: dict[str, int] = defaultdict(int)
    tx_overflow: dict[int, int] = {}
    for r in rows:
        key = cycle_key(date.fromisoformat(r["date"]), day)
        before = used[key]
        used[key] += r["amount"] if r["type"] == "expense" else -r["amount"]
        delta = max(0, used[key] - limit) - max(0, before - limit)
        if delta > 0:
            tx_overflow[r["id"]] = delta

    cur_key = cycle_key(today, day)
    used.setdefault(cur_key, 0)

    cycles = {}
    for key in sorted(used):
        start, end = cycle_range(key, day)
        sd = settle_date(key, day, pay)
        u = used[key]
        cycles[key] = {
            "cycle": key, "start": start.isoformat(), "end": end.isoformat(),
            "used": u, "limit": limit, "remaining": max(0, limit - u), "overflow": max(0, u - limit),
            "settle_date": sd.isoformat(), "settled": sd <= today, "settle_amount": max(0, u),
        }

    settled = [c for c in cycles.values() if c["settled"] and c["settle_amount"] > 0]
    unsettled = [c for c in cycles.values() if not c["settled"]]
    upcoming = next((c for c in unsettled if c["settle_amount"] > 0), None)
    return {
        "settings": s,
        "cycles": cycles,
        "current": cycles[cur_key],
        "tx_overflow": tx_overflow,
        "settlements": settled,                                   # 이미 정산된 주기 (25일 경과)
        "settled_total": sum(c["settle_amount"] for c in settled),
        "pending_overflow": sum(c["overflow"] for c in unsettled),  # 가용 잔액에 선반영할 초과분
        "unpaid": sum(c["settle_amount"] for c in unsettled),      # 아직 결제 안 된 카드 대금
        "next_settlement": upcoming,
    }
