"""Delta Exchange API integration for market data and wallet telemetry."""

import time
import hmac
import hashlib
import logging
from typing import Optional, Dict, Any, List
import requests

from config.settings import settings

logger = logging.getLogger(__name__)


class DeltaExchangeClient:
    """Client for Delta Exchange REST API with HMAC-SHA256 signature authentication."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        base_url: Optional[str] = None,
        enabled: Optional[bool] = None,
        timeout: int = 10,
    ):
        self.api_key = api_key or settings.delta_exchange_api_key
        self.api_secret = api_secret or settings.delta_exchange_api_secret
        base = (base_url or settings.delta_exchange_base_url).rstrip("/")
        if base == "https://india.delta.exchange":
            base = "https://api.india.delta.exchange"
        self.base_url = base
        self.enabled = enabled if enabled is not None else settings.delta_exchange_enabled
        self.timeout = int(timeout)

    def _generate_signature(self, method: str, path: str, timestamp: str, payload: str = "", query_string: str = "") -> str:
        """Create HMAC-SHA256 signature required by Delta Exchange.

        According to official Delta Exchange v2 API docs:
        signature_data = method.upper() + timestamp + path + query_string + payload
        """
        qs = query_string if (not query_string or query_string.startswith("?")) else f"?{query_string}"
        message = method.upper() + timestamp + path + qs + payload
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return signature

    def _get_headers(self, method: str, path: str, payload: str = "", query_string: str = "") -> Dict[str, str]:
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "LocalAITradingAgent/1.0",
        }
        if self.api_key and self.api_secret:
            headers["api-key"] = self.api_key
            headers["timestamp"] = timestamp
            headers["signature"] = self._generate_signature(method, path, timestamp, payload, query_string)
        return headers

    def check_connection(self) -> Dict[str, Any]:
        """Test public and authenticated connectivity to Delta Exchange."""
        if not self.enabled:
            return {"available": False, "authenticated": False, "error": "Delta Exchange integration is disabled in settings."}

        # 1. Test public endpoint (e.g. /v2/products)
        try:
            pub_res = requests.get(f"{self.base_url}/v2/products", timeout=5)
            if pub_res.status_code != 200:
                # Try fallback global domain if india fails
                alt_url = "https://api.delta.exchange" if "india" in self.base_url else "https://india.delta.exchange"
                try:
                    alt_res = requests.get(f"{alt_url}/v2/products", timeout=5)
                    if alt_res.status_code == 200:
                        self.base_url = alt_url
                except Exception as alt_err:  # noqa: BLE001
                    logger.debug("Delta Exchange fallback URL also unreachable: %s", alt_err)
        except Exception as e:
            return {"available": False, "authenticated": False, "error": f"Cannot reach Delta Exchange at {self.base_url}: {e}"}

        # 2. Test authenticated endpoint if keys present
        if not self.api_key or not self.api_secret:
            return {"available": True, "authenticated": False, "error": "API Key or Secret missing."}

        path = "/v2/wallet/balances"
        headers = self._get_headers("GET", path)
        try:
            auth_res = requests.get(f"{self.base_url}{path}", headers=headers, timeout=5)
            if auth_res.status_code == 200:
                data = auth_res.json()
                return {
                    "available": True,
                    "authenticated": True,
                    "base_url": self.base_url,
                    "balances": data.get("result", []),
                    "error": None,
                }
            return {
                "available": True,
                "authenticated": False,
                "base_url": self.base_url,
                "error": f"Auth failed with HTTP {auth_res.status_code}: {auth_res.text[:150]}",
            }
        except Exception as e:
            return {"available": True, "authenticated": False, "base_url": self.base_url, "error": str(e)}

    def get_wallet_balances(self) -> List[Dict[str, Any]]:
        """Retrieve real wallet asset balances (read-only)."""
        if not self.api_key or not self.api_secret:
            return []
        path = "/v2/wallet/balances"
        headers = self._get_headers("GET", path)
        try:
            res = requests.get(f"{self.base_url}{path}", headers=headers, timeout=5)
            if res.status_code == 200:
                return res.json().get("result", [])
            return []
        except Exception as e:  # noqa: BLE001
            logger.warning("Error fetching Delta wallet balances: %s", e)
            return []

    def get_ticker(self, symbol: str = "BTCUSD") -> Optional[Dict[str, Any]]:
        """Fetch real-time ticker data for a crypto product."""
        path = f"/v2/tickers/{symbol}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            res = requests.get(f"{self.base_url}{path}", headers=headers, timeout=5)
            if res.status_code == 200:
                return res.json().get("result")
            return None
        except Exception as e:
            logger.warning("Error fetching Delta ticker for %s: %s", symbol, e)
            return None

    def get_order_by_client_id(self, client_order_id: str) -> Dict[str, Any]:
        """Look up order on Delta Exchange by client order ID."""
        if not self.api_key or not self.api_secret:
            return {"success": False, "error": "API credentials missing."}
        path = f"/v2/orders/client_order_id/{client_order_id}"
        headers = self._get_headers("GET", path)
        try:
            res = requests.get(f"{self.base_url}{path}", headers=headers, timeout=5)
            if res.status_code == 200:
                data = res.json()
                return {"success": True, "result": data.get("result"), "status_code": res.status_code}
            return {
                "success": False,
                "error": f"Order lookup failed with HTTP {res.status_code}: {res.text[:120]}",
                "status_code": res.status_code,
            }
        except Exception as exc:
            return {"success": False, "error": str(exc), "status_code": 0}

    def cancel_order(self, order_id: str, product_id: int) -> Dict[str, Any]:
        """Cancel a single open order on Delta Exchange by order ID."""
        if not self.api_key or not self.api_secret:
            return {"success": False, "error": "API credentials missing."}
        import json
        path = "/v2/orders"
        try:
            oid_val = int(order_id)
        except (ValueError, TypeError):
            oid_val = order_id
        payload_dict = {"id": oid_val, "product_id": int(product_id)}
        compact_payload = json.dumps(payload_dict, separators=(",", ":"))
        headers = self._get_headers("DELETE", path, payload=compact_payload)
        try:
            res = requests.delete(f"{self.base_url}{path}", data=compact_payload, headers=headers, timeout=5)
            if res.status_code in (200, 204):
                data = res.json() if res.text else {}
                return {"success": True, "result": data.get("result"), "status_code": res.status_code}
            return {
                "success": False,
                "error": f"Cancel order failed with HTTP {res.status_code}: {res.text[:120]}",
                "status_code": res.status_code,
            }
        except Exception as exc:
            return {"success": False, "error": str(exc), "status_code": 0}

    def cancel_all_orders(self, product_id: Optional[int] = None) -> Dict[str, Any]:
        """Emergency cancellation of open orders on Delta Exchange."""
        if not self.api_key or not self.api_secret:
            return {"success": False, "error": "API credentials missing."}
        import json
        path = "/v2/orders/all"
        payload_dict = {"product_id": product_id} if product_id else {}
        compact_payload = json.dumps(payload_dict, separators=(",", ":"))
        headers = self._get_headers("DELETE", path, payload=compact_payload)
        try:
            res = requests.delete(f"{self.base_url}{path}", data=compact_payload, headers=headers, timeout=5)
            if res.status_code in (200, 204):
                data = res.json() if res.text else {}
                return {"success": True, "result": data.get("result"), "status_code": res.status_code}
            return {
                "success": False,
                "error": f"Cancel all orders failed with HTTP {res.status_code}: {res.text[:120]}",
                "status_code": res.status_code,
            }
        except Exception as exc:
            return {"success": False, "error": str(exc), "status_code": 0}

    def change_order(
        self,
        order_id: str,
        product_id: int,
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        size: Optional[int] = None,
        bracket_stop_loss_price: Optional[float] = None,
        bracket_stop_loss_limit_price: Optional[float] = None,
        bracket_take_profit_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Modify an existing open order or protective stop on Delta Exchange via PUT /v2/orders."""
        if not self.api_key or not self.api_secret:
            return {"success": False, "error": "API credentials missing."}
        import json
        path = "/v2/orders"
        payload: Dict[str, Any] = {
            "id": int(order_id) if str(order_id).isdigit() else order_id,
            "product_id": int(product_id),
        }
        if limit_price is not None:
            payload["limit_price"] = f"{limit_price:.2f}"
        if stop_price is not None:
            payload["stop_price"] = f"{stop_price:.2f}"
        if size is not None:
            payload["size"] = int(size)
        if bracket_stop_loss_price is not None:
            payload["bracket_stop_loss_price"] = f"{bracket_stop_loss_price:.2f}"
        if bracket_stop_loss_limit_price is not None:
            payload["bracket_stop_loss_limit_price"] = f"{bracket_stop_loss_limit_price:.2f}"
        if bracket_take_profit_price is not None:
            payload["bracket_take_profit_price"] = f"{bracket_take_profit_price:.2f}"

        compact_payload = json.dumps(payload, separators=(",", ":"))
        headers = self._get_headers("PUT", path, payload=compact_payload)
        url = f"{self.base_url}{path}"
        try:
            res = requests.put(url, data=compact_payload, headers=headers, timeout=self.timeout)
            if res.status_code in (200, 201):
                data = res.json()
                data["status_code"] = res.status_code
                return data
            return {
                "success": False,
                "error": f"HTTP {res.status_code}: {res.text[:120]}",
                "status_code": res.status_code,
            }
        except Exception as exc:
            return {"success": False, "error": str(exc), "status_code": 0}

    def get_fills(self, product_id: Optional[int] = None, page_size: int = 50) -> Dict[str, Any]:
        """Fetch recent authenticated trade fills from Delta Exchange (/v2/fills)."""
        if not self.api_key or not self.api_secret:
            return {"success": False, "error": "API credentials missing."}
        path = "/v2/fills"
        params: Dict[str, Any] = {"page_size": int(page_size)}
        if product_id is not None:
            params["product_id"] = int(product_id)
        query_string = "&".join(f"{k}={v}" for k, v in params.items())
        headers = self._get_headers("GET", path, query_string=query_string)
        try:
            res = requests.get(f"{self.base_url}{path}", headers=headers, params=params, timeout=10)
            if res.status_code == 200:
                data = res.json()
                return {"success": True, "result": data.get("result", []), "status_code": res.status_code}
            return {
                "success": False,
                "error": f"Fills lookup failed with HTTP {res.status_code}: {res.text[:120]}",
                "status_code": res.status_code,
            }
        except Exception as exc:
            return {"success": False, "error": str(exc), "status_code": 0}


