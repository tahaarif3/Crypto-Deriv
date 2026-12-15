import unittest
from dataclasses import replace
from decimal import Decimal as D

from performance.engine import evaluate
from performance.models import Event, Plan


PLAN = Plan("BTC", "KXBTC15M-A", "Up", "FLIP", 300, 900, 4, D(49), D(1000))


def event(ts, kind, price, size=4):
    return Event(ts, kind, D(str(price)), D(str(size)))


def run(events, plan=PLAN, now=850, result=None, variant="baseline"):
    return {r.delay: r for r in evaluate(plan, events, now=now, result=result) if r.variant == variant}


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
