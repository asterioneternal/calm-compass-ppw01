from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_UP
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None


API_BASE = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg").rstrip("/")
WINDOW_START = datetime(2026, 12, 26, 23, 47, tzinfo=timezone.utc)
WINDOW_END = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
MAX_ORDER_EQUITY_PCT = 0.25
MIN_CANDIDATE_MID = 0.85
MAX_CANDIDATE_MID = 0.99
MAX_SPREAD = 0.03
MIN_LIQUIDITY = 5000
MIN_RECENT_CHANGE = -0.05
EXTREME_RECENT_CHANGE = -0.15
OPEN_ORDER_REPLACE_MOVE = 0.02
PREFERRED_DAYS = 30


@dataclass(frozen=True)
class Candidate:
    instrument: dict[str, Any]
    market: dict[str, Any]
    event_id: str
    symbol: str
    side: str
    bid: float
    ask: float
    mid: float
    spread: float
    liquidity: float
    recent_change: float
    ends_at: datetime | None
    days_to_end: float
    score: float


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def environment_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return min(max(value, minimum), maximum)


def environment_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return min(max(value, minimum), maximum)


class Logger:
    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, message: str) -> None:
        line = f"{utc_now().isoformat()} {message}"
        print(line, flush=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


class AtomicOrderCounter:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock_path = Path(str(path) + ".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write_atomic(0)

    def _read(self) -> int:
        try:
            return max(0, int(self.path.read_text(encoding="utf-8").strip() or "0"))
        except (OSError, ValueError):
            return 0

    def _write_atomic(self, value: int) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(f"{value}\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_name)

    def next(self) -> int:
        with self.lock_path.open("a+", encoding="utf-8") as lock_handle:
            if fcntl is not None:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            value = self._read() + 1
            self._write_atomic(value)
            if fcntl is not None:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            return value


class PredictedClient:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "X-API-Key": self.api_key,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        last_error: Exception | None = None
        for attempt in range(3):
            try:
                request = urllib.request.Request(url, data=body, headers=headers, method=method)
                with urllib.request.urlopen(request, timeout=30) as response:
                    response_body = response.read()
                return json.loads(response_body) if response_body else {}
            except urllib.error.HTTPError as error:
                last_error = error
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                last_error = error
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"predicted request failed: {method} {path}: {type(last_error).__name__}")

    def paginate(self, path: str, params: dict[str, Any], collection_keys: tuple[str, ...]) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        cursor: Any = None
        seen_cursors: set[str] = set()
        while True:
            request_params = dict(params)
            request_params["limit"] = 200
            if cursor is not None:
                request_params["next_cursor"] = cursor
            response = self.request("GET", path, request_params)
            page: list[Any] = []
            for key in collection_keys:
                value = response.get(key)
                if isinstance(value, list):
                    page.extend(value)
            records.extend(item for item in page if isinstance(item, dict))
            if response.get("has_more") is False:
                break
            cursor = response.get("next_cursor")
            if cursor is None or not str(cursor) or str(cursor) in seen_cursors:
                break
            seen_cursors.add(str(cursor))
        return records


class Bot:
    def __init__(self) -> None:
        self.state_dir = Path(os.environ.get("STATE_DIR", "/tmp/calm-compass-ahfx"))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.logger = Logger(self.state_dir / "bot.log")
        self.order_counter = AtomicOrderCounter(
            Path(os.environ.get("ORDER_COUNTER_FILE", str(self.state_dir / "order-counter")))
        )
        self.client = PredictedClient(API_BASE, os.environ.get("CT_API_KEY", ""))
        self.poll_seconds = environment_float("POLL_SECONDS", 600, 1, 86400)
        self.max_drawdown = environment_float("MAX_DD", 0.05, 0.001, 0.5)
        self.top_markets = environment_int("TOP_MARKETS", 18, 1, 100)
        self.per_market_pct = environment_float("PER_MARKET_PCT", 0.035, 0.001, 0.25)
        self.deploy_pct = environment_float("DEPLOY_PCT", 0.65, 0.01, 0.95)
        self.once = os.environ.get("ONCE", "") == "1"
        self.dry_run = os.environ.get("DRY_RUN", "") == "1" or os.environ.get("DRY_READ_ONLY", "") == "1"
        commit8 = os.environ.get("RACE_COMMIT8", "00000000")
        self.commit8 = commit8[:8] if commit8 else "00000000"
        self.state_path = self.state_dir / "state.json"
        self.positions_path = self.state_dir / "positions-snapshot.json"

    def log(self, message: str) -> None:
        self.logger.write(message)

    def read_state(self) -> dict[str, Any]:
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def write_state_atomic(self, state: dict[str, Any]) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=self.state_path.name + ".", suffix=".tmp", dir=self.state_path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(state, handle, sort_keys=True, default=str)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.state_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_name)

    def write_positions_snapshot(self, equity: float, cash: float, positions: list[dict[str, Any]]) -> None:
        snapshot = {
            "timestamp": utc_now().isoformat(),
            "equity": equity,
            "cash": cash,
            "positions": positions,
        }
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=self.positions_path.name + ".", suffix=".tmp", dir=self.positions_path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(snapshot, handle, sort_keys=True, default=str)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.positions_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_name)

    def get_account(self) -> dict[str, Any]:
        response = self.client.request("GET", "/v1/account")
        return response if isinstance(response, dict) else {}

    def get_positions(self) -> list[dict[str, Any]]:
        response = self.client.request("GET", "/v1/positions")
        if isinstance(response, list):
            return [item for item in response if isinstance(item, dict)]
        if isinstance(response, dict):
            for key in ("positions", "data"):
                value = response.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    def get_instruments(self) -> list[dict[str, Any]]:
        return self.client.paginate(
            "/v1/instruments",
            {"asset_class": "prediction", "resolution_status": "open"},
            ("items", "instruments", "data", "results"),
        )

    def get_market(self, symbol: str) -> dict[str, Any] | None:
        try:
            response = self.client.request("GET", f"/v1/assets/prediction/{urllib.parse.quote(symbol, safe='')}/market")
            return response if isinstance(response, dict) else None
        except RuntimeError as error:
            self.log(f"market fetch failed symbol={symbol} error={type(error).__name__}")
            return None

    def get_open_orders(self) -> list[dict[str, Any]]:
        try:
            response = self.client.paginate(
                "/v1/orders",
                {"status": "open"},
                ("orders", "data", "results"),
            )
        except RuntimeError as error:
            self.log(f"open order fetch failed error={type(error).__name__}")
            return []
        open_orders = []
        for order in response:
            state = order.get("status", order.get("state", "open"))
            if str(state).lower() in {"open", "working", "new", "accepted"}:
                open_orders.append(order)
        return open_orders

    @staticmethod
    def is_true(value: Any) -> bool:
        return value is True or str(value).lower() in {"1", "true", "yes"}

    @staticmethod
    def is_false(value: Any) -> bool:
        return value is False or str(value).lower() in {"0", "false", "no"}

    @staticmethod
    def number(value: Any, default: float = 0.0) -> float:
        if isinstance(value, bool) or value is None:
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def infer_side(symbol: str) -> str | None:
        normalized = symbol.upper()
        stem = normalized.partition(".")[0]
        if stem.endswith("_YES") or stem.endswith("YES"):
            return "YES"
        if stem.endswith("_NO") or stem.endswith("NO"):
            return "NO"
        return None

    @staticmethod
    def first_market_number(market: dict[str, Any], keys: tuple[str, ...], default: float) -> float:
        for key in keys:
            if key in market:
                try:
                    return float(market[key])
                except (TypeError, ValueError):
                    continue
        return default

    def market_view(self, instrument: dict[str, Any]) -> dict[str, Any] | None:
        symbol = instrument.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            return None
        market = self.get_market(symbol)
        if market is None:
            return None
        nested_market = market.get("market")
        if isinstance(nested_market, dict):
            merged = dict(nested_market)
            merged.update({key: value for key, value in market.items() if key != "market"})
            return merged
        return market

    def build_candidates(self, instruments: list[dict[str, Any]]) -> list[Candidate]:
        now = utc_now()
        candidates: list[Candidate] = []
        for instrument in instruments:
            symbol = instrument.get("symbol")
            event_id = instrument.get("event_id", instrument.get("eventId"))
            side = self.infer_side(symbol if isinstance(symbol, str) else "")
            if not isinstance(symbol, str) or not isinstance(event_id, (str, int)) or side is None:
                continue
            active = self.is_true(instrument.get("active", instrument.get("is_active", True))) or instrument.get("status") == "active"
            tradable = instrument.get("tradable", instrument.get("is_tradable", False))
            binary = self.is_true(instrument.get("binary", instrument.get("is_binary", False))) or instrument.get("instrument_type") == "binary"
            close_only = instrument.get("close_only", instrument.get("is_close_only", False))
            if not self.is_true(active) or not self.is_true(tradable) or not self.is_true(binary):
                continue
            if self.is_true(close_only):
                continue
            market = self.market_view(instrument)
            if market is None:
                continue
            bid = self.first_market_number(market, ("bid", "best_bid", "bid_price"), -1.0)
            ask = self.first_market_number(market, ("ask", "best_ask", "ask_price"), -1.0)
            liquidity = self.first_market_number(
                market,
                ("liquidity", "liquidity_count", "available_liquidity"),
                -1.0,
            )
            recent_change = self.first_market_number(
                market,
                ("change_24h", "change24h", "change_24_hours", "price_change_24h"),
                0.0,
            )
            if bid < 0 or ask <= 0 or liquidity < MIN_LIQUIDITY:
                continue
            if side == "NO":
                market_bid = bid
                bid = 1 - ask
                ask = 1 - market_bid
                recent_change = -recent_change
            mid = (bid + ask) / 2
            spread = ask - bid
            if not MIN_CANDIDATE_MID <= mid <= MAX_CANDIDATE_MID:
                continue
            if spread > MAX_SPREAD or recent_change < MIN_RECENT_CHANGE or recent_change < EXTREME_RECENT_CHANGE:
                continue
            ends_at_value = instrument.get("ends_at", instrument.get("end_at", instrument.get("close_at")))
            if ends_at_value is None:
                ends_at_value = market.get("ends_at", market.get("end_at", market.get("close_at")))
            ends_at = parse_datetime(ends_at_value)
            if ends_at is None or ends_at < now:
                continue
            days_to_end = max(0.0, (ends_at - now).total_seconds() / 86400)
            certainty = (mid - MIN_CANDIDATE_MID) / (MAX_CANDIDATE_MID - MIN_CANDIDATE_MID)
            tightness = max(0.0, (MAX_SPREAD - spread) / MAX_SPREAD)
            liquidity_score = min(1.0, math.log1p(max(0.0, liquidity)) / math.log1p(50000))
            time_score = max(0.0, 1.0 - days_to_end / PREFERRED_DAYS)
            stability = max(0.0, min(1.0, (recent_change - MIN_RECENT_CHANGE) / 0.15))
            score = 0.42 * certainty + 0.22 * tightness + 0.18 * liquidity_score + 0.14 * time_score + 0.04 * stability
            candidates.append(
                Candidate(
                    instrument=instrument,
                    market=market,
                    event_id=str(event_id),
                    symbol=symbol,
                    side=side,
                    bid=bid,
                    ask=ask,
                    mid=mid,
                    spread=spread,
                    liquidity=liquidity,
                    recent_change=recent_change,
                    ends_at=ends_at,
                    days_to_end=days_to_end,
                    score=score,
                )
            )

        by_event_side: dict[tuple[str, str], Candidate] = {}
        for candidate in candidates:
            key = (candidate.event_id, candidate.side)
            existing = by_event_side.get(key)
            if existing is None or (candidate.score, -candidate.days_to_end) > (existing.score, -existing.days_to_end):
                by_event_side[key] = candidate

        selected: list[Candidate] = []
        for event_id in sorted({key[0] for key in by_event_side}):
            event_candidates = [value for key, value in by_event_side.items() if key[0] == event_id]
            consensus = max(event_candidates, key=lambda candidate: (candidate.mid, candidate.score))
            selected.append(consensus)
        selected.sort(key=lambda candidate: (-candidate.score, candidate.days_to_end))
        return selected

    @staticmethod
    def position_quantity(positions: list[dict[str, Any]], symbol: str) -> float:
        for position in positions:
            if position.get("symbol") != symbol:
                continue
            for key in ("quantity", "qty", "size", "position"):
                if key in position:
                    return Bot.number(position[key])
        return 0.0

    @staticmethod
    def position_entry_price(positions: list[dict[str, Any]], symbol: str) -> float:
        for position in positions:
            if position.get("symbol") != symbol:
                continue
            for key in ("average_entry_price", "avg_entry_price", "average_price", "avg_price", "cost_basis_price"):
                if key in position:
                    return Bot.number(position[key])
        return 0.0

    @staticmethod
    def position_market_value(positions: list[dict[str, Any]], symbol: str) -> float:
        for position in positions:
            if position.get("symbol") != symbol:
                continue
            for key in ("market_value", "notional", "value"):
                if key in position:
                    return Bot.number(position[key])
            quantity = Bot.number(position.get("quantity", position.get("qty", position.get("size", 0))))
            for key in ("mark_price", "mark", "last_price", "price"):
                if key in position:
                    return quantity * Bot.number(position[key])
        return 0.0

    @staticmethod
    def quantity_increment(instrument: dict[str, Any]) -> float:
        for key in ("qty_increment", "quantity_increment", "increment"):
            value = Bot.number(instrument.get(key), 0.01)
            if value > 0:
                return value
        return 0.01

    @staticmethod
    def price_increment(instrument: dict[str, Any], market: dict[str, Any]) -> float:
        for source in (market, instrument):
            for key in ("price_increment", "price_tick_size", "tick_size"):
                value = Bot.number(source.get(key), 0.0)
                if value > 0:
                    return value
        return 0.001

    @staticmethod
    def minimum_quantity(instrument: dict[str, Any]) -> float:
        for key in ("min_qty", "minimum_quantity", "min_quantity"):
            value = Bot.number(instrument.get(key), 5.0)
            if value >= 0:
                return value
        return 5.0

    @staticmethod
    def round_quantity(quantity: float, increment: float) -> float:
        if increment <= 0:
            increment = 0.01
        return math.floor(quantity / increment + 1e-9) * increment

    @staticmethod
    def format_quantity(quantity: float) -> str:
        return f"{quantity:.2f}"

    @staticmethod
    def format_limit_price(price: float, increment: float) -> str:
        if increment <= 0:
            increment = 0.001
        quantized = Decimal(str(price)).quantize(Decimal(str(increment)), rounding=ROUND_UP)
        formatted = format(quantized, "f")
        if "." not in formatted:
            return f"{formatted}.00"
        whole_number, decimals = formatted.split(".", 1)
        decimals = decimals.rstrip("0")
        return f"{whole_number}.{decimals.ljust(2, '0')}"

    def open_order_map(self, open_orders: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for order in open_orders:
            symbol = order.get("symbol", order.get("instrument_symbol"))
            side = order.get("side", order.get("action"))
            if isinstance(symbol, str) and isinstance(side, str):
                result[(symbol, side.upper())] = order
        return result

    def cancel_order(self, order: dict[str, Any]) -> bool:
        order_id = order.get("id", order.get("order_id", order.get("client_order_id")))
        if order_id is None:
            return False
        if self.dry_run:
            self.log(f"DRY_RUN cancel order_id={order_id}")
            return True
        try:
            self.client.request("DELETE", f"/v1/orders/{urllib.parse.quote(str(order_id), safe='')}")
            return True
        except RuntimeError as error:
            self.log(f"cancel failed order_id={order_id} error={type(error).__name__}")
            return False

    def submit_order(
        self,
        candidate: Candidate,
        quantity: float,
        remaining_budget: float,
        equity: float,
    ) -> float:
        order_notional = quantity * candidate.ask
        if quantity <= 0 or order_notional <= 0:
            return 0.0
        if order_notional > remaining_budget:
            quantity = self.round_quantity(remaining_budget / candidate.ask, self.quantity_increment(candidate.instrument))
            order_notional = quantity * candidate.ask
        max_notional = equity * MAX_ORDER_EQUITY_PCT
        if order_notional > max_notional:
            quantity = self.round_quantity(max_notional / candidate.ask, self.quantity_increment(candidate.instrument))
            order_notional = quantity * candidate.ask
        if quantity < self.minimum_quantity(candidate.instrument) or order_notional <= 0:
            self.log(
                f"skip min_qty symbol={candidate.symbol} qty={quantity:.2f} "
                f"notional={order_notional:.2f} min_qty={self.minimum_quantity(candidate.instrument):.2f}"
            )
            return 0.0
        if order_notional > equity * MAX_ORDER_EQUITY_PCT:
            self.log(
                f"skip 25pct-hard-check symbol={candidate.symbol} "
                f"notional={order_notional:.2f} max={equity * MAX_ORDER_EQUITY_PCT:.2f}"
            )
            return 0.0

        payload = {
            "symbol": candidate.symbol,
            "side": "buy",
            "type": "limit",
            "asset_class": "prediction",
            "qty": self.format_quantity(quantity),
            "limit_price": self.format_limit_price(
                candidate.ask, self.price_increment(candidate.instrument, candidate.market)
            ),
            "time_in_force": "gtc",
            "client_order_id": f"mf1.{self.commit8}.{self.order_counter.next()}",
        }
        if self.dry_run:
            self.log(
                f"DRY_RUN would buy symbol={candidate.symbol} side={candidate.side} qty={quantity:.2f} "
                f"limit={candidate.ask:.2f} notional={order_notional:.2f} event_id={candidate.event_id}"
            )
            return order_notional
        try:
            self.client.request("POST", "/v1/orders", None, payload)
        except RuntimeError as error:
            self.log(f"order failed symbol={candidate.symbol} error={type(error).__name__}")
            return 0.0
        self.log(
            f"submitted buy symbol={candidate.symbol} side={candidate.side} qty={quantity:.2f} "
            f"limit={candidate.ask:.2f} notional={order_notional:.2f} client_order_id={payload['client_order_id']}"
        )
        return order_notional

    def tick(self) -> None:
        now = utc_now()
        if now < WINDOW_START or now > WINDOW_END:
            self.log("outside competition window; trading disabled")
            return
        try:
            account = self.get_account()
        except RuntimeError as error:
            self.log(f"account fetch failed error={type(error).__name__}")
            return
        positions = self.get_positions()
        cash_value = account.get("cash")
        if cash_value is None:
            cash_value = account.get("buying_power")
        cash = Bot.number(cash_value)
        marked_value = sum(Bot.number(position.get("market_value", 0.0)) for position in positions)
        equity = cash + marked_value
        if "equity" in account:
            account_equity = Bot.number(account.get("equity"), 0.0)
            if account_equity > 0:
                equity = account_equity
        state = self.read_state()
        previous_peak = Bot.number(state.get("peak_equity"), 0.0)
        peak_equity = max(previous_peak, equity)
        drawdown_pause = previous_peak > 0 and equity < previous_peak * (1 - self.max_drawdown)
        if drawdown_pause:
            self.log(
                f"drawdown pause equity={equity:.2f} peak={previous_peak:.2f} "
                f"max_dd={self.max_drawdown:.2%}"
            )
        self.write_positions_snapshot(equity, cash, positions)

        try:
            instruments = self.get_instruments()
        except RuntimeError as error:
            self.log(f"instrument fetch failed error={type(error).__name__}")
            self.write_state_atomic({"peak_equity": peak_equity, "last_tick": utc_now().isoformat()})
            return
        candidates = self.build_candidates(instruments)[: self.top_markets]
        self.log(f"ranked candidates={len(candidates)} instruments={len(instruments)}")

        if not drawdown_pause:
            open_orders = self.get_open_orders()
            open_by_contract = self.open_order_map(open_orders)
            current_deployed = sum(
                self.position_market_value(positions, str(position.get("symbol", "")))
                for position in positions
            )
            for order in open_orders:
                if str(order.get("side", order.get("action", ""))).upper() != "BUY":
                    continue
                order_quantity = self.number(
                    order.get("quantity", order.get("qty", order.get("size", 0)))
                )
                order_price = self.number(order.get("limit_price", order.get("price")), 0.0)
                current_deployed += order_quantity * order_price
            deploy_budget = max(0.0, equity * self.deploy_pct - current_deployed)
            for candidate in candidates:
                if deploy_budget <= 0:
                    break
                existing_order = open_by_contract.get((candidate.symbol, "BUY"))
                if existing_order is not None:
                    existing_price = Bot.number(existing_order.get("limit_price", existing_order.get("price")), -1.0)
                    if existing_price < 0 or abs(candidate.ask - existing_price) <= OPEN_ORDER_REPLACE_MOVE:
                        self.log(f"skip open-order symbol={candidate.symbol} price={existing_price:.2f}")
                        continue
                    if not self.cancel_order(existing_order):
                        continue

                quantity = self.position_quantity(positions, candidate.symbol)
                entry_price = self.position_entry_price(positions, candidate.symbol)
                held_notional = self.position_market_value(positions, candidate.symbol)
                target_notional = min(equity * self.per_market_pct, deploy_budget + held_notional)
                target_notional = min(target_notional, equity * self.per_market_pct)
                target_notional = min(target_notional, equity * self.deploy_pct)
                if target_notional <= held_notional:
                    self.log(f"skip target-reached symbol={candidate.symbol}")
                    continue
                price_rose = candidate.ask > entry_price if entry_price > 0 else quantity <= 0
                if not price_rose:
                    self.log(f"skip price-not-risen symbol={candidate.symbol}")
                    continue
                increment = self.quantity_increment(candidate.instrument)
                add_quantity = self.round_quantity((target_notional - held_notional) / candidate.ask, increment)
                spent = self.submit_order(candidate, add_quantity, deploy_budget, equity)
                if spent > 0:
                    deploy_budget = max(0.0, deploy_budget - spent)

        self.write_state_atomic(
            {
                "peak_equity": peak_equity,
                "last_tick": utc_now().isoformat(),
                "drawdown_pause": drawdown_pause,
            }
        )

    def run(self) -> None:
        self.log(f"starting predicted-predictions-week-01 bot: commit8={self.commit8} handle=calm-compass-ahfx")
        if self.dry_run:
            self.log("DRY_RUN enabled: all order mutations are logged and suppressed")
        while True:
            try:
                self.tick()
            except Exception as error:
                self.log(f"tick failed error={type(error).__name__}: {error}")
            if self.once:
                break
            try:
                time.sleep(self.poll_seconds)
            except KeyboardInterrupt:
                break


def main() -> int:
    Bot().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
