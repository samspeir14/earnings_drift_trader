"""SEC EDGAR filing adapter (free). Respects SEC fair-access: descriptive
User-Agent required, ~10 req/s max — we stay far below that."""

from __future__ import annotations

import time
from datetime import date
from functools import lru_cache

import httpx
import structlog

from drifttrader.adapters.base import FilingRef

log = structlog.get_logger(__name__)

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:0>10}.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{accession_nodash}/{doc}"

_MIN_INTERVAL_S = 0.15


class EdgarFilingProvider:
    def __init__(self, user_agent: str, timeout: float = 30.0) -> None:
        if not user_agent or "@" not in user_agent:
            raise ValueError(
                "EDGAR_USER_AGENT must identify you with a contact email per SEC policy"
            )
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=timeout,
        )
        self._last_request = 0.0

    def _get(self, url: str) -> httpx.Response:
        wait = _MIN_INTERVAL_S - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        resp = self._client.get(url)
        self._last_request = time.monotonic()
        resp.raise_for_status()
        return resp

    @lru_cache(maxsize=1)  # noqa: B019 — provider is a long-lived singleton
    def _ticker_map(self) -> dict[str, str]:
        data = self._get(TICKERS_URL).json()
        return {row["ticker"].upper(): str(row["cik_str"]) for row in data.values()}

    def cik_for(self, symbol: str) -> str | None:
        return self._ticker_map().get(symbol.upper())

    def list_filings(self, symbol: str, form_types: list[str], since: date) -> list[FilingRef]:
        cik = self.cik_for(symbol)
        if cik is None:
            log.warning("edgar_no_cik", symbol=symbol)
            return []
        data = self._get(SUBMISSIONS_URL.format(cik=cik)).json()
        recent = data.get("filings", {}).get("recent", {})
        out: list[FilingRef] = []
        for form, filed, accession, doc in zip(
            recent.get("form", []),
            recent.get("filingDate", []),
            recent.get("accessionNumber", []),
            recent.get("primaryDocument", []),
            strict=False,
        ):
            filed_date = date.fromisoformat(filed)
            if form in form_types and filed_date >= since:
                url = ARCHIVES_URL.format(
                    cik_int=int(cik),
                    accession_nodash=accession.replace("-", ""),
                    doc=doc,
                )
                out.append(
                    FilingRef(
                        symbol=symbol,
                        cik=cik,
                        form_type=form,
                        filed_date=filed_date,
                        accession_no=accession,
                        url=url,
                    )
                )
        return sorted(out, key=lambda r: r.filed_date)

    def get_filing_text(self, ref: FilingRef) -> str:
        if not ref.url:
            raise ValueError(f"FilingRef for {ref.accession_no} has no URL")
        return self._get(ref.url).text
