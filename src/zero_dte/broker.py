from __future__ import annotations

from datetime import datetime
from typing import Protocol

import httpx

from .models import Order


class Broker(Protocol):
    async def account(self) -> dict: ...
    async def positions(self) -> dict[str, int]: ...
    async def open_orders(self) -> list[Order]: ...
    async def lookup(self, client_id: str) -> Order | None: ...
    async def submit(self, order: Order) -> Order: ...
    async def cancel(self, order: Order) -> None: ...


class UnconfiguredBroker:
    """Settings/pausing remain usable before paper credentials are installed."""

    async def account(self):
        raise RuntimeError("Paper credentials are not configured")

    async def positions(self):
        raise RuntimeError("Paper credentials are not configured")

    async def open_orders(self):
        raise RuntimeError("Paper credentials are not configured")

    async def lookup(self, client_id):
        raise RuntimeError("Paper credentials are not configured")

    async def submit(self, order):
        raise RuntimeError("Paper credentials are not configured")

    async def cancel(self, order):
        raise RuntimeError("Paper credentials are not configured")


def alpaca_order(raw: dict) -> Order:
    quantity = float(raw.get("filled_qty") or 0)
    if quantity not in (0, 1):
        raise ValueError("Unexpected fill quantity; manual broker review required")
    return Order(
        client_id=raw["client_order_id"], symbol=raw["symbol"], side=raw["side"],
        limit_price=float(raw.get("limit_price") or raw.get("filled_avg_price") or 0.01),
        status=raw["status"], broker_id=raw["id"], filled_qty=int(quantity),
        filled_price=float(raw.get("filled_avg_price") or 0),
        created_at=raw["created_at"], updated_at=raw.get("updated_at") or raw["created_at"],
    )


class AlpacaPaperBroker:
    """Intentionally fixed to paper. Never accepts a live URL from configuration."""

    def __init__(self, key: str, secret: str, *, transport=None):
        if not key or not secret:
            raise ValueError("Set ALPACA_API_KEY and ALPACA_SECRET_KEY in the local .env file")
        self.client = httpx.AsyncClient(
            base_url="https://paper-api.alpaca.markets",
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=10, transport=transport,
        )

    async def close(self):
        await self.client.aclose()

    async def account(self) -> dict:
        response = await self.client.get("/v2/account")
        response.raise_for_status()
        raw = response.json()
        return {"active": raw.get("status") == "ACTIVE" and not raw.get("trading_blocked", True),
                "buying_power": float(raw.get("options_buying_power") or raw.get("buying_power") or 0),
                "options_level": int(raw.get("options_trading_level") or 0)}

    async def positions(self) -> dict[str, int]:
        response = await self.client.get("/v2/positions")
        response.raise_for_status()
        result = {}
        for position in response.json():
            qty = float(position["qty"])
            if not qty.is_integer():
                raise ValueError("Fractional broker position requires review")
            result[position["symbol"]] = int(qty)
        return result

    async def open_orders(self) -> list[Order]:
        response = await self.client.get("/v2/orders", params={"status": "open", "limit": 500})
        response.raise_for_status()
        return [alpaca_order(raw) for raw in response.json()]

    async def lookup(self, client_id: str) -> Order | None:
        response = await self.client.get("/v2/orders:by_client_order_id",
                                         params={"client_order_id": client_id})
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return alpaca_order(response.json())

    async def submit(self, order: Order) -> Order:
        # A timeout is ambiguous: the engine retains the intent and reconciles this client ID.
        response = await self.client.post("/v2/orders", json={
            "symbol": order.symbol, "qty": "1", "side": order.side, "type": "limit",
            "limit_price": str(order.limit_price), "time_in_force": "day",
            "client_order_id": order.client_id,
            "position_intent": "buy_to_open" if order.side == "buy" else "sell_to_close",
        })
        response.raise_for_status()
        result = alpaca_order(response.json())
        result.reason = order.reason
        return result

    async def cancel(self, order: Order):
        if order.broker_id:
            response = await self.client.delete(f"/v2/orders/{order.broker_id}")
            if response.status_code not in (204, 404, 422):
                response.raise_for_status()


class ReplayBroker:
    """Deterministic broker used only by replay. No external network access."""

    def __init__(self):
        self.orders: dict[str, Order] = {}
        self.held: dict[str, int] = {}

    async def account(self):
        return {"active": True, "buying_power": 200, "options_level": 2}

    async def positions(self):
        return dict(self.held)

    async def open_orders(self):
        return [o for o in self.orders.values() if not o.terminal]

    async def lookup(self, client_id):
        return self.orders.get(client_id)

    async def submit(self, order):
        if order.client_id not in self.orders:
            self.orders[order.client_id] = order.model_copy(update={"status": "new"})
        return self.orders[order.client_id]

    async def cancel(self, order):
        self.orders[order.client_id] = order.model_copy(update={"status": "canceled"})

    def fill(self, client_id: str, price: float, at: datetime):
        order = self.orders[client_id]
        self.orders[client_id] = order.model_copy(update={
            "filled_qty": 1, "filled_price": price, "status": "filled", "updated_at": at,
        })
        if order.side == "buy":
            self.held[order.symbol] = 1
        else:
            self.held.pop(order.symbol, None)
