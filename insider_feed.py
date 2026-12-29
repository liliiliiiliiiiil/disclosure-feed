"""SEC Form 4 내부자 거래 + 미 의회 PTR 피드.

두 소스는 신고지연(2영업일 vs 45일)과 금액 정밀도(실액 vs 구간)가 달라
서로 다른 필터를 적용하고 별도 메시지로 전송한다.

의회 PTR 수집은 house_ptr(Clerk)·senate_efd(EFD) 모듈 참조. 두 원(院)은
신고지연과 금액 정밀도가 같아 한 메시지로 합쳐 보내고, 수집 실패와 파서
건강도만 원별로 따로 본다.

환경변수:
  SEC_UA           SEC 필수 User-Agent. 예: "Yunchan Kim yunchan@example.com"
  TELEGRAM_TOKEN
  TELEGRAM_CHAT_ID
  STATE_PATH       (선택) 의회 공시 중복 발송 방지용. 기본 .state/seen.json
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import datetime as dt
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import requests

import house_ptr
import senate_efd
import committee_overlap

# import 시점에 죽으면 테스트조차 불러올 수 없어 여기서는 읽기만 하고,
# 실제 유효성은 main() 에서 한 번에 확인한다.
SEC_UA = os.environ.get("SEC_UA", "")
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_PATH = os.environ.get("STATE_PATH", ".state/seen.json")

# --- 내부자(Form 4) 필터 ---
MIN_BUY_VALUE = 100_000       # 생색내기 매수 컷
BIG_BUY_VALUE = 1_000_000     # 직급 무관 통과
MIN_SELL_VALUE = 5_000_000    # 매도는 신호가 약해 문턱을 높인다
CLUSTER_MIN = 3               # 동일 종목 서로 다른 신고자 수
TOP_N = 12

# --- 의회 PTR 필터 ---
# 구간 공시의 '하단' 기준. 하단을 쓰는 이유는 "최소 이만큼은 거래했다"가
# 확실한 수치이기 때문이다. 상단 기준 + 50,000 이던 이전 설정은 실질적으로
# $15,001-$50,000 구간까지 통과시키고 있었고, 여기서는 그 실제 동작을
# 그대로 두되 상수가 사실을 말하도록 맞췄다.
CONGRESS_LOOKBACK_DAYS = 7
CONGRESS_MIN_AMOUNT = 15_000

SEC_WORKERS = 6
SEC_RATE = 8.0                # req/sec 상한 (SEC 공식 한도 10)

HTTP_RETRIES = 3
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

# --- 이상 감지 ---
# 소스 포맷이 바뀌면 파싱 결과가 0건이 되는데, 그대로 두면 "조용한 날"과
# "고장 난 날"이 구분되지 않는다.
#
# Form 4 는 하루 수백 건이 들어와 한 번의 실행만으로 판단할 수 있다.
FORM4_ALERT_MIN_FILINGS = 100
#
# 하원 PTR 은 주간 물량이 10건 안팎이라 같은 방식이 통하지 않는다. 티커 없는
# 자산(지방채·국채·펀드)만 든 신고가 흔해서 한 번의 실행에서 거래 0건은 정상이고,
# 실행 단위로 세면 오탐이 난다. 그래서 실행이 아니라 문서를 누적해서 센다:
# 텍스트 레이어가 있는 PTR 을 연속 이만큼 파싱하고도 거래가 하나도 안 나오면
# 고장으로 본다. 스캔·지면 제출본은 거래가 안 나오는 게 정상이라 세지 않는다.
# 관측상 PTR 여러 건 중 하나 꼴로는 거래가 나오므로, 30건 연속 0은 사실상 고장이다.
# 원별로 따로 센다. 합치면 물량 많은 쪽이 고장 난 쪽을 가린다.
PTR_DRY_DOCS_ALERT = 30
CHAMBERS = {"house": "하원", "senate": "상원"}
#
# 수집 자체가 실패하는 경우는 파서 붕괴와 다르다. 상대 서버의 WAF 차단처럼
# 며칠씩 이어지는 장애가 있는데, 그동안 매 실행을 실패로 끝내면 경보가
# 소음이 되고 그 뒤에 생긴 다른 고장을 가린다. 연속 이만큼 실패하면
# 한 번 알린 뒤 조용히 재시도만 하고, 복구될 때 다시 한 번 알린다.
PTR_FAIL_QUIET = 2


# ---------- HTTP ----------

_rate_lock = threading.Lock()
_next_slot = [0.0]
_local = threading.local()


def _throttle():
    with _rate_lock:
        now = time.monotonic()
        wait = _next_slot[0] - now
        if wait > 0:
            time.sleep(wait)
            now = _next_slot[0]
        _next_slot[0] = now + 1.0 / SEC_RATE


def _session():
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = SEC_UA
        _local.s = s
    return s


def _get(url):
    """일시적 오류(429/5xx/네트워크)는 지수 백오프로 재시도한다.

    재시도가 없으면 SEC 가 순간 503 을 던질 때 해당 제출이 조용히 빠지고
    다이제스트는 멀쩡한 얼굴로 발송된다. 끝내 실패한 건은 호출 측에서
    개수를 세어 메시지에 표시한다.
    """
    for attempt in range(HTTP_RETRIES + 1):
        last = attempt == HTTP_RETRIES
        _throttle()
        try:
            r = _session().get(url, timeout=30)
            if r.status_code not in RETRY_STATUS or last:
                r.raise_for_status()
                return r
        except (requests.ConnectionError, requests.Timeout):
            if last:
                raise
        time.sleep(2 ** attempt)


# ---------- SEC Form 4 ----------

SENIOR_PAT = re.compile(
    r"chief exec|\bceo\b|chief financ|\bcfo\b|chief oper|\bcoo\b|"
    r"\bpresident\b|chairman|chair of the board",
    re.I,
)


def _prev_business_day(d):
    """d 직전의 평일. 주말 수동 실행 시 빈 인덱스를 조회하는 것을 막는다.

    미 공휴일은 달력을 들고 있지 않아 걸러내지 못한다. 공휴일 다음 날
    실행하면 해당일 인덱스가 없어 0건이 나오는데, 이는 오류가 아니다.
    """
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:      # 5=토, 6=일
        d -= dt.timedelta(days=1)
    return d


def form4_filings(date):
    """해당 날짜 daily-index에서 Form 4 제출 경로 목록."""
    q = (date.month - 1) // 3 + 1
    url = (f"https://www.sec.gov/Archives/edgar/daily-index/"
           f"{date.year}/QTR{q}/master.{date:%Y%m%d}.idx")
    try:
        text = _get(url).text
    except requests.HTTPError:
        return []  # 주말/공휴일

    # 공동신고는 신고자 CIK 마다 한 줄씩 나열되고, Filename 의 디렉터리가
    # 그 CIK 라 경로 문자열이 서로 다르다. 같은 문서인지는 경로 끝의
    # 접수번호(제출당 전역 고유)로만 판별할 수 있다.
    seen, paths = set(), []
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) != 5 or parts[2].strip() != "4":
            continue
        p = parts[4].strip()
        acc = p.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if acc in seen:
            continue
        seen.add(acc)
        paths.append(p)
    return paths


PLAN_FOOTNOTE_RE = re.compile(r"10b5\s*-?\s*1\b", re.I)


NON_COMMON_RE = re.compile(
    r"preferred|warrant|\boption\b|\bright[s]?\b|debenture|\bbond\b|"
    r"convertible note|restricted stock unit|\brsu\b|performance (share|stock|unit)|"
    r"partnership interest|membership interest|\bdeferred\b|phantom",
    re.I,
)


def _is_plan_trade(doc):
    """10b5-1 사전약정 매매 여부.

    실측 기준 태그는 <aff10b5One>1</aff10b5One> 이며 문서 단위 체크박스다.
    숫자 1 이 영단어 One 으로 표기되어 있어 '10b51' 로는 매칭되지 않는다.

    체크박스는 2022년 12월 규칙 개정으로 신설되어 그 이전 신고서에는 없다.
    구형 건은 각주 본문의 10b5-1 언급으로 보완한다. 한 신고서에 계획매매와
    재량매매가 섞인 경우 전부 계획매매로 간주하는데, 애매한 건을 흘려보내는
    것보다 버리는 쪽이 신호 품질에 유리하다.
    """
    for el in doc.iter():
        if "10b5" in el.tag.lower().replace("-", "").replace("_", ""):
            v = (el.findtext("value") or el.text or "").strip().lower()
            if v in ("1", "true"):
                return True
    for fn in doc.iter("footnote"):
        if fn.text and PLAN_FOOTNOTE_RE.search(fn.text):
            return True
    return False


# officerTitle 자리에 직함 대신 "See Remarks" 만 적어 보내는 신고가 하루
# 몇 건씩 들어온다. 그대로 두면 두 가지가 동시에 틀어진다: rank 는 직함이
# 있다는 이유로 OFFICER 에 머물러 상위직 관문을 통과하지 못하고, 메시지에도
# 그 문자열이 직함으로 찍힌다. 말 그대로 실제 직함은 remarks 에 있으니
# 거기서 가져온다.
SEE_REMARKS_RE = re.compile(r"see\s+remarks?\.?$", re.I)
# remarks 는 직함 칸이 아니라 자유 서술이라 문장이 들어오기도 한다.
# 등급 판정에는 그대로 쓰되(정규식이므로 문장이어도 안전), 화면 표기는
# 직함으로 보기 어려운 길이면 버린다.
TITLE_MAX = 48


def _rank(title, is_director, is_ten_pct):
    if title and SENIOR_PAT.search(title):
        return "SENIOR"
    if title:
        return "OFFICER"
    if is_ten_pct:
        return "10%"
    if is_director:
        return "DIRECTOR"
    return ""


def parse_form4(path):
    """제출 파일 하나에서 P/S 거래를 추출.

    반환: 거래 목록. 수집 자체에 실패하면 None (누락 집계용으로 빈 목록과 구분).
    """
    try:
        raw = _get(f"https://www.sec.gov/Archives/{path}").text
    except requests.RequestException as e:
        print(f"[warn] 제출 수집 실패 {path}: {e}", file=sys.stderr)
        return None

    m = re.search(r"<ownershipDocument>.*?</ownershipDocument>", raw, re.S)
    if not m:
        return []
    try:
        doc = ET.fromstring(m.group(0))
    except ET.ParseError:
        return []

    ticker = (doc.findtext("issuer/issuerTradingSymbol") or "").strip().upper()
    # 집합투자기구 등 상장 종목이 아닌 발행인은 심볼 자리에 N/A/NONE 을 넣는다.
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,5}", ticker) or ticker in ("N/A", "NONE"):
        return []

    # 공동신고 대응: reportingOwner 가 복수일 수 있다.
    owners = []                  # (이름, 직함)
    is_director = is_ten_pct = False
    for ro in doc.findall("reportingOwner"):
        name = (ro.findtext("reportingOwnerId/rptOwnerName") or "").strip()
        if not name:
            continue
        rel = ro.find("reportingOwnerRelationship")
        t = ""
        if rel is not None:
            t = (rel.findtext("officerTitle") or "").strip()
            if rel.findtext("isDirector") in ("1", "true"):
                is_director = True
            if rel.findtext("isTenPercentOwner") in ("1", "true"):
                is_ten_pct = True
        owners.append((name, t))
    if not owners:
        return []

    remarks = (doc.findtext("remarks") or "").strip()
    owners = [(n, remarks if SEE_REMARKS_RE.match(t) else t) for n, t in owners]
    # 길이 규칙은 remarks 에서 가져온 직함에만 걸어야 한다. 실제 officerTitle
    # 에는 "Executive Vice President and Chief Administrative Officer" 처럼
    # 긴 것이 정상으로 들어온다.
    shown_remarks = remarks if len(remarks) <= TITLE_MAX else ""

    # 직함은 그 직함을 가진 사람에게 붙어야 한다. 공동신고에서 가장 긴 직함만
    # 뽑아 첫 신고자 옆에 찍으면 남의 직책이 오귀속되고, 그 직함으로 rank 까지
    # 올라가 필터를 통과한다. 표시 대상을 직함 주인으로 맞춘다.
    primary = next((o for o in owners if o[1] and SENIOR_PAT.search(o[1])), None)
    if primary is None:
        primary = next((o for o in owners if o[1]), owners[0])
    names = [primary[0]] + [n for n, _ in owners if n != primary[0]]
    title = primary[1]

    rank = _rank(title, is_director, is_ten_pct)
    if title == remarks:
        title = shown_remarks
    is_plan = _is_plan_trade(doc)   # 문서 단위 체크박스이므로 한 번만 본다

    out = []
    for t in doc.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = t.findtext("transactionCoding/transactionCode")
        if code not in ("P", "S"):
            continue
        shares = t.findtext("transactionAmounts/transactionShares/value")
        price = t.findtext("transactionAmounts/transactionPricePerShare/value")
        if not shares or not price:
            continue
        # nonDerivativeTable 에는 보통주 외에 우선주·워런트·유닛·LP지분도 들어간다.
        # 이들은 티커가 가리키는 종목과 다른 증권이라 주당 가격이 시장가와
        # 무관하다. 사모 우선주 인수가 자사주 매수로 잡히는 것을 막는다.
        if NON_COMMON_RE.search(t.findtext("securityTitle/value") or ""):
            continue
        try:
            sh, px = float(shares), float(price)
        except ValueError:
            continue
        value = sh * px
        if value <= 0:
            continue
        # 거래 후 보유주식수. 금액만으로는 이 거래가 그 사람에게 큰 결정인지
        # 알 수 없다. 거래 전 보유량을 역산하면 "지분을 얼마나 움직였나"가
        # 나오고, 그게 $2M 이라는 숫자보다 훨씬 많은 것을 말한다.
        # 실측(2026-10-27 제출분) P/S 행 29건 전부에 이 값이 있었다.
        after = t.findtext(
            "postTransactionAmounts/sharesOwnedFollowingTransaction/value")
        try:
            after = float(after) if after else None
        except ValueError:
            after = None
        # D=본인 직접 보유, I=신탁·법인 등 간접 보유. 간접은 같은 금액이라도
        # 본인 돈이 아닐 수 있어 따로 표기한다.
        di = (t.findtext("ownershipNature/directOrIndirectOwnership/value")
              or "").strip().upper()
        # "I" 하나로는 보유 풀을 식별할 수 없다. 신탁·펀드·LLC 가 전부 I 로
        # 들어오고 각자 자기 잔고를 보고한다. 풀을 가르는 건 이 서술이다.
        # 실측(RAPP, 2026-10-30): 네 행 모두 I 인데 natureOfOwnership 은
        # Sofinnova / SummitTX 3개로 갈려 잔고도 전부 별개였다.
        nat = (t.findtext("ownershipNature/natureOfOwnership/value") or "").strip()

        out.append({
            "ticker": ticker,
            "src": path.rsplit("/", 1)[-1].rsplit(".", 1)[0],
            "owners": tuple(names),
            "title": title or (rank.title() if rank in ("DIRECTOR",) else ""),
            "rank": rank,
            "code": code,
            "shares": sh,
            "value": value,
            "plan": is_plan,
            "date": t.findtext("transactionDate/value") or "",
            "after": after,
            "direct": {"D": True, "I": False}.get(di),
            "nat": nat,
        })
    return out


def collect_form4(date):
    """반환: (거래 행, 수집 실패 제출 수, 전체 제출 수)."""
    paths = form4_filings(date)
    print(f"[info] Form 4 제출 {len(paths)}건 수집 시작", file=sys.stderr)
    rows, failed = [], 0
    with ThreadPoolExecutor(max_workers=SEC_WORKERS) as ex:
        for chunk in ex.map(parse_form4, paths):
            if chunk is None:
                failed += 1
            else:
                rows.extend(chunk)
    return rows, failed, len(paths)


def _stake(code, shares, after):
    """(거래 전 보유량, 지분 변화율). 판정할 수 없으면 (None, None).

    변화율은 '거래 전 보유량 대비 이번에 움직인 양'이다. 매수면 양수,
    매도면 음수. 합산된 거래에 대해 한 번만 계산해야 한다 — tranche 별로
    내면 분모가 매번 달라져 실제보다 작게 보인다.
    """
    if after is None or shares <= 0:
        return None, None
    before = after - shares if code == "P" else after + shares
    if before < 0:            # 신고 내 수치가 어긋남
        return None, None
    if before == 0:           # 무에서 새로 산 경우. 비율이 정의되지 않는다.
        return 0.0, None
    return before, (shares / before) * (1 if code == "P" else -1)


def _chains(rows):
    """한 풀로 묶인 행들이 하나의 잔고 흐름으로 이어지는가.

    이어지지 않는 이유는 둘이고, 바깥에서는 구별되지 않는다.
      - 중간에 부여(A)·옵션행사(M)·원천징수(F) 가 끼어 잔고가 움직였다
        (정상. 첫 행 기준 역산에는 영향이 없다)
      - 같은 (직접/간접, 서술) 아래 실은 다른 풀이 숨어 있다
        (이때 분모를 과소평가해 비율이 과대 표시된다)
    둘을 가릴 방법이 없으니 이어지지 않으면 버린다. 실측 BROS 에서
    과대 표시가 2.7배였다 — 틀린 숫자를 내보내는 쪽이 훨씬 나쁘다.
    """
    code = rows[0]["code"]
    for prev, cur in zip(rows, rows[1:]):
        if prev["after"] is None or cur["after"] is None:
            return False
        want = cur["shares"] if code == "P" else -cur["shares"]
        if abs((cur["after"] - prev["after"]) - want) > 0.5:
            return False
    return True


def _stake_of(rows):
    """합산된 거래의 (거래 전 보유량, 지분 변화율).

    보유 풀마다 따로 역산해 합한다. 분모는 '이 신고자가 이 종목에 거래
    직전 들고 있던 전부'가 된다. 풀 하나의 잔고만 쓰면 분모가 작아져
    비율이 뻥튀김한다 (실측 BROS: -16% 로 나갔으나 실제 -6%).

    각 풀의 기준은 마지막 행이 아니라 첫 행이다. 첫 행의 '잔고 - 거래량'
    은 그 행 직전의 잔고라서, 이후 부여·행사·원천징수로 잔고가 어떻게
    움직여도 흔들리지 않는다. 마지막 행을 쓰면 그 움직임이 분모에 섞인다.
    """
    code = rows[0]["code"]
    pools = {}
    for r in rows:
        pools.setdefault((r["direct"], r["nat"]), []).append(r)

    before = 0.0
    for prs in pools.values():
        if not _chains(prs):
            return None, None
        b, _ = _stake(code, prs[0]["shares"], prs[0]["after"])
        if b is None:
            return None, None
        before += b

    total = sum(r["shares"] for r in rows)
    if total <= 0:
        return None, None
    if before == 0:               # 모든 풀이 무에서 시작
        return 0.0, None
    return before, (total / before) * (1 if code == "P" else -1)


def aggregate(rows):
    """같은 신고서 내 동일 종목·동일 코드의 분할 체결을 한 건으로 합친다.

    하루치를 여러 가격대로 나눠 체결하면 tranche 마다 행이 생기는데,
    이를 개별 거래로 두면 상위 목록을 한 사람이 잠식하고 각 조각이
    금액 하한에 걸려 전량 탈락하는 일이 생긴다. 단가는 가중평균을 쓴다.
    """
    groups = {}
    for r in rows:
        groups.setdefault((r["src"], r["ticker"], r["code"]), []).append(r)

    out = []
    for rs in groups.values():
        m = dict(rs[0])
        m["shares"] = sum(r["shares"] for r in rs)
        m["value"] = sum(r["value"] for r in rs)
        m["plan"] = any(r["plan"] for r in rs)
        m["date"] = min(r["date"] for r in rs)
        m["price"] = m["value"] / m["shares"] if m["shares"] else 0.0
        # 표기용. 직접분과 간접분이 섞인 거래는 어느 쪽이라고 말할 수 없다.
        dirs = {r["direct"] for r in rs}
        m["direct"] = dirs.pop() if len(dirs) == 1 else None
        m["before"], m["stake"] = _stake_of(rs)
        out.append(m)
    return out


def _buy_eligible(r):
    """클러스터 집계와 최종 필터가 공유하는 '유효 매수' 판정."""
    return r["code"] == "P" and not r["plan"] and r["value"] >= MIN_BUY_VALUE


def annotate_cluster(rows):
    """동일 종목을 매수한 '독립적인 신고 건수'를 각 행에 붙인다.

    신고자 이름 수가 아니라 제출 파일 수를 센다. 계열 펀드 여러 곳이
    한 장에 공동신고한 것은 하나의 판단이지 여러 사람의 합의가 아니므로,
    이름으로 세면 가짜 클러스터가 만들어진다.

    금액 하한과 10b5-1 제외를 통과한 매수만 센다. 필터 이전 원시 P 를 세면
    $500 짜리 매수나 계획매매가 정원을 채워, 자격 없는 건을 클러스터 조건으로
    통과시키고 🔥 까지 붙인다.
    """
    by_ticker = {}
    for r in rows:
        if _buy_eligible(r):
            by_ticker.setdefault(r["ticker"], set()).add(r["src"])
    for r in rows:
        r["cluster"] = len(by_ticker.get(r["ticker"], ())) if r["code"] == "P" else 0


def filter_buys(rows):
    """실전 필터: P + 사전약정 제외 + 금액 하한, 그 뒤 셋 중 하나 충족.

    - 임원 상위직(CEO/CFO/COO/President/Chairman)
    - 클러스터 매수 (서로 다른 신고자 CLUSTER_MIN명 이상)
    - 단건 대형 매수
    """
    out = [
        r for r in rows
        if _buy_eligible(r)
        and (r["rank"] == "SENIOR"
             or r["cluster"] >= CLUSTER_MIN
             or r["value"] >= BIG_BUY_VALUE)
    ]
    out.sort(key=lambda r: (r["cluster"] >= CLUSTER_MIN, r["value"]), reverse=True)
    return out[:TOP_N]


def filter_sells(rows):
    out = [
        r for r in rows
        if r["code"] == "S" and not r["plan"] and r["value"] >= MIN_SELL_VALUE
    ]
    out.sort(key=lambda r: -r["value"])
    return out[:TOP_N // 2]


# ---------- 의회 PTR ----------

def filter_congress(rows):
    """구간 하단 기준. 상단(value)은 정렬·표시에만 쓴다."""
    return [r for r in rows if r["value_min"] >= CONGRESS_MIN_AMOUNT]


# ---------- 중복 발송 방지 ----------

def _dry_map(v):
    """원별 카운터를 {원: 정수} 로 정규화. 상원 추가 전 dry 는 정수였다."""
    if isinstance(v, int):
        v = {"house": v}
    v = v or {}
    return {c: int(v.get(c, 0)) for c in CHAMBERS}


def load_state():
    """(발송 완료 거래, 처리 완료 PTR 문서, 원별 연속 헛파싱 수,
    티커별 SIC, 원별 연속 수집 실패 수).

    구버전은 평면 키 목록이었으므로 그 형태도 읽는다.
    """
    try:
        with open(STATE_PATH) as f:
            data = json.load(f)
    except FileNotFoundError:
        return set(), set(), _dry_map(None), {}, _dry_map(None)
    if isinstance(data, list):
        return set(data), set(), _dry_map(None), {}, _dry_map(None)
    return (set(data.get("keys", ())),
            set(data.get("docs", ())),
            _dry_map(data.get("dry")),
            dict(data.get("sic") or {}),
            _dry_map(data.get("fails")))


def save_state(keys, docs, dry, sic=None, fails=None):
    d = os.path.dirname(STATE_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    # 같은 디렉터리에서 완성한 뒤 교체한다. 쓰기 실패 시 이전 기록을 보존한다.
    data = {"keys": sorted(keys)[-50_000:],
            "docs": sorted(docs)[-50_000:],
            "dry": _dry_map(dry),
            "sic": dict(sorted((sic or {}).items())),
            "fails": _dry_map(fails)}
    tmp = tempfile.NamedTemporaryFile("w", dir=d or ".", delete=False)
    try:
        with tmp:
            json.dump(data, tmp)
        os.replace(tmp.name, STATE_PATH)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def dry_streak(prev, parsed, found):
    """연속 헛파싱 문서 수를 갱신한다.

    parsed 는 이번에 텍스트 레이어를 가지고 파싱된 PTR 수, found 는 그로부터
    나온 거래 수. 거래가 하나라도 나오면 파서는 살아 있으므로 0 으로 리셋한다.
    처리할 새 문서가 없던 실행(parsed=0)은 증거가 아니므로 값을 그대로 둔다.
    """
    return 0 if found else prev + parsed


# ---------- 출력 ----------

def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def tv(ticker):
    """트레이딩뷰 심볼 페이지. 거래소 접두어 없이도 해석된다."""
    return f'<a href="https://www.tradingview.com/symbols/{esc(ticker)}/">{esc(ticker)}</a>'


def price(v):
    return f"${v:,.2f}" if v < 1000 else f"${v:,.0f}"


def money(v):
    if v >= 1e6:
        return f"${v/1e6:.1f}M"
    if v >= 1e3:
        return f"${v/1e3:.0f}K"
    return f"${v:,.0f}"


def stake_str(r):
    """지분 변화 표기. 판정할 수 없으면 빈 문자열.

    금액 옆에 붙는 한 조각이다. "$2.0M" 은 이 거래가 그 사람에게 무엇인지
    말해주지 않지만 "지분 +11%" 는 말해준다.
    """
    if r.get("before") == 0 and r["code"] == "P":
        txt = "신규"                      # 보유가 없던 종목을 새로 샀다
    elif r.get("stake") is None:
        return ""
    elif r["code"] == "S" and r["stake"] <= -1.0:
        txt = "전량 매도"
    else:
        v = r["stake"] * 100
        if abs(v) >= 1000:               # 보유가 미미했던 경우. %로는 안 읽힌다.
            txt = f"지분 {'+' if v > 0 else '-'}{abs(v) / 100:,.0f}배"
        elif abs(v) >= 1:
            txt = f"지분 {v:+.0f}%"
        else:
            txt = f"지분 {v:+.1f}%"
    if r.get("direct") is False:
        txt += " (간접)"                  # 신탁·법인 경유. 본인 돈이 아닐 수 있다.
    return txt


def who_of(r):
    n = esc(r["owners"][0])
    if len(r["owners"]) > 1:
        n += f" 외 {len(r['owners']) - 1}"
    return n


TAG_RE = re.compile(r"<[^>]+>")
# Bot API sendMessage 는 "1-4096 characters after entities parsing" 이므로
# 상한은 마크업을 뺀 가시 길이에 걸린다. <a href="...tradingview..."> 한 줄이
# 태그만으로 70자 넘게 먹는데, 원문 길이로 세면 실제 여유의 절반도 못 쓴다.
MSG_VISIBLE_LIMIT = 3800
MAX_MESSAGES = 4
CONT = "<i>(이어서)</i>"


def paginate(items):
    """(줄, 키) 목록을 여러 텔레그램 메시지로 나눈다.

    반환: (메시지 목록, 실제로 담긴 키 집합)

    한 번에 잘라내지 않고 나누는 이유는, 잘린 줄까지 발송 완료로 기록해
    영구 누락을 만들었기 때문이다. MAX_MESSAGES 를 넘긴 분량은 키를 돌려주지
    않으므로 상태에 기록되지 않고 다음 실행에서 다시 잡힌다.
    """
    pages = _pages(items)
    return [text for text, _ in pages], set().union(*(keys for _, keys in pages))


def _pages(items):
    """각 메시지에 실제로 포함된 키를 그 메시지와 함께 보관한다."""
    pages = []
    cur, cur_keys, vis = [], set(), 0

    def flush():
        nonlocal cur, cur_keys, vis
        pages.append(("\n".join(cur), cur_keys))
        cur, cur_keys, vis = [], set(), 0

    for line, key in items:
        lv = len(TAG_RE.sub("", line)) + 1
        if cur and vis + lv > MSG_VISIBLE_LIMIT:
            flush()
            if len(pages) >= MAX_MESSAGES:
                text, keys = pages[-1]
                pages[-1] = (text + "\n…", keys)
                return pages
            cur, vis = [CONT], len(TAG_RE.sub("", CONT)) + 1
        cur.append(line)
        vis += lv
        if key:
            cur_keys.add(key)
    if cur:
        flush()
    return pages


def build_insider_message(buys, sells, date, total, filings, failed, broken):
    """(줄, 키) 목록. 내부자 피드는 상태를 쓰지 않으므로 키는 전부 None."""
    lines = [
        f"<b>🏢 내부자 거래 · Form 4</b> — {date:%Y-%m-%d}",
        f"<i>신고지연 2영업일 · 제출 {filings}건 → 매매행 {total}건 중 필터 통과분</i>",
    ]
    if broken:
        lines.append(f"<i>⚠️ 제출 {filings}건에서 거래 0건 추출 — 파서 점검 필요</i>")
    elif failed:
        lines.append(f"<i>⚠️ 수집 실패 {failed}건은 이번 집계에서 빠짐</i>")
    lines += ["", f"<b>매수 (P)</b>  <i>10b5-1 제외 · ≥{money(MIN_BUY_VALUE)}</i>"]
    if not buys:
        lines.append("<i>없음</i>")
    for r in buys:
        tag = f" 🔥x{r['cluster']}" if r["cluster"] >= CLUSTER_MIN else ""
        t = f" · {esc(r['title'])}" if r["title"] else ""
        st = f" · {esc(stake_str(r))}" if stake_str(r) else ""
        lines.append(f"{tv(r['ticker'])} {money(r['value'])} @ {price(r['price'])}{st}{tag} — {who_of(r)}{t}")

    lines += ["", f"<b>매도 (S)</b>  <i>10b5-1 제외 · ≥{money(MIN_SELL_VALUE)}</i>"]
    if not sells:
        lines.append("<i>없음</i>")
    for r in sells:
        t = f" · {esc(r['title'])}" if r["title"] else ""
        st = f" · {esc(stake_str(r))}" if stake_str(r) else ""
        lines.append(f"{tv(r['ticker'])} {money(r['value'])} @ {price(r['price'])}{st} — {who_of(r)}{t}")

    return [(ln, None) for ln in lines]


def build_congress_message(rows, scanned, since, broken=None, notices=()):
    """(줄, 키) 목록. 각 거래 줄에는 그 거래의 상태 키를 붙인다.

    TOP_N 으로 잘라내지 않는다. 잘린 분까지 발송 완료로 기록되어 영영
    사라지던 문제 때문이며, 분량은 paginate 가 메시지 분할로 처리한다.

    broken 은 {원: 연속 헛파싱 수}. 비어 있지 않으면 경보를 머리에 붙인다.
    notices 는 수집 상태가 바뀐 순간에만 들어오는 한 줄 공지들이다.
    """
    def group(kind):
        return sorted([r for r in rows if r["type"] == kind], key=lambda r: -r["value"])

    items = [
        (f"<b>🏛 의회 PTR</b> — {since:%m/%d} 이후 신규 제출", None),
        ("<i>하원·상원 · 신고지연 최대 45일 · 금액은 구간 공시(상단 기준 정렬)</i>", None),
    ]
    if any(r.get("overlap") for r in rows):
        items.append(("<i>⚖️ = 그 의원이 소관하는 업종 (★ 위원장)</i>", None))
    for n, v in sorted((broken or {}).items()):
        items.append(
            (f"<i>⚠️ {CHAMBERS[n]} PTR {v}건 연속 거래 0건 — 파서 점검 필요</i>", None))
    for line in notices:
        items.append((f"<i>{esc(line)}</i>", None))
    items.append(("", None))
    # 교환(E)은 드물어 항상 비어 있는 칸을 만들 필요가 없다. 다만 예전처럼
    # 조용히 버리면 상태에는 기록되고 화면에는 없는 건이 생긴다.
    for label, kind, always in (("매수", "purchase", True),
                                ("매도", "sale", True),
                                ("교환 (E)", "exchange", False)):
        g = group(kind)
        if not g and not always:
            continue
        items.append((f"<b>{label}</b>", None))
        if not g:
            items.append(("<i>없음</i>", None))
        for r in g:
            ov = " · ".join(f"{label}{'★' if chair else ''}"
                            for label, chair in r.get("overlap") or ())
            items.append((
                f'{tv(r["ticker"])} {esc(r["amount"])}'
                f'{" ⚖️ " + esc(ov) if ov else ""} — {esc(r["who"])} '
                f'<i>({esc(r["district"] or r["chamber"])}, 거래 {esc(r["traded"])})</i> '
                f'<a href="{esc(r["link"])}">PTR</a>',
                r["key"],
            ))
        items.append(("", None))

    if scanned:
        items.append((f"<b>⚠️ 스캔·지면 제출본 {len(scanned)}건</b> <i>(자동 파싱 불가)</i>", None))
        for f in scanned:
            items.append((
                f'· <a href="{esc(f["url"])}">{esc(f["who"])}</a> {f["filed"]:%m/%d}',
                f["doc_id"],
            ))
    return items


def send(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={
            "chat_id": TG_CHAT,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=30,
    )
    # raise_for_status() 의 예외 메시지에는 요청 URL 이 그대로 들어가고,
    # 그 URL 에 봇 토큰이 박혀 있다. 상태코드와 본문만 남긴다.
    if not r.ok:
        raise RuntimeError(f"telegram {r.status_code}: {r.text[:300]}")


def run_insider():
    target = _prev_business_day(dt.date.today())
    raw, failed, filings = collect_form4(target)
    rows = aggregate(raw)
    annotate_cluster(rows)
    buys, sells = filter_buys(rows), filter_sells(rows)

    broken = filings >= FORM4_ALERT_MIN_FILINGS and not rows
    # 지분 변화율이 몇 건에 붙었는지. 보유량 누락·잔고 불일치로 조용히
    # 빠지는 기능이라, 텔레그램 메시지만 보면 비율이 떨어져도 모른다.
    # sent 쪽이 독자가 실제로 보는 수치다.
    sent = buys + sells
    print(f"form4 target={target} filings={filings} failed={failed} "
          f"rows={len(rows)} buys={len(buys)} sells={len(sells)} "
          f"stake={sum(1 for r in rows if stake_str(r))}/{len(rows)} "
          f"sent_stake={sum(1 for r in sent if stake_str(r))}/{len(sent)}")

    msgs, _ = paginate(
        build_insider_message(buys, sells, target, len(rows), filings, failed, broken))
    for m in msgs:
        send(m)
    if broken:
        raise RuntimeError(f"Form 4 제출 {filings}건에서 거래 0건 추출 — 파서 점검 필요")


def annotate_overlap(rows, sic):
    """소관 위원회와 거래 업종의 겹침을 표시.

    본문이 아니라 주석이므로, 조회가 실패해도 공시는 그대로 보낸다.
    """
    for r in rows:
        r["overlap"] = []
    if not rows:
        return
    try:
        members = committee_overlap.load_members(_get)
        sectors = committee_overlap.sector_lookup(
            {r["ticker"] for r in rows}, _get, sic)
        committee_overlap.annotate(rows, members, sectors)
    except Exception as e:
        print(f"[warn] 위원회 교차참조 건너뜀: {e!r}", file=sys.stderr)


COLLECTORS = (("house", house_ptr.collect_house),
              ("senate", senate_efd.collect_senate))


def run_congress():
    since = dt.date.today() - dt.timedelta(days=CONGRESS_LOOKBACK_DAYS)
    seen, done_docs, dry, sic, fails = load_state()
    # 중도 실패 시 재수집할 문서의 건강도 카운터를 이중 집계하지 않는다.
    prev_dry, prev_fails = dry.copy(), fails.copy()

    rows, scanned, fetched, failed = [], [], set(), []
    notices = []
    for name, collect in COLLECTORS:
        # 두 원은 소스가 완전히 다르다(Clerk ZIP+PDF vs EFD 검색+HTML).
        # 한쪽 서식이 바뀌어도 다른 쪽 공시는 계속 보낸다.
        try:
            r, sc, fe = collect(since, skip_docs=done_docs)
        except Exception as e:
            fails[name] += 1
            failed.append(name)
            print(f"[error] {CHAMBERS[name]} PTR 수집 실패 "
                  f"({fails[name]}회 연속): {e!r}", file=sys.stderr)
            if fails[name] == PTR_FAIL_QUIET:
                notices.append(
                    f"⚠️ {CHAMBERS[name]} PTR {fails[name]}회 연속 수집 실패 — "
                    f"복구될 때까지 조용히 재시도합니다")
            continue
        if fails[name] >= PTR_FAIL_QUIET:
            notices.append(
                f"✅ {CHAMBERS[name]} PTR 수집 복구 ({fails[name]}회 연속 실패 후)")
        fails[name] = 0
        dry[name] = dry_streak(dry[name], len(fe) - len(sc), len(r))
        rows += r
        scanned += sc
        fetched |= fe

    broken = {n: v for n, v in dry.items() if v >= PTR_DRY_DOCS_ALERT}
    # 이미 알린 장애로 매 실행을 빨갛게 만들지 않는다. 첫 실패는 그대로
    # 시끄럽게 두고, 이어지는 실패는 공지 한 줄로 끝낸다.
    loud = [n for n in failed if fails[n] < PTR_FAIL_QUIET]

    eligible = filter_congress(rows)
    fresh = [r for r in eligible if r["key"] not in seen]

    annotate_overlap(fresh, sic)

    scanned = [f for f in scanned if f["doc_id"] not in seen]
    sent = set()
    if fresh or scanned or broken or notices:
        pages = _pages(build_congress_message(fresh, scanned, since, broken, notices))
        for text, keys in pages:
            send(text)
            if keys:
                sent.update(keys)
                seen.update(keys)
                # 같은 문서의 다음 페이지가 남아 있을 수 있어 문서 완료는 아래에서만 처리한다.
                save_state(seen, done_docs, prev_dry, sic, prev_fails)
    print(f"congress fetched={len(fetched)} new={len(fresh)} "
          f"scanned={len(scanned)} sent={len(sent)} dry={dry} fails={fails} "
          f"overlap={sum(1 for r in fresh if r.get('overlap'))}")

    # 발송이 끝난 문서만 완료 처리한다. 페이지 상한에 걸려 남은 행이 있는
    # 문서를 완료로 적으면 그 행을 다시는 받아보지 못한다.
    pending = {r["doc_id"] for r in eligible if r["key"] not in seen}
    pending |= {f["doc_id"] for f in scanned if f["doc_id"] not in sent}
    # 카운터는 예외보다 먼저 저장한다. 저장 전에 죽으면 다음 실행이 같은
    # 자리에서 다시 세기 시작해 경보가 영영 오지 않는다.
    save_state(seen, done_docs | (fetched - pending), dry, sic, fails)

    if broken:
        raise RuntimeError("PTR 연속 파싱 0건 — " + ", ".join(
            f"{CHAMBERS[n]} {v}건" for n, v in sorted(broken.items())))
    if loud:
        raise RuntimeError(
            "PTR 수집 실패: " + ", ".join(CHAMBERS[n] for n in loud))


def main():
    """두 피드는 서로 독립이다. 한쪽이 실패해도 다른 쪽은 시도한다."""
    missing = [n for n, v in (("SEC_UA", SEC_UA),
                              ("TELEGRAM_TOKEN", TG_TOKEN),
                              ("TELEGRAM_CHAT_ID", TG_CHAT)) if not v]
    if missing:
        sys.exit(f"[error] 환경변수 미설정: {', '.join(missing)}")

    failed = []
    for name, fn in (("내부자", run_insider), ("의회", run_congress)):
        try:
            fn()
        except Exception as e:
            failed.append(name)
            print(f"[error] {name} 피드 실패: {e!r}", file=sys.stderr)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
