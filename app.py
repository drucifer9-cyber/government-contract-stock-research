from __future__ import annotations

import io
import json
import math
import re
import time
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st

USA_API = "https://api.usaspending.gov/api/v2"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
USER_AGENT_DEFAULT = "GovContractStockResearch contact@example.com"
CONTRACT_CODES = ["A", "B", "C", "D"]
AWARD_FIELDS = [
    "Award ID", "Recipient Name", "Recipient UEI", "recipient_id",
    "generated_internal_id", "Base Obligation Date", "Start Date", "End Date",
    "Award Amount", "Total Outlays", "Awarding Agency", "Awarding Sub Agency",
    "Funding Agency", "Description", "Contract Award Type", "Last Modified Date",
]

st.set_page_config(page_title="Government Contract Stock Research", page_icon="📊", layout="wide")


def normalize_name(value: Any) -> str:
    text = str(value or "").upper().replace("&", " AND ")
    text = re.sub(r"[^A-Z0-9 ]", " ", text)
    tokens = [t for t in text.split() if t not in {
        "INC", "INCORPORATED", "CORP", "CORPORATION", "LLC", "L L C",
        "LTD", "LIMITED", "LP", "LLP", "PLC", "COMPANY", "CO", "THE",
        "HOLDING", "HOLDINGS", "GROUP"
    }]
    return " ".join(tokens)


def api_post(path: str, payload: dict, timeout: int = 60) -> dict:
    response = requests.post(f"{USA_API}{path}", json=payload, timeout=timeout,
                             headers={"User-Agent": "GovContractStockResearch/1.0"})
    if not response.ok:
        raise RuntimeError(f"USAspending API error {response.status_code}: {response.text[:500]}")
    return response.json()


def api_get(path: str, timeout: int = 45) -> dict:
    response = requests.get(f"{USA_API}{path}", timeout=timeout,
                            headers={"User-Agent": "GovContractStockResearch/1.0"})
    if not response.ok:
        raise RuntimeError(f"USAspending API error {response.status_code}: {response.text[:500]}")
    return response.json()


def fetch_awards(start_date: date, end_date: date, search_mode: str, max_awards: int) -> list[dict]:
    date_type = "new_awards_only" if search_mode == "New awards only" else "action_date"
    payload = {
        "filters": {
            "award_type_codes": CONTRACT_CODES,
            "time_period": [{"start_date": start_date.isoformat(),
                             "end_date": end_date.isoformat(), "date_type": date_type}],
        },
        "fields": AWARD_FIELDS,
        "limit": 100,
        "page": 1,
        "sort": "Base Obligation Date",
        "order": "desc",
        "spending_level": "awards",
    }
    awards: list[dict] = []
    while len(awards) < max_awards:
        payload["page"] = (len(awards) // 100) + 1
        data = api_post("/search/spending_by_award/", payload)
        results = data.get("results") or []
        if not results:
            break
        awards.extend(results)
        meta = data.get("page_metadata") or {}
        if not meta.get("hasNext"):
            break
    return awards[:max_awards]


def fetch_period_obligations(award: dict, start_date: date, end_date: date) -> tuple[float, int, str]:
    generated_id = award.get("generated_internal_id")
    award_id = award.get("Award ID")
    lookup_id = generated_id or award_id
    if not lookup_id:
        return 0.0, 0, "No award identifier returned"
    payload = {"award_id": str(lookup_id), "limit": 5000, "page": 1}
    try:
        data = api_post("/transactions/", payload)
    except Exception as exc:
        return 0.0, 0, f"Transaction lookup failed: {exc}"
    rows = data.get("results") or []
    total = 0.0
    count = 0
    for tx in rows:
        action_date = tx.get("action_date")
        if not action_date:
            continue
        try:
            tx_date = date.fromisoformat(action_date[:10])
        except ValueError:
            continue
        if start_date <= tx_date <= end_date:
            amount = tx.get("federal_action_obligation")
            if amount is None:
                continue
            total += float(amount)
            count += 1
    return total, count, ""


def fetch_sec_ticker_directory(user_agent: str) -> list[dict]:
    response = requests.get(SEC_TICKERS_URL, headers={"User-Agent": user_agent}, timeout=45)
    response.raise_for_status()
    raw = response.json()
    # SEC currently publishes this as {"fields": [...], "data": [[...], ...]}.
    if isinstance(raw, dict) and isinstance(raw.get("data"), list):
        fields = raw.get("fields") or ["cik", "name", "ticker", "exchange"]
        return [dict(zip(fields, row)) for row in raw["data"]]
    # Compatibility with older company_tickers.json layout.
    if isinstance(raw, dict):
        return list(raw.values())
    return raw if isinstance(raw, list) else []


def find_sec_company(name: str, ticker_rows: list[dict]) -> dict | None:
    target = normalize_name(name)
    if not target:
        return None
    candidates = []
    for row in ticker_rows:
        exchange = str(row.get("exchange") or "").upper().strip()
        if not (exchange.startswith("NASDAQ") or exchange in {"NYSE", "NYSE AMERICAN", "NEW YORK STOCK EXCHANGE"}):
            continue
        comp_name = str(row.get("name") or row.get("title") or "")
        key = normalize_name(comp_name)
        if key == target:
            candidates.append({**row, "match_type": "Exact normalized name", "match_confidence": "High"})
    if candidates:
        candidates.sort(key=lambda x: str(x.get("ticker", "")))
        return candidates[0]

    # Conservative fuzzy candidate: only returned as a manual-review lead.
    best = None
    best_ratio = 0.0
    for row in ticker_rows:
        exchange = str(row.get("exchange") or "").upper().strip()
        if not (exchange.startswith("NASDAQ") or exchange in {"NYSE", "NYSE AMERICAN", "NEW YORK STOCK EXCHANGE"}):
            continue
        comp_name = str(row.get("name") or row.get("title") or "")
        key = normalize_name(comp_name)
        if not key:
            continue
        ratio = SequenceMatcher(None, target, key).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best = row
    if best and best_ratio >= 0.94:
        return {**best, "match_type": f"Fuzzy name candidate ({best_ratio:.0%})", "match_confidence": "Review required"}
    return None


def recipient_parent(recipient_id: str | None) -> dict:
    if not recipient_id:
        return {}
    try:
        return api_get(f"/recipient/{quote(str(recipient_id), safe='')}/")
    except Exception:
        return {}


def match_award_recipient(award: dict, ticker_rows: list[dict]) -> dict:
    recipient_name = str(award.get("Recipient Name") or "")
    direct = find_sec_company(recipient_name, ticker_rows)
    parent_data = recipient_parent(award.get("recipient_id"))
    parent_name = parent_data.get("parent_name")
    # The endpoint may identify the parent directly; use it only when a direct listing isn't found.
    parent = find_sec_company(parent_name, ticker_rows) if parent_name else None
    selected = direct or parent
    if direct:
        basis = "Recipient name matched SEC-listed company"
        confidence = direct.get("match_confidence", "High")
        matched_name = direct.get("name") or direct.get("title")
    elif parent:
        basis = "USAspending parent recipient matched SEC-listed company; ownership should be confirmed"
        confidence = "Medium-high" if parent.get("match_confidence") == "High" else "Review required"
        matched_name = parent.get("name") or parent.get("title")
    else:
        basis = "No SEC-listed entity matched"
        confidence = "No match"
        matched_name = None
    if selected:
        cik = selected.get("cik")
        try:
            cik_str = str(int(cik)).zfill(10) if cik is not None else ""
        except (ValueError, TypeError):
            cik_str = str(cik or "").zfill(10)
        ticker = str(selected.get("ticker") or "").upper()
        exchange = str(selected.get("exchange") or "")
        company_name = str(matched_name or "")
    else:
        cik_str, ticker, exchange, company_name = "", "", "", ""
    return {
        "recipient_name": recipient_name,
        "recipient_uei": award.get("Recipient UEI"),
        "recipient_id": award.get("recipient_id"),
        "parent_name": parent_name,
        "matched_company": company_name,
        "ticker": ticker,
        "exchange": exchange,
        "cik": cik_str,
        "match_basis": basis,
        "match_confidence": confidence,
        "sec_url": f"https://www.sec.gov/edgar/browse/?CIK={cik_str}&owner=exclude" if cik_str else "",
        "recipient_profile_url": f"https://www.usaspending.gov/recipient/{quote(str(award.get('recipient_id')), safe='')}" if award.get("recipient_id") else "",
    }


def _unit_values(facts: dict, tags: list[str]) -> tuple[str | None, list[dict]]:
    for tag in tags:
        item = facts.get("facts", {}).get("us-gaap", {}).get(tag)
        if not item:
            continue
        units = item.get("units") or {}
        for unit, values in units.items():
            if values:
                return unit, values
    return None, []


def latest_annual_values(facts: dict, tags: list[str], limit: int = 2) -> list[dict]:
    _, values = _unit_values(facts, tags)
    records = []
    for item in values:
        if item.get("form") not in ("10-K", "20-F", "40-F"):
            continue
        if not item.get("start") or not item.get("end"):
            continue
        try:
            duration = (date.fromisoformat(item["end"]) - date.fromisoformat(item["start"])).days
        except ValueError:
            continue
        if 330 <= duration <= 380:
            records.append(item)
    # Keep the latest filed value for each end date to avoid duplicate comparative values.
    by_end = {}
    for item in sorted(records, key=lambda x: (x.get("end", ""), x.get("filed", ""))):
        by_end[item["end"]] = item
    return sorted(by_end.values(), key=lambda x: x.get("end", ""), reverse=True)[:limit]


def latest_instant_value(facts: dict, tags: list[str]) -> float | None:
    _, values = _unit_values(facts, tags)
    rows = [x for x in values if x.get("form") in ("10-K", "10-Q", "20-F", "40-F") and x.get("end")]
    if not rows:
        return None
    latest = max(rows, key=lambda x: (x.get("end", ""), x.get("filed", "")))
    try:
        return float(latest.get("val"))
    except (TypeError, ValueError):
        return None


def latest_annual_value(facts: dict, tags: list[str]) -> float | None:
    rows = latest_annual_values(facts, tags, 1)
    if not rows:
        return None
    try:
        return float(rows[0].get("val"))
    except (TypeError, ValueError):
        return None


def share_count_change_approx(facts: dict) -> float | None:
    _, values = _unit_values(facts, ["EntityCommonStockSharesOutstanding"])
    rows = [x for x in values if x.get("end") and x.get("form") in ("10-K", "10-Q", "20-F", "40-F")]
    by_end = {}
    for item in sorted(rows, key=lambda x: (x.get("end", ""), x.get("filed", ""))):
        by_end[item["end"]] = item
    ordered = sorted(by_end.values(), key=lambda x: x.get("end", ""), reverse=True)
    if len(ordered) < 2:
        return None
    try:
        latest = ordered[0]
        latest_date = date.fromisoformat(latest["end"])
        prior_candidates = []
        for item in ordered[1:]:
            delta = (latest_date - date.fromisoformat(item["end"])).days
            if 300 <= delta <= 430:
                prior_candidates.append((abs(delta - 365), item))
        if not prior_candidates:
            return None
        previous = min(prior_candidates, key=lambda pair: pair[0])[1]
        latest_value = float(latest["val"])
        previous_value = float(previous["val"])
        if previous_value <= 0:
            return None
        return latest_value / previous_value - 1
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def fetch_sec_financials(cik: str, user_agent: str) -> dict:
    if not cik:
        return {"financial_data_status": "No CIK"}
    response = requests.get(SEC_FACTS_URL.format(cik=cik), headers={"User-Agent": user_agent}, timeout=45)
    response.raise_for_status()
    facts = response.json()
    revenue_tags = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax"]
    rev_values = latest_annual_values(facts, revenue_tags, 2)
    revenue = float(rev_values[0]["val"]) if rev_values else None
    prior_revenue = float(rev_values[1]["val"]) if len(rev_values) > 1 else None
    growth = (revenue / prior_revenue - 1) if revenue and prior_revenue and prior_revenue > 0 else None
    operating_income = latest_annual_value(facts, ["OperatingIncomeLoss"])
    net_income = latest_annual_value(facts, ["NetIncomeLoss"])
    operating_cash_flow = latest_annual_value(facts, ["NetCashProvidedByUsedInOperatingActivities"])
    capex = latest_annual_value(facts, ["PaymentsToAcquirePropertyPlantAndEquipment"])
    # Capital expenditure disclosures are generally reported as positive cash uses.
    fcf = operating_cash_flow - abs(capex) if operating_cash_flow is not None and capex is not None else None
    cash = latest_instant_value(facts, ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"])
    current_debt = latest_instant_value(facts, ["LongTermDebtCurrent", "ShortTermBorrowings"])
    long_debt = latest_instant_value(facts, ["LongTermDebtNoncurrent", "LongTermDebt"])
    debt = (current_debt or 0) + (long_debt or 0) if current_debt is not None or long_debt is not None else None
    latest_end = rev_values[0].get("end") if rev_values else None
    shares_change = share_count_change_approx(facts)
    return {
        "annual_revenue": revenue,
        "prior_annual_revenue": prior_revenue,
        "revenue_growth": growth,
        "operating_income": operating_income,
        "net_income": net_income,
        "operating_cash_flow": operating_cash_flow,
        "capex": capex,
        "free_cash_flow": fcf,
        "cash": cash,
        "debt": debt,
        "share_count_change_approx": shares_change,
        "revenue_period_end": latest_end,
        "financial_data_status": "SEC companyfacts retrieved",
    }


def fetch_yahoo_metrics(ticker: str) -> dict:
    try:
        import yfinance as yf
        obj = yf.Ticker(ticker)
        info = obj.info or {}
        market_cap = info.get("marketCap")
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        ev_sales = info.get("enterpriseToRevenue")
        ev_ebitda = info.get("enterpriseToEbitda")
        trailing_pe = info.get("trailingPE")
        average_volume = info.get("averageDailyVolume10Day") or info.get("averageVolume")
        history = obj.history(period="6mo", interval="1d", auto_adjust=True)
        ret_90d = None
        if history is not None and len(history) >= 2:
            prices = history["Close"].dropna()
            if len(prices) >= 60 and float(prices.iloc[-61]) != 0:
                ret_90d = float(prices.iloc[-1] / prices.iloc[-61] - 1)
            elif len(prices) > 1 and float(prices.iloc[0]) != 0:
                ret_90d = float(prices.iloc[-1] / prices.iloc[0] - 1)
        if not market_cap:
            try:
                market_cap = obj.fast_info.get("market_cap")
            except Exception:
                pass
        if not price:
            try:
                price = obj.fast_info.get("last_price")
            except Exception:
                pass
        return {
            "market_cap": safe_float(market_cap), "share_price": safe_float(price),
            "ev_sales": safe_float(ev_sales), "ev_ebitda": safe_float(ev_ebitda),
            "trailing_pe": safe_float(trailing_pe), "average_daily_volume": safe_float(average_volume),
            "return_90d": ret_90d, "market_data_status": "Yahoo Finance response retrieved",
        }
    except Exception as exc:
        return {"market_data_status": f"Unavailable: {str(exc)[:180]}"}


def safe_float(value: Any) -> float | None:
    try:
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def dollars(value: Any) -> str:
    if value is None or pd.isna(value):
        return "N/A"
    value = float(value)
    if abs(value) >= 1e9:
        return f"${value/1e9:,.2f}B"
    if abs(value) >= 1e6:
        return f"${value/1e6:,.2f}M"
    return f"${value:,.0f}"


def percentage(value: Any) -> str:
    if value is None or pd.isna(value):
        return "N/A"
    return f"{float(value)*100:,.1f}%"


def band_points(ratio: float | None) -> int:
    if ratio is None or pd.isna(ratio) or ratio < 0:
        return 0
    if ratio < 0.005: return 0
    if ratio < 0.01: return 2
    if ratio < 0.03: return 4
    if ratio < 0.05: return 7
    if ratio < 0.10: return 10
    return 12


def calculate_score(company: dict, company_awards: pd.DataFrame) -> dict:
    revenue = company.get("annual_revenue")
    obligations = float(company_awards.get("period_obligations", pd.Series(dtype=float)).fillna(0).sum())
    ratio = obligations / revenue if revenue and revenue > 0 else None
    period = max(1, (company.get("search_days") or 30))
    # Annualized proxy is explicitly a run-rate of observed period obligations, not recognized revenue.
    annualized_proxy = obligations * 365 / period
    annualized_ratio = annualized_proxy / revenue if revenue and revenue > 0 else None

    # 30: contract catalyst
    p_obl = band_points(ratio)
    p_annual = min(8, max(0, round((annualized_ratio or 0) * 40))) if annualized_ratio is not None else 0
    p_funding = 6 if company.get("transaction_data_available") and obligations > 0 else (2 if company.get("transaction_data_available") else 0)
    confidence = company.get("match_confidence", "No match")
    p_parent = 4 if confidence == "High" else 3 if confidence == "Medium-high" else 1 if confidence == "Review required" else 0
    contract_score = min(30, p_obl + p_annual + p_funding + p_parent)

    # 20: contract activity breadth in this report window; this is not a 3-year trend.
    count_awards = len(company_awards)
    agencies = company_awards.get("awarding_agency", pd.Series(dtype=str)).dropna().nunique()
    p_repeat = 8 if count_awards >= 4 else 6 if count_awards == 3 else 4 if count_awards == 2 else 2 if count_awards == 1 else 0
    p_agency = 6 if agencies >= 4 else 4 if agencies >= 3 else 2 if agencies == 2 else 1 if agencies == 1 else 0
    p_obligation_breadth = 6 if obligations > 0 and count_awards >= 2 else 4 if obligations > 0 else 0
    govt_growth_score = p_repeat + p_agency + p_obligation_breadth

    # 15: financial momentum
    growth = company.get("revenue_growth")
    p_growth = 4 if growth is not None and growth >= 0.20 else 3 if growth is not None and growth >= 0.10 else 2 if growth is not None and growth >= 0 else 0
    fcf = company.get("free_cash_flow")
    p_fcf = 3 if fcf is not None and fcf > 0 else 1 if fcf is None else 0
    op_inc = company.get("operating_income")
    p_op = 3 if op_inc is not None and op_inc > 0 else 1 if op_inc is None else 0
    cash, debt = company.get("cash"), company.get("debt")
    p_balance = 3 if cash is not None and debt is not None and cash >= debt else 2 if cash is not None and debt is not None and debt <= cash * 2 else 1 if cash is not None else 0
    share_change = company.get("share_count_change_approx")
    p_dilution = 2 if share_change is not None and share_change <= 0.01 else 1 if share_change is not None and share_change <= 0.05 else 0
    financial_score = p_growth + p_fcf + p_op + p_balance + p_dilution

    # 10: valuation and price setup. Missing values receive only limited neutral credit.
    ev_sales, ev_ebitda, r90 = company.get("ev_sales"), company.get("ev_ebitda"), company.get("return_90d")
    p_sales = 4 if ev_sales is not None and ev_sales < 3 else 3 if ev_sales is not None and ev_sales < 6 else 2 if ev_sales is not None and ev_sales < 10 else 0 if ev_sales is not None else 1
    p_ebitda = 3 if ev_ebitda is not None and 0 < ev_ebitda < 15 else 2 if ev_ebitda is not None and 0 < ev_ebitda < 25 else 0 if ev_ebitda is not None else 1
    p_momentum = 3 if r90 is not None and 0 < r90 < 0.40 else 2 if r90 is not None and -0.15 <= r90 <= 0.60 else 0
    valuation_score = p_sales + p_ebitda + p_momentum

    # 10: execution proxies, not margin data from the contract itself.
    p_actions = 4 if count_awards >= 3 else 2 if count_awards >= 1 else 0
    p_duration = 3 if company_awards.get("contract_years", pd.Series(dtype=float)).dropna().median() >= 2 else 1
    p_transaction_detail = 3 if company.get("transaction_data_available") else 0
    execution_score = p_actions + p_duration + p_transaction_detail

    # 15: lower risk = higher score
    p_cash_debt = 5 if cash is not None and debt is not None and cash >= debt else 3 if cash is not None and debt is not None and debt <= cash * 2 else 1 if cash is not None else 0
    p_fcf_risk = 4 if fcf is not None and fcf > 0 else 1 if fcf is None else 0
    avg_dollar_volume = company.get("average_daily_dollar_volume")
    p_liquidity = 3 if avg_dollar_volume is not None and avg_dollar_volume >= 1_000_000 else 2 if avg_dollar_volume is not None and avg_dollar_volume >= 500_000 else 0 if avg_dollar_volume is not None else 1
    p_data = 3 if company.get("annual_revenue") is not None and company.get("market_cap") is not None else 1
    risk_score = p_cash_debt + p_fcf_risk + p_liquidity + p_data

    total = min(100, contract_score + govt_growth_score + financial_score + valuation_score + execution_score + risk_score)
    if total >= 85: label = "Priority candidate"
    elif total >= 75: label = "Investment candidate"
    elif total >= 65: label = "Watchlist"
    else: label = "Below threshold"
    if confidence != "High":
        label = "Identity review — " + label
    mc = company.get("market_cap")
    if mc is not None and mc < 100_000_000:
        size_band = "Speculative micro-cap (<$100M)"
    elif mc is not None:
        size_band = "Small/mid-cap"
    else:
        size_band = "Market cap unavailable"
    return {
        "score": total, "classification": label, "size_band": size_band,
        "contract_catalyst_score": contract_score,
        "government_activity_score": govt_growth_score,
        "financial_momentum_score": financial_score,
        "valuation_score": valuation_score,
        "execution_score": execution_score,
        "risk_score": risk_score,
        "period_obligations": obligations,
        "obligations_to_annual_revenue": ratio,
        "annualized_obligation_proxy": annualized_proxy,
        "annualized_proxy_to_revenue": annualized_ratio,
        "award_count_in_window": count_awards,
        "agency_count_in_window": agencies,
    }


def build_excel(candidates: pd.DataFrame, awards: pd.DataFrame, match_review: pd.DataFrame, report_date: str) -> bytes:
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        candidates.to_excel(writer, index=False, sheet_name="Investment Candidates")
        awards.to_excel(writer, index=False, sheet_name="Government Contracts")
        match_review.to_excel(writer, index=False, sheet_name="Company Matching")
        methodology = pd.DataFrame([
            ["Report date", report_date],
            ["Contract data", "USAspending.gov public API"],
            ["Public-company identification", "SEC company_tickers_exchange.json; exact normalized name plus conservative fuzzy leads"],
            ["Financial statements", "SEC Company Facts (US-GAAP tags; annual values when reported)"],
            ["Market data", "Yahoo Finance via yfinance; free unofficial feed and may be unavailable or delayed"],
            ["Obligations", "Sum of federal_action_obligation transactions whose action_date falls in the selected report window"],
            ["Revenue ratio", "Selected-window net obligations divided by latest available annual SEC revenue"],
            ["Annualized proxy", "Selected-window obligations annualized by search-window length; not recognized revenue or forecast"],
            ["Award breadth score", "Counts of award records and agencies in this report window; not a multi-year growth metric"],
            ["Persistence", "No external database or historical report store is used by this application"],
            ["Important", "Scores are preliminary research triage, not investment recommendations. Verify source records and filings."],
        ], columns=["Item", "Definition"])
        methodology.to_excel(writer, index=False, sheet_name="Methodology")
        for ws in writer.book.worksheets:
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for col in ws.columns:
                max_len = max((len(str(cell.value or "")) for cell in list(col)[:100]), default=10)
                ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 2, 12), 48)
    output.seek(0)
    return output.read()


def build_pdf(candidates: pd.DataFrame, awards: pd.DataFrame, report_date: str, search_start: str, search_end: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(letter), rightMargin=0.4*inch, leftMargin=0.4*inch,
                            topMargin=0.45*inch, bottomMargin=0.45*inch)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="SmallCell", parent=styles["BodyText"], fontSize=7, leading=8))
    story = [Paragraph("Government Contract Stock Research", styles["Title"]),
             Paragraph(f"Report generated: {report_date} | USAspending search window: {search_start} to {search_end}", styles["Normal"]),
             Spacer(1, 10),
             Paragraph("Research candidates", styles["Heading2"])]
    cols = ["Ticker", "Company", "Score", "Class", "Market cap", "Period obligations", "Obligations / revenue", "Match confidence"]
    rows = [cols]
    for _, r in candidates.head(35).iterrows():
        rows.append([str(r.get("ticker", "")), str(r.get("matched_company", ""))[:32],
                     str(r.get("score", "")), str(r.get("classification", ""))[:24],
                     dollars(r.get("market_cap")), dollars(r.get("period_obligations")),
                     percentage(r.get("obligations_to_annual_revenue")), str(r.get("match_confidence", ""))])
    table = Table(rows, repeatRows=1, colWidths=[0.55*inch, 1.7*inch, 0.45*inch, 1.25*inch, 0.9*inch, 1.0*inch, 1.05*inch, 1.0*inch])
    table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#17365D")),
                               ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                               ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
                               ("FONTSIZE", (0,0), (-1,-1), 7),
                               ("GRID", (0,0), (-1,-1), 0.25, colors.HexColor("#B8C4CE")),
                               ("VALIGN", (0,0), (-1,-1), "TOP"),
                               ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F2F5F8")])]))
    story.append(table)
    story.append(Spacer(1, 12))
    story.append(Paragraph("Important limitations", styles["Heading2"]))
    caveats = [
        "USAspending obligations are government commitments, not contractor revenue, cash receipts, or profit.",
        "The annualized obligation proxy extrapolates the selected report window and is not a forecast.",
        "The score uses current-window award breadth, not a verified three-year federal award growth series.",
        "SEC financials are latest available annual data, not necessarily trailing-twelve-month results.",
        "Yahoo Finance is an unofficial free data source and may be delayed, missing, or unavailable.",
        "Fuzzy company-name matches and USAspending parent relationships require human verification.",
        "This report is a research aid, not personalized financial advice or a trade instruction.",
    ]
    for item in caveats:
        story.append(Paragraph("• " + item, styles["BodyText"]))
    doc.build(story)
    output.seek(0)
    return output.read()


def fmt_df(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    use = [c for c in columns if c in df.columns]
    return df[use].copy() if use else df.copy()


st.title("Government Contract Stock Research")
st.caption("Manual, on-demand research • No database • U.S.-listed stocks • Aggressive small/mid-cap screen")
st.info("This first version fetches data when you click Run. It does not retain previous reports or maintain a history between runs.")

with st.sidebar:
    st.header("Report settings")
    default_end = date.today()
    default_start = default_end - timedelta(days=30)
    start_date = st.date_input("Start date", value=default_start)
    end_date = st.date_input("End date", value=default_end)
    search_mode = st.selectbox("Contract events", ["New awards only", "All contract actions in date range"], index=0)
    max_awards = st.slider("Maximum awards to inspect", min_value=25, max_value=200, value=75, step=25)
    max_companies = st.slider("Maximum matched companies to enrich", min_value=5, max_value=30, value=15, step=5)
    max_market_cap = st.number_input("Maximum market capitalization ($)", min_value=100_000_000, max_value=50_000_000_000, value=10_000_000_000, step=500_000_000)
    sec_user_agent = st.text_input("SEC contact User-Agent", value=USER_AGENT_DEFAULT, help="Replace contact@example.com with a monitored contact email before running. The SEC asks automated users to identify themselves.")
    st.caption("Yahoo Finance market data is free but unofficial and may be delayed or incomplete.")

if start_date > end_date:
    st.error("Start date must be on or before end date.")
    st.stop()

st.markdown("#### What this version does")
st.markdown("Searches prime federal contract awards, checks recipient names and USAspending parent-recipient links against SEC-listed company records, then retrieves SEC annual financial data and free market-data estimates for matched companies.")
st.warning("Subsidiary matching is a lead, not a legal ownership opinion. A USAspending parent-recipient link can be a federal registration hierarchy and must be checked against SEC filings before treating it as a consolidated public-company award.")

run = st.button("▶ Run stock research", type="primary", use_container_width=True)

if run:
    report_date = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    search_days = (end_date - start_date).days + 1
    progress = st.progress(0, text="Connecting to USAspending.gov...")
    status = st.empty()
    try:
        awards = fetch_awards(start_date, end_date, search_mode, max_awards)
        if not awards:
            progress.progress(1.0, text="Complete")
            st.warning("No contract award records were returned for this date window and search mode.")
            st.stop()
        progress.progress(0.15, text=f"Retrieved {len(awards)} award records")
        status.write("Loading SEC-listed company directory...")
        ticker_rows = fetch_sec_ticker_directory(sec_user_agent)
        progress.progress(0.25, text="SEC company directory loaded")

        award_rows = []
        match_rows = []
        recipient_cache: dict[str, dict] = {}
        for idx, award in enumerate(awards):
            status.write(f"Checking award {idx+1} of {len(awards)}: {award.get('Recipient Name', 'Unknown recipient')}")
            obligation, tx_count, tx_error = fetch_period_obligations(award, start_date, end_date)
            recipient_id = str(award.get("recipient_id") or f"name:{award.get('Recipient Name', '')}")
            if recipient_id not in recipient_cache:
                recipient_cache[recipient_id] = match_award_recipient(award, ticker_rows)
            match = recipient_cache[recipient_id]
            start = award.get("Start Date") or award.get("Period of Performance Start Date")
            end = award.get("End Date") or award.get("Period of Performance Current End Date")
            try:
                years = max(0.25, (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days / 365.25) if start and end else None
            except Exception:
                years = None
            rec = {
                **{k: award.get(k) for k in AWARD_FIELDS},
                "period_obligations": obligation,
                "period_transaction_count": tx_count,
                "transaction_lookup_note": tx_error,
                "contract_years": years,
                **match,
                "usaspending_url": f"https://www.usaspending.gov/award/{quote(str(award.get('generated_internal_id') or award.get('Award ID') or ''), safe='_-')}" if (award.get("generated_internal_id") or award.get("Award ID")) else "",
            }
            award_rows.append(rec)
            if (idx + 1) % 5 == 0 or idx + 1 == len(awards):
                progress.progress(0.25 + 0.35 * (idx + 1) / len(awards), text=f"Checking contract transactions and corporate matches: {idx+1}/{len(awards)}")

        awards_df = pd.DataFrame(award_rows)
        public_awards = awards_df[awards_df["ticker"].astype(str).str.len() > 0].copy()
        if public_awards.empty:
            progress.progress(1.0, text="Complete")
            st.warning("No SEC-listed company name or USAspending parent match was identified in the selected award sample. Try a wider date range or higher award limit.")
            st.dataframe(awards_df[["Recipient Name", "Recipient UEI", "Award ID", "Award Amount", "Awarding Agency", "match_confidence"]], use_container_width=True)
            st.stop()

        grouped_candidates = []
        for ticker, all_group in public_awards.groupby("ticker", dropna=True, sort=False):
            trusted_group = all_group[all_group["match_confidence"].isin(["High", "Medium-high"])].copy()
            if not trusted_group.empty:
                grouped_candidates.append((ticker, trusted_group))
        grouped_candidates.sort(key=lambda pair: float(pair[1]["period_obligations"].fillna(0).sum()), reverse=True)
        company_groups = grouped_candidates[:max_companies]
        if not company_groups:
            progress.progress(1.0, text="Complete")
            st.warning("Potential ticker-name matches were found, but none had a sufficiently strong exact-name or USAspending parent-recipient match to score safely. Review the identity leads below.")
            st.dataframe(fmt_df(awards_df, ["Recipient Name", "parent_name", "matched_company", "ticker", "match_basis", "match_confidence", "Award ID", "Award Amount", "usaspending_url", "sec_url"]), use_container_width=True, hide_index=True)
            st.stop()
        company_results = []
        for j, (ticker, group) in enumerate(company_groups):
            status.write(f"Enriching {ticker}: SEC financials and free market data ({j+1}/{len(company_groups)})")
            first = group.iloc[0].to_dict()
            if (group["match_confidence"] == "Medium-high").any():
                first["match_confidence"] = "Medium-high"
            financials = {}
            yahoo = {}
            try:
                financials = fetch_sec_financials(str(first.get("cik") or ""), sec_user_agent)
            except Exception as exc:
                financials = {"financial_data_status": f"SEC companyfacts unavailable: {str(exc)[:180]}"}
            try:
                yahoo = fetch_yahoo_metrics(str(ticker))
            except Exception as exc:
                yahoo = {"market_data_status": f"Yahoo data unavailable: {str(exc)[:180]}"}
            avg_volume = yahoo.get("average_daily_volume")
            price = yahoo.get("share_price")
            combined = {**first, **financials, **yahoo, "search_days": search_days}
            lookup_notes = group.get("transaction_lookup_note", pd.Series(dtype=str)).fillna("").astype(str)
            combined["transaction_data_available"] = bool(len(lookup_notes) and not lookup_notes.str.contains("failed|No award identifier", case=False, regex=True).any())
            combined["average_daily_dollar_volume"] = avg_volume * price if avg_volume is not None and price is not None else None
            score = calculate_score(combined, group)
            combined.update(score)
            if combined.get("market_cap") is not None and combined["market_cap"] > max_market_cap:
                combined["classification"] = "Outside market-cap limit"
            if combined.get("market_cap") is None:
                combined["classification"] = "Market-cap review required"
            company_results.append(combined)
            progress.progress(0.60 + 0.35 * (j + 1) / len(company_groups), text=f"Financially evaluating matched companies: {j+1}/{len(company_groups)}")
            time.sleep(0.12)

        candidates_df = pd.DataFrame(company_results)
        candidates_df = candidates_df.sort_values("score", ascending=False).reset_index(drop=True)
        awards_df = awards_df.sort_values("period_obligations", ascending=False).reset_index(drop=True)
        match_review_df = awards_df[["Recipient Name", "Recipient UEI", "parent_name", "matched_company", "ticker", "exchange", "match_basis", "match_confidence", "recipient_profile_url", "sec_url"]].drop_duplicates()
        progress.progress(1.0, text="Report ready")
        status.empty()

        st.success(f"Research complete. Found {len(awards_df)} award records, {len(public_awards['ticker'].dropna().unique())} SEC ticker leads, and {len(candidates_df)} companies with sufficiently strong identity matches for scoring.")
        c1, c2, c3 = st.columns(3)
        c1.metric("Award records inspected", f"{len(awards_df):,}")
        c2.metric("Matched public tickers", f"{len(public_awards['ticker'].dropna().unique()):,}")
        c3.metric("Companies financially enriched", f"{len(candidates_df):,}")

        st.subheader("Investment candidates")
        display_columns = ["ticker", "matched_company", "score", "classification", "market_cap", "period_obligations", "obligations_to_annual_revenue", "annual_revenue", "revenue_growth", "match_confidence"]
        display_df = fmt_df(candidates_df, display_columns)
        st.dataframe(display_df, use_container_width=True, hide_index=True,
                     column_config={
                         "score": st.column_config.NumberColumn("Score", format="%d/100"),
                         "market_cap": st.column_config.NumberColumn("Market cap", format="$%.0f"),
                         "period_obligations": st.column_config.NumberColumn("Period net obligations", format="$%.0f"),
                         "obligations_to_annual_revenue": st.column_config.NumberColumn("Obligations / annual revenue", format="%.1%%"),
                         "annual_revenue": st.column_config.NumberColumn("Latest annual revenue", format="$%.0f"),
                         "revenue_growth": st.column_config.NumberColumn("Annual revenue growth", format="%.1%%"),
                     })

        st.subheader("Contract activity")
        award_columns = ["Recipient Name", "matched_company", "ticker", "Award ID", "Base Obligation Date", "Award Amount", "period_obligations", "period_transaction_count", "Awarding Agency", "Description", "match_confidence", "usaspending_url"]
        st.dataframe(fmt_df(awards_df, award_columns), use_container_width=True, hide_index=True)

        with st.expander("Company identity and financial-data review"):
            st.dataframe(fmt_df(awards_df, ["Recipient Name", "parent_name", "matched_company", "ticker", "match_basis", "match_confidence", "recipient_profile_url", "sec_url"]), use_container_width=True, hide_index=True)
            st.dataframe(fmt_df(candidates_df, ["ticker", "annual_revenue", "prior_annual_revenue", "revenue_period_end", "revenue_growth", "operating_income", "net_income", "operating_cash_flow", "capex", "free_cash_flow", "cash", "debt", "share_count_change_approx", "market_cap", "ev_sales", "ev_ebitda", "return_90d", "financial_data_status", "market_data_status"]), use_container_width=True, hide_index=True)

        report_stamp = datetime.now().strftime("%Y%m%d_%H%M")
        excel_bytes = build_excel(candidates_df, awards_df, match_review_df, report_date)
        pdf_bytes = build_pdf(candidates_df, awards_df, report_date, start_date.isoformat(), end_date.isoformat())
        d1, d2 = st.columns(2)
        d1.download_button("Download Excel report", data=excel_bytes,
                           file_name=f"government_contract_stock_report_{report_stamp}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           use_container_width=True)
        d2.download_button("Download PDF report", data=pdf_bytes,
                           file_name=f"government_contract_stock_report_{report_stamp}.pdf",
                           mime="application/pdf", use_container_width=True)

        st.subheader("Scoring limitations in this MVP")
        st.markdown("""
- The 20-point government-activity component measures award count and agency breadth **inside this report window**. It does not yet measure verified three-year federal award growth.
- Contract-to-revenue ratio uses net federal obligations dated in the selected window divided by the latest annual revenue reported to the SEC. Obligations are not recognized revenue.
- The annualized obligation proxy is a mechanical annualization of the selected window, not guidance or a forecast.
- The SEC financial extraction uses reported annual data. It does not fully reconstruct trailing-twelve-month quarterly revenue for every issuer or all IFRS reporters.
- The free Yahoo Finance feed is unofficial and may omit or delay quotes, market capitalization, valuation ratios, and volume.
- Share-count change is a rough comparison of SEC-reported shares outstanding about one year apart where available; stock splits, filing dates and share classes can distort it. Contract profit margins are not reliably scored in this first version and require manual diligence.
- SEC exact-name matching and USAspending recipient parent links are research leads. Check corporate ownership against company filings before consolidating subsidiary awards.
""")
        st.caption("No database is used. The report remains available in this browser session until you close or refresh the app; download it if you want to keep it.")
    except Exception as exc:
        progress.empty()
        status.empty()
        st.error(f"The run could not complete: {exc}")
        st.markdown("Check the selected dates and your internet connection. If the SEC blocks the request, update the contact email in the SEC User-Agent field and try again later.")

st.divider()
st.caption("Research tool only. Not an offer, recommendation to buy or sell, or guarantee of investment performance. Review original USAspending records, SEC filings, liquidity, dilution, contract terms, and valuation before acting.")
