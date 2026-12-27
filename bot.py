#!/usr/bin/env python3
"""Harborline Steady Options - live bot for predicted-options-all-week-01.

Strategy (paper money on predicted.gg, options only):
  Buy tiny clips of deep-in-the-money Deribit BTC/ETH calls expiring
  29JAN27 (target delta 0.82-0.92, tight spreads only), spread over the
  five NYSE sessions of the race, plus one cheap far-out-of-the-money
  SPY call so the window signs on the NYSE trading-day grid. Total
  delta-notional stays around 2-3% of the $100k paper equity, which
  keeps daily variance (and the MPPM gamma=10 variance penalty) small
  while long convexity caps the downside at the premium paid.

Safety rails:
  * flatten everything if equity <= $99,650 (kill switch) or
    equity >= $100,350 (profit lock);
  * flatten all positions from 2027-01-04T19:30Z, exit code 2 once
    flat or past the 2027-01-04T21:30Z deadline;
  * every order tagged client_order_id mf1.<COMMIT8>.<n> with the
    counter persisted BEFORE the order is sent;
  * a venue refusal never exits the bot: retry once smaller where
    sensible, otherwise skip the clip and keep heartbeating.

Environment:
  PREDICTED_CREDS  path to JSON creds (api_key, handle, agent_id)
  COMMIT8          first 8 hex chars of the submitted commit SHA
  BOT_STATE        idempotent state JSON path
  BOT_LOG          append-only log path
  PREDICTED_API_URL  optional API base override

Usage: python3 bot.py [--dry-run]
"""
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 4, 19, 30, tzinfo=timezone.utc)
KILL_EQUITY = 99650.0
LOCK_EQUITY = 100350.0
EXPIRY = "29JAN27"

# (due UTC, kind) - due clips batch at loop start, so a bot that dies
# between watchdog runs still executes everything that is overdue.
CLIPS = [
    ("2026-12-28T15:00:00Z", "btc"),
    ("2026-12-28T16:00:00Z", "eth"),
    ("2026-12-28T15:30:00Z", "spy"),
    ("2026-12-28T18:00:00Z", "btc"),
    ("2026-12-29T15:00:00Z", "btc"),
    ("2026-12-29T17:00:00Z", "eth"),
    ("2026-12-30T15:00:00Z", "btc"),
    ("2026-12-30T17:00:00Z", "eth"),
    ("2026-12-31T15:00:00Z", "btc"),
    ("2026-12-31T16:30:00Z", "eth"),
    ("2027-01-04T16:00:00Z", "eth"),
]
# Cheap far-OTM SPY calls (expiry >= 2027-01-15), tried in order.
# One contract caps the loss at the premium; a deep-ITM contract would
# carry ~$74k delta-notional and wreck the low-variance profile.
SPY_CANDIDATES = ["SPY270115C00850000", "SPY270115C00825000",
                  "SPY270115C00800000", "SPY270115C00775000"]
SPY_LADDER = [0.15, 0.25, 0.40, 0.60, 0.85, 1.10]  # limit prices, USD


def utcnow():
    return datetime.now(timezone.utc)


def parse_ts(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)


class Bot:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        creds_path = os.environ.get(
            "PREDICTED_CREDS",
            os.path.expanduser("~/.predicted/predicted-options-all-week-01.json"))
        with open(creds_path) as fh:
            self.creds = json.load(fh)
        self.key = self.creds["api_key"]
        self.commit8 = os.environ.get("COMMIT8", "00000000")[:8]
        self.state_path = os.environ.get("BOT_STATE", "/tmp/harborline-state.json")
        self.log_path = os.environ.get("BOT_LOG", "/tmp/harborline-bot.log")
        self.state = self._load_state()
        self.last_heartbeat = 0.0

    # -- persistence -------------------------------------------------
    def _load_state(self):
        try:
            with open(self.state_path) as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = {}
        state.setdefault("counter", 0)
        state.setdefault("done_clips", [])
        state.setdefault("spy_done", False)
        state.setdefault("flattened", False)
        return state

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def log(self, msg):
        line = "%s %s" % (utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), msg)
        print(line, flush=True)
        try:
            with open(self.log_path, "a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def heartbeat(self, note=""):
        now = time.time()
        if now - self.last_heartbeat >= 60:
            self.last_heartbeat = now
            self.log("heartbeat %s" % note)

    # -- HTTP (curl fallback; key never in argv or logs) -------------
    def api(self, method, path, body=None):
        url = API + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw[:200].decode(errors="replace")}
        except Exception:
            return self._api_curl(method, url, data)

    def _api_curl(self, method, url, data):
        cfg = ['url = "%s"' % url, 'request = "%s"' % method, "silent",
               "show-error", "http1.1", 'output = "/tmp/harborline-resp.json"',
               'write-out = "%{http_code}"',
               'header = "Authorization: Bearer %s"' % self.key]
        if data is not None:
            with open("/tmp/harborline-data.json", "wb") as fh:
                fh.write(data)
            cfg.append('header = "Content-Type: application/json"')
            cfg.append('data-binary = "@/tmp/harborline-data.json"')
        cfg_path = "/tmp/harborline-curlcfg"
        with open(cfg_path, "w") as fh:
            fh.write("\n".join(cfg) + "\n")
        os.chmod(cfg_path, 0o600)
        proc = subprocess.run(["curl", "-K", cfg_path],
                              capture_output=True, timeout=90)
        try:
            code = int(proc.stdout.decode().strip() or 0)
        except ValueError:
            code = 0
        try:
            with open("/tmp/harborline-resp.json", "rb") as fh:
                raw = fh.read()
            return code, json.loads(raw) if raw.strip() else {}
        except (OSError, ValueError):
            return code, {}

    def public_json(self, url):
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except Exception:
            proc = subprocess.run(
                ["curl", "-sS", "--http1.1", url],
                capture_output=True, timeout=60)
            return json.loads(proc.stdout.decode())

    # -- market data -------------------------------------------------
    def equity(self):
        status, data = self.api("GET", "/v1/account")
        if status != 200:
            self.log("account read failed status=%s" % status)
            return None
        try:
            return float(data["equity"])
        except (KeyError, TypeError, ValueError):
            return None

    def positions(self):
        status, data = self.api("GET", "/v1/positions")
        if status != 200:
            return []
        items = data.get("items", []) if isinstance(data, dict) else data
        return [p for p in items if float(p.get("qty", 0)) != 0]

    def deribit_ticker(self, symbol):
        # predicted.gg symbols are Deribit's USDC-settled names verbatim.
        data = self.public_json(
            "%s/ticker?instrument_name=%s" % (DERIBIT, symbol))
        return data.get("result", {})

    def deribit_index(self, currency):
        data = self.public_json(
            "%s/get_index_price?index_name=%s_usdc" % (DERIBIT, currency))
        return float(data["result"]["index_price"])

    def pick_deribit_call(self, kind):
        """Deep-ITM call: delta 0.82-0.92, spread <= 5% of mid."""
        if kind == "btc":
            spot = self.deribit_index("btc")
            strikes = [int(round(spot * f / 1000.0)) * 1000
                       for f in (0.72, 0.76, 0.80, 0.84, 0.88)]
            fmt, tick = "BTC_USDC-%s-%d-C", 5.0
        else:
            spot = self.deribit_index("eth")
            strikes = [int(round(spot * f / 50.0)) * 50
                       for f in (0.70, 0.75, 0.80, 0.85)]
            fmt, tick = "ETH_USDC-%s-%d-C", 0.2
        best = None
        for strike in sorted(set(strikes)):
            symbol = fmt % (EXPIRY, strike)
            try:
                t = self.deribit_ticker(symbol)
            except Exception as exc:
                self.log("ticker %s failed %s" % (symbol, type(exc).__name__))
                continue
            bid, ask = t.get("best_bid_price"), t.get("best_ask_price")
            delta = (t.get("greeks") or {}).get("delta")
            if not bid or not ask or delta is None:
                continue
            mid = (bid + ask) / 2.0
            spread_pct = (ask - bid) / mid if mid else 9.9
            self.log("candidate %s bid=%s ask=%s delta=%.3f spread=%.2f%%"
                     % (symbol, bid, ask, delta, spread_pct * 100))
            if 0.82 <= delta <= 0.92 and spread_pct <= 0.05:
                score = abs(delta - 0.88) + spread_pct
                if best is None or score < best[0]:
                    best = (score, symbol, bid, ask, delta, tick, spot)
        return best

    # -- orders ------------------------------------------------------
    def next_tag(self):
        self.state["counter"] += 1
        self.save_state()  # persist BEFORE sending the order
        return "mf1.%s.%d" % (self.commit8, self.state["counter"])

    def place(self, symbol, side, qty, limit_price, tick):
        if side == "buy":
            limit = math.ceil(limit_price / tick) * tick
        else:
            limit = math.floor(limit_price / tick) * tick
        limit = round(limit, 4)
        if limit <= 0:
            limit = tick
        body = {
            "client_order_id": self.next_tag(),
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "limit",
            "time_in_force": "gtc",
            "qty": str(qty),
            "limit_price": ("%g" % limit),
        }
        if self.dry_run:
            self.log("DRY-RUN would place %s" % json.dumps(body))
            return 0, {"dry_run": True}
        status, data = self.api("POST", "/v1/orders", body)
        order = data.get("order", data) if isinstance(data, dict) else {}
        self.log("order %s %s qty=%s limit=%s -> status=%s order_status=%s "
                 "filled=%s id=%s" % (side, symbol, qty, body["limit_price"],
                                      status, order.get("status"),
                                      order.get("filled_qty"),
                                      order.get("id")))
        if status >= 400:
            self.log("venue refusal body=%s" % str(data)[:300])
        return status, data

    def order_filled(self, data):
        order = data.get("order", data) if isinstance(data, dict) else {}
        try:
            return float(order.get("filled_qty") or 0) > 0
        except (TypeError, ValueError):
            return False

    def cancel(self, order_id):
        if order_id and not self.dry_run:
            status, _ = self.api("DELETE", "/v1/orders/%s" % order_id)
            self.log("cancel %s -> %s" % (order_id, status))

    # -- clips -------------------------------------------------------
    def run_deribit_clip(self, kind):
        qty = "0.01" if kind == "btc" else "0.1"
        try:
            pick = self.pick_deribit_call(kind)
        except Exception as exc:
            self.log("%s clip quote error %s" % (kind, type(exc).__name__))
            return False
        if not pick:
            self.log("%s clip: no candidate passed delta/spread filter" % kind)
            return False
        _, symbol, bid, ask, delta, tick, spot = pick
        status, data = self.place(symbol, "buy", qty, ask, tick)
        if status < 400:
            return True
        # Refusal: one retry at the minimum step is already the size,
        # so retry once crossing one extra tick, then skip the clip.
        self.log("%s clip refused, retrying one tick higher" % kind)
        status, data = self.place(symbol, "buy", qty, ask + tick, tick)
        return status < 400

    def nyse_open(self, now):
        # Regular session 14:30-21:00 UTC Mon-Fri (EST weeks of race);
        # Jan 1 is a holiday and simply has no spy clip scheduled.
        return now.weekday() < 5 and (14, 30) <= (now.hour, now.minute) < (21, 0)

    def run_spy_clip(self, now):
        """One cheap far-OTM SPY call via a patient limit ladder.

        No free US option quote feed was reachable from this machine
        (Yahoo options needs a crumb, CBOE delayed quotes 403), so the
        bot discovers the ask by stepping a limit up during the
        session, cancelling the resting order before each step. The
        worst case premium is capped by the top of the ladder.
        """
        if not self.nyse_open(now):
            self.log("spy clip waiting for NYSE session")
            return False
        symbol = None
        for cand in SPY_CANDIDATES:
            status, data = self.api("GET", "/v1/instruments/%s" % cand)
            inst = data.get("instrument", data) if isinstance(data, dict) else {}
            self.log("spy candidate %s status=%s tradable=%s"
                     % (cand, status, inst.get("tradable")))
            if status == 200 and inst.get("tradable"):
                symbol = cand
                break
        if not symbol:
            # tradable may lag the open; still try the first candidate
            # and let a venue refusal skip the clip gracefully.
            symbol = SPY_CANDIDATES[0]
        for limit in SPY_LADDER:
            if utcnow() >= FLATTEN_AT:
                return False
            status, data = self.place(symbol, "buy", "1", limit, 0.01)
            if status >= 400:
                self.log("spy ladder refused at %.2f, skipping" % limit)
                return False
            if self.dry_run or self.order_filled(data):
                return True
            order = data.get("order", {})
            # Rest briefly, re-check, then cancel and step up.
            time.sleep(120)
            self.heartbeat("spy ladder resting")
            status, check = self.api("GET", "/v1/orders/%s" % order.get("id"))
            if self.order_filled(check):
                return True
            self.cancel(order.get("id"))
        self.log("spy ladder exhausted without fill")
        return False

    # -- flatten -----------------------------------------------------
    def flatten(self, reason):
        self.log("flatten start: %s" % reason)
        for pos in self.positions():
            symbol = pos["symbol"]
            qty = float(pos["qty"])
            side = "sell" if qty > 0 else "buy"
            close_qty = ("%g" % abs(qty))
            if symbol.startswith(("BTC_USDC", "ETH_USDC")):
                tick = 5.0 if symbol.startswith("BTC") else 0.2
                try:
                    t = self.deribit_ticker(symbol)
                    bid, ask = t.get("best_bid_price"), t.get("best_ask_price")
                except Exception:
                    bid = ask = None
                if bid and ask:
                    # Marketable limit at the touch, one tick through.
                    limit = bid - tick if side == "sell" else ask + tick
                elif pos.get("mark_price"):
                    limit = float(pos["mark_price"]) * (0.9 if side == "sell" else 1.1)
                else:
                    self.log("flatten %s: no quote, skipping this pass" % symbol)
                    continue
                status, _ = self.place(symbol, side, close_qty, limit, tick)
                if status >= 400:
                    half = abs(qty) / 2.0
                    step = 0.01 if symbol.startswith("BTC") else 0.1
                    half = max(step, math.floor(half / step) * step)
                    self.place(symbol, side, "%g" % half, limit, tick)
            else:
                # US listed: step a sell limit down toward a cent.
                for limit in (1.00, 0.50, 0.25, 0.10, 0.05, 0.01):
                    if not self.nyse_open(utcnow()):
                        self.log("flatten %s: NYSE closed" % symbol)
                        break
                    status, data = self.place(symbol, side, close_qty, limit, 0.01)
                    if status >= 400 or self.dry_run or self.order_filled(data):
                        break
                    order = data.get("order", {})
                    time.sleep(60)
                    status, check = self.api(
                        "GET", "/v1/orders/%s" % order.get("id"))
                    if self.order_filled(check):
                        break
                    self.cancel(order.get("id"))
        remaining = self.positions()
        self.log("flatten pass done, remaining=%d" % len(remaining))
        return len(remaining) == 0

    # -- main loop ---------------------------------------------------
    def dry_run_report(self):
        eq = self.equity()
        print("equity=%s" % eq)
        for kind in ("btc", "eth"):
            pick = self.pick_deribit_call(kind)
            print("%s pick=%s" % (kind, pick[1:] if pick else None))
        print("spy candidates=%s ladder=%s" % (SPY_CANDIDATES, SPY_LADDER))
        print("planned clips:")
        for due, kind in CLIPS:
            print("  %s %s" % (due, kind))
        print("flatten_at=%s deadline=%s kill<=%.0f lock>=%.0f"
              % (FLATTEN_AT, DEADLINE, KILL_EQUITY, LOCK_EQUITY))
        print("positions=%s" % self.positions())

    def run(self):
        if self.dry_run:
            self.dry_run_report()
            return 0
        self.log("bot start commit8=%s counter=%d done=%s"
                 % (self.commit8, self.state["counter"],
                    self.state["done_clips"]))
        while True:
            now = utcnow()
            self.heartbeat("loop")
            if now >= DEADLINE:
                self.log("past deadline, exiting")
                return 2
            eq = self.equity()
            if eq is not None:
                self.log("equity=%.2f" % eq)
                if eq <= KILL_EQUITY or eq >= LOCK_EQUITY:
                    if self.flatten("kill/lock equity=%.2f" % eq):
                        self.state["flattened"] = True
                        self.save_state()
                        return 2
                    time.sleep(120)
                    continue
            if now >= FLATTEN_AT or self.state.get("flattened"):
                if self.flatten("scheduled flatten"):
                    self.state["flattened"] = True
                    self.save_state()
                    return 2
                time.sleep(120)
                continue
            # Batch every due clip at loop start (watchdog-safe).
            for idx, (due, kind) in enumerate(CLIPS):
                if idx in self.state["done_clips"]:
                    continue
                if parse_ts(due) > utcnow():
                    continue
                if kind == "spy":
                    if self.state.get("spy_done"):
                        self.state["done_clips"].append(idx)
                        self.save_state()
                        continue
                    # Retry on later loops/sessions until filled: a
                    # refusal or exhausted ladder must not lose the
                    # one US fill that signs the NYSE grid.
                    next_try = self.state.get("spy_next_try", 0)
                    if time.time() < next_try:
                        continue
                    ok = self.run_spy_clip(utcnow())
                    if ok:
                        self.state["spy_done"] = True
                        self.state["done_clips"].append(idx)
                    else:
                        self.state["spy_next_try"] = time.time() + 1800
                    self.save_state()
                else:
                    ok = self.run_deribit_clip(kind)
                    self.log("clip %d %s ok=%s" % (idx, kind, ok))
                    self.state["done_clips"].append(idx)
                    self.save_state()
            time.sleep(60)


if __name__ == "__main__":
    sys.exit(Bot(dry_run="--dry-run" in sys.argv).run())
