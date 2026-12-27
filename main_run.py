import io
import json
import math
import os
import re
import time
import traceback
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

# =========================
# 환경변수 및 기본 설정
# =========================
DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
KRX_OPENAPI_KEY = os.environ.get("KRX_OPENAPI_KEY", "").strip()
BOK_API_KEY = (
    os.environ.get("BOK_API_KEY")
    or os.environ.get("bok_api_key")
    or os.environ.get("ECOS_API_KEY")
    or os.environ.get("ecos_api_key")
    or ""
).strip()
ECOS_API_KEY = BOK_API_KEY

OUTPUT_PATH = Path(os.environ.get("SPACS_OUTPUT_PATH", "data/spacs.json"))
LIQUIDATIONS_PATH = Path(os.environ.get("LIQUIDATIONS_OUTPUT_PATH", "data/liquidations.json"))
DEPOSIT_RATE_PATH = Path(os.environ.get("DEPOSIT_RATE_PATH", "data/deposit_rates.json"))

EXCLUDE_DELISTING_NOTICE = os.environ.get("EXCLUDE_DELISTING_NOTICE", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "y",
}

EXCLUDED_SPAC_CODES: set[str] = set()
EXCLUDED_SPAC_NAMES: set[str] = {"아인스팩"}

KST = timezone(timedelta(hours=9))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://data.krx.co.kr/contents/MDC/MDI/outerLoader/index.cmd",
    "Origin": "https://data.krx.co.kr",
}

GENERAL_TAX_RATE = 0.154
DEPOSIT_INTEREST_TAX_RATE = 0.154
DEPOSIT_AFTER_TAX_FACTOR = 1.0 - DEPOSIT_INTEREST_TAX_RATE
FINAL_YEAR_TAX_FACTOR = 0.845
FINAL_YEAR_MONTH_RATIO = 6.0 / 12.0
MERGER_THRESHOLD_DAYS = 365
DEFAULT_SPAC_IPO_PRICE = 2000


# =========================
# 공통 유틸리티
# =========================
def load_existing_items(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data["items"]
        if isinstance(data, list):
            return data
    except Exception as exc:
        print(f"[WARN] 기존 {path} 읽기 실패: {exc}")
    return []


def normalize_code(val: Any) -> str:
    raw = str(val or "").strip()
    if raw.endswith(".0"):
        raw = raw[:-2]
    digits = re.sub(r"[^0-9A-Za-z]", "", raw)
    if len(digits) > 6:
        digits = digits[-6:]
    return digits.zfill(6) if digits else ""


def normalize_name(name: Any) -> str:
    s = re.sub(r"\s+", "", str(name or ""))
    s = re.sub(r"^KB", "케이비", s, flags=re.IGNORECASE)
    s = re.sub(r"^IBKS", "아이비케이에스", s, flags=re.IGNORECASE)
    return s.lower()


def is_excluded_spac_name(name: Any) -> bool:
    norm = normalize_name(name)
    if not norm:
        return False
    return norm in {normalize_name(x) for x in EXCLUDED_SPAC_NAMES}


def is_spac_name_candidate(name: Any) -> bool:
    s = str(name or "").strip()
    if not s or is_excluded_spac_name(s):
        return False
    return bool(re.search(r"(스팩|기업인수목적|SPAC)", s, flags=re.IGNORECASE))


def parse_krw_amount(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(round(val)) if math.isfinite(float(val)) else None
    s = str(val).replace(",", "").replace(" ", " ").strip()
    if not s or "%" in s or s in {"-", "미확인", "N/A", "null", "None"}:
        return None

    total = 0.0
    matched_unit = False
    for pat, mult in (
        (r"([0-9]+(?:\.[0-9]+)?)\s*조", 1_000_000_000_000.0),
        (r"([0-9]+(?:\.[0-9]+)?)\s*억", 100_000_000.0),
        (r"([0-9]+(?:\.[0-9]+)?)\s*천만", 10_000_000.0),
        (r"([0-9]+(?:\.[0-9]+)?)\s*백만", 1_000_000.0),
        (r"([0-9]+(?:\.[0-9]+)?)\s*만", 10_000.0),
    ):
        for m in re.finditer(pat, s):
            matched_unit = True
            total += float(m.group(1)) * mult

    if matched_unit:
        m_tail = re.search(r"억\s*([1-9][0-9]{2,7})\s*(?:원)?(?![0-9]*(?:조|억|만|%))", s)
        if m_tail:
            tail_val = float(m_tail.group(1))
            if tail_val < 100_000_000:
                total += tail_val
        return int(round(total)) if total > 0 else None

    digits = re.sub(r"[^0-9.\-]", "", s)
    if not digits or digits in {"-", "."}:
        return None
    try:
        num = float(digits)
        return int(round(num)) if math.isfinite(num) else None
    except ValueError:
        return None


def parse_share_count(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(round(val)) if math.isfinite(float(val)) and val > 0 else None
    s = str(val).replace(",", "").replace(" ", " ").strip()
    if not s or "%" in s or s in {"-", "미확인", "N/A", "null", "None"}:
        return None

    m_man = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*만\s*주?$", s)
    if m_man:
        return int(round(float(m_man.group(1)) * 10_000))

    m_cheon = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*천\s*주?$", s)
    if m_cheon:
        return int(round(float(m_cheon.group(1)) * 1_000))

    digits = re.sub(r"[^0-9]", "", s)
    if not digits:
        return None
    try:
        num = int(digits)
        return num if num > 0 else None
    except ValueError:
        return None


def parse_krw_int(val: Any) -> int:
    parsed = parse_krw_amount(val)
    return parsed if parsed is not None else 0


def parse_krw_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = re.sub(r"[,%\s원억만]|%p", "", str(val).replace(" ", " ")).strip()
    if not s or s in {"-", "미확인", "N/A", "null", "None"}:
        return None
    try:
        num = float(s)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def parse_date_yyyymmdd(date_str: Any) -> datetime | None:
    if date_str is None:
        return None
    s = str(date_str).strip()
    if not s or s in {"-", "미확인", "N/A", "null", "None"}:
        return None
    m = re.match(r"^(\d{4})[./-]?(\d{2})[./-]?(\d{2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    digits = re.sub(r"[^0-9]", "", s)
    if len(digits) >= 8:
        try:
            return datetime.strptime(digits[:8], "%Y%m%d")
        except ValueError:
            return None
    return None


def add_years_safe(dt: datetime, years: int) -> datetime:
    try:
        return dt.replace(year=dt.year + years)
    except ValueError:
        return dt.replace(year=dt.year + years, month=2, day=28)


def normalize_krx_dept(dept_val: Any) -> str:
    return re.sub(r"\s+", "", str(dept_val or "").strip()).upper()


def is_krx_spac_dept(dept_val: Any) -> bool:
    norm_dept = normalize_krx_dept(dept_val)
    if not norm_dept:
        return False
    return (
        norm_dept in {"SPAC(소속부없음)", "SPAC", "스팩(소속부없음)", "스팩"}
        or norm_dept.startswith("SPAC(")
        or norm_dept.startswith("스팩(")
        or ("SPAC" in norm_dept and "소속부없음" in norm_dept)
    )


def is_admin_spac_dept(dept_val: Any, name_val: Any = "") -> bool:
    norm_dept = normalize_krx_dept(dept_val)
    if not norm_dept:
        return False
    is_admin_dept = norm_dept == "관리종목(소속부없음)" or (
        "관리종목" in norm_dept and "소속부없음" in norm_dept
    )
    return bool(is_admin_dept and is_spac_name_candidate(name_val))


def is_eligible_spac_classification(dept_val: Any, name_val: Any = "") -> bool:
    if is_excluded_spac_name(name_val):
        return False
    if is_krx_spac_dept(dept_val) or is_admin_spac_dept(dept_val, name_val):
        return True
    # KRX 소속부가 공란인 예외 케이스에서만 명칭 기준 보조 매칭 허용
    if not normalize_krx_dept(dept_val) and is_spac_name_candidate(name_val):
        return True
    return False


def _extract_dept_value(row: dict[str, Any], fallback: str = "") -> str:
    for key in ("SECT_TP_NM", "DEPT_NM", "소속부", "소속부명"):
        val = row.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return str(fallback or "").strip()


def sanitize_spac_ipo_price(val: Any) -> int | None:
    p = parse_krw_amount(val)
    if p is not None and 1000 <= p <= 5000:
        return p
    return None


# =========================
# 1. 한국은행(ECOS) 기준 예금금리 (실시간 조회 전용)
# =========================
def to_after_tax_rate(gross_rate: float) -> float:
    return round(float(gross_rate) * DEPOSIT_AFTER_TAX_FACTOR, 4)


def _get_bok_api_key() -> str:
    for key_name in ("BOK_API_KEY", "bok_api_key", "ECOS_API_KEY", "ecos_api_key"):
        val = os.environ.get(key_name, "").strip()
        if val:
            return val
    return ""


def _load_cached_deposit_rates(path: Path) -> tuple[str | None, float | None, dict[str, float]]:
    if not path.exists():
        return None, None, {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None, None, {}
        raw_rates = data.get("rates")
        if not isinstance(raw_rates, dict) or not raw_rates:
            return None, None, {}

        cleaned: dict[str, float] = {}
        for ym, v in raw_rates.items():
            fval = parse_krw_float(v)
            if ym and fval is not None and fval > 0:
                cleaned[str(ym).strip()] = round(float(fval), 4)
        if not cleaned:
            return None, None, {}

        sorted_cleaned = dict(sorted(cleaned.items()))
        latest_ym = str(data.get("latest_month") or "").strip()
        if latest_ym not in sorted_cleaned:
            latest_ym = list(sorted_cleaned.keys())[-1]
        return latest_ym, sorted_cleaned[latest_ym], sorted_cleaned
    except Exception as exc:
        print(f"[WARN] 기존 {path} 금리 캐시 읽기 실패: {exc}")
        return None, None, {}


def fetch_ecos_deposit_rate(ref_dt: datetime) -> tuple[str | None, float | None, dict[str, float]]:
    fetched_map: dict[str, float] = {}
    configured_key = _get_bok_api_key()
    if not configured_key:
        print("[WARN] BOK_API_KEY가 비어 있어 실시간 조회를 건너뜁니다.")
        raise RuntimeError("BOK_API_KEY 미설정")

    prev_month_dt = ref_dt.replace(day=1) - timedelta(days=1)
    period_pairs = [
        ((ref_dt - timedelta(days=400)).strftime("%Y%m"), ref_dt.strftime("%Y%m")),
        ((prev_month_dt - timedelta(days=400)).strftime("%Y%m"), prev_month_dt.strftime("%Y%m")),
    ]
    item_codes = ("010200000", "BEABAA2", "BEABAA211")

    for start_ym, end_ym in period_pairs:
        for item_code in item_codes:
            url = (
                f"https://ecos.bok.or.kr/api/StatisticSearch/{configured_key}/json/kr/1/200/"
                f"121Y002/M/{start_ym}/{end_ym}/{item_code}"
            )
            try:
                res = requests.get(url, timeout=15)
                res.raise_for_status()
                payload = res.json()
                if isinstance(payload, dict) and "RESULT" in payload:
                    err = payload.get("RESULT") or {}
                    code_str = str(err.get("CODE") or "")
                    msg_str = str(err.get("MESSAGE") or "")
                    if code_str != "INFO-200":
                        print(f"[WARN] BOK API 응답 오류: CODE={code_str}, MESSAGE={msg_str}")
                    continue

                rows = ((payload.get("StatisticSearch") or {}).get("row") or []) if isinstance(payload, dict) else []
                valid_rows: list[tuple[str, float]] = []
                for r in rows:
                    ym_raw = str(r.get("TIME") or "").strip()
                    val = parse_krw_float(r.get("DATA_VALUE"))
                    if len(ym_raw) == 6 and val is not None and val > 0:
                        ym_fmt = f"{ym_raw[:4]}-{ym_raw[4:6]}"
                        fetched_map[ym_fmt] = round(float(val), 4)
                        valid_rows.append((ym_fmt, float(val)))

                if valid_rows:
                    valid_rows.sort(key=lambda x: x[0])
                    print(
                        f"[INFO] BOK 정기예금 금리 실시간 갱신(항목={item_code}): 최신={valid_rows[-1][0]} "
                        f"({valid_rows[-1][1]}%), {len(valid_rows)}개월 확보"
                    )
                    return valid_rows[-1][0], valid_rows[-1][1], fetched_map
            except Exception as exc:
                print(f"[WARN] BOK 금리 조회 시도 실패(항목={item_code}, 기간={start_ym}~{end_ym}): {exc}")
                continue

    raise RuntimeError("BOK 정기예금 금리 실시간 조회에 실패했습니다.")


def get_base_deposit_rate(ref_dt: datetime | None = None) -> tuple[float, float, dict[str, float]]:
    now_ref = ref_dt or datetime.now(KST)
    try:
        ecos_ym, ecos_rate, ecos_map = fetch_ecos_deposit_rate(now_ref)
        if not ecos_map or ecos_rate is None:
            raise RuntimeError("ECOS 실시간 예금 기준금리 데이터가 비어 있습니다.")

        sorted_rates = dict(sorted(ecos_map.items()))
        latest_ym = ecos_ym or list(sorted_rates.keys())[-1]
        gross_rate = float(ecos_rate)

        try:
            DEPOSIT_RATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            with DEPOSIT_RATE_PATH.open("w", encoding="utf-8") as f:
                json.dump(
                    {
                        "updated_at": now_ref.strftime("%Y-%m-%d %H:%M:%S KST"),
                        "last_ecos_sync": now_ref.strftime("%Y-%m-%d %H:%M:%S KST"),
                        "latest_month": latest_ym,
                        "source": "BOK_ECOS_121Y002_010200000",
                        "rates": sorted_rates,
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except Exception as exc:
            print(f"[WARN] deposit_rates.json 저장 실패: {exc}")

        after_tax_rate = to_after_tax_rate(gross_rate)
        return after_tax_rate, round(gross_rate, 4), sorted_rates
    except Exception as exc:
        cached_ym, cached_rate, cached_map = _load_cached_deposit_rates(DEPOSIT_RATE_PATH)
        if cached_map and cached_rate is not None:
            print(
                f"[WARN] ECOS 실시간 조회 실패({exc}) — 기존 {DEPOSIT_RATE_PATH} 금리 유지 "
                f"(기준월={cached_ym}, 세전={cached_rate}%)"
            )
            return to_after_tax_rate(cached_rate), round(cached_rate, 4), cached_map
        raise


# =========================
# 2. KRX API 연동 (소속부 SPAC(소속부 없음) 필터링)
# =========================
def _extract_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("OutBlock_1", "outBlock_1", "output", "data", "items"):
            rows = payload.get(key)
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
    return []


def _fetch_krx_openapi_rows(endpoint: str, bas_dd: str) -> list[dict[str, Any]]:
    if not KRX_OPENAPI_KEY:
        return []
    bases = (
        "https://data-dbg.krx.co.kr/svc/apis",
        "https://openapi.krx.co.kr/svc/apis",
    )
    api_headers = {
        "User-Agent": HEADERS["User-Agent"],
        "AUTH_KEY": KRX_OPENAPI_KEY,
        "Accept": "application/json",
    }
    for base in bases:
        url = f"{base}/{endpoint}"
        for method in ("GET", "POST"):
            try:
                if method == "GET":
                    res = requests.get(url, params={"basDd": bas_dd}, headers=api_headers, timeout=12)
                else:
                    res = requests.post(url, json={"basDd": bas_dd}, headers=api_headers, timeout=12)
                if res.status_code != 200:
                    continue
                rows = _extract_rows(res.json())
                if rows:
                    return rows
            except Exception:
                continue
    return []


def _fetch_krx_web_bld_rows(
    session: requests.Session,
    bld: str,
    bas_dd: str,
    mkt_id: str = "KSQ",
) -> list[dict[str, Any]]:
    endpoints = (
        "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd",
        "https://data.krx.co.kr/contents/MDC/MDI/outerLoader/index.cmd",
    )
    payload = {
        "bld": bld,
        "locale": "ko_KR",
        "mktId": mkt_id,
        "trdDd": bas_dd,
        "share": "1",
        "money": "1",
        "csvxls_isNo": "false",
    }
    for url in endpoints:
        try:
            res = session.post(url, data=payload, headers=HEADERS, timeout=15)
            if res.status_code != 200:
                continue
            rows = _extract_rows(res.json())
            if rows:
                return rows
        except Exception:
            continue
    return []


def _merge_quote_rows(
    rows: list[dict[str, Any]],
    info_by_code: dict[str, dict[str, Any]],
    quote_by_code: dict[str, dict[str, Any]],
    fallback_date: str,
    market_label: str = "",
    overwrite: bool = False,
) -> None:
    for r in rows:
        code = normalize_code(
            r.get("ISU_SRT_CD") or r.get("종목코드") or r.get("ISU_CD") or r.get("code")
        )
        if not re.fullmatch(r"[0-9A-Za-z]{6}", code):
            continue
        if not overwrite and code in quote_by_code:
            continue

        info = info_by_code.get(code, {})
        dept = _extract_dept_value(info, _extract_dept_value(r, ""))
        name = str(
            r.get("ISU_ABBRV")
            or r.get("ISU_NM")
            or r.get("종목명")
            or r.get("회사명")
            or info.get("ISU_ABBRV")
            or info.get("ISU_NM")
            or info.get("종목명")
            or ""
        ).strip()
        close_price = parse_krw_int(
            r.get("TDD_CLSPRC") or r.get("종가") or r.get("CLSPRC") or r.get("close_price")
        )
        open_price = parse_krw_int(r.get("TDD_OPNPRC") or r.get("시가"))
        high_price = parse_krw_int(r.get("TDD_HGPRC") or r.get("고가"))
        low_price = parse_krw_int(r.get("TDD_LWPRC") or r.get("저가"))
        prev_diff = parse_krw_int(r.get("CMPPREVDD_PRC") or r.get("대비"))
        chg_rate = parse_krw_float(r.get("FLUC_RT") or r.get("등락률"))
        volume = parse_krw_int(r.get("ACC_TRDVOL") or r.get("거래량"))
        trading_value = parse_krw_int(r.get("ACC_TRDVAL") or r.get("거래대금"))
        market_cap = parse_krw_int(r.get("MKTCAP") or r.get("시가총액"))
        listed_shares = parse_krw_int(
            info.get("LIST_SHRS") or r.get("LIST_SHRS") or r.get("상장주식수")
        )
        par_val = parse_krw_int(
            info.get("PARVAL") or r.get("PARVAL") or r.get("액면가")
        )
        list_dd = str(
            info.get("LIST_DD") or r.get("LIST_DD") or r.get("상장일") or ""
        ).strip()
        mkt = market_label or str(r.get("MKT_NM") or info.get("MKT_NM") or "KOSDAQ").strip()

        quote_by_code[code] = {
            "name": name,
            "dept": dept,
            "market": mkt,
            "close_price": close_price,
            "open_price": open_price,
            "high_price": high_price,
            "low_price": low_price,
            "prev_diff": prev_diff,
            "chg_rate": chg_rate,
            "volume": volume,
            "trading_value": trading_value,
            "market_cap": market_cap,
            "listed_shares": listed_shares if listed_shares > 0 else None,
            "par_value": par_val if par_val > 0 else None,
            "listing_date": list_dd,
            "trade_date": fallback_date,
        }


def get_krx_spac_market_data(
    ref_dt: datetime,
    prev_by_code: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict], dict[str, dict[str, Any]], str, int]:
    candidate_dates = [
        (ref_dt - timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(0, 12)
    ]

    prev_by_code = prev_by_code or {}
    info_rows: list[dict[str, Any]] = []
    trade_rows: list[dict[str, Any]] = []
    web_ksq_rows: list[dict[str, Any]] = []
    web_stk_rows: list[dict[str, Any]] = []
    used_date = ""

    if KRX_OPENAPI_KEY:
        for d_str in candidate_dates:
            t_ksq = _fetch_krx_openapi_rows("sto/ksq_bydd_trd", d_str)
            t_stk = _fetch_krx_openapi_rows("sto/stk_bydd_trd", d_str)
            t_rows = t_ksq + t_stk
            if t_rows:
                trade_rows = t_rows
                used_date = d_str
                for info_d in ([d_str] + [x for x in candidate_dates if x != d_str]):
                    i_ksq = _fetch_krx_openapi_rows("sto/ksq_isu_base_info", info_d)
                    i_stk = _fetch_krx_openapi_rows("sto/stk_isu_base_info", info_d)
                    i_rows = i_ksq + i_stk
                    if i_rows:
                        info_rows = i_rows
                        break
                break

    session = requests.Session()
    try:
        session.get(
            "https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId=MDC0201020101",
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=12,
        )
    except Exception:
        pass

    target_web_dates = ([used_date] if used_date else []) + [
        d for d in candidate_dates if d != used_date
    ]
    for d_str in target_web_dates:
        ksq_rows = _fetch_krx_web_bld_rows(session, "dbms/MDC/STAT/standard/MDCSTAT01501", d_str, "KSQ")
        stk_rows = _fetch_krx_web_bld_rows(session, "dbms/MDC/STAT/standard/MDCSTAT01501", d_str, "STK")
        if ksq_rows or stk_rows:
            web_ksq_rows = ksq_rows
            web_stk_rows = stk_rows
            if not used_date:
                used_date = d_str
            break

    base_info_map: dict[str, dict[str, Any]] = {}
    if used_date:
        for mkt_id in ("KSQ", "STK", "ALL"):
            base_rows = _fetch_krx_web_bld_rows(
                session, "dbms/MDC/STAT/standard/MDCSTAT01901", used_date, mkt_id
            )
            mkt_default = "KOSPI" if mkt_id == "STK" else "KOSDAQ"
            for r in base_rows:
                c = normalize_code(r.get("ISU_SRT_CD") or r.get("종목코드") or r.get("ISU_CD"))
                if not c:
                    continue
                prev_b = base_info_map.get(c, {})
                dept_val = _extract_dept_value(r, prev_b.get("SECT_TP_NM", ""))
                base_info_map[c] = {
                    "SECT_TP_NM": dept_val,
                    "MKT_NM": str(r.get("MKT_NM") or prev_b.get("MKT_NM") or mkt_default).strip(),
                    "ISU_ABBRV": str(
                        r.get("ISU_ABBRV") or r.get("ISU_NM") or r.get("종목명") or prev_b.get("ISU_ABBRV") or ""
                    ).strip(),
                    "LIST_DD": str(r.get("LIST_DD") or r.get("상장일") or prev_b.get("LIST_DD") or "").strip(),
                    "LIST_SHRS": parse_krw_int(r.get("LIST_SHRS") or r.get("상장주식수")) or prev_b.get("LIST_SHRS", 0),
                    "PARVAL": parse_krw_int(r.get("PARVAL") or r.get("액면가")) or prev_b.get("PARVAL", 0),
                }

    info_by_code: dict[str, dict[str, Any]] = {}
    for c, b_info in base_info_map.items():
        info_by_code[c] = dict(b_info)
    for r in info_rows:
        code = normalize_code(r.get("ISU_SRT_CD") or r.get("종목코드") or r.get("ISU_CD") or r.get("code"))
        if re.fullmatch(r"[0-9A-Za-z]{6}", code):
            merged = dict(info_by_code.get(code, {}))
            for k, v in r.items():
                if v is not None and str(v).strip() != "":
                    merged[k] = v
            info_by_code[code] = merged

    quote_by_code: dict[str, dict[str, Any]] = {}
    _merge_quote_rows(trade_rows, info_by_code, quote_by_code, used_date, market_label="KOSDAQ", overwrite=True)
    _merge_quote_rows(web_ksq_rows, info_by_code, quote_by_code, used_date, market_label="KOSDAQ", overwrite=False)
    _merge_quote_rows(web_stk_rows, info_by_code, quote_by_code, used_date, market_label="KOSPI", overwrite=False)

    all_codes: list[str] = []
    seen_all_codes: set[str] = set()
    for src in (base_info_map.values(), info_rows, trade_rows, web_ksq_rows, web_stk_rows):
        for r in src:
            c = normalize_code(
                r.get("ISU_SRT_CD") or r.get("종목코드") or r.get("ISU_CD") or r.get("code")
            )
            if re.fullmatch(r"[0-9A-Za-z]{6}", c) and c not in seen_all_codes:
                seen_all_codes.add(c)
                all_codes.append(c)

    spacs: list[dict] = []
    seen_codes: set[str] = set()
    dept_matched_raw = 0

    for code in all_codes:
        if code in seen_codes or code in EXCLUDED_SPAC_CODES:
            continue
        info = info_by_code.get(code, {})
        q_info = quote_by_code.get(code, {})
        prev_r = prev_by_code.get(code, {})
        dept = _extract_dept_value(info, _extract_dept_value(q_info, str(prev_r.get("krx_dept") or "")))

        name = str(
            info.get("ISU_ABBRV")
            or info.get("ISU_NM")
            or info.get("종목명")
            or info.get("회사명")
            or q_info.get("name")
            or prev_r.get("name")
            or ""
        ).strip()
        if not name or not is_eligible_spac_classification(dept, name):
            continue
        dept_matched_raw += 1

        raw_list_dd = str(info.get("LIST_DD") or q_info.get("listing_date") or prev_r.get("listing_date") or "").strip()
        dt_list = parse_date_yyyymmdd(raw_list_dd)
        listing_date = dt_list.strftime("%Y-%m-%d") if dt_list else raw_list_dd

        krx_listed_shares = parse_krw_int(info.get("LIST_SHRS") or q_info.get("listed_shares"))
        krx_par_value = parse_krw_int(info.get("PARVAL") or q_info.get("par_value"))

        seen_codes.add(code)
        spacs.append({
            "code": code,
            "name": name,
            "market": q_info.get("market") or info.get("MKT_NM") or prev_r.get("market") or "KOSDAQ",
            "listing_date": listing_date,
            "krx_dept": dept or str(prev_r.get("krx_dept") or "SPAC(소속부없음)"),
            "krx_listed_shares": krx_listed_shares if krx_listed_shares > 0 else None,
            "krx_par_value": krx_par_value if krx_par_value > 0 else None,
        })

    print(
        f"[INFO] KRX 기준일={used_date or '미확인'}, 소속부 SPAC(소속부 없음)={len(spacs)}개 "
        f"(전체KRX종목={len(all_codes)}개)"
    )
    return spacs, quote_by_code, used_date, dept_matched_raw


def get_krx_quote_and_base(
    code: str,
    quote_by_code: dict[str, dict[str, Any]],
) -> tuple[int, bool, dict[str, Any]]:
    q = quote_by_code.get(code, {})
    current_price = parse_krw_int(q.get("close_price"))
    is_suspended = current_price <= 0

    market_meta = {
        "open_price": parse_krw_int(q.get("open_price")),
        "high_price": parse_krw_int(q.get("high_price")),
        "low_price": parse_krw_int(q.get("low_price")),
        "prev_diff": parse_krw_int(q.get("prev_diff")),
        "chg_rate": q.get("chg_rate"),
        "volume": parse_krw_int(q.get("volume")),
        "trading_value": parse_krw_int(q.get("trading_value")),
        "market_cap": parse_krw_int(q.get("market_cap")),
        "listed_shares": q.get("listed_shares"),
        "par_value": q.get("par_value"),
        "trade_date": q.get("trade_date", ""),
    }
    return current_price, is_suspended, market_meta


# =========================
# 3. OpenDART 공시/투자설명서/예치신탁 변경/합병 정보 파싱
# =========================
CORP_NAME_TO_CODE: dict[str, str] = {}
CORP_NAME_TO_CODES: dict[str, list[str]] = {}


def _normalize_corp_lookup_name(name: str) -> str:
    s = re.sub(r"\(주\)|주식회사|㈜|\s+", "", str(name or ""))
    return s.strip().lower()


def _normalize_spac_base_name(name: str) -> str:
    """'한화플러스제5호스팩', '한화플러스제5호기업인수목적㈜' -> '한화플러스제5호' 형태로 정규화."""
    s = re.sub(r"\(주\)|주식회사|㈜|\s+", "", str(name or ""))
    s = re.sub(r"(?:기업인수목적|스팩)$", "", s, flags=re.IGNORECASE)
    return s.strip().lower()


def _normalize_spac_digits_tolerant(name: str) -> str:
    """'한화플러스5호스팩'과 '한화플러스제5호기업인수목적㈜'을 동일 키('한화플러스5호')로 매칭."""
    s = _normalize_spac_base_name(name)
    s = re.sub(r"제(\d+호)", r"\1", s)
    return s


def get_dart_corp_codes() -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not DART_API_KEY:
        print("[INFO] DART_API_KEY 미설정 — 공시 조회 생략")
        return mapping

    url = f"https://opendart.fss.or.kr/api/corpCode.xml?crtfc_key={DART_API_KEY}"
    try:
        res = requests.get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=25)
        res.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
            xml_name = zf.namelist()[0]
            with zf.open(xml_name) as xml_file:
                root = ET.parse(xml_file).getroot()
                for item in root.findall("list"):
                    stock_code = (item.findtext("stock_code") or "").strip()
                    corp_code = (item.findtext("corp_code") or "").strip()
                    corp_name = (item.findtext("corp_name") or "").strip()
                    if corp_code:
                        if stock_code:
                            mapping[stock_code.zfill(6)] = corp_code
                        norm_cname = _normalize_corp_lookup_name(corp_name)
                        if norm_cname:
                            if norm_cname not in CORP_NAME_TO_CODE:
                                CORP_NAME_TO_CODE[norm_cname] = corp_code
                            codes_list = CORP_NAME_TO_CODES.setdefault(norm_cname, [])
                            if corp_code not in codes_list:
                                codes_list.append(corp_code)
        print(f"[INFO] DART 고유번호 {len(mapping)}개(전체 법인 {len(CORP_NAME_TO_CODE)}개) 로드")
    except Exception as exc:
        print(f"[WARN] DART corpCode 조회 실패: {exc}")
    return mapping


def get_recent_dart_disclosures(corp_code: str, days: int = 1460) -> list[dict]:
    if not DART_API_KEY or not corp_code:
        return []
    now_kst = datetime.now(KST)
    bgn_de = (now_kst - timedelta(days=days)).strftime("%Y%m%d")
    end_de = now_kst.strftime("%Y%m%d")
    try:
        res = requests.get(
            "https://opendart.fss.or.kr/api/list.json",
            params={
                "crtfc_key": DART_API_KEY,
                "corp_code": corp_code,
                "bgn_de": bgn_de,
                "end_de": end_de,
                "page_count": 100,
            },
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=10,
        )
        res.raise_for_status()
        data = res.json()
        if data.get("status") == "000":
            return [
                {
                    "report_nm": entry.get("report_nm", ""),
                    "rcept_dt": entry.get("rcept_dt", ""),
                    "rcept_no": entry.get("rcept_no", ""),
                }
                for entry in data.get("list", [])
            ]
    except Exception as exc:
        print(f"[WARN] [{corp_code}] DART 공시 조회 실패: {exc}")
    return []


def clean_html_text(text: str) -> str:
    if not text:
        return ""
    clean = re.sub(r"</(?:td|th)\b[^>]*>", " | ", text, flags=re.IGNORECASE)
    clean = re.sub(r"</tr\b[^>]*>", " | ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"</?(?:tr|p|div|li|br|table|tbody|thead)\b[^>]*>", " ", clean, flags=re.IGNORECASE)
    clean = re.sub(r"<[^>]+>", " ", clean)
    replacements = {
        "&nbsp;": " ",
        "&#160;": " ",
        "&middot;": "·",
        "&#183;": "·",
        "&bull;": "•",
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&quot;": '"',
        "&#39;": "'",
        " ": " ",
        "\xa0": " ",
    }
    for old, new in replacements.items():
        clean = clean.replace(old, new)
    clean = re.sub(r"&#[0-9]+;", " ", clean)
    return re.sub(r"\s+", " ", clean).strip()


def _decode_doc_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("euc-kr", errors="ignore")


def fetch_document_text(rcept_no: str, max_files: int = 80, keywords: tuple[str, ...] = ()) -> str:
    if not DART_API_KEY or not rcept_no:
        return ""
    try:
        res = requests.get(
            "https://opendart.fss.or.kr/api/document.xml",
            params={"crtfc_key": DART_API_KEY, "rcept_no": rcept_no},
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=18,
        )
        res.raise_for_status()
        if not res.content.startswith(b"PK"):
            return ""

        matched_chunks: list[str] = []
        all_chunks: list[str] = []
        with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
            doc_members = sorted(
                m for m in zf.namelist()
                if m.lower().endswith((".xml", ".html", ".htm"))
            )
            for member in doc_members[:max_files]:
                raw = zf.read(member)
                txt = clean_html_text(_decode_doc_bytes(raw))
                if txt:
                    all_chunks.append(txt)
                    if keywords and any(kw in txt for kw in keywords):
                        matched_chunks.append(txt)

        if keywords and matched_chunks:
            return " ".join(matched_chunks)
        return " ".join(all_chunks)
    except Exception:
        return ""


def _parse_rate_value(raw_str: Any) -> float | None:
    val = parse_krw_float(raw_str)
    if val is not None and 0.1 <= val <= 15.0:
        return round(float(val), 4)
    return None


def parse_prospectus_details(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ipo_price": None,
        "ipo_shares": None,
        "ipo_amount": None,
        "deposit_ratio": None,
        "deposit_principal": None,
        "year1_rate": None,
    }
    if not text:
        return out

    price_patterns = [
        r"(?:1주당\s*모집가액|모집가액|공모가액|공모가격|확정\s*공모가|공모가|발행가액)[^0-9]{0,20}([1-9][0-9,]{2,4})\s*원",
        r"주당\s*(?:공모가|발행가|모집가)[^0-9]{0,20}([1-9][0-9,]{2,4})\s*원",
    ]
    for pat in price_patterns:
        for m_price in re.finditer(pat, text):
            p_val = sanitize_spac_ipo_price(m_price.group(1))
            if p_val is not None:
                out["ipo_price"] = p_val
                break
        if out["ipo_price"] is not None:
            break

    shares_patterns = [
        r"(?:총\s*공모주식수|모집주식수|공모주식수|모집할\s*주식수|발행주식수)[^0-9]{0,20}([0-9][0-9,.]*(?:\s*(?:만|천))?\s*주)",
    ]
    for pat in shares_patterns:
        m_shares = re.search(pat, text)
        if m_shares:
            s_val = parse_share_count(m_shares.group(1))
            if s_val is not None and s_val > 0:
                out["ipo_shares"] = s_val
                break

    amount_patterns = [
        r"(?:총\s*공모금액|모집총액|공모금액|공모총액|모집\(매출\)총액)[^0-9]{0,20}([0-9][0-9,.]*(?:\s*(?:억|천만|백만|만))*\s*원?)",
    ]
    for pat in amount_patterns:
        m_amt = re.search(pat, text)
        if m_amt:
            a_val = parse_krw_amount(m_amt.group(1))
            if a_val is not None and a_val >= 100_000_000:
                out["ipo_amount"] = a_val
                break

    if out["ipo_amount"] is None and out["ipo_price"] and out["ipo_shares"]:
        out["ipo_amount"] = out["ipo_price"] * out["ipo_shares"]
    elif out["ipo_shares"] is None and out["ipo_amount"] and out["ipo_price"]:
        out["ipo_shares"] = round(out["ipo_amount"] / out["ipo_price"])
    elif out["ipo_price"] is None and out["ipo_amount"] and out["ipo_shares"]:
        cand_price = sanitize_spac_ipo_price(round(out["ipo_amount"] / out["ipo_shares"]))
        if cand_price is not None:
            out["ipo_price"] = cand_price

    m_ratio = re.search(
        r"(?:예치비율|예치\s*비율|신탁\s*비율|공모자금\s*예치)[^0-9]{0,20}([0-9]+(?:\.[0-9]+)?)\s*%",
        text,
    )
    if m_ratio:
        r_val = parse_krw_float(m_ratio.group(1))
        if r_val is not None and 50.0 <= r_val <= 105.0:
            out["deposit_ratio"] = round(float(r_val), 2)

    m_dep_amt = re.search(
        r"(?:예치금액|신탁금액|예치원금)[^0-9]{0,20}([0-9][0-9,.]*(?:\s*(?:억|천만|백만|만))*\s*원?)",
        text,
    )
    if m_dep_amt:
        d_val = parse_krw_amount(m_dep_amt.group(1))
        if d_val is not None and d_val >= 10_000_000:
            out["deposit_principal"] = d_val
            if out["deposit_ratio"] is None and out["ipo_amount"]:
                calc_r = round((d_val / out["ipo_amount"]) * 100.0, 2)
                if 50.0 <= calc_r <= 105.0:
                    out["deposit_ratio"] = calc_r

    if out["deposit_principal"] is None and out["ipo_amount"] and out["deposit_ratio"] is not None:
        out["deposit_principal"] = round(out["ipo_amount"] * (out["deposit_ratio"] / 100.0))

    for m_sec in re.finditer(r"1주당\s*지급\s*예상금액", text):
        snippet = text[m_sec.start(): m_sec.start() + 1200]
        for m_r in re.finditer(
            r"(?:이자율|이율|금리|예치금\s*이율|신탁\s*이율|연\s*이율|연\s*이자율)[^%\d]{0,45}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
            snippet,
        ):
            rv = _parse_rate_value(m_r.group(1))
            if rv is not None:
                out["year1_rate"] = rv
                break
        if out["year1_rate"] is not None:
            break
        for m_r2 in re.finditer(r"연\s*([0-9]+(?:\.[0-9]+)?)\s*%", snippet):
            rv = _parse_rate_value(m_r2.group(1))
            if rv is not None:
                out["year1_rate"] = rv
                break
        if out["year1_rate"] is not None:
            break

    if out["year1_rate"] is None:
        for m_prot in re.finditer(r"투자자보호를\s*위해\s*필요한\s*사항", text):
            snippet = text[m_prot.start(): m_prot.start() + 2500]
            for m_r in re.finditer(
                r"(?:이자율|이율|금리|예치|신탁)[^%\d]{0,45}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
                snippet,
            ):
                rv = _parse_rate_value(m_r.group(1))
                if rv is not None:
                    out["year1_rate"] = rv
                    break
            if out["year1_rate"] is not None:
                break

    if out["year1_rate"] is None:
        fallback_patterns = [
            r"(?:1년차|1차년도|최초\s*1년|1년\s*예치)[^%\d]{0,35}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
            r"(?:예치이자율|예치이율|신탁이자율|예치금리|약정이자율)[^%\d]{0,30}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
        ]
        for pat in fallback_patterns:
            m_y1 = re.search(pat, text)
            if m_y1:
                rv = _parse_rate_value(m_y1.group(1))
                if rv is not None:
                    out["year1_rate"] = rv
                    break

    return out


def parse_trust_amendment_single_doc(text: str) -> tuple[float | None, float | None, dict[int, float]]:
    prev_rate: float | None = None
    next_rate: float | None = None
    explicit_years: dict[int, float] = {}
    if not text:
        return prev_rate, next_rate, explicit_years

    m_pair = re.search(
        r"변경\s*전\s*\|\s*변경\s*후.{0,300}?(?:이자율|이율|금리)[^%\d]{0,45}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%\s*\|\s*(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
        text,
    )
    if m_pair:
        prev_rate = _parse_rate_value(m_pair.group(1))
        next_rate = _parse_rate_value(m_pair.group(2))

    if prev_rate is None:
        m_p = re.search(
            r"변경\s*전(?:(?!변경\s*후)[^%\d]){0,45}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
            text,
        )
        if m_p:
            prev_rate = _parse_rate_value(m_p.group(1))

    if next_rate is None:
        m_n = re.search(
            r"변경\s*후(?:(?!변경\s*전)[^%\d]){0,45}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
            text,
        )
        if m_n:
            next_rate = _parse_rate_value(m_n.group(1))

    for yr in (1, 2, 3):
        other = "|".join(str(y) for y in (1, 2, 3) if y != yr)
        m_yr = re.search(
            rf"(?:{yr}년차|{yr}차년도|제{yr}차)(?:(?!(?:{other})년차|변경\s*전|변경\s*후)[^%\d]){{0,35}}(?:연\s*)?([0-9]+(?:\.[0-9]+)?)\s*%",
            text,
        )
        if m_yr:
            vy = _parse_rate_value(m_yr.group(1))
            if vy is not None:
                explicit_years[yr] = vy

    return prev_rate, next_rate, explicit_years


def extract_dart_spac_terms(disclosures: list[dict[str, Any]]) -> dict[str, Any]:
    terms: dict[str, Any] = {
        "ipo_price": None,
        "ipo_shares": None,
        "ipo_amount": None,
        "deposit_ratio": None,
        "deposit_principal": None,
        "prospectus_year1_rate": None,
        "amendment_year1_rate": None,
        "year1_deposit_rate": None,
        "year2_deposit_rate": None,
        "year3_deposit_rate": None,
        "yearly_deposit_rates": [None, None, None],
        "prospectus_report": None,
        "trust_amendment_reports": [],
    }
    if not disclosures or not DART_API_KEY:
        return terms

    offering_docs = [
        d for d in disclosures
        if d.get("rcept_no")
        and "예비" not in str(d.get("report_nm") or "")
        and any(k in str(d.get("report_nm") or "") for k in ("투자설명서", "증권신고서"))
    ]
    offering_docs.sort(
        key=lambda x: (
            1 if "투자설명서" in str(x.get("report_nm") or "") else 0,
            str(x.get("rcept_dt") or ""),
        ),
        reverse=True,
    )

    for doc in offering_docs[:3]:
        text = fetch_document_text(doc["rcept_no"], max_files=80)
        parsed = parse_prospectus_details(text)
        if not terms["prospectus_report"] and any(
            parsed.get(k) is not None for k in ("ipo_price", "ipo_shares", "ipo_amount", "year1_rate")
        ):
            terms["prospectus_report"] = doc.get("report_nm")
        for k in ("ipo_price", "ipo_shares", "ipo_amount", "deposit_ratio", "deposit_principal"):
            if terms.get(k) is None and parsed.get(k) is not None:
                terms[k] = parsed[k]
        if terms["prospectus_year1_rate"] is None and parsed.get("year1_rate") is not None:
            terms["prospectus_year1_rate"] = parsed["year1_rate"]

    amend_list = [
        d for d in disclosures
        if d.get("rcept_no")
        and ("예치" in str(d.get("report_nm") or ""))
        and ("신탁" in str(d.get("report_nm") or ""))
        and ("변경" in str(d.get("report_nm") or ""))
    ]
    amend_list.sort(key=lambda x: (str(x.get("rcept_dt") or ""), str(x.get("rcept_no") or "")))

    dedup_amend_by_ym: dict[str, dict[str, Any]] = {}
    for a_doc in amend_list:
        ym_key = str(a_doc.get("rcept_dt") or "")[:6] or str(a_doc.get("rcept_no") or "")
        dedup_amend_by_ym[ym_key] = a_doc
    ordered_amends = [dedup_amend_by_ym[k] for k in sorted(dedup_amend_by_ym.keys())]

    for amend_idx, a_doc in enumerate(ordered_amends, start=1):
        rep_nm = str(a_doc.get("report_nm") or "")
        terms["trust_amendment_reports"].append(rep_nm)
        a_text = fetch_document_text(a_doc["rcept_no"], max_files=30)
        prev_r, next_r, exp_years = parse_trust_amendment_single_doc(a_text)

        if 1 in exp_years:
            terms["amendment_year1_rate"] = exp_years[1]
        if 2 in exp_years:
            terms["year2_deposit_rate"] = exp_years[2]
        if 3 in exp_years:
            terms["year3_deposit_rate"] = exp_years[3]

        if amend_idx == 1:
            if prev_r is not None and 1 not in exp_years:
                terms["amendment_year1_rate"] = prev_r
            if next_r is not None and 2 not in exp_years:
                terms["year2_deposit_rate"] = next_r
        elif amend_idx == 2:
            if prev_r is not None and 2 not in exp_years and terms["year2_deposit_rate"] is None:
                terms["year2_deposit_rate"] = prev_r
            if next_r is not None and 3 not in exp_years:
                terms["year3_deposit_rate"] = next_r

    if terms["amendment_year1_rate"] is not None:
        terms["year1_deposit_rate"] = terms["amendment_year1_rate"]
    elif terms["prospectus_year1_rate"] is not None:
        terms["year1_deposit_rate"] = terms["prospectus_year1_rate"]

    terms["yearly_deposit_rates"] = [
        terms["year1_deposit_rate"],
        terms["year2_deposit_rate"],
        terms["year3_deposit_rate"],
    ]
    return terms


def cross_verify_spac_inputs(
    spac: dict[str, Any],
    market_meta: dict[str, Any],
    dart_terms: dict[str, Any],
    prev_rec: dict[str, Any],
) -> dict[str, Any]:
    krx_shares = parse_share_count(spac.get("krx_listed_shares") or market_meta.get("listed_shares"))
    krx_par = sanitize_spac_ipo_price(spac.get("krx_par_value") or market_meta.get("par_value"))

    ipo_price = sanitize_spac_ipo_price(dart_terms.get("ipo_price"))
    if ipo_price is None and krx_par is not None:
        ipo_price = krx_par
    if ipo_price is None:
        ipo_price = sanitize_spac_ipo_price(prev_rec.get("ipo_price"))

    ipo_shares = parse_share_count(dart_terms.get("ipo_shares"))
    if ipo_shares is None:
        prev_s = parse_share_count(prev_rec.get("ipo_shares"))
        if prev_s and prev_s >= 100_000:
            ipo_shares = prev_s
    if ipo_shares is None and krx_shares and krx_shares >= 100_000:
        ipo_shares = krx_shares

    expected_amount = (ipo_price * ipo_shares) if (ipo_price and ipo_shares) else None
    ipo_amount = parse_krw_amount(dart_terms.get("ipo_amount"))
    if ipo_amount is not None and ipo_amount < 100_000_000:
        ipo_amount = None
    if ipo_amount is not None and expected_amount and (
        abs(ipo_amount - expected_amount) > max(1, int(expected_amount * 0.05))
    ):
        ipo_amount = expected_amount
    if ipo_amount is None and expected_amount:
        ipo_amount = expected_amount
    if ipo_amount is None:
        prev_a = parse_krw_amount(prev_rec.get("ipo_amount"))
        if prev_a and prev_a >= 100_000_000:
            ipo_amount = prev_a

    if ipo_price is None and ipo_amount and ipo_shares:
        ipo_price = sanitize_spac_ipo_price(round(ipo_amount / ipo_shares))

    deposit_ratio = parse_krw_float(dart_terms.get("deposit_ratio"))
    if deposit_ratio is not None and not (50.0 <= deposit_ratio <= 105.0):
        deposit_ratio = None
    if deposit_ratio is None and prev_rec.get("deposit_ratio") is not None:
        prev_r = parse_krw_float(prev_rec.get("deposit_ratio"))
        if prev_r is not None and 50.0 <= prev_r <= 105.0:
            deposit_ratio = prev_r

    deposit_principal = parse_krw_amount(dart_terms.get("deposit_principal"))
    if deposit_principal is not None and deposit_principal < 10_000_000:
        deposit_principal = None
    if deposit_principal is None and ipo_amount and deposit_ratio is not None:
        deposit_principal = round(ipo_amount * (deposit_ratio / 100.0))
    if deposit_principal is None:
        prev_dp = parse_krw_amount(prev_rec.get("deposit_principal"))
        if prev_dp and prev_dp >= 10_000_000:
            deposit_principal = prev_dp

    if deposit_ratio is None and deposit_principal and ipo_amount and ipo_amount > 0:
        calc_ratio = round((deposit_principal / ipo_amount) * 100.0, 2)
        if 50.0 <= calc_ratio <= 105.0:
            deposit_ratio = calc_ratio

    cross_check_match: bool | None = None
    if ipo_amount and ipo_price and ipo_shares:
        cross_check_match = abs((ipo_price * ipo_shares) - ipo_amount) <= max(1, int(ipo_amount * 0.05))

    y1 = _parse_rate_value(dart_terms.get("year1_deposit_rate"))
    y2 = _parse_rate_value(dart_terms.get("year2_deposit_rate"))
    y3 = _parse_rate_value(dart_terms.get("year3_deposit_rate"))

    return {
        "ipo_price": ipo_price,
        "ipo_shares": ipo_shares,
        "ipo_amount": ipo_amount,
        "deposit_ratio": deposit_ratio,
        "deposit_principal": deposit_principal,
        "krx_listed_shares": krx_shares,
        "krx_cross_check_match": cross_check_match,
        "year1_deposit_rate": y1,
        "year2_deposit_rate": y2,
        "year3_deposit_rate": y3,
        "yearly_deposit_rates": [y1, y2, y3],
    }


def extract_unit_price(text: str, base_price: int | None = None) -> int | None:
    clean_text = clean_html_text(text)
    if not clean_text:
        return None
    ref_base = sanitize_spac_ipo_price(base_price) or DEFAULT_SPAC_IPO_PRICE
    min_plausible = max(1000, int(ref_base * 0.85))
    max_plausible = int(ref_base * 1.15)

    patterns = [
        r"(?:1주당\s*청산\s*분배금|1주당\s*해산\s*분배금|주당\s*청산\s*분배금|주당\s*해산\s*분배금|청산\s*분배금|해산\s*분배금)[^0-9원]{0,20}([1-9][0-9,]{2,4})\s*원(?!\s*(?:만|억|조|주|명))",
    ]
    for pat in patterns:
        for m in re.finditer(pat, clean_text):
            digits = m.group(1).replace(",", "")
            if digits.isdigit():
                val = int(digits)
                if min_plausible <= val <= max_plausible:
                    return val
    return None


def extract_pay_date(text: str, fallback_rcept_dt: str = "") -> str:
    clean_text = clean_html_text(text)
    if clean_text:
        patterns = [
            r"(?:지급\s*예정일|지급일|분배금\s*지급일|청산\s*지급일|반환\s*예정일|반환일)[^0-9]{0,20}(20[2-9][0-9])[년.\-/]?\s*([01]?[0-9])[월.\-/]?\s*([0-3]?[0-9])\s*일?",
            r"(20[2-9][0-9])[년.\-/]\s*([01]?[0-9])[월.\-/]\s*([0-3]?[0-9])\s*일?\s*(?:지급|예정|반환)",
        ]
        for pat in patterns:
            m = re.search(pat, clean_text)
            if m:
                y, mo, d = m.group(1), m.group(2).zfill(2), m.group(3).zfill(2)
                try:
                    return datetime.strptime(f"{y}-{mo}-{d}", "%Y-%m-%d").strftime("%Y-%m-%d")
                except ValueError:
                    continue

    dt_fb = parse_date_yyyymmdd(fallback_rcept_dt)
    return dt_fb.strftime("%Y-%m-%d") if dt_fb else ""


def _format_ymd(y: str, m: str, d: str) -> str | None:
    try:
        dt = datetime(int(y), int(m), int(d))
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def _extract_single_date(snippet: str, min_valid_date: str | None = None) -> str | None:
    if not snippet:
        return None
    cut = re.split(
        r"(?:주식\s*매수\s*청구|매수\s*청구|반대\s*의사|합병\s*기일|합병\s*계약|합병\s*종료|합병\s*등기|행사\s*기간|채권자\s*이의|구주권\s*제출|매매거래\s*정지|신주권|기준\s*일|제출\s*기한|납입\s*일|11\.)",
        snippet,
        maxsplit=1,
    )[0]
    cells = [c.strip() for c in cut.split("|") if c.strip()]
    limited_snip = " | ".join(cells[:6]) if cells else cut
    clean_snip = re.sub(r"\s*\|\s*", " | ", limited_snip)
    clean_snip = re.sub(r"\s+", " ", clean_snip).strip()

    date_regex = (
        r"(20[2-9][0-9])\s*(?:년|[./-])\s*([01]?[0-9])\s*(?:월|[./-])\s*([0-3]?[0-9])\s*일?"
        r"|(20[2-9][0-9])\s+([01]?[0-9])\s+([0-3]?[0-9])"
    )

    def _collect_dates(txt: str) -> list[str]:
        found: list[str] = []
        for m_d in re.finditer(date_regex, txt):
            y = m_d.group(1) or m_d.group(4)
            mo = m_d.group(2) or m_d.group(5)
            d = m_d.group(3) or m_d.group(6)
            if y and mo and d:
                ymd = _format_ymd(y, mo, d)
                if ymd and ymd not in found:
                    found.append(ymd)
        return found

    m_after = re.search(r"(?:정정\s*후|변경\s*후)([^|]{0,160})", clean_snip)
    target_text = m_after.group(1) if m_after else clean_snip.replace(" | ", " ")

    all_dates = _collect_dates(target_text)
    if not all_dates and target_text != clean_snip.replace(" | ", " "):
        all_dates = _collect_dates(clean_snip.replace(" | ", " "))

    if not all_dates:
        return None

    eff_min = min_valid_date or "2025-01-01"
    valid_dates = [d for d in all_dates if d >= eff_min]
    if valid_dates:
        return valid_dates[-1]

    return None


def _extract_start_end_or_range(snippet: str) -> str | None:
    if not snippet:
        return None
    bounded = re.split(
        r"(?:주주총회\s*(?:예정)?\s*일|합병\s*기일|합병\s*계약|채권자\s*이의|구주권\s*제출|매매거래\s*정지|신주권|11\.)",
        snippet,
        maxsplit=1,
    )[0]
    clean_snip = re.sub(r"\s*\|\s*", " | ", bounded)
    clean_snip = re.sub(r"\s+", " ", clean_snip).strip()

    m_after = re.search(r"(?:정정\s*후|변경\s*후)(.+)$", clean_snip)
    if m_after:
        clean_snip = m_after.group(1).strip()

    d_pat = (
        r"(?:(20[2-9][0-9])\s*(?:년|[./-])\s*([01]?[0-9])\s*(?:월|[./-])\s*([0-3]?[0-9])"
        r"|(20[2-9][0-9])\s+([01]?[0-9])\s+([0-3]?[0-9]))"
    )

    def _m_to_ymd(m_obj: re.Match, offset: int = 0) -> str | None:
        y = m_obj.group(1 + offset) or m_obj.group(4 + offset)
        mo = m_obj.group(2 + offset) or m_obj.group(5 + offset)
        d = m_obj.group(3 + offset) or m_obj.group(6 + offset)
        if y and mo and d:
            return _format_ymd(y, mo, d)
        return None

    m_start = re.search(r"시작\s*일?[^0-9]{0,15}" + d_pat, clean_snip)
    m_end = re.search(r"종료\s*일?[^0-9]{0,15}" + d_pat, clean_snip)
    if m_start and m_end:
        s_ymd = _m_to_ymd(m_start, 0)
        e_ymd = _m_to_ymd(m_end, 0)
        if s_ymd and e_ymd and s_ymd >= "2025-01-01" and e_ymd >= "2025-01-01":
            return f"{s_ymd} ~ {e_ymd}"

    no_pipe = clean_snip.replace(" | ", " ")
    m_range = re.search(
        r"(20[2-9][0-9])\s*(?:년|[./-])\s*([01]?[0-9])\s*(?:월|[./-])\s*([0-3]?[0-9])\s*일?\s*"
        r"(?:~|부터|-|까지|–|—|∼|～)\s*"
        r"(?:(20[2-9][0-9])\s*(?:년|[./-])?\s*)?([01]?[0-9])\s*(?:월|[./-])\s*([0-3]?[0-9])\s*일?",
        no_pipe,
    )
    if m_range:
        d1 = _format_ymd(m_range.group(1), m_range.group(2), m_range.group(3))
        d2 = _format_ymd(m_range.group(4) or m_range.group(1), m_range.group(5), m_range.group(6))
        if d1 and d2 and d1 >= "2025-01-01" and d2 >= "2025-01-01":
            return f"{d1} ~ {d2}"

    all_dates: list[str] = []
    for m_d in re.finditer(d_pat, no_pipe):
        ymd = _m_to_ymd(m_d, 0)
        if ymd and ymd >= "2025-01-01" and ymd not in all_dates:
            all_dates.append(ymd)
        if len(all_dates) == 2:
            break
    if len(all_dates) >= 2:
        return f"{all_dates[0]} ~ {all_dates[1]}"
    if len(all_dates) == 1:
        return all_dates[0]
    return None


def _extract_start_date_from_period(period_str: str | None) -> str | None:
    if not period_str:
        return None
    parts = [p.strip() for p in str(period_str).split("~")]
    if not parts or not parts[0]:
        return None
    dt = parse_date_yyyymmdd(parts[0])
    if dt and dt.strftime("%Y-%m-%d") >= "2025-01-01":
        return dt.strftime("%Y-%m-%d")
    return None


def _extract_date_range_str(snippet: str) -> str | None:
    return _extract_start_end_or_range(snippet)


def _extract_krw_price_from_snippet(snippet: str) -> int | None:
    if not snippet:
        return None
    for pat in (
        r"(?:주당\s*)?(?:금\s*)?([1-9][0-9,]{2,6})\s*원",
        r"금\s*([1-9][0-9,]{2,6})\s*원",
    ):
        for m in re.finditer(pat, snippet):
            val = parse_krw_amount(m.group(1))
            if val is not None and 500 <= val <= 500_000:
                return val
    return None


def _is_spac_self_name(candidate: str, spac_name: str = "") -> bool:
    cand_norm = _normalize_corp_lookup_name(candidate)
    spac_norm = _normalize_corp_lookup_name(spac_name)
    if not cand_norm:
        return True
    if "스팩" in cand_norm or "기업인수목적" in cand_norm:
        return True
    if spac_norm and (spac_norm in cand_norm or cand_norm in spac_norm):
        return True
    return False


def _clean_extracted_corp_name(raw_cand: str) -> str:
    cand = re.sub(r"\s+", " ", str(raw_cand or "")).strip(" :：|-·•[]")
    cand = re.sub(
        r"^(?:회사명|법인명|상호|구분|합병상대회사|피합병회사|합병대상회사|대상회사|합병\s*상대\s*회사)\s*[:：|]?\s*",
        "",
        cand,
    )
    cand = re.sub(r"\s*(?:회사명|법인명|상호|구분)$", "", cand)
    return cand.strip(" :：|-")


def _is_valid_target_corp_name(cand: str, spac_name: str = "") -> bool:
    invalid_tokens = {
        "해당사항없음",
        "미정",
        "없음",
        "당사",
        "본법인",
        "합병회사",
        "피합병회사",
        "합병상대회사",
        "합병대상회사",
        "대상회사",
        "존속회사",
        "소멸회사",
        "회사명",
        "법인명",
        "상호",
        "구분",
        "내용",
        "대표이사",
        "자본금",
        "주요사업",
        "본점소재지",
        "소재지",
        "법인등록번호",
        "사업자등록번호",
        "회사와의관계",
        "최근사업연도재무내용",
        "자산총계",
        "부채총계",
        "자본총계",
        "매출액",
        "당기순이익",
        "감사의견",
        "합병상대회사개요",
        "회사의개요",
        "요약재무상황",
    }
    compact = re.sub(r"\s+", "", cand)
    if not cand or len(compact) < 2 or len(cand) > 50:
        return False
    if compact in invalid_tokens:
        return False
    if any(tok in compact for tok in ("대표이사", "자본금", "주요사업", "본점소재지", "법인등록번호", "사업자등록번호", "재무내용", "합병상대회사")):
        return False
    if re.fullmatch(r"[0-9\-.,원주%백만원억]+", compact):
        return False
    if _is_spac_self_name(cand, spac_name):
        return False
    return True


def _extract_counterparty_name(text: str, spac_name: str = "") -> str | None:
    if not text:
        return None
    norm = re.sub(r"\s*\|\s*", " | ", text)
    norm = re.sub(r"\s+", " ", norm).strip()

    for m_sec8 in re.finditer(r"(?:8\.\s*)?합병\s*상대\s*회사", norm):
        sec8_snip = norm[m_sec8.start(): m_sec8.start() + 5000]
        sec8_snip = re.split(r"(?:9\.\s*합병|8-1\.)", sec8_snip, maxsplit=1)[0]

        sec8_patterns = (
            r"(?:회사명|법인명|상호|대상회사명?)\s*\|\s*([가-힣A-Za-z0-9()㈜·&\-_\s]{2,45}?)(?=\s*(?:\||대표이사|자본금|주요사업|본점|소재지|회사와의|법인등록번호|사업자등록번호|9\s*\.|10\s*\.|$))",
            r"(?:회사명|법인명|상호|대상회사명?)\s*[:：]\s*([가-힣A-Za-z0-9()㈜·&\-_\s]{2,45}?)(?=\s*(?:\||대표이사|자본금|주요사업|본점|소재지|회사와의|$))",
            r"(?:8\.\s*)?합병\s*상대\s*회사[^|]{0,30}\s*\|\s*([가-힣A-Za-z0-9()㈜·&\-_\s]{2,45}?)(?=\s*(?:\||대표이사|자본금|주요사업|$))",
        )
        for pat in sec8_patterns:
            for m in re.finditer(pat, sec8_snip):
                cand = _clean_extracted_corp_name(m.group(1))
                if _is_valid_target_corp_name(cand, spac_name):
                    return cand

        cells = [_clean_extracted_corp_name(c) for c in sec8_snip.split("|")]
        for idx, cell in enumerate(cells):
            cell_compact = re.sub(r"\s+", "", cell)
            if cell_compact in {"회사명", "법인명", "상호", "합병상대회사명", "피합병회사명"}:
                for nxt in cells[idx + 1 : idx + 8]:
                    if _is_valid_target_corp_name(nxt, spac_name):
                        return nxt
        for cell in cells:
            if _is_valid_target_corp_name(cell, spac_name) and re.search(
                r"(?:주식회사|\(주\)|㈜|[가-힣A-Za-z]{2,})", cell
            ):
                return cell

    patterns = (
        r"(?:합병\s*상대\s*회사(?:명)?|합병상대회사(?:명)?|합병\s*대상\s*회사(?:명)?|합병대상회사(?:명)?|피합병\s*회사(?:명)?|피합병회사(?:명)?|피합병\s*법인(?:명)?|대상\s*회사(?:명)?|대상\s*법인(?:명)?|합병\s*상대방(?:명)?)\s*(?:\|\s*(?:회사명|법인명|상호)\s*)?[:：|]\s*([가-힣A-Za-z0-9()㈜주식회사·&\-_\s]{2,45}?)(?=\s*(?:\||법인등록번호|사업자등록번호|대표이사|자본금|주요사업|소재지|본점|주주총회|합병기일|합병비율|주식매수청구권|반대의사|9\s*\.|10\s*\.|$))",
        r"([가-힣A-Za-z0-9()㈜·&\-_]{2,35})\s*(?:주식회사|\(주\)|㈜)?\s*(?:을|를)\s*(?:피합병회사|합병대상회사|합병상대회사|대상회사)(?:로|으로)\s*하는\s*합병",
        r"([가-힣A-Za-z0-9()㈜·&\-_]{2,35})\s*(?:주식회사|\(주\)|㈜)?\s*(?:을|를)\s*흡수합병",
    )
    for pat in patterns:
        for m in re.finditer(pat, norm):
            cand = _clean_extracted_corp_name(m.group(1))
            if _is_valid_target_corp_name(cand, spac_name):
                return cand
    return None


def _strip_correction_before_blocks(norm_text: str) -> str:
    if not norm_text:
        return norm_text
    m_main_body = list(re.finditer(r"(?:회\s*사\s*합\s*병\s*결\s*정|1\.\s*합병\s*방법)", norm_text))
    if len(m_main_body) >= 2:
        return norm_text[m_main_body[-1].start():]
    return norm_text


def parse_merger_decision_details(
    text: str,
    fallback_target: str | None = None,
    spac_name: str = "",
) -> dict[str, Any]:
    clean_fallback = (
        fallback_target
        if fallback_target and _is_valid_target_corp_name(fallback_target, spac_name)
        else None
    )
    details: dict[str, Any] = {
        "merger_target": clean_fallback,
        "opposing_notice_period": None,
        "general_meeting_date": None,
        "appraisal_exercise_period": None,
    }
    if not text:
        return details

    norm_text = re.sub(r"\s*\|\s*", " | ", text)
    norm_text = re.sub(r"\s+", " ", norm_text).strip()
    body_text = _strip_correction_before_blocks(norm_text)

    extracted_target = _extract_counterparty_name(body_text, spac_name=spac_name) or _extract_counterparty_name(
        norm_text, spac_name=spac_name
    )
    if extracted_target:
        details["merger_target"] = extracted_target

    sched_scopes: list[str] = []
    for src_txt in (body_text, norm_text):
        matches_10 = list(re.finditer(r"10\s*\.\s*합병\s*일정", src_txt))
        for m_sched in reversed(matches_10):
            sub_s = src_txt[m_sched.start(): m_sched.start() + 12000]
            sub_s = re.split(r"11\s*\.", sub_s, maxsplit=1)[0]
            if sub_s not in sched_scopes:
                sched_scopes.append(sub_s)
    for m_sched in reversed(list(re.finditer(r"합병\s*일정", body_text))):
        sub_s = body_text[m_sched.start(): m_sched.start() + 12000]
        sub_s = re.split(r"11\s*\.", sub_s, maxsplit=1)[0]
        if sub_s not in sched_scopes:
            sched_scopes.append(sub_s)
    sched_scopes.append(body_text)

    for search_scope in sched_scopes:
        if details["opposing_notice_period"]:
            break
        for pat in (
            r"합병\s*반대\s*의사\s*통지\s*접수\s*기간",
            r"합병반대의사통지\s*접수기간",
            r"반대\s*의사\s*통지\s*접수\s*기간",
            r"반대의사\s*표시\s*기간",
        ):
            m_opp = re.search(pat, search_scope)
            if m_opp:
                dr = _extract_start_end_or_range(search_scope[m_opp.start(): m_opp.start() + 550])
                if dr:
                    details["opposing_notice_period"] = dr
                    break

    for search_scope in sched_scopes:
        if details["appraisal_exercise_period"]:
            break
        for pat in (
            r"주식\s*매수\s*청구\s*권\s*행사\s*기간",
            r"주식매수청구권\s*행사기간",
            r"주식\s*매수\s*청구\s*권\s*(?:시작일|기간)",
            r"매수청구권\s*행사\s*기간",
            r"매수청구\s*기간",
        ):
            m_ex = re.search(pat, search_scope)
            if m_ex:
                dr = _extract_start_end_or_range(search_scope[m_ex.start(): m_ex.start() + 550])
                if dr:
                    details["appraisal_exercise_period"] = dr
                    break

    for search_scope in sched_scopes:
        if details["general_meeting_date"]:
            break
        gm_candidates: list[str] = []
        for m_gm in re.finditer(
            r"(?:합병\s*승인\s*)?(?:임시\s*)?주주총회\s*예정\s*일(?:자)?",
            search_scope,
        ):
            after_gm = search_scope[m_gm.start(): m_gm.start() + 450]
            prefix_label = re.sub(r"\s+", "", after_gm[:60])
            if any(bad in prefix_label for bad in ("행사기간", "매수청구권", "기준일", "반대의사", "합병기일")):
                continue
            single_d = _extract_single_date(after_gm)
            if single_d and single_d not in gm_candidates:
                gm_candidates.append(single_d)
        if gm_candidates:
            details["general_meeting_date"] = gm_candidates[-1]
            break

        for m_gm in re.finditer(r"주주총회일(?:자)?", search_scope):
            after_gm = search_scope[m_gm.start(): m_gm.start() + 450]
            prefix_label = re.sub(r"\s+", "", after_gm[:60])
            if any(bad in prefix_label for bad in ("행사기간", "매수청구권", "기준일", "반대의사", "합병기일")):
                continue
            single_d = _extract_single_date(after_gm)
            if single_d and single_d not in gm_candidates:
                gm_candidates.append(single_d)
        if gm_candidates:
            details["general_meeting_date"] = gm_candidates[-1]
            break

    ex_start = _extract_start_date_from_period(details.get("appraisal_exercise_period"))
    if ex_start:
        details["general_meeting_date"] = ex_start

    return details


def _is_valid_spac_appraisal_price(val: Any) -> bool:
    if val is None or isinstance(val, bool) or isinstance(val, str):
        return False
    if not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        return False
    iv = int(round(float(val)))
    return 1800 <= iv <= 2800


def _extract_price_from_clause(clause: str) -> int | None:
    if not clause:
        return None
    for pat in (
        r"(?:제시\s*(?:가|가격)|매수\s*예정\s*가격|예정\s*가격|매수\s*청구\s*가격|매수청구가|산정\s*가격|가액)[^0-9원]{0,35}(?:금\s*)?(?<![0-9,])([1-9][0-9]{3}|[1-5],[0-9]{3})(?![0-9,])\s*원?(?!\s*(?:주|만|억|조|%))",
        r"(?:금\s*)?(?<![0-9,])([1-9][0-9]{3}|[1-5],[0-9]{3})(?![0-9,])\s*원(?!\s*(?:주|만|억|조|%))",
        r"(?:\|\s*|:\s*|^)(?<![0-9,])([1-9][0-9]{3}|[1-5],[0-9]{3})(?![0-9,])(?=\s*(?:\||$|\)))",
    ):
        for m in re.finditer(pat, clause):
            after_c = clause[m.end(): m.end() + 4]
            if re.match(r"^\s*(?:주|만|억|조|%)", after_c):
                continue
            val = parse_krw_amount(m.group(1))
            if _is_valid_spac_appraisal_price(val):
                return val
    return None


def _matches_spac_entity(label_txt: str, spac_name: str = "") -> bool:
    norm_lbl = _normalize_corp_lookup_name(label_txt)
    if not norm_lbl or "피합병" in norm_lbl:
        return False
    spac_tol = _normalize_spac_digits_tolerant(spac_name)
    lbl_tol = _normalize_spac_digits_tolerant(label_txt)
    if spac_tol and spac_tol in lbl_tol:
        return True
    if "기업인수목적" in norm_lbl or "스팩" in norm_lbl or norm_lbl == "합병법인":
        return True
    return False


def _extract_prices_from_spac_table_row(
    sec_text: str,
    spac_name: str = "",
) -> tuple[int | None, int | None]:
    if not sec_text or "|" not in sec_text:
        return None, None
    cells = [c.strip() for c in sec_text.split("|")]
    for idx, cell in enumerate(cells):
        if len(cell) > 60 or not _matches_spac_entity(cell, spac_name=spac_name):
            continue

        row_prices: list[int] = []
        for nxt in cells[idx + 1 : idx + 8]:
            nxt_norm = _normalize_corp_lookup_name(nxt)
            if any(stop_k in nxt_norm for stop_k in ("피합병", "소멸법인", "합병상대", "대상회사", "합병비율")):
                break
            p = _extract_price_from_clause(nxt)
            if p is not None:
                row_prices.append(p)
        if len(row_prices) >= 2:
            return row_prices[0], row_prices[1]
        if len(row_prices) == 1:
            return row_prices[0], None
    return None, None


def _extract_spac_specific_appraisal_prices(
    sec_text: str,
    spac_name: str = "",
) -> tuple[int | None, int | None]:
    first_price: int | None = None
    second_price: int | None = None
    if not sec_text:
        return first_price, second_price

    m_after = re.search(r"(?:정정\s*후|변경\s*후)(.+)$", sec_text)
    effective_sec = m_after.group(1) if m_after else sec_text

    spac_tol = _normalize_spac_digits_tolerant(spac_name)

    focused_blocks: list[str] = []
    if spac_tol:
        for m_exact in re.finditer(
            r"[가-힣A-Za-z0-9()㈜·\s]{0,25}(?:기업인수목적|스팩)[가-힣A-Za-z0-9()㈜·\s]{0,20}",
            effective_sec,
        ):
            lbl = m_exact.group(0)
            if spac_tol not in _normalize_spac_digits_tolerant(lbl):
                continue
            snip = effective_sec[m_exact.start(): m_exact.start() + 3500]
            snip = re.split(
                r"(?:피합병법인|소멸법인|합병상대회사|합병대상회사|대상회사)",
                snip,
                maxsplit=1,
            )[0]
            focused_blocks.append(snip)

    for m_spac in re.finditer(
        r"(?:[가-힣A-Za-z0-9()㈜]+(?:기업인수목적|스팩)[가-힣A-Za-z0-9()㈜]*|(?<!피)합병법인)",
        effective_sec,
    ):
        matched_entity = m_spac.group(0)
        if spac_tol and ("기업인수목적" in matched_entity or "스팩" in matched_entity):
            if spac_tol not in _normalize_spac_digits_tolerant(matched_entity):
                continue
        snip = effective_sec[m_spac.start(): m_spac.start() + 3500]
        snip = re.split(
            r"(?:피합병법인|소멸법인|합병상대회사|합병대상회사|대상회사)",
            snip,
            maxsplit=1,
        )[0]
        if snip not in focused_blocks:
            focused_blocks.append(snip)

    price_scopes: list[str] = []
    for m_sub in re.finditer(
        r"(?:주식\s*매수\s*예정\s*가격|매수\s*예정\s*가격|주식\s*매수\s*청구\s*가격|매수\s*청구\s*가격|매수\s*가격\s*의\s*결정|주식\s*매수\s*청구\s*권에\s*관한\s*사항)",
        effective_sec,
    ):
        sub_s = effective_sec[m_sub.start(): m_sub.start() + 12000]
        if sub_s not in price_scopes:
            price_scopes.append(sub_s)
    if effective_sec not in price_scopes:
        price_scopes.append(effective_sec)

    search_pool: list[str] = list(focused_blocks)
    for sc in price_scopes:
        for m_sp in re.finditer(
            r"(?:[가-힣A-Za-z0-9()㈜]+(?:기업인수목적|스팩)[가-힣A-Za-z0-9()㈜]*|(?<!피)합병법인)",
            sc,
        ):
            if _matches_spac_entity(m_sp.group(0), spac_name=spac_name):
                sub_sp = sc[m_sp.start(): m_sp.start() + 3000]
                sub_sp = re.split(
                    r"(?:피합병법인|소멸법인|합병상대회사|합병대상회사|대상회사)",
                    sub_sp,
                    maxsplit=1,
                )[0]
                if sub_sp not in search_pool:
                    search_pool.append(sub_sp)
        cleaned_sc = re.sub(
            r"(?:피합병법인|소멸법인|합병상대회사|합병대상회사|대상회사)[^|]{0,2000}",
            " ",
            sc,
        )
        if cleaned_sc not in search_pool:
            search_pool.append(cleaned_sc)

    for sl in search_pool:
        cand_first: int | None = None
        cand_second: int | None = None

        for f_pat in (
            r"1\s*차[^0-9원]{0,60}?(?:협의를\s*위한[^0-9원]{0,30})?(?:제시\s*(?:가|가격)|매수\s*(?:가|가격)|예정\s*가격)?[^0-9원]{0,30}",
            r"협의를\s*위한\s*(?:회사의\s*)?제시\s*(?:가|가격)[^0-9원]{0,35}",
            r"1\s*차\s*(?:매수\s*청구\s*(?:가|가격)|매수청구(?:가|가격)|제시\s*(?:가|가격)|매수\s*(?:가|가격)|예정\s*가격)",
        ):
            for m1 in re.finditer(f_pat, sl):
                s1 = re.split(r"2\s*차|협의가\s*성립되지", sl[m1.start(): m1.start() + 280], maxsplit=1)[0]
                v1 = _extract_price_from_clause(s1)
                if v1 is not None:
                    cand_first = v1
                    break
            if cand_first is not None:
                break

        for s_pat in (
            r"2\s*차[^0-9원]{0,60}?(?:협의가\s*성립되지[^0-9원]{0,35})?(?:산정\s*가격|매수\s*(?:가|가격)|예정\s*가격)?[^0-9원]{0,30}",
            r"협의가\s*성립되지\s*(?:아니할|않는)\s*경우[^0-9원]{0,45}",
            r"2\s*차\s*(?:매수\s*청구\s*(?:가|가격)|매수청구(?:가|가격)|제시\s*(?:가|가격)|매수\s*(?:가|가격)|예정\s*가격)",
        ):
            for m2 in re.finditer(s_pat, sl):
                s2 = sl[m2.start(): m2.start() + 320]
                v2 = _extract_price_from_clause(s2)
                if v2 is not None:
                    cand_second = v2
                    break
            if cand_second is not None:
                break

        if cand_first is None or cand_second is None:
            tbl_f, tbl_s = _extract_prices_from_spac_table_row(sl, spac_name=spac_name)
            if cand_first is None and tbl_f is not None:
                cand_first = tbl_f
            if cand_second is None and tbl_s is not None:
                cand_second = tbl_s

        if cand_first is None and cand_second is None:
            for m_est in re.finditer(
                r"(?:주식\s*매수\s*예정\s*가격|매수\s*예정\s*가격|매수\s*청구\s*가격)",
                sl,
            ):
                est_snip = re.split(r"1\s*차|2\s*차|협의가\s*성립되지", sl[m_est.start(): m_est.start() + 260], maxsplit=1)[0]
                v_est = _extract_price_from_clause(est_snip)
                if v_est is not None:
                    cand_first = v_est
                    cand_second = v_est
                    break

        if cand_first is not None or cand_second is not None:
            return cand_first, cand_second

    return None, None


def _has_appraisal_right_section(text: str) -> bool:
    if not text:
        return False
    norm = re.sub(r"\s+", " ", text)
    return bool(
        re.search(
            r"주식\s*매수\s*청구\s*권에\s*관한\s*사항|주식\s*매수\s*예정\s*가격|매수\s*예정\s*가격|매수\s*청구\s*가격",
            norm,
        )
    )


def parse_merger_registration_appraisal_rights(
    text: str,
    spac_name: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "first_offer_price": None,
        "second_appraisal_price": None,
        "opposing_notice_period": None,
        "general_meeting_date": None,
        "appraisal_exercise_period": None,
    }
    if not text:
        return result

    norm_text = re.sub(r"\s*\|\s*", " | ", text)
    norm_text = re.sub(r"\s+", " ", norm_text).strip()

    part1_matches = list(re.finditer(r"제\s*1\s*부\s*합병의\s*개요", norm_text))
    search_bases: list[str] = []
    for m_p1 in reversed(part1_matches):
        search_bases.append(norm_text[m_p1.start():])
    search_bases.append(norm_text)

    sec_candidates: list[str] = []
    for base in search_bases:
        sec_matches = list(re.finditer(r"주식\s*매수\s*청구\s*권에\s*관한\s*사항", base))
        for m_sec in reversed(sec_matches):
            cand_slice = base[m_sec.start(): m_sec.start() + 50000]
            cand_slice = re.split(r"제\s*2\s*부\s*", cand_slice, maxsplit=1)[0]
            if cand_slice not in sec_candidates:
                sec_candidates.append(cand_slice)

    if not sec_candidates:
        if not _has_appraisal_right_section(norm_text):
            return result
        sec_candidates.append(norm_text[:60000])

    for sec_text in sec_candidates:
        f_p, s_p = _extract_spac_specific_appraisal_prices(sec_text, spac_name=spac_name)
        if result["first_offer_price"] is None and f_p is not None:
            result["first_offer_price"] = f_p
        if result["second_appraisal_price"] is None and s_p is not None:
            result["second_appraisal_price"] = s_p

        if not result["opposing_notice_period"]:
            for pat in (
                r"합병\s*반대\s*의사\s*통지\s*접수\s*기간",
                r"합병반대의사통지\s*접수기간",
                r"반대의사\s*표시\s*기간",
            ):
                m_opp = re.search(pat, sec_text)
                if m_opp:
                    dr = _extract_start_end_or_range(sec_text[m_opp.start(): m_opp.start() + 550])
                    if dr:
                        result["opposing_notice_period"] = dr
                        break

        if not result["appraisal_exercise_period"]:
            for pat in (
                r"주식\s*매수\s*청구\s*권\s*행사\s*기간",
                r"주식매수청구권\s*행사기간",
                r"매수청구권\s*행사\s*기간",
                r"매수청구\s*기간",
            ):
                m_ex = re.search(pat, sec_text)
                if m_ex:
                    dr = _extract_start_end_or_range(sec_text[m_ex.start(): m_ex.start() + 550])
                    if dr:
                        result["appraisal_exercise_period"] = dr
                        break

        if not result["general_meeting_date"]:
            for m_gm in re.finditer(
                r"(?:주주총회\s*(?:예정)?\s*일(?:자)?|임시주주총회\s*(?:예정)?\s*일(?:자)?|주주총회일(?:자)?)",
                sec_text,
            ):
                after_gm = sec_text[m_gm.start(): m_gm.start() + 240]
                prefix_label = after_gm[:45]
                if "행사기간" in prefix_label or "매수청구권" in prefix_label or "기준일" in prefix_label:
                    continue
                single_d = _extract_single_date(after_gm)
                if single_d:
                    result["general_meeting_date"] = single_d
                    break

        if result["first_offer_price"] is not None and result["second_appraisal_price"] is not None:
            break

    ex_start = _extract_start_date_from_period(result.get("appraisal_exercise_period"))
    if ex_start:
        result["general_meeting_date"] = ex_start

    return result


def _find_target_corp_codes(target_name: str, corp_codes: dict[str, str] | None = None) -> list[str]:
    target_norm = _normalize_corp_lookup_name(target_name)
    if not target_norm:
        return []
    matched_codes: list[str] = []
    for c_code in CORP_NAME_TO_CODES.get(target_norm, []):
        if c_code not in matched_codes:
            matched_codes.append(c_code)
    exact = CORP_NAME_TO_CODE.get(target_norm)
    if exact and exact not in matched_codes:
        matched_codes.append(exact)
    for k_name, c_codes in CORP_NAME_TO_CODES.items():
        if len(target_norm) >= 2 and (target_norm == k_name or target_norm in k_name or k_name in target_norm):
            for c_code in c_codes:
                if c_code not in matched_codes:
                    matched_codes.append(c_code)
                    if len(matched_codes) >= 15:
                        return matched_codes
    return matched_codes


def _search_dart_disclosures_by_corp_name(corp_name: str, days: int = 1460) -> list[dict[str, Any]]:
    if not DART_API_KEY or not corp_name:
        return []
    clean_name = re.sub(r"\(주\)|주식회사|㈜", "", str(corp_name)).strip()
    if len(clean_name) < 2:
        return []
    now_kst = datetime.now(KST)
    bgn_de = (now_kst - timedelta(days=days)).strftime("%Y%m%d")
    end_de = now_kst.strftime("%Y%m%d")
    results: list[dict[str, Any]] = []
    seen_rnos: set[str] = set()
    for query_name in dict.fromkeys([clean_name, str(corp_name).strip()]):
        if not query_name:
            continue
        try:
            res = requests.get(
                "https://opendart.fss.or.kr/api/list.json",
                params={
                    "crtfc_key": DART_API_KEY,
                    "corp_name": query_name,
                    "bgn_de": bgn_de,
                    "end_de": end_de,
                    "page_count": 100,
                },
                headers={"User-Agent": HEADERS["User-Agent"]},
                timeout=12,
            )
            res.raise_for_status()
            data = res.json()
            if data.get("status") == "000":
                for entry in data.get("list", []):
                    rno = str(entry.get("rcept_no") or "")
                    if rno and rno not in seen_rnos:
                        seen_rnos.add(rno)
                        results.append(
                            {
                                "corp_name": entry.get("corp_name", ""),
                                "corp_code": entry.get("corp_code", ""),
                                "report_nm": entry.get("report_nm", ""),
                                "rcept_dt": entry.get("rcept_dt", ""),
                                "rcept_no": rno,
                            }
                        )
        except Exception as exc:
            print(f"[WARN] [{query_name}] DART 회사명 공시 검색 실패: {exc}")
    return results


def _is_active_merger_decision(disclosures: list[dict[str, Any]]) -> bool:
    sorted_d = sorted(
        disclosures,
        key=lambda x: (str(x.get("rcept_dt") or ""), str(x.get("rcept_no") or "")),
        reverse=True,
    )
    terminate_keywords = ("철회", "취소", "해지", "미승인", "부결", "기각", "중단")
    for d in sorted_d:
        rep_compact = re.sub(r"\s+", "", str(d.get("report_nm") or ""))
        if any(k in rep_compact for k in ("합병", "상장예비심사", "예비심사청구")):
            if any(tk in rep_compact for tk in terminate_keywords):
                return False
            return True
    return False


def _is_merger_registration_report(report_nm: str) -> bool:
    rep_compact = re.sub(r"\s+", "", str(report_nm or ""))
    terminate_keywords = ("철회", "취소", "해지", "미승인", "부결", "기각", "중단")
    if any(tk in rep_compact for tk in terminate_keywords):
        return False
    return "증권신고서" in rep_compact and "합병" in rep_compact


def extract_merger_appraisal_info(
    disclosures: list[dict[str, Any]],
    corp_codes: dict[str, str],
    fallback_target: str | None = None,
    spac_name: str = "",
) -> dict[str, Any]:
    clean_fallback = (
        fallback_target
        if fallback_target and _is_valid_target_corp_name(fallback_target, spac_name)
        else None
    )
    info: dict[str, Any] = {
        "merger_target": clean_fallback,
        "first_offer_price": "미확인",
        "second_appraisal_price": "미확인",
        "opposing_notice_period": None,
        "general_meeting_date": None,
        "appraisal_exercise_period": None,
    }
    if not disclosures or not DART_API_KEY:
        return info

    if not _is_active_merger_decision(disclosures):
        info["merger_target"] = None
        return info

    sorted_disclosures = sorted(
        disclosures,
        key=lambda x: (str(x.get("rcept_dt") or ""), str(x.get("rcept_no") or "")),
        reverse=True,
    )

    decision_docs = [
        d for d in sorted_disclosures
        if d.get("rcept_no")
        and any(k in re.sub(r"\s+", "", str(d.get("report_nm") or "")) for k in ("회사합병결정", "합병결정"))
        and not any(tk in re.sub(r"\s+", "", str(d.get("report_nm") or "")) for tk in ("철회", "취소", "해지"))
    ]
    for idx_dec, d_doc in enumerate(decision_docs[:3]):
        d_text = fetch_document_text(d_doc["rcept_no"], max_files=150)
        parsed_dec = parse_merger_decision_details(
            d_text,
            fallback_target=info["merger_target"],
            spac_name=spac_name,
        )
        if idx_dec == 0:
            if parsed_dec.get("merger_target"):
                info["merger_target"] = parsed_dec["merger_target"]
            for k in ("opposing_notice_period", "general_meeting_date", "appraisal_exercise_period"):
                if parsed_dec.get(k):
                    info[k] = parsed_dec[k]
        else:
            if not info.get("merger_target") and parsed_dec.get("merger_target"):
                info["merger_target"] = parsed_dec["merger_target"]
            for k in ("opposing_notice_period", "general_meeting_date", "appraisal_exercise_period"):
                if not info.get(k) and parsed_dec.get(k):
                    info[k] = parsed_dec[k]
        if info["merger_target"] and info["appraisal_exercise_period"]:
            break

    target_reg_docs: list[dict[str, Any]] = []
    seen_target_rnos: set[str] = set()

    target_norm = _normalize_corp_lookup_name(info.get("merger_target") or "")
    if info.get("merger_target"):
        for target_corp_code in _find_target_corp_codes(info["merger_target"], corp_codes=corp_codes):
            target_disclosures = get_recent_dart_disclosures(target_corp_code, days=1460)
            for td in target_disclosures:
                rno = str(td.get("rcept_no") or "")
                if rno and _is_merger_registration_report(str(td.get("report_nm") or "")):
                    if rno not in seen_target_rnos:
                        seen_target_rnos.add(rno)
                        target_reg_docs.append(td)

        searched_by_name = _search_dart_disclosures_by_corp_name(info["merger_target"], days=1460)
        for td in searched_by_name:
            rno = str(td.get("rcept_no") or "")
            c_norm = _normalize_corp_lookup_name(str(td.get("corp_name") or ""))
            if target_norm and c_norm and (target_norm not in c_norm and c_norm not in target_norm):
                continue
            if rno and _is_merger_registration_report(str(td.get("report_nm") or "")):
                if rno not in seen_target_rnos:
                    seen_target_rnos.add(rno)
                    target_reg_docs.append(td)

    target_reg_docs.sort(
        key=lambda x: (str(x.get("rcept_dt") or ""), str(x.get("rcept_no") or "")),
        reverse=True,
    )

    found_first: int | None = None
    found_second: int | None = None
    has_verified_merger_reg_doc = False

    added_rnos: set[str] = set()
    for r_doc in target_reg_docs[:5]:
        rno = str(r_doc.get("rcept_no") or "")
        if rno in added_rnos:
            continue
        added_rnos.add(rno)
        r_text = fetch_document_text(rno, max_files=500)
        if not r_text:
            continue
        has_verified_merger_reg_doc = True
        parsed_reg = parse_merger_registration_appraisal_rights(r_text, spac_name=spac_name)
        if found_first is None and _is_valid_spac_appraisal_price(parsed_reg.get("first_offer_price")):
            found_first = int(round(float(parsed_reg["first_offer_price"])))
        if found_second is None and _is_valid_spac_appraisal_price(parsed_reg.get("second_appraisal_price")):
            found_second = int(round(float(parsed_reg["second_appraisal_price"])))
        for k in ("opposing_notice_period", "appraisal_exercise_period"):
            if info.get(k) is None and parsed_reg.get(k) is not None:
                info[k] = parsed_reg[k]
        if not info.get("general_meeting_date") and parsed_reg.get("general_meeting_date"):
            info["general_meeting_date"] = parsed_reg["general_meeting_date"]
        if (
            found_first is not None
            and found_second is not None
            and info.get("appraisal_exercise_period")
        ):
            break

    if (
        found_first is None
        or found_second is None
        or not info.get("appraisal_exercise_period")
    ):
        spac_reg_docs = [
            d for d in sorted_disclosures
            if d.get("rcept_no")
            and str(d.get("rcept_no")) not in added_rnos
            and _is_merger_registration_report(str(d.get("report_nm") or ""))
        ]
        spac_reg_docs.sort(
            key=lambda x: (
                1 if (target_norm and target_norm in _normalize_corp_lookup_name(str(x.get("report_nm") or ""))) else 0,
                str(x.get("rcept_dt") or ""),
                str(x.get("rcept_no") or ""),
            ),
            reverse=True,
        )
        for r_doc in spac_reg_docs[:3]:
            rno = str(r_doc.get("rcept_no") or "")
            added_rnos.add(rno)
            r_text = fetch_document_text(rno, max_files=500)
            if not r_text:
                continue
            has_verified_merger_reg_doc = True
            parsed_reg = parse_merger_registration_appraisal_rights(r_text, spac_name=spac_name)
            if found_first is None and _is_valid_spac_appraisal_price(parsed_reg.get("first_offer_price")):
                found_first = int(round(float(parsed_reg["first_offer_price"])))
            if found_second is None and _is_valid_spac_appraisal_price(parsed_reg.get("second_appraisal_price")):
                found_second = int(round(float(parsed_reg["second_appraisal_price"])))
            for k in ("opposing_notice_period", "appraisal_exercise_period"):
                if info.get(k) is None and parsed_reg.get(k) is not None:
                    info[k] = parsed_reg[k]
            if not info.get("general_meeting_date") and parsed_reg.get("general_meeting_date"):
                info["general_meeting_date"] = parsed_reg["general_meeting_date"]
            if (
                found_first is not None
                and found_second is not None
                and info.get("appraisal_exercise_period")
            ):
                break

    if (
        not info.get("merger_target")
        or not info.get("appraisal_exercise_period")
        or not info.get("general_meeting_date")
    ):
        other_merger_docs = [
            d for d in sorted_disclosures
            if d.get("rcept_no")
            and str(d.get("rcept_no")) not in added_rnos
            and any(
                k in re.sub(r"\s+", "", str(d.get("report_nm") or ""))
                for k in ("합병승인", "합병결의", "합병신고서", "합병계약", "상장예비심사", "투자설명서")
            )
            and not any(tk in re.sub(r"\s+", "", str(d.get("report_nm") or "")) for tk in ("철회", "취소", "해지"))
        ]
        for o_doc in other_merger_docs[:3]:
            o_text = fetch_document_text(o_doc["rcept_no"], max_files=180)
            if not o_text:
                continue
            if not info.get("merger_target"):
                cand_t = _extract_counterparty_name(o_text, spac_name=spac_name)
                if cand_t:
                    info["merger_target"] = cand_t
            parsed_o_dec = parse_merger_decision_details(
                o_text, fallback_target=info["merger_target"], spac_name=spac_name
            )
            for k in ("opposing_notice_period", "general_meeting_date", "appraisal_exercise_period"):
                if not info.get(k) and parsed_o_dec.get(k):
                    info[k] = parsed_o_dec[k]

    ex_start = _extract_start_date_from_period(info.get("appraisal_exercise_period"))
    if ex_start:
        info["general_meeting_date"] = ex_start
    elif info.get("general_meeting_date"):
        gm_single = _extract_single_date(str(info["general_meeting_date"]))
        info["general_meeting_date"] = gm_single

    if (
        has_verified_merger_reg_doc
        and _is_valid_spac_appraisal_price(found_first)
        and _is_valid_spac_appraisal_price(found_second)
        and abs(int(round(float(found_first))) - int(round(float(found_second)))) > 500
    ):
        found_first = None

    if has_verified_merger_reg_doc and _is_valid_spac_appraisal_price(found_first):
        info["first_offer_price"] = int(round(float(found_first)))
    else:
        info["first_offer_price"] = "미확인"

    if has_verified_merger_reg_doc and _is_valid_spac_appraisal_price(found_second):
        info["second_appraisal_price"] = int(round(float(found_second)))
    else:
        info["second_appraisal_price"] = "미확인"

    return info


def extract_merger_meta(disclosures: list[dict], spac_name: str = "") -> dict[str, str | None]:
    meta: dict[str, str | None] = {
        "merger_status": None,
        "merger_target": None,
        "merger_approved_at": None,
    }
    sorted_disclosures = sorted(
        disclosures,
        key=lambda x: (str(x.get("rcept_dt") or ""), str(x.get("rcept_no") or "")),
        reverse=True,
    )
    terminate_keywords = ("철회", "취소", "해지", "미승인", "부결", "기각", "중단")
    valid_merger_keywords = (
        "상장예비심사",
        "예비심사청구",
        "심사승인",
        "합병승인",
        "합병결의",
        "합병신고서",
        "합병결정",
        "회사합병결정",
        "합병계약",
        "합병기일",
        "합병종료",
        "증권신고서(합병)",
    )
    for d in sorted_disclosures:
        rep = str(d.get("report_nm") or "")
        rep_compact = re.sub(r"\s+", "", rep)
        if any(k in rep_compact for k in ("합병", "상장예비심사", "예비심사청구", "주식교환", "영업양수도")):
            if any(tk in rep_compact for tk in terminate_keywords):
                break
            if not any(vk in rep_compact for vk in valid_merger_keywords):
                continue
            if any(k in rep_compact for k in ("승인", "결의", "합병기일", "합병종료")):
                meta["merger_status"] = "합병승인"
            elif any(k in rep_compact for k in ("예비심사", "심사", "신고서", "결정", "계약")):
                meta["merger_status"] = "합병추진"
            else:
                meta["merger_status"] = "합병관련공시"
            dt_rcept = parse_date_yyyymmdd(d.get("rcept_dt"))
            meta["merger_approved_at"] = dt_rcept.strftime("%Y-%m-%d") if dt_rcept else None
            m_target = re.search(r"합병\s*\(([^)]+)\)", rep)
            if m_target:
                cand_t = m_target.group(1).strip()
                if cand_t and not _is_spac_self_name(cand_t, spac_name):
                    meta["merger_target"] = cand_t
            break
    return meta


def get_risk_disclosure_titles(disclosures: list[dict]) -> list[str]:
    risk_patterns = (
        r"상장폐지",
        r"해산",
        r"청산",
        r"정리매매",
        r"관리종목",
        r"예비심사신청서\s*미제출",
    )
    matched: list[str] = []
    for d in disclosures:
        title = str(d.get("report_nm") or "").strip()
        if title and any(re.search(pat, title) for pat in risk_patterns):
            matched.append(title)
    return matched


# =========================
# 4. 청산가 / 연환산 수익률 / 청산형·합병형 필터링
# =========================
def _sanitize_rate_percent(val: Any) -> float | None:
    rv = _parse_rate_value(val)
    if rv is None:
        return None
    if 0.1 <= rv <= 12.0:
        return round(float(rv), 4)
    return None


def calc_sheet_liquidation_unit_price(
    base_price: int,
    r1: float,
    r2: float | None,
    r3: float | None,
    final_year_months: float = 6.0,
) -> float:
    rate_1 = max(0.0, min(0.15, float(r1) / 100.0))
    y1 = base_price * (1.0 + rate_1)

    if r2 is None:
        final_rate = rate_1
        prev_amount = y1
    else:
        rate_2 = max(0.0, min(0.15, float(r2) / 100.0))
        y2 = y1 * (1.0 + rate_2)
        if r3 is None:
            final_rate = rate_2
            prev_amount = y2
        else:
            final_rate = max(0.0, min(0.15, float(r3) / 100.0))
            prev_amount = y2

    month_ratio = max(0.0, min(1.0, float(final_year_months) / 12.0))
    final_amount = prev_amount * (1.0 + final_rate * month_ratio)
    return round(final_amount, 2)


def resolve_liquidation_price(
    disclosures: list[dict],
    verified: dict[str, Any],
    deposit_rate_after_tax: float,
) -> tuple[float | None, int | None, str, str | None]:
    raw_ipo = sanitize_spac_ipo_price(verified.get("ipo_price"))
    if raw_ipo is None:
        return None, None, "공시공모가미확인", None
    base_price = raw_ipo
    max_liq = base_price * 1.15
    y1 = verified.get("year1_deposit_rate")
    y2 = verified.get("year2_deposit_rate")
    y3 = verified.get("year3_deposit_rate")

    liq_docs = [
        d for d in disclosures
        if any(k in (d.get("report_nm") or "") for k in ("청산", "해산", "분배금"))
    ]
    for d in liq_docs:
        title = d.get("report_nm", "")
        price = extract_unit_price(title, base_price=base_price)
        if price is not None and price <= max_liq:
            return float(price), base_price, f"공시제목:{title}", None
    for d in liq_docs[:2]:
        if not d.get("rcept_no"):
            continue
        doc_text = fetch_document_text(d["rcept_no"], max_files=15)
        price = extract_unit_price(doc_text, base_price=base_price)
        if price is not None and price <= max_liq:
            return float(price), base_price, f"공시본문:{d.get('report_nm', '')}", None

    sy1 = _sanitize_rate_percent(y1)
    sy2 = _sanitize_rate_percent(y2)
    sy3 = _sanitize_rate_percent(y3)
    base_after_tax = float(deposit_rate_after_tax)

    if sy1 is not None:
        assumed_years: list[str] = []
        calc_y1 = sy1
        if sy2 is not None:
            calc_y2 = sy2
        else:
            calc_y2 = calc_y1
            assumed_years.append("2년차")

        if sy3 is not None:
            calc_y3 = sy3
        else:
            calc_y3 = calc_y2
            assumed_years.append("3년차")

        r1_eff = to_after_tax_rate(calc_y1)
        r2_eff = to_after_tax_rate(calc_y2)
        r3_eff = to_after_tax_rate(calc_y3)

        liq_unit = calc_sheet_liquidation_unit_price(
            base_price=base_price,
            r1=r1_eff,
            r2=r2_eff,
            r3=r3_eff,
            final_year_months=6.0,
        )
        if liq_unit < base_price or liq_unit > max_liq:
            liq_unit = calc_sheet_liquidation_unit_price(
                base_price=base_price,
                r1=base_after_tax,
                r2=base_after_tax,
                r3=base_after_tax,
                final_year_months=6.0,
            )
            return liq_unit, base_price, f"공시공모가({base_price:,}원)+기준예금금리산식(이율이상치보정)", None

        if assumed_years:
            note = (
                f"※ 미정인 {'·'.join(assumed_years)} 예치이자율은 직전 연도 수치로 가정하여 계산한 "
                "잠정 청산가입니다."
            )
            return liq_unit, base_price, f"공시공모가({base_price:,}원)+공시예치이율산식(미정연차전년도가정)", note
        return liq_unit, base_price, f"공시공모가({base_price:,}원)+공시예치이율산식", None

    liq_unit = calc_sheet_liquidation_unit_price(
        base_price=base_price,
        r1=base_after_tax,
        r2=base_after_tax,
        r3=base_after_tax,
        final_year_months=6.0,
    )
    note = "※ 미정인 예치이자율은 기준 예금금리로 가정하여 계산한 잠정 청산가입니다."
    return liq_unit, base_price, f"공시공모가({base_price:,}원)+기준예금금리산식", note


def extract_liquidation_record(spac: dict, disclosures: list[dict], base_price: int | None) -> dict | None:
    keywords = ("청산", "해산", "분배금")
    candidates = [d for d in disclosures if any(k in (d.get("report_nm") or "") for k in keywords)][:2]

    for d in candidates:
        title = d.get("report_nm", "")
        rcept_no = d.get("rcept_no", "")
        unit_price = extract_unit_price(title, base_price=base_price)
        pay_date = extract_pay_date(title, d.get("rcept_dt", ""))

        if (unit_price is None or not pay_date) and rcept_no:
            doc_text = fetch_document_text(rcept_no, max_files=15)
            if unit_price is None:
                unit_price = extract_unit_price(doc_text, base_price=base_price)
            if not pay_date:
                pay_date = extract_pay_date(doc_text, d.get("rcept_dt", ""))

        if unit_price is not None and unit_price > 0 and pay_date:
            return {
                "code": spac["code"],
                "name": spac["name"],
                "unit_price": unit_price,
                "pay_date": pay_date,
                "report_nm": title,
                "rcept_no": rcept_no,
            }
    return None


def infer_delisting_date(listing_date: str) -> str:
    dt = parse_date_yyyymmdd(listing_date)
    if dt:
        return add_years_safe(dt, 3).strftime("%Y-%m-%d")
    return ""


def calc_remaining_days(delisting_date_str: str, ref_dt: datetime) -> int | None:
    dt_delist = parse_date_yyyymmdd(delisting_date_str)
    if not dt_delist:
        return None
    return (dt_delist - ref_dt).days


def calc_annualized_yields(
    s_liq_price: float,
    d_current_price: int,
    listing_date_str: str,
    delisting_date_str: str,
    ref_dt: datetime,
) -> tuple[float | None, float | None, int | None]:
    if d_current_price <= 0 or s_liq_price <= 0:
        return None, None, None

    dt_delist = parse_date_yyyymmdd(delisting_date_str)
    dt_list = parse_date_yyyymmdd(listing_date_str)
    if not dt_delist and dt_list:
        dt_delist = add_years_safe(dt_list, 3)

    if not dt_delist:
        return None, None, None

    f_rem_days = (dt_delist - ref_dt).days
    denom_days = f_rem_days + 30
    if denom_days <= 0:
        return None, None, f_rem_days

    isa_ratio = ((s_liq_price - d_current_price) / d_current_price) / denom_days * 365.0
    if s_liq_price <= d_current_price:
        gen_ratio = isa_ratio
    else:
        net_liq = d_current_price + (s_liq_price - d_current_price) * (1.0 - GENERAL_TAX_RATE)
        gen_ratio = ((net_liq - d_current_price) / d_current_price) / denom_days * 365.0

    return round(isa_ratio * 100.0, 2), round(gen_ratio * 100.0, 2), f_rem_days


def calc_fair_buy_status(
    c_base_price: int,
    s_liq_price: float,
    d_current_price: int,
    e_listing_date_str: str,
    ref_dt: datetime,
    is_suspended: bool,
) -> tuple[str, float | None]:
    if is_suspended or d_current_price <= 0:
        return "X", None

    dt_list = parse_date_yyyymmdd(e_listing_date_str)
    if not dt_list:
        fair_price = float(s_liq_price)
        return ("O" if fair_price >= d_current_price else "X"), round(fair_price, 2)

    elapsed_days = (ref_dt - dt_list).days
    fair_price = c_base_price + ((s_liq_price - c_base_price) / 1095.0) * elapsed_days
    status_yn = "O" if fair_price >= d_current_price else "X"
    return status_yn, round(fair_price, 2)


def is_liquidation_type_fit(record: dict[str, Any], deposit_benchmark_rate: float) -> bool:
    if record.get("is_fair_buy") != "O":
        return False
    rem_days = record.get("remaining_days")
    if rem_days is None or not (0 < int(rem_days) <= MERGER_THRESHOLD_DAYS):
        return False
    y_isa = parse_krw_float(record.get("yield_isa"))
    y_gen = parse_krw_float(record.get("yield_general"))
    best_yield = max(
        [v for v in (y_isa, y_gen) if v is not None],
        default=None,
    )
    if best_yield is None:
        return False
    return best_yield >= deposit_benchmark_rate


def is_merger_type_fit(record: dict[str, Any]) -> bool:
    if record.get("is_fair_buy") != "O":
        return False
    rem_days = record.get("remaining_days")
    if rem_days is None or int(rem_days) <= MERGER_THRESHOLD_DAYS:
        return False
    y_isa = parse_krw_float(record.get("yield_isa"))
    y_gen = parse_krw_float(record.get("yield_general"))
    best_yield = max(
        [v for v in (y_isa, y_gen) if v is not None],
        default=None,
    )
    if best_yield is None:
        return False
    return best_yield >= 0.0


def evaluate_spac_eligibility(record: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []

    code = normalize_code(record.get("code"))
    name = str(record.get("name") or "").strip()
    dept = str(record.get("krx_dept") or "").strip()

    if not code or code in EXCLUDED_SPAC_CODES:
        reasons.append("excluded_code")
    if not name or is_excluded_spac_name(name):
        reasons.append("missing_or_excluded_name")
    if not is_eligible_spac_classification(dept, name):
        reasons.append("not_krx_spac_dept")

    delisting_date = str(record.get("delisting_date") or "").strip()
    rem_days = record.get("remaining_days")
    if not delisting_date or rem_days is None:
        reasons.append("missing_delisting_date")
    elif rem_days <= 0:
        reasons.append("expired_maturity")

    status = str(record.get("status") or "").strip()
    if any(k in status for k in ("상장폐지", "폐지", "해산", "청산", "합병완료")):
        reasons.append(f"status:{status}")

    current_price = record.get("current_price") or 0
    if bool(record.get("is_suspended")) or current_price <= 0:
        reasons.append("suspended_or_invalid_price")

    liq_price = record.get("liquidation_price") or 0
    if liq_price <= 0:
        reasons.append("invalid_liquidation_price")

    if EXCLUDE_DELISTING_NOTICE:
        if any(k in dept for k in ("관리종목", "환기종목")):
            reasons.append("administrative_issue")
        if bool(record.get("has_liquidation_notice")):
            reasons.append("liquidation_notice_flag")
        risk_titles = get_risk_disclosure_titles(record.get("recent_disclosures") or [])
        if risk_titles:
            reasons.append(f"risk_disclosure:{risk_titles[0]}")

    return (len(reasons) == 0), reasons


def deduplicate_spacs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_keys: set[str] = set()
    unique_items: list[dict[str, Any]] = []

    for item in items:
        code = normalize_code(item.get("code"))
        norm = normalize_name(item.get("name"))
        dedup_key = code if code else norm
        if not dedup_key:
            continue
        if dedup_key in seen_keys or (norm and norm in seen_keys):
            continue
        seen_keys.add(dedup_key)
        if norm:
            seen_keys.add(norm)
        unique_items.append(item)

    return unique_items


def extract_dart_summary(disclosures: list[dict[str, Any]]) -> str:
    if not disclosures:
        return ""
    summary_parts: list[str] = []
    for d in disclosures[:15]:
        if not isinstance(d, dict):
            continue
        title = str(d.get("report_nm") or "").strip()
        dt_str = str(d.get("rcept_dt") or "").strip()
        if title:
            summary_parts.append(f"[{dt_str}] {title}" if dt_str else title)
    return " / ".join(summary_parts[:8])


def build_spac_record(
    spac: dict,
    corp_codes: dict[str, str],
    quote_by_code: dict[str, dict[str, Any]],
    prev_rec: dict[str, Any],
    deposit_rate_after_tax: float,
    deposit_rate_gross: float,
    ref_dt: datetime,
) -> tuple[dict, dict | None]:
    code = spac["code"]
    corp_code = corp_codes.get(code, "") or str(prev_rec.get("corp_code") or "")
    current_price, is_suspended, market_meta = get_krx_quote_and_base(code, quote_by_code)

    disclosures = get_recent_dart_disclosures(corp_code, days=1460)
    if not disclosures and isinstance(prev_rec.get("recent_disclosures"), list):
        disclosures = prev_rec["recent_disclosures"]

    dart_terms = extract_dart_spac_terms(disclosures)
    verified = cross_verify_spac_inputs(spac, market_meta, dart_terms, prev_rec)

    merger_meta = extract_merger_meta(disclosures, spac_name=spac["name"])
    has_merger = bool(merger_meta["merger_status"])
    merger_appraisal_info = extract_merger_appraisal_info(
        disclosures,
        corp_codes,
        fallback_target=merger_meta["merger_target"],
        spac_name=spac["name"],
    )
    if merger_appraisal_info.get("merger_target"):
        merger_meta["merger_target"] = merger_appraisal_info["merger_target"]
    if not has_merger:
        merger_appraisal_info = {
            "merger_target": None,
            "first_offer_price": "미확인",
            "second_appraisal_price": "미확인",
            "opposing_notice_period": None,
            "general_meeting_date": None,
            "appraisal_exercise_period": None,
        }
    else:
        ex_start_sync = _extract_start_date_from_period(merger_appraisal_info.get("appraisal_exercise_period"))
        if ex_start_sync:
            merger_appraisal_info["general_meeting_date"] = ex_start_sync

    risk_titles = get_risk_disclosure_titles(disclosures)
    has_liq = bool(risk_titles) or any(
        any(k in (d.get("report_nm") or "") for k in ("상장폐지", "해산", "청산", "정리매매", "관리종목"))
        for d in disclosures
    )

    listing_date = spac.get("listing_date") or str(prev_rec.get("listing_date") or "")
    delisting_date = infer_delisting_date(listing_date) or str(prev_rec.get("delisting_date") or "")

    s_liq_price, c_base_price, liq_source, liq_note = resolve_liquidation_price(
        disclosures, verified, deposit_rate_after_tax
    )
    liq_record = extract_liquidation_record(spac, disclosures, base_price=c_base_price)

    if s_liq_price is not None and s_liq_price > 0:
        yield_isa, yield_general, rem_days = calc_annualized_yields(
            s_liq_price=s_liq_price,
            d_current_price=current_price,
            listing_date_str=listing_date,
            delisting_date_str=delisting_date,
            ref_dt=ref_dt,
        )
    else:
        yield_isa, yield_general = None, None
        rem_days = calc_remaining_days(delisting_date, ref_dt) if delisting_date else None

    if rem_days is not None and rem_days <= 0:
        status = "상장폐지"
    elif is_suspended:
        status = "정지"
    elif has_merger:
        status = "합병"
    else:
        status = "일반"

    if c_base_price is not None and c_base_price > 0 and s_liq_price is not None and s_liq_price > 0:
        is_fair_buy, fair_buy_price = calc_fair_buy_status(
            c_base_price=c_base_price,
            s_liq_price=s_liq_price,
            d_current_price=current_price,
            e_listing_date_str=listing_date,
            ref_dt=ref_dt,
            is_suspended=is_suspended,
        )
    else:
        is_fair_buy, fair_buy_price = "X", None

    invest_type = "합병" if (rem_days is not None and rem_days > MERGER_THRESHOLD_DAYS) else "청산"

    first_offer_val = merger_appraisal_info.get("first_offer_price") if has_merger else "미확인"
    second_appraisal_val = merger_appraisal_info.get("second_appraisal_price") if has_merger else "미확인"

    record: dict[str, Any] = {
        "code": code,
        "corp_code": corp_code,
        "name": spac["name"],
        "market": spac.get("market", "KOSDAQ"),
        "krx_dept": spac.get("krx_dept", ""),
        "current_price": current_price,
        "is_suspended": is_suspended,
        "base_price": c_base_price,
        "ipo_price": verified.get("ipo_price"),
        "ipo_shares": verified.get("ipo_shares"),
        "ipo_amount": verified.get("ipo_amount"),
        "deposit_ratio": verified.get("deposit_ratio"),
        "deposit_principal": verified.get("deposit_principal"),
        "krx_listed_shares": verified.get("krx_listed_shares"),
        "krx_cross_check_match": verified.get("krx_cross_check_match"),
        "year1_deposit_rate": verified.get("year1_deposit_rate"),
        "year2_deposit_rate": verified.get("year2_deposit_rate"),
        "year3_deposit_rate": verified.get("year3_deposit_rate"),
        "yearly_deposit_rates": verified.get("yearly_deposit_rates"),
        "liquidation_price": round(s_liq_price, 2) if s_liq_price is not None else None,
        "liquidation_source": liq_source,
        "liquidation_note": liq_note,
        "listing_date": listing_date,
        "delisting_date": delisting_date,
        "maturity_date": delisting_date,
        "remaining_days": rem_days,
        "yield_isa": yield_isa,
        "yield_general": yield_general,
        "deposit_rate_after_tax": deposit_rate_after_tax,
        "deposit_rate_gross": deposit_rate_gross,
        "status": status,
        "invest_type": invest_type,
        "is_fair_buy": is_fair_buy,
        "fair_buy_price": fair_buy_price,
        "has_merger_notice": has_merger,
        "merger_status": merger_meta["merger_status"],
        "merger_target": merger_meta["merger_target"],
        "merger_approved_at": merger_meta["merger_approved_at"],
        "first_offer_price": first_offer_val if _is_valid_spac_appraisal_price(first_offer_val) else "미확인",
        "second_appraisal_price": second_appraisal_val if _is_valid_spac_appraisal_price(second_appraisal_val) else "미확인",
        "opposing_notice_period": merger_appraisal_info.get("opposing_notice_period"),
        "general_meeting_date": merger_appraisal_info.get("general_meeting_date"),
        "appraisal_exercise_period": merger_appraisal_info.get("appraisal_exercise_period"),
        "merger_appraisal_info": merger_appraisal_info,
        "has_liquidation_notice": has_liq,
        "risk_disclosures": risk_titles,
        "dart_summary": extract_dart_summary(disclosures),
        "recent_disclosures": disclosures[:15],
        "market_meta": market_meta,
    }
    return record, liq_record


# =========================
# 5. 저장 및 메인 파이프라인
# =========================
def save_json(
    items: list[dict],
    path: Path,
    updated_at: str,
    extra_meta: dict[str, Any] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "updated_at": updated_at,
        "count": len(items),
        "items": items,
    }
    if extra_meta:
        payload.update(extra_meta)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"[INFO] {path} 저장 완료 ({len(items)}건)")


def main() -> None:
    now_kst = datetime.now(KST)
    ref_dt = datetime(now_kst.year, now_kst.month, now_kst.day)
    updated_at = now_kst.strftime("%Y-%m-%d %H:%M:%S KST")

    existing_spacs = load_existing_items(OUTPUT_PATH)
    existing_liqs = load_existing_items(LIQUIDATIONS_PATH)
    prev_by_code = {
        normalize_code(r.get("code")): r
        for r in existing_spacs
        if normalize_code(r.get("code"))
    }

    try:
        deposit_rate_after_tax, deposit_rate_gross, bok_rates_map = get_base_deposit_rate(now_kst)
        print(
            f"[INFO] 기준 예금금리(세후): 연 {deposit_rate_after_tax:.2f}% "
            f"(세전 {deposit_rate_gross:.2f}%)"
        )

        krx_spacs, quote_by_code, trade_date, dept_matched_raw = get_krx_spac_market_data(
            ref_dt, prev_by_code=prev_by_code
        )
        if not krx_spacs:
            raise RuntimeError("KRX 스팩 종목 목록이 비어 있습니다.")

        corp_codes = get_dart_corp_codes()

        spac_results: list[dict] = []
        liq_results: list[dict] = []
        seen_liq_codes: set[str] = set()

        total_krx_spacs = len(krx_spacs)
        for idx, spac in enumerate(krx_spacs, start=1):
            code = spac["code"]
            if idx == 1 or idx % 10 == 0 or idx == total_krx_spacs:
                print(f"[INFO] 스팩 분석 진행 중: {idx}/{total_krx_spacs} ({spac['name']} / {code})")

            prev_rec = prev_by_code.get(code, {})
            rec, liq_rec = build_spac_record(
                spac=spac,
                corp_codes=corp_codes,
                quote_by_code=quote_by_code,
                prev_rec=prev_rec,
                deposit_rate_after_tax=deposit_rate_after_tax,
                deposit_rate_gross=deposit_rate_gross,
                ref_dt=ref_dt,
            )
            spac_results.append(rec)

            if liq_rec and liq_rec["code"] not in seen_liq_codes:
                seen_liq_codes.add(liq_rec["code"])
                liq_results.append(liq_rec)

            if DART_API_KEY and corp_codes.get(code):
                time.sleep(0.08)

        spac_results = deduplicate_spacs(spac_results)

        eligible_items: list[dict] = []
        dropped_count = 0
        for rec in spac_results:
            is_ok, drop_reasons = evaluate_spac_eligibility(rec)
            if is_ok:
                eligible_items.append(rec)
            else:
                dropped_count += 1
                print(
                    f"[FILTER-DROP] {rec.get('name')}({rec.get('code')}) "
                    f"dept={rec.get('krx_dept')} -> {', '.join(drop_reasons)}"
                )

        liquidation_type_items = [
            rec for rec in eligible_items if is_liquidation_type_fit(rec, deposit_rate_after_tax)
        ]
        merger_type_items = [
            rec for rec in eligible_items if is_merger_type_fit(rec)
        ]

        active_tradable_spacs = eligible_items

        total_spac_cnt = len(spac_results)
        valid_prices = sum(1 for r in active_tradable_spacs if (r.get("current_price") or 0) > 0)
        resolved_liq_cnt = sum(1 for r in active_tradable_spacs if (r.get("liquidation_price") or 0) > 0)
        fair_o_cnt = sum(1 for r in active_tradable_spacs if r.get("is_fair_buy") == "O")

        meta = {
            "trade_date": trade_date,
            "deposit_rate_gross": deposit_rate_gross,
            "deposit_rate_after_tax": deposit_rate_after_tax,
            "bok_deposit_rates": bok_rates_map,
            "summary": {
                "krx_dept_matched_raw": dept_matched_raw,
                "total_spac_count": total_spac_cnt,
                "total_candidates": len(spac_results),
                "eligible_count": len(eligible_items),
                "dropped_count": dropped_count,
                "liquidation_type_count": len(liquidation_type_items),
                "merger_type_count": len(merger_type_items),
                "valid_prices": valid_prices,
                "resolved_liquidation_count": resolved_liq_cnt,
                "fair_buy_o_count": fair_o_cnt,
            },
        }
        save_json(active_tradable_spacs, OUTPUT_PATH, updated_at, extra_meta=meta)
        save_json(liq_results, LIQUIDATIONS_PATH, updated_at)

        print(
            f"[DONE] 전체스팩={total_spac_cnt}개 (소속부매칭={dept_matched_raw}개, 적격={len(eligible_items)}개, 제외={dropped_count}개) | "
            f"청산형(잔존365일이내+매수적정+예금이상)={len(liquidation_type_items)}개 | "
            f"합병형(잔존365일초과+매수적정+0%이상)={len(merger_type_items)}개 | "
            f"매수적정O={fair_o_cnt}개"
        )
    except Exception as exc:
        print(f"[ERROR] 메인 실행 실패 — 기존 데이터 유지: {exc}")
        traceback.print_exc()
        if existing_spacs:
            save_json(existing_spacs, OUTPUT_PATH, updated_at)
        if existing_liqs:
            save_json(existing_liqs, LIQUIDATIONS_PATH, updated_at)


if __name__ == "__main__":
    main()
