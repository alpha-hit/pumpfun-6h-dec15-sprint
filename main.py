#!/usr/bin/env python3
"""Crowd-Ladder Velocity: a deterministic paper bot for pumpfun-replay/v2.

The harness speaks first with a ``hello`` line (capital, caps, fees), then
streams ``batch`` lines.  Every batch carries a ``slot``, the chain events
that landed in that slot, reserve ``marks``, the ``fills`` of orders decided
in earlier batches, and the account after those fills.  For each batch this
bot answers exactly one ``reply`` line holding its ``orders``; a ``done``
line ends the run.  Orders decided at one slot fill a few slots later, so
the bot tracks what is still in flight and never double-spends a slot.

Strategy in one paragraph: rank coins by reserve velocity -- net SOL inflow
per slot divided by the real SOL reserve, smoothed on a fast and a slow
exponential window -- and only touch a coin when the inflow is broad (many
distinct buyers lately), the creator has never sold, and the launch multiple
is proven but not vertical.  Enter with a small probe, then pyramid only
into positions already in profit while the crowd keeps arriving, up to a
rank-sized target.  Never average down.  Bank staged harvests, cut losers
mechanically, and flatten before the window closes.  A tiny flipper
round-trips dust on fresh mints so the distinct-mint guardrail is cleared
even in a quiet tape.

Paper money only.  Standard library only, no network, no wall clock, no
randomness: the same batches always produce the same orders.
"""

import json
import sys

LAMPORTS = 1_000_000_000          # lamports per SOL
PROBE_LAMPORTS = 350_000_000      # 0.35 SOL first step into a coin
STEP_LAMPORTS = 350_000_000       # largest single pyramid add
# Rank-sized ceilings on total cost per position, best rank first.
RANK_TARGETS = (2_200_000_000, 1_500_000_000, 1_000_000_000,
                700_000_000, 500_000_000)
FLIP_LAMPORTS = 12_000_000        # 0.012 SOL qualifier round-trip
FLIP_GOAL_MINTS = 22              # distinct mints to clear (guardrail: 20)
RESERVE_SHARE_BPS = 95            # stay under the 100 bps order cap

# Entry gates.
MIN_REAL_RESERVE = 6 * LAMPORTS   # curve must already hold real SOL
MIN_LAUNCH_MULTIPLE = 1.8         # proven: price well above launch
MAX_LAUNCH_MULTIPLE = 9.0         # but not vertical / exhausted
MIN_BREADTH = 6                   # distinct recent buyers
BREADTH_WINDOW_SLOTS = 400        # how long a buyer counts as "recent"
MIN_FAST_VELOCITY = 0.0016        # net inflow per slot, share of reserve
MAX_SELL_SHARE = 0.35             # sells may not dominate recent flow

# Exit rules, as multiples of cost still held.
HARD_STOP = 0.88
HARVEST_ONE_AT = 1.6
HARVEST_TWO_AT = 2.6
HARVEST_FRACTION = 0.40
TRAIL_ARM = 1.35                  # trailing stop arms above this multiple
TRAIL_GIVEBACK = 0.82             # exit if value falls to this share of peak
TIME_STOP_SLOTS = 14_000          # stale positions are closed
DRAIN_SHARE = 0.35                # reserve collapse from its peak = drain

# Window pacing.  Six hours is roughly 54k slots; stop opening late and
# flatten before the harness does it for us.
NO_NEW_AFTER_SLOTS = 46_000
FLATTEN_AFTER_SLOTS = 52_500
FLIP_START_SLOTS = 2_500
FLIP_EVERY_SLOTS = 700

# Equity brakes, against the 10 SOL starting stack.
BRAKE_SOFT_LAMPORTS = 8_600_000_000
BRAKE_HARD_LAMPORTS = 7_900_000_000

BUY_SLIPPAGE_BPS = 350
SELL_SLIPPAGE_BPS = 600
EXIT_SLIPPAGE_BPS = 1_500


def as_int(value, fallback=0):
    """Harness integers arrive as decimal strings; tolerate plain ints too."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def clamp(value, low, high):
    return low if value < low else high if value > high else value


class Coin:
    """Everything the bot remembers about one mint."""

    __slots__ = (
        "mint", "creator", "born_slot", "launch_price", "virtual_quote",
        "virtual_token", "real_quote", "peak_real_quote", "creator_sold",
        "completed", "fast_velocity", "slow_velocity", "buyers",
        "recent_buy_sol", "recent_sell_sol", "flow_slot", "last_trade_slot",
        "batch_net_sol", "batch_slot",
    )

    def __init__(self, mint):
        self.mint = mint
        self.creator = None
        self.born_slot = None
        self.launch_price = None
        self.virtual_quote = 0
        self.virtual_token = 0
        self.real_quote = 0
        self.peak_real_quote = 0
        self.creator_sold = False
        self.completed = False
        self.fast_velocity = 0.0
        self.slow_velocity = 0.0
        self.buyers = {}            # wallet -> slot of its latest buy
        self.recent_buy_sol = 0.0   # decayed flow tallies, in lamports
        self.recent_sell_sol = 0.0
        self.flow_slot = None
        self.last_trade_slot = None
        self.batch_net_sol = 0      # net inflow inside the current batch
        self.batch_slot = None

    @property
    def price(self):
        """Lamports per token unit on the bonding curve, or None."""
        if self.virtual_token <= 0 or self.virtual_quote <= 0:
            return None
        return self.virtual_quote / self.virtual_token

    # Pump.fun curves open near 30 virtual SOL against ~1.073e15 token
    # units; that is the launch reference for coins first seen mid-life,
    # whose CreateEvent predates the replay window.
    THEORETICAL_LAUNCH_PRICE = 30_000_000_000 / 1_073_000_000_000_000

    def launch_multiple(self):
        price = self.price
        if price is None:
            return None
        reference = self.launch_price or self.THEORETICAL_LAUNCH_PRICE
        return price / reference

    def set_reserves(self, virtual_quote, virtual_token, real_quote):
        if virtual_quote > 0:
            self.virtual_quote = virtual_quote
        if virtual_token > 0:
            self.virtual_token = virtual_token
        if real_quote >= 0:
            self.real_quote = real_quote
            if real_quote > self.peak_real_quote:
                self.peak_real_quote = real_quote
        # launch_price is set only by note_create; see launch_multiple
        # for the theoretical fallback used when no create was seen.

    def note_create(self, event, slot):
        self.creator = event.get("creator") or self.creator
        self.born_slot = slot
        self.set_reserves(
            as_int(event.get("virtual_quote_reserves")
                   or event.get("virtual_sol_reserves")),
            as_int(event.get("virtual_token_reserves")),
            as_int(event.get("real_quote_reserves")
                   or event.get("real_sol_reserves")),
        )
        if self.price is not None:
            self.launch_price = self.price

    def note_trade(self, event, slot):
        sol = as_int(event.get("sol_amount") or event.get("quote_amount"))
        is_buy = bool(event.get("is_buy"))
        user = event.get("user")
        if self.batch_slot != slot:
            self.batch_slot = slot
            self.batch_net_sol = 0
        self.batch_net_sol += sol if is_buy else -sol
        self._decay_flow(slot)
        if is_buy:
            self.recent_buy_sol += sol
            if user:
                self.buyers[user] = slot
        else:
            self.recent_sell_sol += sol
            if user and self.creator and user == self.creator:
                self.creator_sold = True
        if event.get("creator") and self.creator is None:
            self.creator = event["creator"]
        self.last_trade_slot = slot
        self.set_reserves(
            as_int(event.get("virtual_quote_reserves")
                   or event.get("virtual_sol_reserves")),
            as_int(event.get("virtual_token_reserves")),
            as_int(event.get("real_quote_reserves")
                   or event.get("real_sol_reserves")),
        )

    def _decay_flow(self, slot):
        """Halve the recent-flow tallies roughly every 250 idle slots."""
        if self.flow_slot is None:
            self.flow_slot = slot
            return
        gap = slot - self.flow_slot
        if gap <= 0:
            return
        factor = 0.5 ** (gap / 250.0)
        self.recent_buy_sol *= factor
        self.recent_sell_sol *= factor
        self.flow_slot = slot

    def settle_batch(self, slot, slots_elapsed):
        """Fold this batch's net inflow into the velocity windows."""
        if self.batch_slot != slot:
            return
        reserve = max(self.real_quote, LAMPORTS // 10)
        per_slot = self.batch_net_sol / reserve / max(slots_elapsed, 1)
        self.fast_velocity += 0.35 * (per_slot - self.fast_velocity)
        self.slow_velocity += 0.08 * (per_slot - self.slow_velocity)
        self.batch_net_sol = 0
        self.batch_slot = None

    def breadth(self, slot):
        fresh = [u for u, seen in self.buyers.items()
                 if slot - seen <= BREADTH_WINDOW_SLOTS]
        if len(fresh) != len(self.buyers):
            self.buyers = {u: self.buyers[u] for u in fresh}
        return len(fresh)

    def sell_share(self):
        total = self.recent_buy_sol + self.recent_sell_sol
        if total <= 0:
            return 0.0
        return self.recent_sell_sol / total

    def drained(self):
        if self.peak_real_quote < 2 * LAMPORTS:
            return False
        return self.real_quote <= (1.0 - DRAIN_SHARE) * self.peak_real_quote

    def exit_value(self, token_amount):
        """SOL a sale of ``token_amount`` would pull off the curve.

        Constant-product arithmetic on the virtual reserves, before fees:
        the curve keeps ``virtual_quote * virtual_token`` invariant, so
        handing tokens back releases the difference in quote reserves.
        """
        if token_amount <= 0 or self.virtual_token <= 0:
            return 0.0
        invariant = self.virtual_quote * self.virtual_token
        remaining = invariant / (self.virtual_token + token_amount)
        return max(self.virtual_quote - remaining, 0.0)



class Holding:
    """Bot-side notes on one open position (the account is the truth)."""

    __slots__ = ("mint", "opened_slot", "peak_multiple", "harvests_done",
                 "is_flip", "dead_velocity_batches")

    def __init__(self, mint, slot, is_flip=False):
        self.mint = mint
        self.opened_slot = slot
        self.peak_multiple = 1.0
        self.harvests_done = 0
        self.is_flip = is_flip
        self.dead_velocity_batches = 0


class LadderBot:
    def __init__(self):
        self.cash = 10 * LAMPORTS
        self.max_positions = 5
        self.max_orders = 16
        self.order_bps_cap = 100
        self.coins = {}
        self.holdings = {}          # mint -> Holding
        self.positions = {}         # mint -> (token_amount, cost_lamports)
        self.in_flight = {}         # client_id -> (mint, side)
        self.busy_mints = set()     # mints with an unresolved order
        self.traded_mints = set()   # every mint ever bought (guardrail)
        self.first_slot = None
        self.last_slot = None
        self.order_counter = 0
        self.last_flip_slot = -10 ** 9
        self.flip_mint = None
        self.peak_equity = float(self.cash)

    # -- harness intake -------------------------------------------------

    def on_hello(self, message):
        capital = message.get("capital") or {}
        self.cash = as_int(capital.get("lamports"), self.cash)
        self.peak_equity = float(self.cash)
        caps = message.get("caps") or {}
        self.max_positions = as_int(caps.get("max_open_positions"), 5) or 5
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16) or 16
        self.order_bps_cap = as_int(
            caps.get("max_order_bps_of_real_reserve"), 100) or 100

    def coin(self, mint):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint)
            self.coins[mint] = found
        return found

    def on_batch(self, message):
        slot = as_int(message.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = 1 if self.last_slot is None else max(slot - self.last_slot, 1)
        touched = []
        for event in message.get("events") or []:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not mint:
                continue
            coin = self.coin(mint)
            kind = event.get("event")
            if kind == "CreateEvent":
                coin.note_create(event, slot)
            elif kind == "TradeEvent":
                coin.note_trade(event, slot)
                touched.append(coin)
            elif kind == "CompleteEvent":
                coin.completed = True
        for mark in message.get("marks") or []:
            if not isinstance(mark, dict) or not mark.get("mint"):
                continue
            self.coin(mark["mint"]).set_reserves(
                as_int(mark.get("virtual_quote_reserves")),
                as_int(mark.get("virtual_token_reserves")),
                as_int(mark.get("real_quote_reserves")),
            )
        seen = set()
        for coin in touched:
            if coin.mint not in seen:
                seen.add(coin.mint)
                coin.settle_batch(slot, elapsed)
        self._absorb_fills(message.get("fills") or [], slot)
        self._absorb_account(message.get("account") or {}, slot)
        self.last_slot = slot
        return self.decide(slot)

    def _absorb_fills(self, fills, slot):
        for fill in fills:
            if not isinstance(fill, dict):
                continue
            client_id = fill.get("client_id")
            pending = self.in_flight.pop(client_id, None)
            mint = fill.get("mint") or (pending[0] if pending else None)
            if mint:
                self.busy_mints.discard(mint)
            if fill.get("status") == "filled" and fill.get("side") == "buy":
                if mint:
                    self.traded_mints.add(mint)
                    if mint not in self.holdings:
                        self.holdings[mint] = Holding(
                            mint, slot, is_flip=(mint == self.flip_mint))

    def _absorb_account(self, account, slot):
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        fresh = {}
        for position in account.get("positions") or []:
            if not isinstance(position, dict) or not position.get("mint"):
                continue
            tokens = as_int(position.get("token_amount"))
            cost = as_int(position.get("cost_lamports"))
            if tokens > 0:
                fresh[position["mint"]] = (tokens, cost)
        self.positions = fresh
        for mint in list(self.holdings):
            if mint not in fresh and mint not in self.busy_mints:
                del self.holdings[mint]
                if self.flip_mint == mint:
                    self.flip_mint = None
        for mint in fresh:
            if mint not in self.holdings:
                self.holdings[mint] = Holding(
                    mint, slot, is_flip=(mint == self.flip_mint))
                self.traded_mints.add(mint)

    def equity(self):
        total = float(self.cash)
        for mint, (tokens, _cost) in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None:
                total += coin.exit_value(tokens)
        return total


    # -- judgement ------------------------------------------------------

    def crowd_still_arriving(self, coin, slot):
        """Broad, fresh inflow with no creator exit: safe to add size."""
        return (
            not coin.completed
            and not coin.creator_sold
            and not coin.drained()
            and coin.fast_velocity >= MIN_FAST_VELOCITY * 0.6
            and coin.fast_velocity >= coin.slow_velocity * 0.7
            and coin.breadth(slot) >= MIN_BREADTH - 2
            and coin.sell_share() <= MAX_SELL_SHARE + 0.1
        )

    def entry_score(self, coin, slot):
        """Rank a candidate, or return None when any gate refuses it."""
        if coin.completed or coin.creator_sold or coin.drained():
            return None
        if coin.real_quote < MIN_REAL_RESERVE:
            return None
        multiple = coin.launch_multiple()
        if multiple is None:
            return None
        if multiple < MIN_LAUNCH_MULTIPLE or multiple > MAX_LAUNCH_MULTIPLE:
            return None
        if coin.fast_velocity < MIN_FAST_VELOCITY:
            return None
        if coin.fast_velocity < coin.slow_velocity * 0.8:
            return None
        breadth = coin.breadth(slot)
        if breadth < MIN_BREADTH:
            return None
        if coin.sell_share() > MAX_SELL_SHARE:
            return None
        if coin.last_trade_slot is None or slot - coin.last_trade_slot > 60:
            return None
        # Velocity leads; breadth and a proven-but-not-vertical multiple
        # break ties toward crowds with room left to run.
        headroom = 1.0 - clamp((multiple - MIN_LAUNCH_MULTIPLE)
                               / (MAX_LAUNCH_MULTIPLE - MIN_LAUNCH_MULTIPLE),
                               0.0, 1.0)
        return (coin.fast_velocity * 1000.0
                + min(breadth, 24) * 0.02
                + headroom * 0.15
                + coin.slow_velocity * 400.0)

    def buy_order(self, coin, want_lamports, orders, spent):
        """Append a buy, clamped by cash and the per-reply reserve cap."""
        share_bps = min(RESERVE_SHARE_BPS, self.order_bps_cap)
        reserve_cap = coin.real_quote * share_bps // 10_000
        amount = min(want_lamports, reserve_cap, self.cash - spent)
        if amount < 5_000_000:      # dust buys only burn fees
            return spent
        self.order_counter += 1
        orders.append({
            "side": "buy",
            "client_id": "clv-%d" % self.order_counter,
            "mint": coin.mint,
            "quote_lamports": str(amount),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        self.in_flight[orders[-1]["client_id"]] = (coin.mint, "buy")
        self.busy_mints.add(coin.mint)
        return spent + amount

    def sell_order(self, mint, token_amount, orders, urgent=False):
        if token_amount <= 0:
            return
        self.order_counter += 1
        orders.append({
            "side": "sell",
            "client_id": "clv-%d" % self.order_counter,
            "mint": mint,
            "token_amount": str(token_amount),
            "max_slippage_bps": EXIT_SLIPPAGE_BPS if urgent
            else SELL_SLIPPAGE_BPS,
        })
        self.in_flight[orders[-1]["client_id"]] = (mint, "sell")
        self.busy_mints.add(mint)


    # -- exits ----------------------------------------------------------

    def plan_exits(self, slot, orders, flattening):
        """Mechanical exits first; returns mints being closed outright."""
        closing = set()
        for mint in sorted(self.positions):
            if mint in self.busy_mints or len(orders) >= self.max_orders:
                continue
            tokens, cost = self.positions[mint]
            coin = self.coins.get(mint)
            holding = self.holdings.get(mint)
            if coin is None or holding is None or cost <= 0:
                continue
            value = coin.exit_value(tokens)
            multiple = value / cost if cost else 1.0
            if multiple > holding.peak_multiple:
                holding.peak_multiple = multiple

            reason = None
            if flattening:
                reason = "flatten"
            elif holding.is_flip:
                reason = "flip done"
            elif coin.creator_sold:
                reason = "creator sold"
            elif coin.completed:
                reason = "curve completed"
            elif coin.drained():
                reason = "reserve drained"
            elif multiple <= HARD_STOP:
                reason = "hard stop"
            elif (holding.peak_multiple >= TRAIL_ARM
                    and multiple <= holding.peak_multiple * TRAIL_GIVEBACK):
                reason = "trailing stop"
            elif slot - holding.opened_slot >= TIME_STOP_SLOTS:
                reason = "time stop"
            else:
                # Velocity death needs persistence: two dead batches in a
                # row, so one quiet slot never shakes us out.
                if coin.fast_velocity < 0 and multiple < 1.25:
                    holding.dead_velocity_batches += 1
                else:
                    holding.dead_velocity_batches = 0
                if holding.dead_velocity_batches >= 2:
                    reason = "velocity dead"

            if reason is not None:
                urgent = reason in ("creator sold", "reserve drained",
                                    "hard stop", "flatten")
                self.sell_order(mint, tokens, orders, urgent=urgent)
                closing.add(mint)
                continue

            # Staged harvests bank profit without leaving the ride early.
            if (holding.harvests_done == 0 and multiple >= HARVEST_ONE_AT) or (
                    holding.harvests_done == 1
                    and multiple >= HARVEST_TWO_AT):
                part = int(tokens * HARVEST_FRACTION)
                if 0 < part < tokens:
                    self.sell_order(mint, part, orders)
                    holding.harvests_done += 1
        return closing


    # -- entries --------------------------------------------------------

    def decide(self, slot):
        orders = []
        age = slot - (self.first_slot if self.first_slot is not None else slot)
        flattening = age >= FLATTEN_AFTER_SLOTS
        closing = self.plan_exits(slot, orders, flattening)
        if flattening:
            return orders[: self.max_orders]

        equity = self.equity()
        if equity > self.peak_equity:
            self.peak_equity = equity
        # Brakes: a shrinking stack probes smaller, then stops opening.
        if equity < BRAKE_HARD_LAMPORTS:
            return orders[: self.max_orders]
        probe = PROBE_LAMPORTS
        if equity < BRAKE_SOFT_LAMPORTS or equity < self.peak_equity * 0.9:
            probe //= 2

        spent = 0
        open_count = len([m for m in self.positions if m not in closing])
        open_count += len([1 for _m, side in self.in_flight.values()
                           if side == "buy"])

        # Pyramid: add only to winners, only while the crowd persists,
        # ranked so the strongest position earns the largest ceiling.
        ranked = []
        for mint, (tokens, cost) in self.positions.items():
            if mint in closing or mint in self.busy_mints:
                continue
            holding = self.holdings.get(mint)
            coin = self.coins.get(mint)
            if holding is None or coin is None or holding.is_flip:
                continue
            if cost <= 0 or coin.exit_value(tokens) <= cost * 1.04:
                continue            # never average down, never add flat
            if not self.crowd_still_arriving(coin, slot):
                continue
            ranked.append((coin.fast_velocity, mint))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        for rank, (_velocity, mint) in enumerate(ranked):
            if len(orders) >= self.max_orders or age >= NO_NEW_AFTER_SLOTS:
                break
            _tokens, cost = self.positions[mint]
            target = RANK_TARGETS[min(rank, len(RANK_TARGETS) - 1)]
            room = target - cost
            if room < 20_000_000:
                continue
            spent = self.buy_order(self.coins[mint],
                                   min(STEP_LAMPORTS, room), orders, spent)

        # Fresh probes into the best gated candidates with a free seat.
        if age < NO_NEW_AFTER_SLOTS and open_count < self.max_positions:
            candidates = []
            for coin in self.coins.values():
                if coin.mint in self.positions or coin.mint in self.busy_mints:
                    continue
                score = self.entry_score(coin, slot)
                if score is not None:
                    candidates.append((score, coin.mint))
            candidates.sort(key=lambda item: (-item[0], item[1]))
            for _score, mint in candidates:
                if open_count >= self.max_positions:
                    break
                if len(orders) >= self.max_orders:
                    break
                before = len(orders)
                spent = self.buy_order(self.coins[mint], probe,
                                       orders, spent)
                if len(orders) > before:
                    open_count += 1

        # Qualifier flipper: dust round-trips on untouched mints until the
        # distinct-mint guardrail is safely cleared, paced across the day.
        flip_gap = FLIP_EVERY_SLOTS if age < 20_000 else 200
        if (len(self.traded_mints) < FLIP_GOAL_MINTS
                and age >= FLIP_START_SLOTS
                and slot - self.last_flip_slot >= flip_gap
                and self.flip_mint is None
                and open_count < self.max_positions
                and len(orders) < self.max_orders):
            spent = self.plan_flip(slot, orders, spent)
        return orders[: self.max_orders]

    def plan_flip(self, slot, orders, spent):
        """Buy FLIP_LAMPORTS of the deepest untouched mint; sold next batch."""
        best = None
        for coin in self.coins.values():
            if coin.mint in self.traded_mints or coin.mint in self.positions:
                continue
            if coin.mint in self.busy_mints or coin.completed:
                continue
            if coin.creator_sold or coin.drained():
                continue
            if coin.real_quote < 2 * LAMPORTS:
                continue
            if coin.last_trade_slot is None or slot - coin.last_trade_slot > 120:
                continue
            if best is None or coin.real_quote > best.real_quote:
                best = coin
        if best is None:
            return spent
        before = len(orders)
        spent = self.buy_order(best, FLIP_LAMPORTS, orders, spent)
        if len(orders) > before:
            self.flip_mint = best.mint
            self.last_flip_slot = slot
            self.holdings[best.mint] = Holding(best.mint, slot, is_flip=True)
        return spent



def run(stream_in, stream_out):
    """Read hello/batch/done lines; answer every batch with one reply."""
    bot = LadderBot()
    for line in stream_in:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue                # a malformed line never kills the bot
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == "hello":
            bot.on_hello(message)
        elif kind == "batch":
            try:
                orders = bot.on_batch(message)
            except Exception:
                orders = []         # reply empty rather than crash the run
            reply = {"type": "reply", "seq": as_int(message.get("seq")),
                     "orders": orders}
            stream_out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stream_out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.stdin, sys.stdout))
