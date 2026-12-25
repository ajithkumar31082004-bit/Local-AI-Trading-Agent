"""Delta Exchange India REST API client with HMAC-SHA256 authentication."""
import time
import hmac
import hashlib
import json
import logging
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from config import settings

logger = logging.getLogger(__name__)


class DeltaExchangeClient:
    """Client for Delta Exchange India REST API."""

    def __init__(self, api_key: str = "", api_secret: str = "", base_url: str = ""):
        self.api_key = api_key or settings.delta_api_key
        self.api_secret = api_secret or settings.delta_api_secret
        self.base_url = base_url or settings.delta_base_url
        self._client = httpx.Client(timeout=30.0)

    def _generate_signature(
        self, method: str, path: str, query_string: str = "", payload: str = ""
    ) -> tuple[str, str]:
        """Generate HMAC-SHA256 signature for authenticated requests.

        Returns (timestamp, signature)
        """
        timestamp = str(int(time.time()))
        # Format: method + timestamp + path + query_string + payload
        message = method.upper() + timestamp + path
        if query_string:
            message += "?" + query_string
        if payload:
            message += payload

        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        return timestamp, signature

    def _get_headers(self, method: str, path: str, query_string: str = "", payload: str = "") -> dict:
        """Get headers for authenticated requests."""
        timestamp, signature = self._generate_signature(method, path, query_string, payload)
        return {
            "api-key": self.api_key,
            "timestamp": timestamp,
            "signature": signature,
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
        auth: bool = False,
    ) -> dict:
        """Make HTTP request to Delta Exchange API."""
        url = f"{self.base_url}{path}"
        query_string = urlencode(params) if params else ""
        payload = json.dumps(json_body) if json_body else ""

        headers = {}
        if auth:
            if not self.api_key or not self.api_secret:
                raise ValueError("API key and secret required for authenticated requests")
            headers = self._get_headers(method, path, query_string, payload)

        try:
            response = self._client.request(
                method=method.upper(),
                url=url,
                params=params,
                json=json_body,
                headers=headers,
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"API error {e.response.status_code}: {e.response.text}")
            raise
        except Exception as e:
            logger.error(f"Request failed: {e}")
            raise

    # Public endpoints
    def get_candles(
        self,
        symbol: str,
        resolution: str,
        start: int,
        end: Optional[int] = None,
    ) -> list[dict]:
        """Fetch historical candles.

        Args:
            symbol: Trading symbol (e.g., "XAUTUSD")
            resolution: Candle resolution (e.g., "5m")
            start: Start timestamp (seconds since epoch)
            end: End timestamp (seconds since epoch), defaults to now

        Returns:
            List of candle dicts with time, open, high, low, close, volume
        """
        params = {
            "symbol": symbol,
            "resolution": resolution,
            "start": start,
        }
        if end:
            params["end"] = end

        result = self._request("GET", "/v2/history/candles", params=params)
        return result.get("result", [])

    def get_ticker(self, symbol: str) -> dict:
        """Get current ticker for a symbol."""
        result = self._request("GET", "/v2/tickers", params={"symbol": symbol})
        return result.get("result", {})

    def get_product(self, product_id: int) -> dict:
        """Get product details."""
        result = self._request("GET", f"/v2/products/{product_id}")
        return result.get("result", {})

    # Private endpoints (require authentication)
    def place_order(self, order_data: dict) -> dict:
        """Place a new order.

        Args:
            order_data: Order payload dict

        Returns:
            Order response from exchange
        """
        payload = json.dumps(order_data)
        return self._request("POST", "/v2/orders", json_body=order_data, auth=True)

    def cancel_order(self, order_id: str) -> dict:
        """Cancel an order by ID."""
        return self._request("DELETE", f"/v2/orders/{order_id}", auth=True)

    def get_order(self, order_id: str) -> dict:
        """Get order details."""
        return self._request("GET", f"/v2/orders/{order_id}", auth=True)

    def get_open_orders(self, symbol: Optional[str] = None) -> list[dict]:
        """Get all open orders."""
        params = {}
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v2/orders", params=params, auth=True)
        return result.get("result", [])

    def get_positions(self, symbol: Optional[str] = None) -> list[dict]:
        """Get open positions."""
        params = {}
        if symbol:
            params["symbol"] = symbol
        result = self._request("GET", "/v2/positions", params=params, auth=True)
        return result.get("result", [])

    def get_wallet_balance(self) -> dict:
        """Get wallet balance."""
        result = self._request("GET", "/v2/wallet/balances", auth=True)
        return result.get("result", {})

    def _post(self, path: str, payload: dict) -> dict:
        """POST request to authenticated endpoint."""
        return self._request("POST", path, json_body=payload, auth=True)

    def close(self):
        """Close the HTTP client."""
        self._client.close()


def create_bracket_order_payload(
    product_id: int,
    size: int,
    side: str,  # "buy" or "sell"
    entry_price: float,
    stop_loss_price: float,
    take_profit_price: float,
    client_order_id: str,
    leverage: int = 100,
) -> dict:
    """Create bracket order payload for Delta Exchange.

    Uses exchange-native bracket orders with SL/TP.

    Args:
        product_id: Product ID (131253 for XAUTUSD)
        size: Order size in lots (1 lot = 0.001 XAUT)
        side: "buy" for long, "sell" for short
        entry_price: Limit entry price
        stop_loss_price: Stop loss trigger price
        take_profit_price: Take profit trigger price
        client_order_id: Unique client order ID for idempotency
        leverage: Leverage (default 100x)

    Returns:
        Order payload dict
    """
    return {
        "product_id": product_id,
        "size": size,
        "side": side,
        "order_type": "limit_order",
        "limit_price": f"{entry_price:.2f}",
        "time_in_force": "gtc",
        "stop_trigger_method": "last_traded_price",
        "bracket_stop_loss_price": f"{stop_loss_price:.2f}",
        "bracket_take_profit_price": f"{take_profit_price:.2f}",
        "bracket_take_profit_limit_price": f"{take_profit_price:.2f}",
        "client_order_id": client_order_id,
        "leverage": leverage,
    }