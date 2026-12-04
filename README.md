# Government Contract Stock Research — MVP

A manually operated Streamlit browser app that searches USAspending.gov federal prime contract awards, attempts to match recipients/USAspending parent recipients to SEC-listed companies, enriches matched tickers with SEC company facts and free Yahoo Finance data, calculates a preliminary 100-point aggressive-growth research score, and exports Excel and PDF reports.

## What this MVP does

- Searches USAspending contract awards (contract award type codes A, B, C, D).
- Default mode searches **new awards only** within the chosen date range. An alternate mode searches awards with contract actions in the date range.
- Retrieves each award's transaction history and sums `federal_action_obligation` values whose `action_date` falls in the selected period. Negative de-obligations reduce the period total.
- Reads SEC's public ticker/exchange directory and attempts normalized exact-name matches; conservative fuzzy matches are clearly marked for review.
- Checks the USAspending recipient profile for parent-recipient information and attempts to match that parent to an SEC-listed issuer.
- Requests the SEC company-facts endpoint for the matched issuer's latest available annual revenue, operating income, net income, operating cash flow, capex, cash and debt.
- Uses `yfinance` as a free, unofficial source for market capitalization, stock price, valuation estimates, volume and recent price history.
- Exports an Excel workbook with Investment Candidates, Government Contracts, Company Matching and Methodology sheets, plus a PDF summary.

## Important limitations

This is an early MVP, not a production investment system.

- A USAspending parent-recipient relationship is not proof of corporate ownership or consolidation under GAAP. Validate every subsidiary against the issuer's SEC filings.
- Exact-name and fuzzy-name matching are leads; fuzzy matches must not be treated as verified identities.
- Government obligations are commitments by the government, not recognized contractor revenue, cash receipts or profit.
- The annualized-obligation figure is a mechanical annualization of the selected search window, not a revenue forecast.
- The current score's government-activity component uses award count and agency breadth in the chosen window. It does not yet establish three-year award growth.
- The SEC financial extraction uses annual XBRL facts and is not a complete TTM reconstruction for every issuer or foreign filer.
- Yahoo Finance through `yfinance` is unofficial and may be delayed, incomplete, throttled or changed without notice. Do not rely on it for execution prices.
- Share-count change is only a rough comparison of SEC-reported outstanding-share observations about one year apart where available; stock splits, filing dates and share classes can distort it. Contract gross margins, option/IDIQ funding ceilings, protests and termination clauses are not reliably assessed in this first version.
- The tool does not retain reports in a database. Download the report if you want to keep it. Streamlit may temporarily hold the current results in the active session's memory.
- Scores are triage indicators and must be back-tested before use. They are not buy/sell instructions.

## Run locally

### Requirements

- Python 3.10 or newer
- Internet access

### Start

```bash
python -m venv .venv
# macOS/Linux:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
streamlit run app.py
```

Streamlit will print a local URL, usually `http://localhost:8501`, and open the app in your browser.

## Publish a browser-accessible hosted copy

The simplest no-cost route is Streamlit Community Cloud:

1. Create or sign in to a GitHub account.
2. Create a new **private** or public repository and upload `app.py`, `requirements.txt`, and `README.md` from this folder. (A private repository can be used if supported by your hosting account.)
3. Open https://share.streamlit.io/ and connect GitHub.
4. Select the repository, branch, and `app.py` as the main file.
5. Deploy. Streamlit will provide a browser URL.
6. In the app's sidebar, replace `contact@example.com` in the SEC User-Agent with a real monitored contact email before running. SEC asks automated clients to identify themselves.

Hosting terms, free-tier availability, sleep/compute limits, and account requirements are controlled by Streamlit and may change. A hosted application sends requests from the hosting service, not from your browser.

## How to use

1. Set a start and end date in the sidebar. The default is the previous 30 days through today.
2. Leave **New awards only** selected for first-award discoveries. Choose **All contract actions in date range** to include amendments/modifications that had an action in the selected period.
3. Keep the maximum award and matched-company limits conservative for the first run (75 awards, 15 tickers).
4. Enter a real contact email in the SEC User-Agent field.
5. Click **Run stock research** and wait for API requests to finish.
6. Review identity confidence and the financial-data status fields. A fuzzy match or parent-recipient match needs verification.
7. Download the Excel and/or PDF report before refreshing or closing the app.

## Data sources

- USAspending API: https://api.usaspending.gov/docs/endpoints
- SEC EDGAR API guide: https://www.sec.gov/search-filings/edgar-application-programming-interfaces
- SEC company ticker/exchange file: https://www.sec.gov/files/company_tickers_exchange.json
- SEC company facts API: https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json
- Yahoo Finance data retrieved with the `yfinance` Python package (unofficial)

## Troubleshooting

- **USAspending 400/500:** reduce the date range or max awards, then retry. API response schemas and service availability can change.
- **SEC 403/429:** replace the placeholder contact email with a real monitored email, avoid repeated concurrent runs, and retry later.
- **No public-company matches:** increase the award limit or date range. SEC ticker directory matching cannot prove every private subsidiary's ultimate owner.
- **Yahoo fields missing:** this is an external free-feed limitation. The report will retain the candidate with market data marked unavailable; market-cap eligibility cannot then be verified.
- **PDF/Excel download missing:** make sure the run completed successfully and that your browser allows downloads.
