"""PrimeXBT PXTrader 2.0 Trade API broker.

Mirrors the parts of ExnessBroker the bot's engines use, so a client account stored
with metaapi_account_id = "pxt:<account id>" runs through the same trade flow.

Sizes: the bot thinks in MT5 lots. PrimeXBT orders are sized in the instrument's base
currency (forex: units, gold: ounces, BTC: coins), so lots are multiplied by a contract
size (PXT_CONTRACT below) and then snapped to the instrument's minQty / qtyStep.

Trading is OFF unless env PXT_TRADING=1. Reads (account, positions) always work.
"""
import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN

import requests

PXT_BASE = "https://api.primexbt.com"

# canonical bot pair name -> PrimeXBT symbol
PXT_SYMBOLS = {
    "XAUUSD": "XAU/USD", "XAUUSD247": "XAU/USD.24", "XAGUSD": "XAG/USD", "USOIL": "CRUDE",
    "BTCUSD": "BTC/USD", "GBPJPY": "GBP/JPY", "EURJPY": "EUR/JPY", "USDJPY": "USD/JPY",
    "GBPUSD": "GBP/USD", "EURUSD": "EUR/USD", "AUDUSD": "AUD/USD", "USDCAD": "USD/CAD",
    "USDCHF": "USD/CHF", "NZDUSD": "NZD/USD",
    # 31 Dec 2026 (Henry): confirmed on PrimeXBT (market list read from the owner's demo account): US30, USTEC, ETH/USD
    "US30": "US30", "NAS100": "USTEC", "ETHUSD": "ETH/USD",
}
# MT5 lots -> PrimeXBT base units (override with env PXT_CONTRACT_JSON='{"CRUDE":1000}')
PXT_CONTRACT = {"XAU/USD": 100, "XAU/USD.24": 100, "XAG/USD": 5000, "CRUDE": 1000, "BTC/USD": 1,
               "US30": 1, "USTEC": 1, "ETH/USD": 1}
FOREX_CONTRACT = 100000
# 31 Dec 2026 (Henry): same smallest trade size as Exness on these markets (Exness's own minimum): US30 / US Tech 0.05, Ethereum 0.1. Smaller account lots are raised to this; bigger ones are kept.
PXT_MIN_LOTS = {"US30": 0.05, "USTEC": 0.05, "ETH/USD": 0.1}


def trading_enabled():
    return os.environ.get("PXT_TRADING", "") == "1"


def _contract(symbol):
    try:
        extra = json.loads(os.environ.get("PXT_CONTRACT_JSON", "") or "{}")
    except Exception:
        extra = {}
    if symbol in extra:
        return float(extra[symbol])
    return float(PXT_CONTRACT.get(symbol, FOREX_CONTRACT))


class PXTBroker:
    TRANSIENT = (429, 500, 502, 503, 504)

    def __init__(self, key_id, secret_b64, account_id):
        from cryptography.hazmat.primitives.serialization import load_der_private_key
        self.key_id = key_id
        self.account_id = str(account_id)
        self._priv = load_der_private_key(base64.b64decode(secret_b64), password=None)
        self._settings = None
        self._lock = threading.Lock()

    # -- transport ---------------------------------------------------------
    def _call(self, method, path, body=None, timeout=20):
        payload = json.dumps(body, separators=(",", ":")).encode() if body is not None else b""
        ts = str(int(time.time() * 1000))
        msg = "\n".join([method, path, "", ts, hashlib.sha256(payload).hexdigest()]).encode()
        headers = {"X-API-KEY": self.key_id, "X-API-TIMESTAMP": ts,
                   "X-API-SIGNATURE": base64.b64encode(self._priv.sign(msg)).decode()}
        if payload:
            headers["Content-Type"] = "application/json"
        r = requests.request(method, PXT_BASE + path, data=payload or None, headers=headers, timeout=timeout)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {"raw": r.text[:300]}

    def _read(self, method, path, body=None):
        code, data = self._call(method, path, body)
        if code in (401, 403):
            raise RuntimeError(f"AUTH_INVALID_API_KEY PrimeXBT HTTP {code}")
        if code != 200:
            raise RuntimeError(f"PrimeXBT HTTP {code}: {str(data)[:160]}")
        return data

    # -- reference data ----------------------------------------------------
    def snapshot(self):
        return self._read("GET", "/v3/trading/metrics")

    def settings(self):
        if self._settings is None:
            d = self._read("POST", "/v3/trading/settings", {})
            self._settings = {s["symbol"]: s for s in d.get("symbols", [])}
        return self._settings

    def instrument_names(self):
        return list(self.settings().keys())

    def resolve_symbol_map(self, pair_names, known_suffixes=()):
        have = self.settings()
        out = {}
        for base in pair_names:
            s = PXT_SYMBOLS.get(str(base).upper())
            if s and s in have:
                out[base] = s
        return out

    def quantize_volume(self, symbol, lots):
        """MT5 lots -> PrimeXBT qty (snapped to minQty/qtyStep)."""
        c = self.settings().get(symbol) or {}
        vmin = Decimal(str(c.get("minQty") or "0.01"))
        vmax = Decimal(str(c.get("maxQty") or "1000000"))
        step = Decimal(str(c.get("qtyStep") or c.get("minQty") or "0.01"))
        if step <= 0:
            step = vmin
        lots = max(float(lots), PXT_MIN_LOTS.get(symbol, 0.0))
        v = Decimal(str(lots)) * Decimal(str(_contract(symbol)))
        v = max(vmin, min(vmax, v))
        n = ((v - vmin) / step).to_integral_value(rounding=ROUND_DOWN)
        v = vmin + n * step
        return v

    # -- account -----------------------------------------------------------
    def account_info(self):
        m = self.snapshot()
        def f(k):
            try:
                return float(m.get(k))
            except (TypeError, ValueError):
                return None
        return {"balance": f("balance"), "equity": f("equity"), "margin": f("usedMargin")}

    @staticmethod
    def _iso(t):
        if t is None:
            return None
        if isinstance(t, (int, float)):
            return datetime.fromtimestamp(t / 1000 if t > 1e11 else t, tz=timezone.utc).isoformat()
        return str(t)

    def _positions_raw(self):
        return self._read("GET", "/v3/trading/positions").get("positions") or []

    def positions_metaapi(self):
        out = []
        for p in self._positions_raw():
            sym = p.get("symbol")
            buy = str(p.get("side")).upper() == "BUY"
            qty = float(p.get("qty") or 0)
            lots = qty / _contract(sym)
            opn = float(p.get("openPrice") or 0)
            cur = p.get("currentPrice")
            out.append({
                "id": str(p.get("id")), "symbol": sym,
                "type": "POSITION_TYPE_BUY" if buy else "POSITION_TYPE_SELL",
                "volume": lots, "openPrice": opn,
                "currentPrice": float(cur) if cur is not None else opn,
                "profit": float(p.get("upl") or 0),
                "stopLoss": float(p["stopLossPrice"]) if p.get("stopLossPrice") else None,
                "takeProfit": float(p["takeProfitPrice"]) if p.get("takeProfitPrice") else None,
                "time": self._iso(p.get("openTime")), "comment": "",
            })
        return out

    # -- trading -----------------------------------------------------------
    def quote(self, symbol, side, qty):
        """PrimeXBT's own live price for a market order (no order is placed)."""
        code, imp = self._call("POST", "/v3/trading/orders/market/impact",
                               {"symbol": symbol, "side": side, "qty": float(qty)})
        if code == 200 and isinstance(imp, dict) and imp.get("price") is not None:
            return float(imp["price"])
        return None

    def place_trade(self, symbol, direction, volume, stop_loss, take_profit, comment="Nexora AI", ref_price=None):
        """Returns (position_id_or_None, detail). A retry first checks whether the
        first attempt already opened a position, so a retry can never double up.

        ref_price: the price the signal was built on (the Exness feed). PrimeXBT's own
        price can differ (e.g. oil), so the stop/target are moved by that same difference.
        Their distances from the entry stay exactly what the signal set, and they can no
        longer land on the wrong side of PrimeXBT's market and close the trade at once."""
        if not trading_enabled():
            return None, "PrimeXBT trading is not switched on"
        have = self.settings().get(symbol)
        if not have:
            return None, f"{symbol} is not available on this PrimeXBT account"
        qty = self.quantize_volume(symbol, volume)
        scale = int(have.get("priceScale") or 5)
        buy = str(direction).upper() == "BUY"
        side = "BUY" if buy else "SELL"
        before = {str(p.get("id")) for p in self._positions_raw()}
        px = None
        try:
            px = self.quote(symbol, side, qty)
        except Exception:
            px = None
        if px and ref_price:
            off = px - float(ref_price)
            if abs(off) > 0.05 * px:
                return None, f"PrimeXBT price {px} is too far from the signal price {ref_price}; trade not opened"
            print(f"[PXT] {symbol} {side}: PrimeXBT {px} vs Exness {ref_price} (gap {off:+.3f}); "
                  f"SL {stop_loss} -> {float(stop_loss) + off if stop_loss else None}, "
                  f"TP {take_profit} -> {float(take_profit) + off if take_profit else None}")
            if stop_loss:
                stop_loss = float(stop_loss) + off
            if take_profit:
                take_profit = float(take_profit) + off
        if px:
            bad = (stop_loss and ((buy and float(stop_loss) >= px) or (not buy and float(stop_loss) <= px))) or \
                  (take_profit and ((buy and float(take_profit) <= px) or (not buy and float(take_profit) >= px)))
            if bad:
                return None, f"stop/target on the wrong side of PrimeXBT price {px}; trade not opened"
        body = {"symbol": symbol, "side": side, "qty": float(qty),
                "clientOrderId": ("nx" + hashlib.md5(f"{symbol}{side}{time.time()}".encode()).hexdigest())[:30]}
        if stop_loss:
            body["stopLoss"] = round(float(stop_loss), scale)
        if take_profit:
            body["takeProfit"] = round(float(take_profit), scale)
        order_id = None
        for attempt in range(3):
            code, ack = self._call("POST", "/v3/trading/orders/market/place", body)
            if code == 200 and isinstance(ack, dict) and ack.get("orderId"):
                order_id = ack["orderId"]
                break
            if code in self.TRANSIENT and attempt < 2:
                time.sleep(2 * (attempt + 1))
                new = [p for p in self._positions_raw()
                       if str(p.get("id")) not in before and p.get("symbol") == symbol
                       and str(p.get("side")).upper() == side]
                if new:
                    return str(new[-1]["id"]), "ok"
                continue
            return None, f"PrimeXBT rejected the order (HTTP {code}): {str(ack)[:200]}"
        for _ in range(12):
            time.sleep(0.7)
            new = [p for p in self._positions_raw()
                   if str(p.get("id")) not in before and p.get("symbol") == symbol
                   and str(p.get("side")).upper() == side]
            if new:
                return str(new[-1]["id"]), "ok"
        return None, f"PrimeXBT accepted order {order_id} but no position appeared"

    def close_one(self, position_id):
        code, ack = self._call("POST", "/v3/trading/positions/id/close", {"positionId": int(position_id)})
        return code == 200 and bool(ack.get("accepted")), f"HTTP {code} {str(ack)[:160]}"

    def close_symbol(self, symbol):
        ok_all, detail = True, "no positions"
        for p in self._positions_raw():
            if str(p.get("symbol")).upper() == str(symbol).upper():
                ok, d = self.close_one(p["id"])
                ok_all, detail = ok_all and ok, d
        return ok_all, detail

    def set_sltp(self, position_id, stop_loss=None, take_profit=None):
        pos = next((p for p in self._positions_raw() if str(p.get("id")) == str(position_id)), None)
        if not pos:
            return False, "position not found"
        scale = int((self.settings().get(pos["symbol"]) or {}).get("priceScale") or 5)
        ok_all, detail = True, "nothing to change"
        for typ, price in (("STOP_LOSS", stop_loss), ("TAKE_PROFIT", take_profit)):
            if price is None:
                continue
            code, ack = self._call("POST", "/v3/trading/positions/id/protective-order/set",
                                   {"positionId": int(position_id), "type": typ, "price": round(float(price), scale)})
            ok = code == 200 and bool(ack.get("accepted"))
            ok_all, detail = ok_all and ok, f"HTTP {code} {str(ack)[:160]}"
        return ok_all, detail

    def trade_action(self, payload):
        t = payload.get("actionType")
        if t == "POSITION_MODIFY":
            return self.set_sltp(payload.get("positionId"), payload.get("stopLoss"), payload.get("takeProfit"))
        if t == "POSITION_CLOSE_ID":
            return self.close_one(payload.get("positionId"))
        if t == "POSITIONS_CLOSE_SYMBOL":
            return self.close_symbol(payload.get("symbol"))
        return False, f"unsupported action {t}"

    def fills(self, from_ms=None, to_ms=None, symbol=None, page=100, max_rows=5000):
        """Read-only: executed fills (size, price, fee, realised P&L) from POST /v3/trading/report/fills, newest range first-paged."""
        out, off = [], 0
        while off < max_rows:
            body = {"limit": page, "offset": off}
            if from_ms is not None:
                body["from"] = int(from_ms)
            if to_ms is not None:
                body["to"] = int(to_ms)
            if symbol:
                body["symbol"] = symbol
            d = self._read("POST", "/v3/trading/report/fills", body)
            rows = d.get("fills") or []
            out += rows
            if len(rows) < page or off + page >= int(d.get("total") or 0):
                break
            off += page
            time.sleep(0.2)
        return out

    def order_history(self, from_ms=None, to_ms=None, page=100, max_rows=3000):
        """Read-only: finished orders (executed price, realised P&L, fee, position id) from POST /v3/trading/report/orders."""
        out, off = [], 0
        while off < max_rows:
            body = {"limit": page, "offset": off}
            if from_ms is not None:
                body["from"] = int(from_ms)
            if to_ms is not None:
                body["to"] = int(to_ms)
            d = self._read("POST", "/v3/trading/report/orders", body)
            rows = d.get("orders") or []
            out += rows
            if len(rows) < page or off + page >= int(d.get("total") or 0):
                break
            off += page
            time.sleep(0.2)
        return out

    def closed_position_profit(self, position_id):
        return None  # fills report not wired yet; callers treat None as unknown
