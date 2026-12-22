"""Minimal Delta Exchange India REST client (stdlib only).

Auth (Delta v2): signature = HMAC_SHA256(secret, method + timestamp + path + query_string + body), hex.
Headers: api-key, timestamp (unix seconds), signature. Reads retry on network/5xx/429; order POSTs are NOT
blindly retried (the caller looks the order up by client_order_id instead, so a timeout can't double-order).
"""
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("delta")


class DeltaError(Exception):
    def __init__(self, msg, status=None, body=None):
        super().__init__(msg)
        self.status, self.body = status, body


class DeltaClient:
    def __init__(self, base_url, api_key=None, api_secret=None, timeout=10, retries=3, backoff=2.0):
        self.base, self.key, self.secret = base_url.rstrip("/"), api_key, api_secret
        self.timeout, self.retries, self.backoff = timeout, retries, backoff

    # ------------------------------------------------------------------ transport
    def _request(self, method, path, query=None, body=None, auth=False, retry=True):
        qs = ("?" + urllib.parse.urlencode(query)) if query else ""
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        attempts = self.retries if retry else 1
        for n in range(1, attempts + 1):
            headers = {"User-Agent": "v3-trading-bot", "Content-Type": "application/json", "Accept": "application/json"}
            if auth:
                if not (self.key and self.secret):
                    raise DeltaError("API key/secret not configured")
                ts = str(int(time.time()))
                sig = hmac.new(self.secret.encode(), (method + ts + path + qs + payload).encode(), hashlib.sha256)
                headers.update({"api-key": self.key, "timestamp": ts, "signature": sig.hexdigest()})
            req = urllib.request.Request(self.base + path + qs, data=payload.encode() if payload else None,
                                         method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.loads(r.read().decode() or "{}")
                if isinstance(data, dict) and data.get("success") is False:
                    raise DeltaError(f"{method} {path} failed: {data.get('error')}", 200, data)
                return data.get("result", data) if isinstance(data, dict) else data
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")[:500]
                transient = e.code == 429 or e.code >= 500
                if not (transient and n < attempts):
                    raise DeltaError(f"{method} {path} HTTP {e.code}: {text}", e.code, text) from None
                log.warning("HTTP %s on %s %s (attempt %d/%d), retrying", e.code, method, path, n, attempts)
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                if n >= attempts:
                    raise DeltaError(f"{method} {path} network error: {e}") from None
                log.warning("network error on %s %s (attempt %d/%d): %s", method, path, n, attempts, e)
            time.sleep(self.backoff * n)

    # ------------------------------------------------------------------ public
    def product(self, symbol):
        return self._request("GET", f"/v2/products/{symbol}")

    def ticker(self, symbol):
        return self._request("GET", f"/v2/tickers/{symbol}")

    def candles(self, symbol, resolution, start, end):
        return self._request("GET", "/v2/history/candles",
                             {"resolution": resolution, "symbol": symbol, "start": int(start), "end": int(end)})

    # ------------------------------------------------------------------ private
    def balances(self):
        return self._request("GET", "/v2/wallet/balances", auth=True)

    def position(self, product_id):
        return self._request("GET", "/v2/positions", {"product_id": product_id}, auth=True)

    def get_order(self, order_id):
        return self._request("GET", f"/v2/orders/{order_id}", auth=True)

    def get_order_by_client_id(self, client_order_id):
        return self._request("GET", f"/v2/orders/client_order_id/{client_order_id}", auth=True)

    def open_orders(self, product_id):
        return self._request("GET", "/v2/orders", {"product_ids": product_id, "states": "open,pending"}, auth=True)

    def place_order(self, body):
        return self._request("POST", "/v2/orders", body=body, auth=True, retry=False)

    def edit_order(self, body):
        return self._request("PUT", "/v2/orders", body=body, auth=True, retry=False)

    def cancel_order(self, order_id, product_id):
        return self._request("DELETE", "/v2/orders", body={"id": order_id, "product_id": product_id}, auth=True,
                             retry=False)

    def set_leverage(self, product_id, leverage):
        return self._request("POST", f"/v2/products/{product_id}/orders/leverage", body={"leverage": str(leverage)},
                             auth=True, retry=False)
