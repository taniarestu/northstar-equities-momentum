#!/usr/bin/env python3
"""Northstar Equities Momentum - live bot for predicted-stocks-week-01.

Runs on the owner's machine against https://api.predicted.gg during
regular NYSE sessions. Python 3.13 standard library only; no external
quote feed is used (the venue returns no quotes), so the morning trend
direction is read from the bot's own probe positions on the venue.

Strategy, per session:
  1. Probe at 09:35 ET: buy $2,000 TQQQ and $2,000 SQQQ, wait 15
     minutes, then compare unrealized PnL per position. The winning
     side is the morning trend direction.
  2. Close the losing probe and pyramid the winning side up to a
     gross exposure of GROSS_PCT percent of equity (default 165),
     spread over TQQQ+SOXL+UPRO (long) or SQQQ+SOXS+SPXU (inverse),
     in tranches of at most $24,000 per order.
  3. Daily profit lock at +2.5% of day-start equity: close
     everything and stop for the day. Trailing exit: once the
     intraday peak reaches +1.5%, a 0.7 percentage-point giveback
     closes everything. Hard stop at -2.0%: close everything, stop.
  4. Flat by 15:50 ET every day; no overnight leveraged-ETF decay.

Every race order is asset_class "stock", a market order with
time_in_force "day", sized by notional (decimal string) when opening
and by exact held qty when closing, and tagged
client_order_id = mf1.<commit8>.<n> with a persistent monotonic
counter. client_order_id is the venue's idempotency key, so retries
of the same order always reuse the same id and body.

The API key comes from CT_API_KEY / PREDICTED_API_KEY, or from the
JSON file named by PREDICTED_KEY_FILE (default
~/.private/predicted-stocks.json), reading a generic key field from
it. The key is never printed or logged.

Modes:
  COMMIT8=<commit8> python3 bot.py     live trading session
  python3 bot.py --dry-run             print the plan, no network
  python3 bot.py --selftest            offline logic tests
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_URL = "https://api.predicted.gg"
ET = ZoneInfo("America/New_York")

LONG_SYMBOLS = ["TQQQ", "SOXL", "UPRO"]
INVERSE_SYMBOLS = ["SQQQ", "SOXS", "SPXU"]
PROBE_LONG = "TQQQ"
PROBE_INVERSE = "SQQQ"

DEFAULT_STATE_FILE = "~/.private/northstar-state.json"
DEFAULT_LOG_FILE = "~/.private/northstar.log"
DEFAULT_KILL_FILE = "~/.private/northstar.kill"
DEFAULT_KEY_FILE = "~/.private/predicted-stocks.json"


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------

def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return float(default)
    return float(raw)


class Config:
    def __init__(self, args):
        self.commit8 = (args.commit8 or os.environ.get("COMMIT8") or "").strip().lower()
        self.gross_pct = _env_float("GROSS_PCT", 165.0)
        if args.gross_pct is not None:
            self.gross_pct = float(args.gross_pct)
        self.probe_notional = _env_float("PROBE_NOTIONAL", 2000.0)
        self.probe_wait_min = _env_float("PROBE_WAIT_MIN", 15.0)
        self.max_tranche = _env_float("MAX_TRANCHE", 24000.0)
        self.lock_pct = _env_float("LOCK_PCT", 2.5)
        self.trail_trigger_pct = _env_float("TRAIL_TRIGGER_PCT", 1.5)
        self.trail_giveback_pp = _env_float("TRAIL_GIVEBACK_PP", 0.7)
        self.hard_stop_pct = _env_float("HARD_STOP_PCT", 2.0)
        self.probe_time = _parse_hhmm(os.environ.get("PROBE_TIME", "09:35"))
        self.flat_time = _parse_hhmm(os.environ.get("FLAT_TIME", "15:50"))
        self.state_file = Path(
            os.path.expanduser(
                args.state_file
                or os.environ.get("NORTHSTAR_STATE_FILE", DEFAULT_STATE_FILE)
            )
        )
        self.log_file = Path(
            os.path.expanduser(
                args.log_file or os.environ.get("NORTHSTAR_LOG_FILE", DEFAULT_LOG_FILE)
            )
        )
        self.kill_file = Path(
            os.path.expanduser(
                args.kill_file
                or os.environ.get("NORTHSTAR_KILL_FILE", DEFAULT_KILL_FILE)
            )
        )


def _parse_hhmm(raw):
    hh, mm = raw.strip().split(":")
    return dtime(int(hh), int(mm))


# ----------------------------------------------------------------------
# Pure strategy helpers (covered by --selftest)
# ----------------------------------------------------------------------

def decide_exit(pct, peak_pct, cfg):
    """Return the exit reason for the day, or None to keep holding.

    pct and peak_pct are percent of day-start equity.
    """
    if pct >= cfg.lock_pct:
        return "profit_lock"
    if pct <= -cfg.hard_stop_pct:
        return "hard_stop"
    if peak_pct >= cfg.trail_trigger_pct and (peak_pct - pct) >= cfg.trail_giveback_pp:
        return "trailing"
    return None


def chunk_amount(amount, max_tranche):
    """Split amount into chunks of at most max_tranche, remainder last."""
    chunks = []
    remaining = round(float(amount), 2)
    while remaining > 0.005:
        take = min(remaining, float(max_tranche))
        chunks.append(round(take, 2))
        remaining = round(remaining - take, 2)
    return chunks


def allocation_plan(symbols, existing, target_gross, max_tranche):
    """Orders needed to reach target_gross, spread evenly per symbol.

    existing maps symbol -> current gross dollars held. Returns a list
    of (symbol, notional) with every notional <= max_tranche.
    """
    if not symbols or target_gross <= 0:
        return []
    per_symbol = target_gross / len(symbols)
    plan = []
    for symbol in symbols:
        need = per_symbol - float(existing.get(symbol, 0.0))
        if need < 100.0:
            continue
        for notional in chunk_amount(need, max_tranche):
            if notional >= 1.0:
                plan.append((symbol, notional))
    return plan


def fmt_decimal(value):
    """Format a number as the venue's decimal string."""
    text = f"{float(value):.2f}"
    return text


def fmt_qty(raw):
    """Absolute qty as a decimal string, preserving venue precision."""
    text = str(raw).strip()
    if text.startswith("-"):
        text = text[1:]
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?", text):
        return text
    return f"{abs(float(raw)):.8f}".rstrip("0").rstrip(".")


def parse_retry_after(value, default=5.0):
    if value is None:
        return default
    try:
        return max(0.0, min(300.0, float(value)))
    except (TypeError, ValueError):
        return default


def extract_key(obj):
    """Find an API key in a parsed JSON object by generic field name."""
    preferred = ("api_key", "apikey", "key", "token", "access_token", "secret")
    if isinstance(obj, dict):
        for name in preferred:
            value = obj.get(name)
            if isinstance(value, str) and len(value) >= 16:
                return value
        for key_name, value in obj.items():
            lowered = str(key_name).lower()
            if isinstance(value, str) and len(value) >= 16 and any(
                token in lowered for token in ("key", "token", "secret")
            ):
                return value
        for value in obj.values():
            found = extract_key(value)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = extract_key(value)
            if found:
                return found
    return None


def load_api_key():
    for name in ("CT_API_KEY", "PREDICTED_API_KEY"):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    key_file = Path(
        os.path.expanduser(os.environ.get("PREDICTED_KEY_FILE", DEFAULT_KEY_FILE))
    )
    if key_file.is_file():
        with open(key_file, "r", encoding="utf-8") as fh:
            return extract_key(json.load(fh))
    return None


def make_tag(commit8, n):
    return f"mf1.{commit8}.{n}"


# ----------------------------------------------------------------------
# Persistent state (counter, day anchors) outside the repo
# ----------------------------------------------------------------------

class State:
    def __init__(self, path):
        self.path = Path(path)
        self.data = {}
        if self.path.is_file():
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    self.data = loaded
            except (OSError, ValueError):
                self.data = {}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def next_counter(self, commit8):
        counters = self.data.setdefault("counters", {})
        n = int(counters.get(commit8, 0)) + 1
        counters[commit8] = n
        # Persist before the order is sent: a crash can waste a number
        # but can never reuse one for a different order.
        self.save()
        return n

    def get(self, name, default=None):
        return self.data.get(name, default)

    def set(self, name, value):
        self.data[name] = value
        self.save()


# ----------------------------------------------------------------------
# predicted.gg API client
# ----------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, code, reason, message):
        super().__init__(f"HTTP {status} {code} {reason}: {message}")
        self.status = status
        self.code = code or ""
        self.reason = reason or ""
        self.message = message or ""


class Client:
    def __init__(self, api_key, log):
        self.api_key = api_key
        self.log = log

    def request(self, method, path, body=None, wait_budget=1800.0):
        """One API call with idempotent retries.

        429/503 honor Retry-After. A session_closed refusal waits a
        minute between tries instead of spamming the venue; the same
        body (hence the same client_order_id) is resent, which the
        venue treats idempotently. Network errors retry the same way.
        """
        deadline = time.monotonic() + wait_budget
        backoff = 2.0
        while True:
            payload = None
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            }
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                BASE_URL + path, data=payload, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as err:
                raw = err.read()
                code, reason, message = "", "", ""
                try:
                    parsed = json.loads(raw) if raw else {}
                    code = str(parsed.get("code", ""))
                    message = str(parsed.get("message", ""))
                    details = parsed.get("details") or {}
                    if isinstance(details, dict):
                        reason = str(details.get("reason", ""))
                except ValueError:
                    message = raw[:200].decode("utf-8", "replace")
                retry_after = parse_retry_after(err.headers.get("Retry-After"))
                if err.code in (429, 503):
                    wait = max(retry_after, backoff)
                elif code == "session_closed" or reason == "session_closed":
                    wait = 60.0
                else:
                    raise ApiError(err.code, code, reason, message)
                if time.monotonic() + wait > deadline:
                    raise ApiError(err.code, code, reason, message)
                self.log(
                    f"{method} {path} -> {err.code} {code or reason}; "
                    f"waiting {wait:.0f}s before retry"
                )
                time.sleep(wait)
                backoff = min(60.0, backoff * 2)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                if time.monotonic() + backoff > deadline:
                    raise ApiError(0, "network", "", str(err))
                self.log(f"{method} {path} network error; retry in {backoff:.0f}s")
                time.sleep(backoff)
                backoff = min(60.0, backoff * 2)

    def account(self):
        return self.request("GET", "/v1/account", wait_budget=600.0)

    def positions(self):
        data = self.request("GET", "/v1/positions", wait_budget=600.0)
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    def place_order(self, body):
        data = self.request("POST", "/v1/orders", body=body, wait_budget=2700.0)
        if isinstance(data, dict) and isinstance(data.get("order"), dict):
            return data["order"]
        return data if isinstance(data, dict) else {}


def _to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def position_gross(pos):
    market_value = pos.get("market_value")
    if market_value is not None:
        return abs(_to_float(market_value))
    return abs(_to_float(pos.get("qty")) * _to_float(pos.get("mark_price")))


# ----------------------------------------------------------------------
# The bot
# ----------------------------------------------------------------------

class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.state = State(cfg.state_file)
        self.client = None
        self.day_start_equity = None
        self.peak_pct = 0.0
        self._last_equity_log = 0.0
        cfg.log_file.parent.mkdir(parents=True, exist_ok=True)

    def log(self, message):
        stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
        line = f"[{stamp}] {message}"
        print(line, flush=True)
        try:
            with open(self.cfg.log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    # -- order placement ------------------------------------------------

    def _next_tag(self):
        return make_tag(self.cfg.commit8, self.state.next_counter(self.cfg.commit8))

    def buy_notional(self, symbol, notional):
        body = {
            "client_order_id": self._next_tag(),
            "symbol": symbol,
            "asset_class": "stock",
            "side": "buy",
            "type": "market",
            "time_in_force": "day",
            "notional": fmt_decimal(notional),
            "position_effect": "open",
        }
        order = self.client.place_order(body)
        self.log(
            f"buy {symbol} notional ${notional:,.2f} tag {body['client_order_id']} "
            f"status {order.get('status')} filled_qty {order.get('filled_qty')}"
        )
        return order

    def close_position(self, pos):
        qty = _to_float(pos.get("qty"))
        if qty == 0:
            return None
        body = {
            "client_order_id": self._next_tag(),
            "symbol": pos.get("symbol"),
            "asset_class": "stock",
            "side": "sell" if qty > 0 else "buy",
            "type": "market",
            "time_in_force": "day",
            "qty": fmt_qty(pos.get("qty")),
            "position_effect": "close",
        }
        order = self.client.place_order(body)
        self.log(
            f"close {pos.get('symbol')} qty {body['qty']} tag "
            f"{body['client_order_id']} status {order.get('status')} "
            f"filled_qty {order.get('filled_qty')}"
        )
        return order

    # -- account / risk monitoring --------------------------------------

    def equity(self):
        return _to_float(self.client.account().get("equity"))

    def check_exit(self, force_log=False):
        """Log equity (at most once a minute) and evaluate exit rules."""
        equity = self.equity()
        if not self.day_start_equity:
            self.day_start_equity = equity
        pct = (equity / self.day_start_equity - 1.0) * 100.0
        if pct > self.peak_pct:
            self.peak_pct = pct
            self.state.set("peak_pct", round(self.peak_pct, 6))
        now = time.monotonic()
        if force_log or now - self._last_equity_log >= 55.0:
            self._last_equity_log = now
            self.log(
                f"equity ${equity:,.2f} day {pct:+.3f}% peak {self.peak_pct:+.3f}%"
            )
        if self.cfg.kill_file.exists():
            return "kill_switch"
        return decide_exit(pct, self.peak_pct, self.cfg)

    def wait_seconds(self, seconds, monitor=True):
        """Sleep in slices, checking exits each minute. Returns a
        reason string if an exit rule fired while waiting."""
        end = time.monotonic() + max(0.0, seconds)
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(30.0, remaining))
            if monitor and time.monotonic() < end:
                reason = self.check_exit()
                if reason:
                    return reason

    def wait_until_et(self, target_time, monitor=False):
        now = datetime.now(ET)
        target = datetime.combine(now.date(), target_time, tzinfo=ET)
        seconds = (target - now).total_seconds()
        if seconds > 0:
            self.log(f"waiting until {target_time.strftime('%H:%M')} ET")
            return self.wait_seconds(seconds, monitor=monitor)
        return None

    # -- flattening -------------------------------------------------------

    def flatten(self, reason):
        self.log(f"flattening all stock positions ({reason})")
        for round_no in range(1, 4):
            positions = [
                p
                for p in self.client.positions()
                if p.get("asset_class") == "stock" and _to_float(p.get("qty")) != 0
            ]
            if not positions:
                self.log("flat: no stock positions")
                break
            for pos in positions:
                try:
                    self.close_position(pos)
                except ApiError as err:
                    self.log(f"close {pos.get('symbol')} refused: {err}")
            # Give fills time to land before deciding a retry is needed.
            self.wait_seconds(45.0, monitor=False)
        else:
            remaining = [
                p.get("symbol")
                for p in self.client.positions()
                if p.get("asset_class") == "stock" and _to_float(p.get("qty")) != 0
            ]
            if remaining:
                self.log(f"WARNING still holding after flatten: {remaining}")
        equity = self.equity()
        pct = (
            (equity / self.day_start_equity - 1.0) * 100.0
            if self.day_start_equity
            else 0.0
        )
        self.log(f"day done ({reason}): equity ${equity:,.2f} day {pct:+.3f}%")
        self.state.set("phase", "done")
        self.state.set("done_date", datetime.now(ET).date().isoformat())

    # -- strategy phases --------------------------------------------------

    def ensure_probe(self):
        """Place any missing probe leg; return {symbol: position}."""
        for attempt in range(2):
            positions = {p.get("symbol"): p for p in self.client.positions()}
            missing = [
                s
                for s in (PROBE_LONG, PROBE_INVERSE)
                if s not in positions or _to_float(positions[s].get("qty")) == 0
            ]
            if not missing:
                return positions
            for symbol in missing:
                try:
                    self.buy_notional(symbol, self.cfg.probe_notional)
                except ApiError as err:
                    self.log(f"probe {symbol} refused: {err}")
            self.wait_seconds(30.0, monitor=False)
        return {p.get("symbol"): p for p in self.client.positions()}

    def run_probe_and_pyramid(self):
        cfg = self.cfg
        self.state.set("phase", "probe")
        if not self.state.get("probe_at"):
            self.state.set("probe_at", datetime.now(ET).isoformat())
        positions = self.ensure_probe()
        probe_at = datetime.fromisoformat(self.state.get("probe_at"))
        decide_at = probe_at + timedelta(minutes=cfg.probe_wait_min)
        wait = (decide_at - datetime.now(ET)).total_seconds()
        if wait > 0:
            self.log(f"probe placed; reading direction in {wait / 60.0:.1f} min")
            reason = self.wait_seconds(wait, monitor=True)
            if reason:
                self.flatten(reason)
                return False

        positions = {p.get("symbol"): p for p in self.client.positions()}
        long_pnl = _to_float((positions.get(PROBE_LONG) or {}).get("unrealized_pnl"))
        inverse_pnl = _to_float(
            (positions.get(PROBE_INVERSE) or {}).get("unrealized_pnl")
        )
        long_wins = long_pnl >= inverse_pnl
        symbols = LONG_SYMBOLS if long_wins else INVERSE_SYMBOLS
        loser = PROBE_INVERSE if long_wins else PROBE_LONG
        self.log(
            f"probe PnL {PROBE_LONG} {long_pnl:+.2f} vs {PROBE_INVERSE} "
            f"{inverse_pnl:+.2f} -> {'long' if long_wins else 'inverse'} {symbols}"
        )
        self.state.set("direction", "long" if long_wins else "inverse")
        self.state.set("phase", "pyramid")

        if loser in positions and _to_float(positions[loser].get("qty")) != 0:
            try:
                self.close_position(positions[loser])
            except ApiError as err:
                self.log(f"close losing probe {loser} refused: {err}")
            self.wait_seconds(20.0, monitor=False)

        equity = self.equity()
        target_gross = equity * cfg.gross_pct / 100.0
        self.log(
            f"pyramid target gross ${target_gross:,.2f} "
            f"({cfg.gross_pct:.0f}% of equity ${equity:,.2f})"
        )
        for round_no in range(3):
            positions = {p.get("symbol"): p for p in self.client.positions()}
            existing = {
                s: position_gross(positions[s]) for s in symbols if s in positions
            }
            gross_now = sum(existing.values())
            shortfall = target_gross - gross_now
            if round_no > 0 and shortfall <= max(5000.0, 0.03 * target_gross):
                break
            plan = allocation_plan(symbols, existing, target_gross, cfg.max_tranche)
            if not plan:
                break
            if round_no > 0:
                # The venue's volume cap counts a minute of same-side
                # orders per instrument; let that window clear first.
                self.log(f"top-up round {round_no}: gross ${gross_now:,.2f}, "
                         f"shortfall ${shortfall:,.2f}; waiting 65s")
                reason = self.wait_seconds(65.0, monitor=True)
                if reason:
                    self.flatten(reason)
                    return False
            for symbol, notional in plan:
                try:
                    self.buy_notional(symbol, notional)
                except ApiError as err:
                    self.log(f"pyramid {symbol} ${notional:,.2f} refused: {err}")
                time.sleep(2.0)
            self.wait_seconds(30.0, monitor=False)
            reason = self.check_exit(force_log=True)
            if reason:
                self.flatten(reason)
                return False

        positions = self.client.positions()
        gross = sum(position_gross(p) for p in positions)
        self.log(
            f"pyramid done: gross ${gross:,.2f} across "
            f"{[p.get('symbol') for p in positions]}"
        )
        self.state.set("phase", "monitor")
        return True

    def monitor_until_flat(self):
        while True:
            now = datetime.now(ET)
            if now.time() >= self.cfg.flat_time:
                self.flatten("flat_time")
                return
            reason = self.check_exit()
            if reason:
                self.flatten(reason)
                return
            # Wake at least once a minute and never sleep past flat time.
            flat_at = datetime.combine(now.date(), self.cfg.flat_time, tzinfo=ET)
            sleep_for = min(60.0, max(1.0, (flat_at - now).total_seconds()))
            time.sleep(sleep_for)

    # -- main session -----------------------------------------------------

    def run(self):
        cfg = self.cfg
        if not re.fullmatch(r"[0-9a-f]{8}", cfg.commit8):
            self.log("COMMIT8 env (first 8 hex of the submitted commit) is required")
            return 2
        api_key = load_api_key()
        if not api_key:
            self.log("no API key found in env or key file; refusing to start")
            return 2
        self.client = Client(api_key, self.log)

        now = datetime.now(ET)
        today = now.date().isoformat()
        if now.weekday() >= 5:
            self.log("weekend: NYSE closed, nothing to do")
            return 0
        if self.state.get("done_date") == today:
            self.log("already finished for today; nothing to do")
            return 0
        if cfg.kill_file.exists():
            self.log("kill-switch file present at start; not trading")
            return 0

        account = self.client.account()
        equity = _to_float(account.get("equity"))
        if self.state.get("date") != today:
            self.state.data.update(
                {
                    "date": today,
                    "day_start_equity": equity,
                    "peak_pct": 0.0,
                    "phase": "new",
                    "direction": None,
                    "probe_at": None,
                }
            )
            self.state.save()
        self.day_start_equity = _to_float(self.state.get("day_start_equity"), equity)
        self.peak_pct = _to_float(self.state.get("peak_pct"))
        phase = self.state.get("phase", "new")
        self.log(
            f"session {today} ET phase {phase} equity ${equity:,.2f} "
            f"day-start ${self.day_start_equity:,.2f} gross target "
            f"{cfg.gross_pct:.0f}% lock +{cfg.lock_pct:.1f}% "
            f"hard stop -{cfg.hard_stop_pct:.1f}%"
        )

        positions = [
            p
            for p in self.client.positions()
            if p.get("asset_class") == "stock" and _to_float(p.get("qty")) != 0
        ]
        if now.time() >= cfg.flat_time:
            if positions:
                self.flatten("flat_time")
            else:
                self.log("past flat time and already flat")
            return 0

        if positions and phase in ("pyramid", "monitor"):
            self.log("resuming with open positions; monitoring")
            self.monitor_until_flat()
            return 0
        if not positions and phase in ("pyramid", "monitor"):
            self.log("flat after pyramid/monitor phase; treating day as done")
            self.state.set("done_date", today)
            return 0

        # Fresh day (or a probe-only restart): wait for probe time,
        # then probe, pyramid, and monitor until an exit rule fires.
        self.wait_until_et(cfg.probe_time, monitor=False)
        if datetime.now(ET).time() >= dtime(15, 20) and not positions:
            self.log("too late to start a probe today; staying flat")
            return 0
        if cfg.kill_file.exists():
            self.log("kill-switch file appeared; not trading")
            return 0
        if self.run_probe_and_pyramid():
            self.monitor_until_flat()
        return 0


# ----------------------------------------------------------------------
# Offline modes
# ----------------------------------------------------------------------

def dry_run(cfg):
    equity = _env_float("DRY_RUN_EQUITY", 100000.0)
    target = equity * cfg.gross_pct / 100.0
    print("DRY RUN - no network calls, no orders placed")
    print(f"probe {cfg.probe_time.strftime('%H:%M')} ET: buy "
          f"${cfg.probe_notional:,.0f} {PROBE_LONG} + "
          f"${cfg.probe_notional:,.0f} {PROBE_INVERSE}, wait "
          f"{cfg.probe_wait_min:.0f} min, read unrealized PnL")
    for label, symbols in (("long", LONG_SYMBOLS), ("inverse", INVERSE_SYMBOLS)):
        existing = {symbols[0]: cfg.probe_notional}
        plan = allocation_plan(symbols, existing, target, cfg.max_tranche)
        total = sum(notional for _, notional in plan)
        print(f"{label} {symbols}: target gross ${target:,.0f} "
              f"({cfg.gross_pct:.0f}% of ${equity:,.0f}), "
              f"{len(plan)} pyramid orders totalling ${total:,.0f}, "
              f"max tranche ${max(n for _, n in plan):,.0f}")
        for symbol, notional in plan:
            print(f"  buy {symbol} ${notional:,.2f}")
    print(f"lock +{cfg.lock_pct:.1f}% / trailing peak>="
          f"+{cfg.trail_trigger_pct:.1f}% giveback {cfg.trail_giveback_pp:.1f}pp / "
          f"hard stop -{cfg.hard_stop_pct:.1f}% / flat "
          f"{cfg.flat_time.strftime('%H:%M')} ET")
    print(f"tags mf1.<commit8>.<n>; state {cfg.state_file}; log {cfg.log_file}; "
          f"kill-switch {cfg.kill_file}")
    return 0


def selftest(cfg):
    import tempfile

    checks = []

    def check(name, condition):
        checks.append((name, bool(condition)))
        print(f"{'ok' if condition else 'FAIL'} - {name}")

    # Exit rules: lock, hard stop, trailing, and the quiet zone.
    check("lock at +2.5%", decide_exit(2.5, 2.5, cfg) == "profit_lock")
    check("no lock at +2.49%", decide_exit(2.49, 2.49, cfg) is None)
    check("hard stop at -2.0%", decide_exit(-2.0, 0.4, cfg) == "hard_stop")
    check("no hard stop at -1.99%", decide_exit(-1.99, 0.4, cfg) is None)
    check("trailing after +1.5% peak, 0.7pp giveback",
          decide_exit(0.8, 1.5, cfg) == "trailing")
    check("no trailing before +1.5% peak",
          decide_exit(0.7, 1.4, cfg) is None)
    check("no trailing on small giveback",
          decide_exit(1.2, 1.8, cfg) is None)
    check("lock beats trailing", decide_exit(2.6, 3.0, cfg) == "profit_lock")

    # Sizing: tranches capped, total reaches target, spread per symbol.
    plan = allocation_plan(LONG_SYMBOLS, {"TQQQ": 2000.0}, 165000.0, 24000.0)
    total = sum(n for _, n in plan) + 2000.0
    check("pyramid tranches all <= $24,000", all(n <= 24000.0 for _, n in plan))
    check("pyramid reaches 165% gross", abs(total - 165000.0) < 1.0)
    check("pyramid spreads over 3 symbols",
          {s for s, _ in plan} == set(LONG_SYMBOLS))
    inv = allocation_plan(INVERSE_SYMBOLS, {"SQQQ": 2000.0}, 175000.0, 24000.0)
    check("inverse pyramid reaches 175% gross",
          abs(sum(n for _, n in inv) + 2000.0 - 175000.0) < 1.0)
    check("chunking keeps remainder", chunk_amount(55000.0, 24000.0)
          == [24000.0, 24000.0, 7000.0])
    check("no plan when already at target",
          allocation_plan(LONG_SYMBOLS, {s: 60000.0 for s in LONG_SYMBOLS},
                          165000.0, 24000.0) == [])

    # Tags, decimal formatting, retry-after, key extraction.
    check("tag format", make_tag("abcd1234", 7) == "mf1.abcd1234.7")
    check("tag matches venue pattern",
          re.fullmatch(r"[A-Za-z0-9._:\-]{1,64}", make_tag("abcd1234", 123)))
    check("notional decimal string", fmt_decimal(2000) == "2000.00")
    check("qty keeps precision, drops sign", fmt_qty("-12.3400") == "12.3400")
    check("retry-after parsed", parse_retry_after("17") == 17.0)
    check("retry-after fallback", parse_retry_after("soon") == 5.0)
    check("key from generic field",
          extract_key({"nested": {"api_key": "x" * 32}}) == "x" * 32)
    check("no key in empty object", extract_key({"handle": "abc"}) is None)

    # Counter persistence across restarts, per commit.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        first = State(path)
        check("counter starts at 1", first.next_counter("abcd1234") == 1)
        check("counter increments", first.next_counter("abcd1234") == 2)
        second = State(path)
        check("counter survives restart", second.next_counter("abcd1234") == 3)
        check("counter is per-commit", second.next_counter("ffff0000") == 1)

    failed = [name for name, ok in checks if not ok]
    print(f"selftest: {len(checks) - len(failed)}/{len(checks)} passed")
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print the session plan; no network, no orders")
    parser.add_argument("--selftest", action="store_true",
                        help="run offline logic tests and exit")
    parser.add_argument("--commit8", default=None,
                        help="first 8 hex of the submitted commit (or COMMIT8)")
    parser.add_argument("--gross-pct", type=float, default=None,
                        help="gross exposure target, percent of equity")
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--log-file", default=None)
    parser.add_argument("--kill-file", default=None)
    args = parser.parse_args(argv)
    cfg = Config(args)
    if args.selftest:
        return selftest(cfg)
    if args.dry_run:
        return dry_run(cfg)
    return Bot(cfg).run()


if __name__ == "__main__":
    raise SystemExit(main())
