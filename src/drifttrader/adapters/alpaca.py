"""Alpaca broker adapter. Same REST API for paper and live — only the base URL
and keys differ. Live construction is gated hard: env flag AND typed phrase."""

from __future__ import annotations

import httpx
import structlog

from drifttrader.adapters.base import (
    AccountInfo,
    BrokerPosition,
    OrderRequest,
    OrderResult,
    OrderType,
)

log = structlog.get_logger(__name__)

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"

LIVE_CONFIRMATION_PHRASE = "I understand this trades real money"


class LiveTradingNotAuthorized(RuntimeError):
    pass


class AlpacaBroker:
    def __init__(
        self,
        key_id: str,
        secret_key: str,
        paper: bool = True,
        live_trading_env: bool = False,
        live_confirmation: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        if not key_id or not secret_key:
            raise ValueError("Alpaca credentials are not set")
        if not paper:
            if not live_trading_env:
                raise LiveTradingNotAuthorized("LIVE_TRADING env flag is not set")
            if live_confirmation != LIVE_CONFIRMATION_PHRASE:
                raise LiveTradingNotAuthorized(
                    f"Live mode requires typing the confirmation phrase: "
                    f"{LIVE_CONFIRMATION_PHRASE!r}"
                )
            log.warning("live_trading_enabled")
        self._paper = paper
        self._client = httpx.Client(
            base_url=PAPER_URL if paper else LIVE_URL,
            headers={"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key},
            timeout=timeout,
        )

    def get_account(self) -> AccountInfo:
        row = self._client.get("/v2/account").raise_for_status().json()
        return AccountInfo(
            equity=float(row["equity"]),
            cash=float(row["cash"]),
            buying_power=float(row["buying_power"]),
            is_paper=self._paper,
        )

    def get_positions(self) -> list[BrokerPosition]:
        rows = self._client.get("/v2/positions").raise_for_status().json()
        return [
            BrokerPosition(
                symbol=row["symbol"],
                qty=float(row["qty"]),
                avg_entry_price=float(row["avg_entry_price"]),
                market_value=float(row["market_value"]),
            )
            for row in rows
        ]

    def submit_order(self, request: OrderRequest) -> OrderResult:
        # Limit-on-open = limit order with TIF "opg" at Alpaca.
        if request.order_type == OrderType.LIMIT_ON_OPEN:
            order_type, tif = "limit", "opg"
        elif request.order_type == OrderType.LIMIT:
            order_type, tif = "limit", "day"
        else:
            order_type, tif = "market", "day"
        payload: dict[str, object] = {
            "symbol": request.symbol,
            "qty": str(request.qty),
            "side": request.side.value,
            "type": order_type,
            "time_in_force": tif,
        }
        if request.limit_price is not None:
            payload["limit_price"] = str(round(request.limit_price, 2))
        if request.client_order_id:
            payload["client_order_id"] = request.client_order_id
        row = self._client.post("/v2/orders", json=payload).raise_for_status().json()
        log.info("order_submitted", symbol=request.symbol, broker_order_id=row["id"])
        return self._to_result(row)

    def cancel_order(self, broker_order_id: str) -> None:
        self._client.delete(f"/v2/orders/{broker_order_id}").raise_for_status()

    def get_order(self, broker_order_id: str) -> OrderResult | None:
        resp = self._client.get(f"/v2/orders/{broker_order_id}")
        if resp.status_code == 404:
            return None
        return self._to_result(resp.raise_for_status().json())

    def is_market_open(self) -> bool:
        row = self._client.get("/v2/clock").raise_for_status().json()
        return bool(row["is_open"])

    @staticmethod
    def _to_result(row: dict) -> OrderResult:
        return OrderResult(
            broker_order_id=row["id"],
            status=row["status"],
            filled_qty=float(row.get("filled_qty") or 0),
            filled_avg_price=(
                float(row["filled_avg_price"]) if row.get("filled_avg_price") else None
            ),
        )
