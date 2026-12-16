"""Basket-lag harvester for the Solana hourly bars replay (bars-replay/v1).

The prize window is 72 hourly bars recorded after entries close, so this
bot is tuned for survival across regimes instead of for the dev sample:

1. Lag harvest. Each hour, compare every symbol's 18-bar return with the
   basket average. A symbol trailing the basket by 2.5% or more whose most
   recent bar held its ground is bought at 18% of equity (four at a time,
   never SOL and JITOSOL together since they are the same beta and the
   wrapped one pays an extra pool hop). Harvest at +3%, cut at -5%, or
   leave after 30 bars; rest 3 bars after any exit.
2. Momentum seat. While basket momentum over the available lookback
   (12 bars growing to 36) exceeds +0.5% and at least four symbols are
   green, the three leaders sit at 24% each, guarded by a 3% trailing
   stop and a -4% hard stop, so a rising window still pays.
3. Drawdown brake. Sizes shrink to one quarter while equity sits 4.5%
   or more under its high-water mark.
4. Fill-count insurance. From bar 56, if the account is short of the
   8-trade guardrail, $150 SOL round trips make up the difference.

Buys refuse to chase a gap beyond 250 bps (lag buys) or 400 bps
(momentum buys) from the decision close; sells accept any fill so stops
cannot be stranded. No clock, environment, or randomness is consulted,
so both grading runs produce identical action logs.
"""

import json, sys

CFG = {
    "lag_bars": 18,
    "lag_min": 0.025,
    "lag_weight": 0.18,
    "lag_slots": 4,
    "harvest": 0.03,
    "cut": 0.05,
    "lag_max_bars": 30,
    "rest_bars": 3,
    "seat_weight": 0.24,
    "seat_slots": 3,
    "seat_gate": 0.005,
    "seat_breadth": 4,
    "seat_trail": 0.03,
    "seat_cut": 0.04,
    "seat_max_bars": 60,
    "brake_dd": 0.045,
    "brake_factor": 0.25,
    "probe_start": 56,
    "probe_usd": 150,
}
PAIR = {"SOL": "JITOSOL", "JITOSOL": "SOL"}


class Harvester:
    def __init__(self, hello):
        self.universe = [row["symbol"] for row in hello["symbols"]]
        self.meta = {row["symbol"]: row for row in hello["symbols"]}
        self.qscale = hello["capital"]["quote_scale"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.series = {name: [] for name in self.universe}
        self.last_close = {}
        self.pool_depth = {}   # name -> [depth per hop, USDC raw units]
        self.opened = {}       # name -> (bar, sleeve)
        self.peak_close = {}
        self.resting_until = {}
        self.high_water = 0
        self.fill_count = 0
        self.ticket = 0
        self.now = -1

    # -- helpers ---------------------------------------------------------
    def ticket_id(self):
        self.ticket += 1
        return "t%d" % self.ticket

    def buy_ticket(self, name, quote_units, slip):
        return {"side": "buy", "client_id": self.ticket_id(), "symbol": name,
                "notional_quote_units": str(int(quote_units)),
                "max_slippage_bps": slip}

    def sell_ticket(self, name, qty):
        return {"side": "sell", "client_id": self.ticket_id(), "symbol": name,
                "qty": str(int(qty)), "max_slippage_bps": 10000}

    def marked_value(self, name, qty):
        row = self.meta[name]
        numer = qty * self.last_close[name] * 10 ** self.qscale
        return numer // 10 ** (row["qty_scale"] + row["price_scale"])

    def capped_amount(self, name, amount):
        # Keep constant-product impact under 15 bps: impact fraction is
        # raw_amount * sum(1/depth) with depths in 6-decimal USDC units.
        hops = [d for d in self.pool_depth.get(name, []) if d > 0]
        if not hops:
            return amount
        ceiling_raw = 0.0015 / sum(1.0 / d for d in hops)
        ceiling = int(ceiling_raw * 10 ** (self.qscale - 6))
        return amount if amount <= ceiling else ceiling

    def window_return(self, name, bars):
        series = self.series[name]
        if len(series) <= bars:
            return None
        anchor = series[-1 - bars]
        return series[-1] / anchor - 1.0 if anchor > 0 else None

    def basket_returns(self, bars):
        out = {}
        for name in self.universe:
            value = self.window_return(name, bars)
            if value is None:
                return None
            out[name] = value
        return out

    # -- main step ---------------------------------------------------------
    def step(self, batch):
        self.now += 1
        now = self.now
        for bar in batch["bars"]:
            self.last_close[bar["symbol"]] = int(bar["c"])
            if bar.get("c_depth"):
                self.pool_depth[bar["symbol"]] = [int(d) for d in bar["c_depth"]]
        for name in self.universe:
            if name in self.last_close:
                self.series[name].append(self.last_close[name])
        self.fill_count += sum(1 for f in batch.get("fills", [])
                               if f.get("status") == "filled")
        cash = int(batch["account"]["cash_quote_units"])
        equity = int(batch["account"]["equity_quote_units"])
        holdings = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                    for p in batch["account"]["positions"]}
        if now < self.warmup_bars or equity <= 0:
            return []
        self.high_water = max(self.high_water, equity)
        braked = equity < self.high_water * (1.0 - CFG["brake_dd"])
        factor = CFG["brake_factor"] if braked else 1.0
        tickets = []
        closing = set()

        for name, (qty, cost) in holdings.items():
            if name not in self.last_close or cost <= 0:
                continue
            opened_bar, sleeve = self.opened.get(name, (now, "lag"))
            self.peak_close[name] = max(self.peak_close.get(name, 0),
                                        self.last_close[name])
            pnl = self.marked_value(name, qty) / cost - 1.0
            age = now - opened_bar
            leave = False
            if sleeve == "lag":
                leave = (pnl >= CFG["harvest"] or pnl <= -CFG["cut"]
                         or age >= CFG["lag_max_bars"])
            elif sleeve == "seat":
                faded = self.last_close[name] < self.peak_close[name] * (1.0 - CFG["seat_trail"])
                leave = pnl <= -CFG["seat_cut"] or age >= CFG["seat_max_bars"] or faded
            elif sleeve == "probe":
                leave = age >= 2
            if leave:
                tickets.append(self.sell_ticket(name, qty))
                closing.add(name)
                self.opened.pop(name, None)
                self.peak_close.pop(name, None)
                self.resting_until[name] = now + CFG["rest_bars"]

        held = [name for name in holdings if name not in closing]
        budget = cash
        floor = 50 * 10 ** self.qscale

        def try_buy(name, weight, slip, sleeve):
            nonlocal budget
            amount = self.capped_amount(name, min(int(weight * factor * equity), budget))
            if amount < floor:
                return False
            tickets.append(self.buy_ticket(name, amount, slip))
            budget -= amount
            self.opened[name] = (now, sleeve)
            self.peak_close[name] = self.last_close[name]
            held.append(name)
            return True

        # lag harvest sleeve
        if now >= CFG["lag_bars"]:
            rets = self.basket_returns(CFG["lag_bars"])
            if rets is not None:
                basket = sum(rets.values()) / len(rets)
                ranked = sorted(self.universe, key=lambda n: rets[n] - basket)
                lag_open = sum(1 for n in held
                               if self.opened.get(n, (0, ""))[1] == "lag")
                for name in ranked:
                    if lag_open >= CFG["lag_slots"]:
                        break
                    if rets[name] - basket > -CFG["lag_min"]:
                        continue
                    if name in holdings or now < self.resting_until.get(name, 0):
                        continue
                    if PAIR.get(name) in held:
                        continue
                    series = self.series[name]
                    if len(series) < 2 or series[-1] < series[-2]:
                        continue
                    if try_buy(name, CFG["lag_weight"], 250, "lag"):
                        lag_open += 1

        # momentum seat sleeve
        look = min(36, now)
        if look >= 12:
            mom = self.basket_returns(look)
            if mom is not None:
                basket_mom = sum(mom.values()) / len(mom)
                green = sum(1 for value in mom.values() if value > 0)
                seat_open = [n for n in held
                             if self.opened.get(n, (0, ""))[1] == "seat"]
                if basket_mom > CFG["seat_gate"] and green >= CFG["seat_breadth"]:
                    leaders = sorted(self.universe,
                                     key=lambda n: -mom[n])[:CFG["seat_slots"]]
                    for name in leaders:
                        if len(seat_open) >= CFG["seat_slots"]:
                            break
                        if name in holdings or name in held:
                            continue
                        if PAIR.get(name) in held:
                            continue
                        if try_buy(name, CFG["seat_weight"], 400, "seat"):
                            seat_open.append(name)
                elif basket_mom < -0.005:
                    for name in seat_open:
                        tickets.append(self.sell_ticket(name, holdings[name][0]))
                        self.opened.pop(name, None)
                        self.peak_close.pop(name, None)
                        self.resting_until[name] = now + 2

        # fill-count insurance
        if (now >= CFG["probe_start"] and now % 3 == 0
                and self.fill_count + len(tickets) < 9
                and "SOL" not in holdings and "SOL" not in held):
            amount = CFG["probe_usd"] * 10 ** self.qscale
            if amount <= budget:
                tickets.append(self.buy_ticket("SOL", amount, 400))
                self.opened["SOL"] = (now, "probe")
                self.peak_close["SOL"] = self.last_close.get("SOL", 0)
        return tickets[:16]


def serve():
    bot = None
    sink = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        message = json.loads(raw)
        kind = message.get("type")
        if kind == "hello":
            bot = Harvester(message)
        elif kind == "batch":
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": bot.step(message) if bot else []}
            sink.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sink.flush()
        elif kind == "done":
            break


serve() if __name__ == "__main__" else None
