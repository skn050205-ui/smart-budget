"""스마트폰 결제 알림 원문 → [결제수단, 금액, 소비처, 카테고리] 추출."""
import re
from datetime import date

from .database import CARD_NAME, CASH_NAME

NPAY_NAME, LOCAL_NAME = "네이버페이", "지역화폐"

# 현대카드 실제 SMS는 "[Web발신] 현대 ZERO 승인", "현대 M BOOST 승인" 등 '카드' 글자 없이 상품명만 오는 경우가 많음
HYUNDAI_HEADER_RE = (
    r"(?<![가-힣A-Za-z0-9])현대(?:\s*카드)?[A-Za-z0-9]*"
    r"(?:\s+(?!백화점|오일|자동차|해상|홈쇼핑|모비스|건설|중공업|엘리베이터|리바트|면세점|그린|식품|약품|산업)[^\s\x00]{1,20}){0,4}"
    r"\s+(?:(?:해외|국내|체크|신용|일시불)\s*)?(?:승인|결제|취소|출금)"
)

# 결제수단 인식 패턴 (대소문자 무시, 긴 패턴 우선)
ASSET_PATTERNS: list[tuple[str, str]] = [
    (CARD_NAME, rf"{HYUNDAI_HEADER_RE}|현대\s*카드|hyundai\s*card"),
    (CASH_NAME, r"카카오\s*뱅크|카뱅|kakao\s*bank"),
    (NPAY_NAME, r"네이버\s*페이|naver\s*pay|n\s*pay"),
    (LOCAL_NAME, r"지역\s*화폐|지역\s*사랑\s*상품권|지역\s*상품권|온누리|chak"),
]

SPEND_RE = re.compile(r"승인|출금|결제")
REJECT_RE = re.compile(r"취소|환불|입금|거절|실패|반품|정정")
CHARGE_RE = re.compile(r"충전")
AMOUNT_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)\s*원")
# 결제 금액이 아닌 금액(누적·잔액 등)은 먼저 제거
NOISE_AMOUNT_RE = re.compile(r"(누적|잔액|한도|이용\s*가능|가용)\s*:?\s*-?[\d,]+\s*원")
DATE_RE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)")

# 위에서부터 먼저 일치하는 분류 적용 (쿠팡이츠 → 식비가 쿠팡 → 쇼핑보다 먼저)
CATEGORY_RULES: list[tuple[str, list[str]]] = [
    ("카페", ["스타벅스", "starbucks", "커피", "coffee", "카페", "cafe", "투썸", "이디야", "메가커피", "메가mgc",
             "빽다방", "컴포즈", "폴바셋", "할리스", "공차", "파스쿠찌", "블루보틀", "던킨", "배스킨"]),
    ("식비", ["gs25", "cu ", "씨유", "세븐일레븐", "7-eleven", "이마트24", "emart24", "편의점", "배민", "배달의민족",
             "요기요", "쿠팡이츠", "식당", "김밥", "맥도날드", "버거", "롯데리아", "kfc", "치킨", "피자", "분식",
             "국밥", "떡볶이", "도시락", "반찬", "한솥", "본죽", "서브웨이", "베이커리", "파리바게뜨", "뚜레쥬르",
             "마트", "이마트", "홈플러스", "롯데마트", "식육", "푸드", "고기", "초밥", "라멘", "짜장", "중화"]),
    ("교통", ["버스", "택시", "카카오t", "kakao t", "지하철", "코레일", "korail", "ktx", "srt", "티머니", "t-money",
             "캐시비", "고속", "시외", "주유", "주차", "하이패스", "타다", "우티"]),
    ("쇼핑", ["쿠팡", "coupang", "다이소", "11번가", "g마켓", "gmarket", "옥션", "무신사", "올리브영", "지그재그",
             "에이블리", "ssg", "29cm", "알리", "테무", "아이허브", "네이버쇼핑", "스마트스토어", "백화점", "아울렛"]),
    ("문화/여가", ["cgv", "메가박스", "롯데시네마", "넷플릭스", "netflix", "유튜브", "youtube", "멜론", "스포티파이",
                "pc방", "노래", "볼링", "티켓", "인터파크", "yes24", "교보", "서점"]),
    ("의료", ["약국", "병원", "의원", "치과", "한의원", "안과", "정형외과"]),
    ("통신", ["skt", "sk텔레콤", "kt ", "lg u+", "lgu+", "알뜰폰", "통신"]),
]


def detect_asset(text: str) -> str | None:
    """앞쪽 대괄호 태그([Web발신][현대카드]) 우선, 없으면 본문에서 가장 먼저 나오는 결제수단."""
    for tag in re.findall(r"[\[【(]([^\]】)]+)[\]】)]", text[:40]):
        for name, pat in ASSET_PATTERNS:
            if re.search(pat, tag, re.I):
                return name
    best = None
    for name, pat in ASSET_PATTERNS:
        m = re.search(pat, text, re.I)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), name)
    return best[1] if best else None


def classify(merchant: str) -> str:
    low = f" {merchant.lower()} "
    for cat, words in CATEGORY_RULES:
        if any(w in low for w in words):
            return cat
    return "기타"


def _extract_merchant(text: str, amount_span: tuple[int, int], asset: str) -> str:
    s = text[: amount_span[0]] + " \x00 " + text[amount_span[1]:]
    s = re.sub(r"^(?:\s*[\[【(][^\]】)]+[\]】)])+", " ", s)         # 맨 앞 [Web발신][결제수단] 태그
    asset_pat = dict(ASSET_PATTERNS).get(asset)
    if asset_pat:
        s = re.sub(asset_pat, " ", s, flags=re.I)                   # '현대 ZERO 승인' 등 결제수단 헤더 먼저 제거
    s = s.replace("\x00", " ")
    s = re.sub(r"\d{1,2}/\d{1,2}|\d{1,2}:\d{2}(:\d{2})?", " ", s)  # 날짜·시각
    s = re.sub(r"\S*\*\S*", " ", s)                                 # 마스킹 이름/카드번호(홍*동, 1234****)
    s = re.sub(r"\(\d{3,4}\)", " ", s)                              # (1234) 카드 끝자리
    s = re.sub(r"승인|출금|결제|일시불|할부\s*\d*\s*(개월)?|체크|신용|국내|해외|완료|되었습니다|됐습니다|하였습니다", " ", s)
    s = re.sub(r"[\[\]【】()|·,:;!\-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:50] or "알 수 없음"


def _extract_date(text: str, today: date) -> date:
    m = DATE_RE.search(text)
    if m:
        try:
            d = date(today.year, int(m.group(1)), int(m.group(2)))
            return d.replace(year=today.year - 1) if d > today else d  # 12/31 알림이 1/1에 들어온 경우
        except ValueError:
            pass
    return today


def parse(text: str, today: date) -> dict:
    """반환: {"ok": bool, "reason": str, "type", "asset", "to_asset", "amount", "merchant", "category", "date"}"""
    t = re.sub(r"\s+", " ", text).strip()
    fail = lambda reason: {"ok": False, "reason": reason}  # noqa: E731

    if REJECT_RE.search(t):
        return fail("입금/취소/환불 알림은 자동 처리하지 않습니다.")
    if not SPEND_RE.search(t):
        return fail("승인·출금·결제 키워드가 없어 지출 알림이 아닌 것으로 판단했습니다.")
    asset = detect_asset(t)
    if not asset:
        return fail("결제수단(현대카드/카카오뱅크/네이버페이/지역화폐)을 인식하지 못했습니다.")

    body = NOISE_AMOUNT_RE.sub(" ", t)
    m = AMOUNT_RE.search(body)
    if not m:
        return fail("결제 금액(○○원)을 찾지 못했습니다.")
    amount = int(m.group(1).replace(",", ""))
    if amount <= 0:
        return fail("결제 금액이 0원입니다.")

    merchant = _extract_merchant(body, m.span(), asset)
    result = {"ok": True, "reason": "", "asset": asset, "to_asset": None, "amount": amount,
              "merchant": merchant, "date": _extract_date(t, today).isoformat()}

    # 충전(이체) 판별: 카카오뱅크 출금처가 네이버페이/지역화폐면 지출이 아니라 충전
    rest = re.sub(r"^(?:\s*[\[【(][^\]】)]+[\]】)])+", " ", body)
    if asset == CASH_NAME:
        for name in (NPAY_NAME, LOCAL_NAME):
            if re.search(dict(ASSET_PATTERNS)[name], rest, re.I):
                return {**result, "type": "transfer", "to_asset": name, "category": "충전", "merchant": f"{name} 충전"}
    elif CHARGE_RE.search(t):
        return fail("페이 충전 알림입니다. 충전은 카카오뱅크 출금 알림으로 한 번만 처리합니다.")

    return {**result, "type": "expense", "category": classify(merchant)}
