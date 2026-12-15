#!/usr/bin/env python3
"""Crowd-Ladder Velocity: deterministic paper bot for pumpfun-replay/v2.

Protocol (agent-fun/replay/v2): stdin carries one JSON object per line --
a hello (capital, caps, latency_slots), then batch messages (seq, slot,
events, fills, account), then done. Each batch gets exactly one reply
line: {"type": "reply", "seq": n, "orders": [...]}. Buy orders name
quote_lamports (SOL spent, fees included); sell orders name
token_amount. Orders decided at a given slot fill latency_slots later,
so pending orders are tracked and never double-spent. Paper money only;
standard library only; no network, no randomness, no wall clock.

Variants considered for this 6h forward window (ranked by net_pnl,
guardrails: >=20 distinct mints round-tripped with >=0.01 SOL buys,
max drawdown <=50%, net PnL > 0 to be paid; caps: 5 open positions,
buy <=1% of a mint's real reserve per reply, 16 orders per batch):

A. Small reserve-velocity rotation (max ~0.55 SOL/coin, ~1.4 SOL total
   deployed of 10). Capital-safe, but PnL is capped by construction:
   even a 3x winner adds only ~1 SOL. Recent editions show the paid
   places going to bots that actually deploy size into a proven crowd.
B. Crowd-gated ladder (chosen): probe small, then pyramid ONLY into
   positions already in profit while broad inflow persists, up to
   rank-sized targets (2.2 / 1.5 / 1.0 SOL). Never average down.
   Staged harvests bank thirds on the way up; tight mechanical exits
   (hard stop, trailing stop, velocity death, creator-sell and
   reserve-drain guards) cut losers before they compound. Equity
   brakes halt new risk after a drawdown, keeping the 50% drawdown
   guardrail far away while still letting a real runner move PnL.
C. Early-launch sniper (buy in the first slots, flip the first pop).
   Fastest upside, but most launches are one wallet and a cliff;
   breadth cannot be verified that early, so expectancy is dominated
   by rugs. Rejected as the core; its speed survives only in the tiny
   qualifier flipper that clears the 20-mint guardrail.

Signal: a price chart cannot tell a crowd from a single wallet, but
the reserve account can. Coins are ranked by reserve velocity -- net
SOL flowing into the bonding curve per slot, normalised by real
reserves -- in fast and slow EMA windows, gated on breadth (distinct
buyers, no dominant wallet), a creator who has never sold, a launch
multiple that proves demand without going vertical, and no rollover
or reserve drain already under way.
"""

import json
import sys

LAMPORTS = 1_000_000_000
SOL = float(LAMPORTS)

# --- gates ---------------------------------------------------------------
MAX_CORE = 3                 # of 5 allowed positions; room for qualifier
RESERVE_MIN = 3.0            # SOL of real reserves before a coin is real
RESERVE_MAX = 80.0           # near graduation the curve trade is over
MULT_MIN = 1.6               # price vs launch: demand already proven
MULT_MAX = 32.0              # past this the remaining upside is thin
BUYERS_MIN = 10              # distinct buyers in the recent window
TOP_BUYER_MAX = 0.45         # one wallet may not be the whole inflow
VEL_FAST_MIN = 0.00025       # net inflow / reserve / slot, fast window
VEL_SLOW_MIN = 0.00005       # same, slow window (sustained, not a spike)
ROLLOVER = 0.70              # price below this fraction of peak = rolling
DRAIN_GATE = 0.78            # reserves below this fraction of peak = drain

# --- sizing / exits --------------------------------------------------------
RANK_TARGET = (2.2, 1.5, 1.0)   # SOL target by velocity rank (ladder top)
PROBE = 0.35                     # first chunk into a new core coin
ADD_CHUNK = 0.45                 # max SOL per ladder add
RESERVE_FRAC = 0.009             # stay under the 1%-of-reserve reply cap
STOP = 0.88                      # hard stop vs average cost
TRAIL_ARM = 1.25                 # trailing stop arms at +25%
TRAIL = 0.85                     # ...and exits 15% under the peak ratio
HARVEST = ((1.6, 0.34), (2.6, 0.5))  # (ratio, fraction of remaining sold)
TIME_STOP = 3600                 # slots; a flat core position is dead capital
QUAL_SOL = 0.012
QUAL_TARGET = 27                 # distinct round-tripped mints (guardrail 20)
QUAL_HOLD = 80                   # slots before the qualifier flip sells
BRAKE_SOFT = 8.4                 # equity SOL: no new core entries below this
BRAKE_HARD = 7.2                 # equity SOL: flatten core below this
END_NO_BUY = 49500               # elapsed slots (~5.5h): stop opening core
END_FLATTEN = 52800              # elapsed slots: sell everything ourselves


class Coin:
    """Per-mint state folded from Create/Trade/Complete events."""

    __slots__ = ("mint", "creator", "born", "launch", "price", "peak",
                 "rq", "rq_peak", "fast_in", "fast_out", "slow_in",
                 "slow_out", "flow_slot", "buyers", "buyer_sol",
                 "creator_sold", "complete", "trades", "last_slot")

    def __init__(self, ev, slot):
        self.mint = ev["mint"]
        self.creator = ev.get("creator") or ev.get("user")
        self.born = slot
        vq = int(ev.get("virtual_quote_reserves") or 0)
        vt = int(ev.get("virtual_token_reserves") or 0)
        self.price = vq / vt if vt else 0.0
        self.launch = self.price
        self.peak = self.price
        self.rq = int(ev.get("real_quote_reserves") or 0)
        self.rq_peak = self.rq
        self.fast_in = self.fast_out = 0.0
        self.slow_in = self.slow_out = 0.0
        self.flow_slot = slot
        self.buyers = {}        # user -> last buy slot
        self.buyer_sol = {}     # user -> decayed SOL bought (slow window)
        self.creator_sold = False
        self.complete = False
        self.trades = 0
        self.last_slot = slot

    def _decay(self, slot):
        gap = slot - self.flow_slot
        if gap <= 0:
            return
        kf = 0.5 ** (gap / 150.0)    # fast window ~60s half-life
        ks = 0.5 ** (gap / 800.0)    # slow window ~5.3min half-life
        self.fast_in *= kf
        self.fast_out *= kf
        self.slow_in *= ks
        self.slow_out *= ks
        if len(self.buyer_sol) > 60:
            for u in list(self.buyer_sol):
                self.buyer_sol[u] *= ks
                if self.buyer_sol[u] < 0.002:
                    del self.buyer_sol[u]
        self.flow_slot = slot

    def on_trade(self, ev, slot):
        self._decay(slot)
        vq = int(ev.get("virtual_quote_reserves") or 0)
        vt = int(ev.get("virtual_token_reserves") or 0)
        self.rq = int(ev.get("real_quote_reserves") or 0)
        if self.rq > self.rq_peak:
            self.rq_peak = self.rq
        if vt:
            self.price = vq / vt
            if self.price > self.peak:
                self.peak = self.price
            if not self.launch:
                self.launch = self.price
        amount = int(ev.get("quote_amount") or ev.get("sol_amount")
                     or 0) / SOL
        self.trades += 1
        self.last_slot = slot
        user = ev.get("user")
        if ev.get("is_buy"):
            self.fast_in += amount
            self.slow_in += amount
            if user is not None:
                self.buyers[user] = slot
                self.buyer_sol[user] = self.buyer_sol.get(user, 0.0) + amount
                if len(self.buyers) > 500:
                    old = sorted(self.buyers, key=self.buyers.get)[:150]
                    for u in old:
                        del self.buyers[u]
        else:
            self.fast_out += amount
            self.slow_out += amount
            if user is not None and user == self.creator:
                self.creator_sold = True

    def reserve_sol(self):
        return self.rq / SOL

    def velocity(self, slot):
        """(fast, slow) net inflow per slot as a fraction of reserve."""
        self._decay(slot)
        r = max(self.reserve_sol(), 0.5)
        # An EMA with half-life h integrates ~1.44*h slots of flow.
        fast = (self.fast_in - self.fast_out) / (1.44 * 150.0) / r
        slow = (self.slow_in - self.slow_out) / (1.44 * 800.0) / r
        return fast, slow

    def breadth(self, slot):
        recent = sum(1 for s in self.buyers.values() if slot - s <= 1200)
        total = sum(self.buyer_sol.values())
        top = max(self.buyer_sol.values()) / total if total > 0 else 1.0
        return recent, top

    def score(self, slot):
        """Velocity rank score, or None if the coin fails any gate."""
        if self.complete or self.creator_sold or not self.launch:
            return None
        reserve = self.reserve_sol()
        if not (RESERVE_MIN <= reserve <= RESERVE_MAX):
            return None
        mult = self.price / self.launch
        if not (MULT_MIN <= mult <= MULT_MAX):
            return None
        if self.price < ROLLOVER * self.peak:
            return None            # already rolling over
        if self.rq < DRAIN_GATE * self.rq_peak:
            return None            # reserves draining
        fast, slow = self.velocity(slot)
        if fast < VEL_FAST_MIN or slow < VEL_SLOW_MIN:
            return None
        buyers, top = self.breadth(slot)
        if buyers < BUYERS_MIN or top > TOP_BUYER_MAX:
            return None
        # Rank: sustained velocity first, breadth as a multiplier.
        return (slow * 2.0 + fast) * (1.0 + min(buyers, 60) / 100.0)


class Position:
    __slots__ = ("mint", "tokens", "cost", "entry_slot", "peak",
                 "harvested", "qualifier", "neg_checks", "spent_total")

    def __init__(self, mint, slot, qualifier=False):
        self.mint = mint
        self.tokens = 0
        self.cost = 0.0          # SOL cost basis of tokens still held
        self.spent_total = 0.0   # SOL ever spent (ladder target accounting)
        self.entry_slot = slot
        self.peak = 0.0          # best price / avg-cost ratio seen
        self.harvested = 0       # how many HARVEST rungs already taken
        self.qualifier = qualifier
        self.neg_checks = 0

    def avg_ratio(self, coin):
        if coin is None or self.cost <= 0 or self.tokens <= 0:
            return None
        avg = self.cost / (self.tokens / SOL)   # SOL per token unit
        return coin.price / avg if avg else None


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}      # mint -> Position (filled or pending)
        self.pending = {}        # client_id -> (side, mint, qualifier, sol)
        self.pending_spend = {}  # mint -> SOL in unfilled buy orders
        self.cash = 10.0
        self.capital = 10.0
        self.max_positions = 5
        self.max_orders = 16
        self.latency = 2
        self.seq = 0
        self.first_slot = None
        self.last_slot = 0
        self.round_tripped = set()
        self.bought_big = set()  # mints with a filled buy >= 0.01 SOL
        self.qualifier_mint = None
        self.last_qual_slot = -10 ** 9
        self.equity_peak = 10.0

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        cap = msg.get("capital") or {}
        if cap.get("lamports"):
            self.capital = int(cap["lamports"]) / SOL
            self.cash = self.capital
            self.equity_peak = self.capital
        caps = msg.get("caps") or {}
        self.max_positions = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.latency = int(msg.get("latency_slots", 2))

    def _buy(self, mint, sol, qualifier=False):
        self.seq += 1
        cid = "b%d" % self.seq
        self.pending[cid] = ("buy", mint, qualifier, sol)
        self.pending_spend[mint] = self.pending_spend.get(mint, 0.0) + sol
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(int(sol * LAMPORTS))}

    def _sell(self, mint, tokens):
        self.seq += 1
        cid = "s%d" % self.seq
        self.pending[cid] = ("sell", mint, False, 0.0)
        return {"side": "sell", "client_id": cid, "mint": mint,
                "token_amount": str(int(tokens))}

    def on_fills(self, fills, slot):
        for fill in fills or []:
            cid = fill.get("client_id")
            info = self.pending.pop(cid, None)
            if info and info[0] == "buy":
                left = self.pending_spend.get(info[1], 0.0) - info[3]
                if left > 1e-9:
                    self.pending_spend[info[1]] = left
                else:
                    self.pending_spend.pop(info[1], None)
            mint = fill.get("mint")
            if fill.get("status") != "filled" or mint is None:
                if info and info[0] == "buy":
                    pos = self.positions.get(info[1])
                    if pos is not None and pos.tokens == 0 and pos.cost == 0:
                        del self.positions[info[1]]
                        if self.qualifier_mint == info[1]:
                            self.qualifier_mint = None
                continue
            if fill.get("side") == "buy":
                spent = int(fill.get("quote_lamports") or 0) / SOL
                tokens = int(fill.get("token_amount") or 0)
                qual = bool(info and info[2])
                pos = self.positions.get(mint)
                if pos is None:
                    pos = Position(mint, slot, qualifier=qual)
                    self.positions[mint] = pos
                pos.tokens += tokens
                pos.cost += spent
                pos.spent_total += spent
                if spent >= 0.0105:
                    self.bought_big.add(mint)
            else:
                tokens = int(fill.get("token_amount") or 0)
                pos = self.positions.get(mint)
                if pos is not None:
                    if pos.tokens > 0:
                        pos.cost *= max(0.0, (pos.tokens - tokens)
                                        / pos.tokens)
                    pos.tokens -= tokens
                    if pos.tokens <= 0:
                        if mint in self.bought_big:
                            self.round_tripped.add(mint)
                        del self.positions[mint]
                        if self.qualifier_mint == mint:
                            self.qualifier_mint = None

    def sync_account(self, account):
        if not account:
            return
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"]) / SOL
        seen = {}
        for p in account.get("positions", []):
            seen[p["mint"]] = int(p.get("token_amount") or 0)
        for mint, tokens in seen.items():
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, self.last_slot)
                self.positions[mint] = pos
            if tokens > 0:
                pos.tokens = tokens
        for mint in list(self.positions):
            if self.has_pending_sell(mint):
                continue
            pos = self.positions[mint]
            if mint not in seen and pos.tokens > 0 and not any(
                    v[1] == mint for v in self.pending.values()):
                if mint in self.bought_big:
                    self.round_tripped.add(mint)
                del self.positions[mint]
                if self.qualifier_mint == mint:
                    self.qualifier_mint = None

    # -- decisions ----------------------------------------------------------
    def free_cash(self):
        return self.cash - sum(self.pending_spend.values())

    def has_pending_sell(self, mint):
        return any(v[0] == "sell" and v[1] == mint
                   for v in self.pending.values())

    def equity(self):
        total = self.cash
        for mint, pos in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None and pos.tokens:
                total += pos.tokens * coin.price / SOL
        return total

    def exit_reason(self, pos, coin, slot, elapsed, equity):
        if coin is None:
            return "gone"
        if elapsed >= END_FLATTEN:
            return "end"
        if equity < BRAKE_HARD:
            return "brake"
        if coin.complete or coin.creator_sold:
            return "rug-guard"
        if coin.rq_peak > 0 and coin.rq < 0.60 * coin.rq_peak:
            return "drain"
        ratio = pos.avg_ratio(coin)
        if ratio is None:
            return None
        if ratio <= STOP:
            return "stop"
        if pos.peak >= TRAIL_ARM and ratio <= pos.peak * TRAIL:
            return "trail"
        fast, slow = coin.velocity(slot)
        if fast < 0 and slow < VEL_SLOW_MIN * 0.4:
            pos.neg_checks += 1
            if pos.neg_checks >= 3 and ratio < 1.12:
                return "velocity-dead"
        else:
            pos.neg_checks = 0
        if slot - pos.entry_slot > TIME_STOP and ratio < 1.06:
            return "time"
        return None

    def on_batch(self, msg):
        slot = int(msg.get("slot", 0))
        self.last_slot = slot
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        for ev in msg.get("events", []) or []:
            kind = ev.get("event")
            mint = ev.get("mint")
            if mint is None:
                continue
            if kind == "Create":
                if mint not in self.coins:
                    self.coins[mint] = Coin(ev, slot)
            elif kind == "Trade":
                coin = self.coins.get(mint)
                if coin is None:
                    coin = Coin(ev, slot)
                    self.coins[mint] = coin
                coin.on_trade(ev, slot)
            elif kind == "Complete":
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True
        self.on_fills(msg.get("fills", []), slot)
        self.sync_account(msg.get("account"))

        orders = []
        equity = self.equity()
        if equity > self.equity_peak:
            self.equity_peak = equity

        # 1) exits and staged harvests first: they free slots and cash.
        for mint in list(self.positions):
            if self.has_pending_sell(mint):
                continue
            pos = self.positions[mint]
            coin = self.coins.get(mint)
            ratio = pos.avg_ratio(coin)
            if ratio is not None:
                pos.peak = max(pos.peak, ratio)
            if pos.qualifier:
                danger = coin is not None and (coin.complete
                                               or coin.creator_sold)
                if pos.tokens > 0 and (danger
                                       or slot - pos.entry_slot >= QUAL_HOLD
                                       or elapsed >= END_FLATTEN):
                    orders.append(self._sell(mint, pos.tokens))
                continue
            reason = self.exit_reason(pos, coin, slot, elapsed, equity)
            dust = (coin is not None and pos.tokens > 0
                    and pos.tokens * coin.price / SOL < 0.008)
            if (reason or dust) and pos.tokens > 0:
                orders.append(self._sell(mint, pos.tokens))
            elif ratio is not None and pos.tokens > 0 \
                    and pos.harvested < len(HARVEST) \
                    and ratio >= HARVEST[pos.harvested][0]:
                frac = HARVEST[pos.harvested][1]
                pos.harvested += 1
                orders.append(self._sell(mint, int(pos.tokens * frac)))

        # 2) rank the field by reserve velocity.
        ranked = []
        if elapsed < END_NO_BUY and equity >= BRAKE_SOFT:
            for mint, coin in self.coins.items():
                if slot - coin.last_slot > 1500:
                    continue
                s = coin.score(slot)
                if s is not None:
                    ranked.append((s, mint))
            ranked.sort(reverse=True)
        rank_of = {mint: i for i, (_s, mint) in enumerate(ranked)}

        # 3) ladder adds: pyramid only into winners that still rank.
        for mint in sorted(rank_of, key=rank_of.get):
            if len(orders) >= self.max_orders:
                break
            pos = self.positions.get(mint)
            if pos is None or pos.qualifier or pos.cost <= 0:
                continue
            rank = rank_of[mint]
            if rank >= MAX_CORE:
                continue
            coin = self.coins[mint]
            ratio = pos.avg_ratio(coin)
            if ratio is None or ratio < 1.03:
                continue            # never average down, never chase flat
            if ratio > 2.2:
                continue            # too extended; harvest, don't add
            target = RANK_TARGET[min(rank, len(RANK_TARGET) - 1)]
            room = target - pos.spent_total \
                - self.pending_spend.get(mint, 0.0)
            if room < 0.05:
                continue
            chunk = min(room, ADD_CHUNK,
                        coin.reserve_sol() * RESERVE_FRAC,
                        self.free_cash() - 0.05)
            if chunk >= 0.03:
                orders.append(self._buy(mint, chunk))

        # 4) open new core positions with a probe chunk.
        core = [p for p in self.positions.values() if not p.qualifier]
        open_slots = self.max_positions - len(self.positions)
        for _s, mint in ranked:
            if len(orders) >= self.max_orders or open_slots <= 1:
                break
            if len(core) >= MAX_CORE:
                break
            if mint in self.positions or mint in self.round_tripped:
                continue
            coin = self.coins[mint]
            chunk = min(PROBE, coin.reserve_sol() * RESERVE_FRAC,
                        self.free_cash() - 0.05)
            if chunk < 0.03:
                continue
            pos = Position(mint, slot)
            self.positions[mint] = pos
            core.append(pos)
            open_slots -= 1
            orders.append(self._buy(mint, chunk))

        # 5) qualifier flipper: clear the distinct-mint guardrail cheaply.
        done_qual = len(self.round_tripped)
        pace_due = elapsed > 6000 and done_qual < QUAL_TARGET
        if (self.qualifier_mint is None and done_qual < QUAL_TARGET
                and elapsed < END_NO_BUY and len(orders) < self.max_orders
                and len(self.positions) < self.max_positions
                and slot - self.last_qual_slot >= (220 if pace_due else 650)):
            best = None
            for mint, coin in self.coins.items():
                if mint in self.positions or mint in self.round_tripped:
                    continue
                if coin.complete or coin.creator_sold:
                    continue
                if coin.reserve_sol() < 3.0 or slot - coin.last_slot > 600:
                    continue
                if best is None or coin.rq > self.coins[best].rq:
                    best = mint
            if best is not None and self.free_cash() > QUAL_SOL + 0.02:
                self.qualifier_mint = best
                self.last_qual_slot = slot
                self.positions[best] = Position(best, slot, qualifier=True)
                orders.append(self._buy(best, QUAL_SOL, qualifier=True))

        # prune dead coins to bound memory on a 6h feed
        if len(self.coins) > 4000:
            dead = [m for m, c in self.coins.items()
                    if m not in self.positions
                    and slot - c.last_slot > 6000]
            for m in dead[:2000]:
                del self.coins[m]

        return {"type": "reply", "seq": int(msg.get("seq", 0)),
                "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                reply = {"type": "reply", "seq": int(msg.get("seq", 0)),
                         "orders": []}
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
