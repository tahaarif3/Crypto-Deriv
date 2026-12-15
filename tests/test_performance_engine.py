import unittest
from dataclasses import replace
from decimal import Decimal as D

from performance.engine import evaluate, settle
from performance.models import Event, Plan


PLAN = Plan("BTC", "KXBTC15M-A", "Up", "FLIP", 300, 900, 4, D(49), D(1000))


def event(ts, kind, price, size=4):
    return Event(ts, kind, D(str(price)), D(str(size)))


def run(events, plan=PLAN, now=850, result=None, variant="baseline"):
    rows = evaluate(plan, events, now=now, result=result, experiments=variant != "baseline")
    return {r.delay: r for r in rows if r.variant == variant}


class PaperPerformanceTests(unittest.TestCase):
    def test_fill_delay_target_and_fees(self):
        events = [event(301, "sell", 49), event(303, "sell", 48, 1), event(307, "ask", 49),
                  event(309, "bid", 68), event(311, "sell", 48), event(321, "sell", 34)]
        rows = run(reversed(events))
        self.assertEqual(list(rows), [0, 2, 5, 10])
        self.assertEqual([r.filled_at for r in rows.values()], [301, 303, 307, None])
        for delay in (0, 2, 5):
            row = rows[delay]
            self.assertEqual((row.status, row.trigger, row.trigger_at, row.exited_at, row.exit_cents),
                             ("closed", "target", 309, 309, 64))
            self.assertEqual((row.gross, row.fees, row.net), (D(".60"), D(".16"), D(".44")))
        self.assertEqual((rows[10].status, rows[10].trigger, rows[10].net), ("unfilled", "target", None))

    def test_no_reusing_liquidity_or_filling_on_own_bid(self):
        events = [event(301, "bid", 49), event(302, "buy", 49), event(303, "ask", 49, 3),
                  event(304, "ask", 49, 3), event(304.5, "sell", 49, 2), event(305, "sell", 49, 2)]
        self.assertEqual(run(events, now=304.9)[0].status, "waiting")
        rows = run(events, now=305)
        self.assertEqual([r.filled_at for r in rows.values()], [305, 305, None, None])
        self.assertEqual(rows[0].status, "open")
        self.assertEqual(run([event(301, "buy", 48, ".01")])[0].filled_at, 301)

    def test_price_stop_before_recovery_includes_slippage_and_partial_prints(self):
        events = [event(301, "ask", 49), event(302, "sell", 38, 1), event(303, "bid", 37, 2),
                  event(304, "sell", 36, 3), event(306, "bid", 70)]
        row = run(events)[0]
        self.assertEqual((row.status, row.trigger, row.trigger_at, row.exited_at),
                         ("closed", "stop", 302, 304))
        self.assertEqual((row.exit_cents, row.gross, row.fees, row.net),
                         (D("36.5"), D("-.50"), D(".16"), D("-.66")))
        # The first post-alert trade could execute a resting maker order straight into its stop.
        row = run([event(302, "sell", 35)])[2]
        self.assertEqual((row.filled_at, row.exited_at, row.exit_cents), (302, 302, 35))

    def test_recross_ties_and_priorities_do_not_look_ahead(self):
        events = [event(301, "ask", 49), event(302, "spot", 1000), event(303, "spot", 999),
                  event(304, "bid", 45), event(306, "bid", 70)]
        up = run(events)[0]
        down = run(events, replace(PLAN, side="Down"))[0]
        self.assertEqual((up.trigger, up.trigger_at, up.exit_cents), ("recross", 303, 45))
        self.assertEqual((down.trigger, down.trigger_at, down.exit_cents), ("recross", 302, 45))
        pending = run(events, now=303)[0]
        self.assertEqual((pending.status, pending.trigger_at, pending.net), ("open", 303, None))
        lost = run(events[:3], now=900, result="yes")[0]
        self.assertEqual((lost.status, lost.trigger, lost.net), ("unknown", "recross", None))
        self.assertEqual(run(events + [event(303, "buy", 70)])[0].trigger, "recross")
        self.assertEqual(run([event(301, "spot", 999), event(302, "sell", 49)])[0].status, "unfilled")

    def test_expiry_and_fees_use_only_official_settlement(self):
        events = [event(301, "sell", 49), event(900, "bid", 78)]
        self.assertEqual(run(events, now=899, result="yes")[0].status, "open")
        self.assertIsNone(run(events, now=901)[0].net)
        rows = run(events, now=901, result="yes")
        self.assertEqual((rows[0].trigger, rows[0].exit_cents, rows[0].fees, rows[0].net),
                         ("settlement", 100, D(".08"), D("1.96")))
        self.assertEqual((rows[5].status, rows[5].trigger, rows[5].net), ("unfilled", "expired", None))
        loss = run(events, replace(PLAN, side="Down"), now=900, result="yes")[0]
        self.assertEqual((loss.exit_cents, loss.net), (0, D("-2.04")))

    def test_entry_deadline_and_pre_alert_evidence(self):
        for mode, deadline in (("SURGE", 690), ("FLIP", 780)):
            plan = replace(PLAN, mode=mode, sent_at=deadline - 5)
            events = [event(deadline - 6, "sell", 49), event(deadline - 5, "bid", 90),
                      event(deadline + .001, "sell", 49)]
            self.assertTrue(all(r.status == "unfilled" for r in run(events, plan).values()))
            rows = run(events + [event(deadline, "ask", 48)], plan)
            self.assertEqual([r.filled_at for r in rows.values()], [deadline, deadline, deadline, None])

    def test_target_cap_and_sufficient_liquidity(self):
        plan = replace(PLAN, maker=D(74), mode="SURGE")
        events = [event(303, "sell", 74), event(304, "bid", 88, 2),
                  event(305, "buy", 88, 2), event(306, "buy", 88, 2)]
        self.assertIsNone(run(events, plan, now=305)[0].trigger)
        row = run(events, plan)[0]
        self.assertEqual((row.trigger, row.exited_at, row.exit_cents, row.net),
                         ("target", 306, 88, D(".44")))

    def test_target_liquidity_prior_to_entry_is_not_reused(self):
        events = [event(301, "buy", 64, 2), event(302, "sell", 49), event(303, "buy", 64, 2)]
        self.assertEqual(run(events)[0].status, "open")


class PaperExperimentsTests(unittest.TestCase):
    def test_settle_saved_outcomes_without_trade_history(self):
        events = [event(301, "ask", 49), event(304, "spot", 999)]
        delayed = run(events, now=305, variant="hold")[0]
        final = run(events, now=900, result="no", variant="hold")[0]
        self.assertEqual(settle(PLAN, delayed, "no"), final)
        self.assertEqual(settle(PLAN, run(events[:1], now=900)[0], "yes"),
                         run(events[:1], now=900, result="yes")[0])
        self.assertIs(settle(PLAN, delayed, "void"), delayed)
        for untouched in (final, run(events)[0], run(events)[10], run(events, now=901)[0]):
            self.assertIs(settle(PLAN, untouched, "yes"), untouched)

    def test_one_factor_at_a_time_across_four_delays(self):
        events = [event(311, "sell", 49), event(312, "bid", 59), event(313, "bid", 64),
                  event(314, "buy", 71)]
        base = evaluate(PLAN, events, now=320)
        rows = evaluate(PLAN, iter(events), now=320, experiments=True)
        names = {"baseline", "two_closes", "target_10", "target_20", "stop_5", "stop_15", "hold"}
        self.assertEqual(len(base), 4)
        self.assertEqual(len(rows), 28)
        self.assertEqual({(r.variant, r.delay) for r in rows}, {(v, d) for v in names for d in (0, 2, 5, 10)})
        self.assertEqual(base, [r for r in rows if r.variant == "baseline"])
        for row in rows:
            expected = {"target_10": (312, 59), "target_20": (314, 69), "hold": (None, None)}
            self.assertEqual((row.exited_at, row.exit_cents), expected.get(row.variant, (313, 64)))
        high = replace(PLAN, maker=D(74), mode="SURGE")
        self.assertEqual(run([event(301, "ask", 74), event(303, "bid", 91)],
                             high, variant="target_20")[0].exit_cents, 88)

    def test_immediate_price_stops_alongside_delayed_recross(self):
        events = [event(301, "ask", 49), event(302, "sell", 44), event(303, "bid", 39),
                  event(304, "sell", 32), event(305, "close", 999)]
        for variant, stop in (("baseline", 39), ("two_closes", 39), ("stop_5", 44), ("stop_15", 32)):
            row = run(events, variant=variant)[0]
            self.assertEqual((row.trigger, row.exit_cents), ("stop", stop))

    def test_two_closes_excludes_partial_missing_and_interrupted_intervals(self):
        plan = replace(PLAN, sent_at=301)
        events = [
            event(302, "ask", 49), event(303, "spot", 999), event(305, "close", 999),
            event(310, "close", 999), event(315.1, "close", 999), event(320, "close", 999),
            event(325, "close", 1000), event(330, "close", 999), event(330, "spot", 999),
            event(335, "close", 998), event(336, "bid", 46),
        ]
        self.assertEqual(run(events, plan)[0].trigger_at, 303)
        partial = run(events, plan, now=334.999, variant="two_closes")[0]
        self.assertEqual((partial.status, partial.trigger), ("open", None))
        full = run(reversed(events), plan, variant="two_closes")[0]
        self.assertEqual((full.trigger, full.trigger_at, full.exited_at), ("recross", 335, 336))
        tied = [event(301, "ask", 49), event(305, "close", 1000), event(310, "close", 1000)]
        down = run(tied, replace(PLAN, side="Down"), variant="two_closes")[0]
        self.assertEqual((down.trigger, down.trigger_at), ("recross", 310))
        self.assertIsNone(run(tied, variant="two_closes")[0].trigger)

    def test_hold_uses_exact_baseline_entries_and_waits_for_official_result(self):
        for trigger in (event(304, "spot", 999), event(304, "bid", 65), event(304, "bid", 36)):
            events = [event(301, "sell", 49), event(303, "ask", 49), trigger, event(312, "sell", 40)]
            base = run(events)
            hold = run(events, now=900, result="yes", variant="hold")
            for delay in (0, 2, 5, 10):
                self.assertEqual(hold[delay].filled_at, base[delay].filled_at)
            self.assertEqual((hold[10].status, hold[10].trigger, hold[10].net), ("unfilled", "expired", None))
            self.assertEqual((hold[0].trigger, hold[0].exited_at, hold[0].fees, hold[0].net),
                             ("settlement", 900, D(".08"), D("1.96")))
            self.assertEqual(run(events, now=901, result="no", variant="hold")[0].net, D("-2.04"))
            self.assertEqual(run(events, now=901, variant="hold")[0].status, "open")
            self.assertIsNone(run(events, now=899, result="yes", variant="hold")[0].net)
