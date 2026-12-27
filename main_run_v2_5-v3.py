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
        norm_dept in {"SPAC(소속부없음)", "SPAC"}
        or norm_dept.startswith("SPAC(")
        or ("SPAC" in norm_dept and "소속부없음" in norm_dept)
    )


def _has_admin_spac_keyword(name_val: Any) -> bool:
    """관리종목 내 스팩 종목 여부 판별 ('스팩' 또는 '기업인수' 포함, '아인스팩' 등 일반 종목 제외)."""
    s = re.sub(r"\s+", "", str(name_val or "")).strip()
    if not s:
        return False
    non_spac_exact = {"아인스팩"}
    if s.lower() in non_spac_exact:
        return False
    if "기업인수" in s:
        return True
    if re.search(r"(?:제?\d+호스팩|스팩제?\d+호)", s):
        return True
    if s.endswith("스팩") and re.search(r"(?:제?\d+호|호)스팩$", s):
        return True
    return False


def is_admin_spac_dept(dept_val: Any, name_val: Any = "") -> bool:
    norm_dept = normalize_krx_dept(dept_val)
    if not norm_dept:
        return False
    is_admin_dept = "관리종목" in norm_dept
    return bool(is_admin_dept and _has_admin_spac_keyword(name_val))
