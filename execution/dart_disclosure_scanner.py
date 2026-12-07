"""
dart_disclosure_scanner.py - Stage 1 & 장중 전자공시 수집/분류 모듈.

- 기본(옵션 B): 키 발급 없이 즉시 가동되는 DART 공식 RSS(todayRSS.xml) + KRX KIND 장후·장중 공시 파서.
- 확장(옵션 A): .env에 OPENDART_API_KEY가 설정되면 OpenDART REST API Provider가 자동 활성화되도록
  DisclosureProvider 인터페이스로 추상화되어 있습니다.
"""

from __future__ import annotations

import html
import logging
import os
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)

try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(PROJECT_ROOT, ".env"), override=False)
except Exception:
    pass

logger = logging.getLogger("DartDisclosureScanner")

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
}


def normalize_corp_name(name: str) -> str:
    s = str(name or "").strip()
    for tok in ("(주)", "주식회사", "㈜", "코스닥", "유가", "[유]", "[코]", "[코넥스]"):
        s = s.replace(tok, "")
    return re.sub(r"\s+", "", s).upper()


def _extract_ratio_pct(text: str, keywords: Tuple[str, ...]) -> Optional[float]:
    for kw in keywords:
        m = re.search(rf"{kw}[^\d\n]{{0,24}}(\d+(?:[.,]\d+)?)\s*%", text)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    return None


def classify_disclosure(
    title: str,
    body: str = "",
    market_cap_won: float = 0.0,
    annual_revenue_won: float = 0.0,
) -> Dict[str, Any]:
    """
    공시 제목/본문 기반 규칙 우선 분류기:
      - Rule 0: 해지/철회/취소 -> 즉시 VETO, [기재정정]/정정 -> 0점 무효화
      - 악재 VETO: 주주배정·일반공모 유상증자, 운영/채무상환 목적 CB/BW/EB, 횡령·배임·거래정지·상폐·불성실공시
      - 4대 호재: 단일판매·공급계약(>=10% / >=30%), 영업이익 흑자전환/호실적, 무상증자(>=0.5주), 자기주식 소각
    """
    t = html.unescape(str(title or "")).strip()
    b = html.unescape(str(body or "")).strip()
    joined = f"{t} {b}"

    # Rule 0: 공급계약 해지·취소 VETO; 유증/CB 철회는 악재 발행 철회이므로 중립 처리
    if any(k in joined for k in ("계약해지", "계약 해지", "공급계약해지", "공급계약 해지")):
        return {
            "category": "VETO_TERMINATION",
            "grade": "F",
            "score_delta": -50.0,
            "hard_veto": True,
            "reason": "공급계약 해지/취소 공시",
        }
    if any(k in joined for k in ("유상증자", "전환사채", "신주인수권부사채")) and any(k in joined for k in ("철회", "취소")):
        return {
            "category": "OFFERING_WITHDRAWN",
            "grade": "N",
            "score_delta": 0.0,
            "hard_veto": False,
            "reason": "증자/사채 발행 철회(중립)",
        }

    # 치명적 악재 VETO (정정/첨부정정 공시여도 VETO는 반드시 유지)
    critical_bad = (
        "횡령", "배임", "압수수색", "매매거래정지", "거래정지",
        "상장폐지", "상장적격성", "실질심사", "감사의견거절", "감사의견 거절",
        "불성실공시", "회생절차", "파산",
    )
    for bad in critical_bad:
        if bad in joined:
            return {
                "category": "VETO_CRITICAL_RISK",
                "grade": "F",
                "score_delta": -60.0,
                "hard_veto": True,
                "reason": f"치명 악재({bad})",
            }

    if "유상증자" in joined:
        if "제3자배정" in joined or "제3자 배정" in joined:
            if "운영자금" in joined and any(k in joined for k in ("할인율", "10% 이상", "채무상환")):
                return {
                    "category": "THIRDPARTY_CAUTION",
                    "grade": "B",
                    "score_delta": 0.0,
                    "hard_veto": False,
                    "reason": "제3자배정 유상증자(운영자금 주의)",
                }
            return {
                "category": "POSITIVE_THIRDPARTY_EQUITY",
                "grade": "B",
                "score_delta": 6.0,
                "hard_veto": False,
                "reason": "제3자배정 유상증자(투자 유치)",
            }
        return {
            "category": "VETO_RIGHTS_OFFERING",
            "grade": "F",
            "score_delta": -50.0,
            "hard_veto": True,
            "reason": "주주배정/일반공모 유상증자(VETO)",
        }

    if any(k in joined for k in ("전환사채", "신주인수권부사채", "교환사채", "CB발행", "CB 발행", "BW발행", "BW 발행")):
        if ("시설자금" in joined or "타법인" in joined) and ("운영자금" not in joined and "채무상환" not in joined):
            return {
                "category": "MEZZANINE_FACILITY",
                "grade": "C",
                "score_delta": -5.0,
                "hard_veto": False,
                "reason": "시설/타법인 목적 CB·BW(경계)",
            }
        return {
            "category": "VETO_MEZZANINE",
            "grade": "F",
            "score_delta": -45.0,
            "hard_veto": True,
            "reason": "운영/채무상환 CB·BW·EB 발행(VETO)",
        }

    if any(k in t for k in ("[기재정정]", "[첨부정정]", "기재정정", "첨부정정", "정정신고", "(정정)")):
        return {
            "category": "AMENDMENT_IGNORED",
            "grade": "N",
            "score_delta": 0.0,
            "hard_veto": False,
            "reason": "정정 공시(신규 호재 제외)",
        }

    # 1) 단일판매·공급계약 체결
    if any(k in t for k in ("단일판매", "공급계약", "대규모수주", "수주계약")):
        ratio = _extract_ratio_pct(joined, ("매출액대비", "최근매출액", "매출액 대비", "비율"))
        # 기간 5년 초과 장기 분산 계약은 0.5x 감쇠
        long_term_mult = 1.0
        m_yr = re.search(r"(\d+)\s*년", joined)
        if m_yr and int(m_yr.group(1)) > 5:
            long_term_mult = 0.5
        if ratio is None and annual_revenue_won > 0:
            m_amt = re.search(r"계약금액[^\d\n]{0,20}([\d,]+)\s*(억|억원|백만원|원)", joined)
            if m_amt:
                raw_n = float(m_amt.group(1).replace(",", ""))
                unit = m_amt.group(2)
                amt_won = raw_n * (1e8 if "억" in unit else 1e6 if "백만" in unit else 1.0)
                ratio = amt_won / annual_revenue_won * 100.0

        global_bonus = 5.0 if any(k in joined for k in ("글로벌", "해외", "빅테크", "NVIDIA", "엔비디아", "테슬라", "국방")) else 0.0
        if ratio is not None:
            if ratio < 10.0:
                return {
                    "category": "MINOR_CONTRACT",
                    "grade": "C",
                    "score_delta": 2.0,
                    "hard_veto": False,
                    "sales_ratio_pct": round(ratio, 2),
                    "reason": f"소규모 공급계약(매출대비 {ratio:.1f}% < 10%)",
                }
            base = 30.0 if ratio >= 30.0 else 18.0
            grade = "S" if ratio >= 30.0 else "A"
            return {
                "category": "SUPPLY_CONTRACT",
                "grade": grade,
                "score_delta": round((base + global_bonus) * long_term_mult, 1),
                "hard_veto": False,
                "sales_ratio_pct": round(ratio, 2),
                "reason": f"단일판매·공급계약(매출대비 {ratio:.1f}%)",
            }
        # RSS 제목만 수신되어 비율 텍스트가 없는 경우 Stage 2/3 수급 검증용 기본 가산점
        return {
            "category": "SUPPLY_CONTRACT",
            "grade": "B",
            "score_delta": round(14.0 + global_bonus, 1),
            "hard_veto": False,
            "sales_ratio_pct": None,
            "needs_ratio_verify": True,
            "reason": "단일판매·공급계약 체결(비율 본문 미포함·Stage2 확증 필요)",
        }

    # 2) 영업(잠정)실적 / 손익구조 변동 / 흑자전환
    if any(k in joined for k in ("흑자전환", "영업(잠정)실적", "잠정실적", "손익구조", "실적공시")):
        if any(k in joined for k in ("적자전환", "적자지속", "영업손실")):
            return {
                "category": "EARNINGS_WEAK",
                "grade": "D",
                "score_delta": -20.0,
                "hard_veto": False,
                "reason": "실적 적자/부진 공시",
            }
        if "흑자전환" in joined:
            return {
                "category": "EARNINGS_TURNAROUND",
                "grade": "S",
                "score_delta": 24.0,
                "hard_veto": False,
                "reason": "영업이익 흑자전환 공시",
            }
        yoy = _extract_ratio_pct(joined, ("전년동기", "증감률", "증가", "YoY"))
        if yoy is not None and yoy >= 50.0:
            return {
                "category": "EARNINGS_SURPRISE",
                "grade": "A",
                "score_delta": 22.0,
                "hard_veto": False,
                "reason": f"호실적 급증(+{yoy:.1f}%)",
            }

    # 3) 무상증자 결정
    if "무상증자" in t:
        ratio_share = None
        m_sh = re.search(r"1주당[^\d]{0,12}(\d+(?:\.\d+)?)\s*주", joined)
        if m_sh:
            ratio_share = float(m_sh.group(1))
        if ratio_share is not None and ratio_share >= 1.0:
            return {
                "category": "BONUS_ISSUE",
                "grade": "S",
                "score_delta": 25.0,
                "hard_veto": False,
                "reason": f"고비율 무상증자(1주당 {ratio_share}주)",
            }
        if ratio_share is None or ratio_share >= 0.5:
            return {
                "category": "BONUS_ISSUE",
                "grade": "A",
                "score_delta": 16.0,
                "hard_veto": False,
                "reason": "무상증자 결정",
            }
        return {
            "category": "BONUS_ISSUE_MINOR",
            "grade": "B",
            "score_delta": 8.0,
            "hard_veto": False,
            "reason": f"소폭 무상증자(1주당 {ratio_share}주)",
        }

    # 4) 자기주식 소각 결정 (단순 취득/신탁 제외)
    if "자기주식" in t or "자사주" in t:
        if "소각" in joined and "취소" not in joined:
            ratio_mc = _extract_ratio_pct(joined, ("시가총액", "발행주식총수"))
            if ratio_mc is None and market_cap_won > 0:
                m_amt = re.search(r"소각예정금액[^\d\n]{0,20}([\d,]+)\s*(억|억원|백만원|원)", joined)
                if m_amt:
                    raw_n = float(m_amt.group(1).replace(",", ""))
                    amt_won = raw_n * (1e8 if "억" in m_amt.group(2) else 1e6 if "백만" in m_amt.group(2) else 1.0)
                    ratio_mc = amt_won / market_cap_won * 100.0
            if ratio_mc is not None and ratio_mc < 2.0:
                return {
                    "category": "BUYBACK_CANCEL_SMALL",
                    "grade": "B",
                    "score_delta": 8.0,
                    "hard_veto": False,
                    "reason": f"소규모 자사주 소각({ratio_mc:.1f}%)",
                }
            return {
                "category": "TREASURY_CANCEL",
                "grade": "A",
                "score_delta": 20.0,
                "hard_veto": False,
                "reason": "자기주식 소각 결정",
            }
        if "취득" in t or "신탁" in t:
            return {
                "category": "TREASURY_ACQUIRE",
                "grade": "C",
                "score_delta": 5.0,
                "hard_veto": False,
                "reason": "자기주식 단순 취득(소각 미확인)",
            }

    return {
        "category": "NEUTRAL",
        "grade": "N",
        "score_delta": 0.0,
        "hard_veto": False,
        "reason": "일반 공시",
    }


class DisclosureProvider(ABC):
    """DART / KIND / OpenDART 공시 수집 어댑터 공통 인터페이스."""

    @abstractmethod
    def fetch_recent(self, target_date: Optional[str] = None, limit: int = 120) -> List[Dict[str, Any]]:
        raise NotImplementedError


class DartRssProvider(DisclosureProvider):
    """[옵션 B 기본] 무키 DART 공식 todayRSS.xml 파서."""

    RSS_URL = "https://dart.fss.or.kr/api/todayRSS.xml"

    def fetch_recent(self, target_date: Optional[str] = None, limit: int = 120) -> List[Dict[str, Any]]:
        try:
            resp = requests.get(self.RSS_URL, headers=_HTTP_HEADERS, timeout=6)
            if resp.status_code != 200 or not resp.content:
                return []
            root = ET.fromstring(resp.content)
            items = root.findall(".//item")
            out: List[Dict[str, Any]] = []
            for it in items[:limit]:
                raw_title = html.unescape((it.findtext("title") or "").strip())
                link = (it.findtext("link") or "").strip()
                pub_date = (it.findtext("pubDate") or "").strip()
                creator = ""
                for child in it:
                    if child.tag.lower().endswith("creator"):
                        creator = (child.text or "").strip()
                        break

                corp_name = creator
                report_nm = raw_title
                # 거래소 시장본부("코스닥시장본부" 등) 제출 안내 공시는 제목 앞부분 실제 기업명 우선 추출
                creator_is_exchange = any(corp_name.endswith(sfx) for sfx in ("시장본부", "거래소", "위원회"))
                if " - " in raw_title and (not corp_name or creator_is_exchange):
                    left, right = raw_title.split(" - ", 1)
                    corp_name = re.sub(r"^[\[\(][^\]\)]+[\]\)]\s*", "", left).strip()
                    report_nm = right.strip()
                elif not corp_name or creator_is_exchange:
                    m_prefix = re.match(r"^[\[\(][^\]\)]+[\]\)]\s*([^\s\-]+)\s+(.*)$", raw_title)
                    if m_prefix:
                        corp_name = m_prefix.group(1).strip()
                        report_nm = m_prefix.group(2).strip()

                rcp_no = ""
                m_rcp = re.search(r"rcpNo=(\d+)", link)
                if m_rcp:
                    rcp_no = m_rcp.group(1)

                if report_nm:
                    out.append({
                        "provider": "DART_RSS",
                        "rcept_no": rcp_no,
                        "stock_code": "",
                        "corp_name": re.sub(r"^[\[\(][^\]\)]+[\]\)]\s*", "", corp_name).strip(),
                        "title": report_nm,
                        "raw_title": raw_title,
                        "pub_date": pub_date,
                        "link": link,
                    })
            return out
        except Exception as exc:
            logger.debug(f"DART RSS 파싱 예외: {exc}")
            return []


class KrxKindProvider(DisclosureProvider):
    """[옵션 B 기본] 무키 KRX KIND 당일 공시 목록 파서."""

    KIND_URL = "https://kind.krx.co.kr/disclosure/todaydisclosure.do"

    def fetch_recent(self, target_date: Optional[str] = None, limit: int = 120) -> List[Dict[str, Any]]:
        dt_s = target_date or datetime.now().strftime("%Y%m%d")
        sel_date = f"{dt_s[:4]}-{dt_s[4:6]}-{dt_s[6:8]}" if len(dt_s) >= 8 else datetime.now().strftime("%Y-%m-%d")
        payload = {
            "method": "searchTodayDisclosureSub",
            "currentPageSize": str(min(100, max(30, limit))),
            "pageIndex": "1",
            "orderMode": "0",
            "orderStat": "D",
            "forward": "todaydisclosure_sub",
            "chose": "S",
            "todayFlag": "Y",
            "selDate": sel_date,
        }
        try:
            resp = requests.post(self.KIND_URL, data=payload, headers=_HTTP_HEADERS, timeout=6)
            if resp.status_code != 200 or not resp.text:
                return []
            return self.parse_kind_html(resp.text, limit=limit)
        except Exception as exc:
            logger.debug(f"KRX KIND 공시 조회 예외: {exc}")
            return []

    @staticmethod
    def parse_kind_html(html_text: str, limit: int = 120) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(html_text, "html.parser")
            for tr in soup.select("table.list tbody tr"):
                if len(out) >= limit:
                    break
                tds = tr.find_all("td")
                if len(tds) < 3:
                    continue
                time_txt = tds[0].get_text(strip=True)
                corp_a = tds[1].find("a")
                corp_name = tds[1].get_text(strip=True)
                stock_code = ""
                if corp_a:
                    onclick = str(corp_a.get("onclick") or "")
                    m_cd = re.search(r"['\"](\d{6})['\"]", onclick)
                    if m_cd:
                        stock_code = m_cd.group(1)
                title_a = tds[2].find("a")
                title = html.unescape(tds[2].get_text(" ", strip=True))
                rcept_no = ""
                if title_a:
                    onclick_t = str(title_a.get("onclick") or "")
                    m_rcp = re.search(r"['\"](\d{14})['\"]", onclick_t)
                    if m_rcp:
                        rcept_no = m_rcp.group(1)
                if corp_name and title:
                    out.append({
                        "provider": "KRX_KIND",
                        "rcept_no": rcept_no,
                        "stock_code": stock_code,
                        "corp_name": corp_name,
                        "title": title,
                        "raw_title": f"{corp_name} - {title}",
                        "pub_date": time_txt,
                        "link": "",
                    })
            if out:
                return out
        except Exception:
            pass

        # BeautifulSoup 미사용 환경용 경량 정규식 폴백
        row_matches = re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, flags=re.S | re.I)
        for row_html in row_matches:
            if len(out) >= limit:
                break
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.S | re.I)
            if len(cells) < 3:
                continue
            time_txt = re.sub(r"<[^>]+>", "", cells[0]).strip()
            corp_name = html.unescape(re.sub(r"<[^>]+>", "", cells[1])).strip()
            title = html.unescape(re.sub(r"<[^>]+>", " ", cells[2])).strip()
            m_cd = re.search(r"['\"](\d{6})['\"]", cells[1])
            m_rcp = re.search(r"['\"](\d{14})['\"]", cells[2])
            if corp_name and title:
                out.append({
                    "provider": "KRX_KIND",
                    "rcept_no": m_rcp.group(1) if m_rcp else "",
                    "stock_code": m_cd.group(1) if m_cd else "",
                    "corp_name": corp_name,
                    "title": title,
                    "raw_title": f"{corp_name} - {title}",
                    "pub_date": time_txt,
                    "link": "",
                })
        return out


class OpenDartApiProvider(DisclosureProvider):
    """
    [옵션 A 확장 어댑터] OPENDART_API_KEY가 환경변수(.env)로 제공되면 자동 활성화됩니다.
    """

    LIST_URL = "https://opendart.fss.or.kr/api/list.json"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = str(api_key or os.getenv("OPENDART_API_KEY") or os.getenv("DART_API_KEY") or "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def fetch_recent(self, target_date: Optional[str] = None, limit: int = 120) -> List[Dict[str, Any]]:
        if not self.api_key:
            return []
        dt_s = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
        out: List[Dict[str, Any]] = []
        for pblntf_ty in ("I", "B"):
            try:
                params = {
                    "crtfc_key": self.api_key,
                    "bgn_de": dt_s,
                    "end_de": dt_s,
                    "pblntf_ty": pblntf_ty,
                    "page_count": str(min(100, limit)),
                }
                resp = requests.get(self.LIST_URL, params=params, timeout=6)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                if str(payload.get("status")) != "000":
                    continue
                for row in payload.get("list") or []:
                    sc = str(row.get("stock_code") or "").strip()
                    if not sc or len(sc) != 6:
                        continue
                    out.append({
                        "provider": "OPENDART_API",
                        "rcept_no": str(row.get("rcept_no") or "").strip(),
                        "stock_code": sc,
                        "corp_name": str(row.get("corp_name") or "").strip(),
                        "title": str(row.get("report_nm") or "").strip(),
                        "raw_title": f"{row.get('corp_name', '')} - {row.get('report_nm', '')}",
                        "pub_date": str(row.get("rcept_dt") or dt_s),
                        "link": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={row.get('rcept_no', '')}",
                    })
            except Exception as exc:
                logger.debug(f"OpenDART list.json 조회 예외 ({pblntf_ty}): {exc}")
        return out[:limit]


class DartDisclosureScanner:
    """
    옵션 B(DART RSS + KRX KIND) 기본 구동 + 옵션 A(OPENDART_API_KEY) 자동 확장 공시 스캐너.
    """

    def __init__(
        self,
        name_to_code: Optional[Dict[str, str]] = None,
        providers: Optional[List[DisclosureProvider]] = None,
    ):
        self.name_to_code: Dict[str, str] = {}
        if name_to_code:
            for nm, cc in name_to_code.items():
                norm = normalize_corp_name(nm)
                c_clean = str(cc or "").strip().zfill(6)
                if norm and c_clean.isdigit() and len(c_clean) == 6:
                    self.name_to_code[norm] = c_clean

        if providers is not None:
            self.providers = list(providers)
        else:
            provs: List[DisclosureProvider] = []
            opendart = OpenDartApiProvider()
            if opendart.is_configured:
                provs.append(opendart)
            provs.extend([DartRssProvider(), KrxKindProvider()])
            self.providers = provs

    def update_name_map(self, name_to_code: Dict[str, str]) -> None:
        for nm, cc in (name_to_code or {}).items():
            norm = normalize_corp_name(nm)
            c_clean = str(cc or "").strip().zfill(6)
            if norm and len(c_clean) == 6:
                self.name_to_code[norm] = c_clean

    def _resolve_code(self, item: Dict[str, Any]) -> str:
        raw_c = str(item.get("stock_code") or "").strip()
        if raw_c and len(raw_c) == 6 and raw_c.isdigit():
            return raw_c
        corp = normalize_corp_name(item.get("corp_name") or "")
        return self.name_to_code.get(corp, "")

    def scan(self, target_date: Optional[str] = None, limit_per_provider: int = 120) -> Dict[str, Any]:
        """모든 활성 프로바이더로부터 공시를 수집·중복제거·분류하여 종목별 결과를 반환합니다."""
        raw_items: List[Dict[str, Any]] = []
        used_providers: List[str] = []
        for prov in self.providers:
            rows = prov.fetch_recent(target_date=target_date, limit=limit_per_provider)
            if rows:
                used_providers.append(type(prov).__name__)
                raw_items.extend(rows)

        by_code: Dict[str, Dict[str, Any]] = {}
        veto_codes: Dict[str, str] = {}
        seen_keys = set()
        unmapped_hits: List[Dict[str, Any]] = []

        for item in raw_items:
            code = self._resolve_code(item)
            title = str(item.get("title") or "").strip()
            corp = str(item.get("corp_name") or "").strip()
            dedup_key = (code or normalize_corp_name(corp), re.sub(r"\s+", "", title))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            clf = classify_disclosure(title=title, body=str(item.get("body") or ""))
            if clf["category"] == "NEUTRAL":
                continue
            if not code:
                if clf["score_delta"] != 0.0 or clf["hard_veto"]:
                    unmapped_hits.append({**item, **clf})
                continue

            rec = by_code.setdefault(code, {
                "code": code,
                "name": corp or code,
                "filings": [],
                "dart_score": 0.0,
                "hard_veto": False,
                "veto_reason": None,
            })
            rec["filings"].append({
                "provider": item.get("provider"),
                "rcept_no": item.get("rcept_no", ""),
                "title": title,
                "category": clf["category"],
                "grade": clf["grade"],
                "score_delta": clf["score_delta"],
                "reason": clf["reason"],
                "pub_date": item.get("pub_date", ""),
            })
            if clf["hard_veto"]:
                rec["hard_veto"] = True
                rec["veto_reason"] = clf["reason"]
                rec["dart_score"] = 0.0
                veto_codes[code] = f"DART_{clf['category']}: {clf['reason']}"
            elif not rec["hard_veto"]:
                rec["dart_score"] = max(0.0, min(100.0, rec["dart_score"] + float(clf["score_delta"])))

        return {
            "target_date": target_date or datetime.now().strftime("%Y%m%d"),
            "providers_used": used_providers,
            "by_code": by_code,
            "veto_codes": veto_codes,
            "unmapped_hits": unmapped_hits[:30],
        }
