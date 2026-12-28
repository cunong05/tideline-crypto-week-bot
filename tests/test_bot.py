"""Unit tests for Tideline's tag, quantity, funding-gate and nonce logic."""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bind
import bot


class TagTests(unittest.TestCase):
    def test_tag_format(self):
        self.assertEqual(bot.make_tag("0123abcd", 7), "mf1.0123abcd.7")

    def test_tag_rejects_placeholder_commit(self):
        with self.assertRaises(ValueError):
            bot.make_tag("00000000", 1)

    def test_tag_rejects_bad_counter(self):
        with self.assertRaises(ValueError):
            bot.make_tag("0123abcd", 0)


class QtyTests(unittest.TestCase):
    def test_qty_floors_to_step(self):
        self.assertEqual(bot.format_qty("BTC", 0.123456789), "0.12345")
        self.assertEqual(bot.format_qty("ETH", 1.23456), "1.2345")
        self.assertEqual(bot.format_qty("SOL", 12.345), "12.34")

    def test_qty_rejects_unknown_coin(self):
        with self.assertRaises(ValueError):
            bot.format_qty("DOGE", 10.0)

    def test_qty_rejects_non_finite(self):
        with self.assertRaises(ValueError):
            bot.format_qty("BTC", float("inf"))


class PairTargetTests(unittest.TestCase):
    def test_positive_funding_builds_full_weight(self):
        self.assertAlmostEqual(bot.pair_target("BTC", 100000.0, 0.0000125),
                               22000.0)
        self.assertAlmostEqual(bot.pair_target("SOL", 100000.0, 0.0),
                               12000.0)

    def test_negative_funding_builds_nothing(self):
        self.assertEqual(bot.pair_target("ETH", 100000.0, -0.00001), 0.0)

    def test_weights_sum_to_half_equity(self):
        self.assertAlmostEqual(sum(bot.PAIR_WEIGHT.values()), 0.5)

    def test_eth_weight_and_unwind_threshold(self):
        self.assertAlmostEqual(bot.pair_target("ETH", 100000.0, 0.0001),
                               16000.0)
        self.assertLess(bot.FUNDING_UNWIND, bot.FUNDING_BUILD_MIN)


class NonceTests(unittest.TestCase):
    def test_nonce_shape_and_determinism(self):
        nonce = bind.compute_bind_nonce("predicted-crypto-week-02",
                                        "acct-1", "agt_example")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(nonce, bind.compute_bind_nonce(
            "predicted-crypto-week-02", "acct-1", "agt_example"))

    def test_nonce_depends_on_agent(self):
        self.assertNotEqual(
            bind.compute_bind_nonce("predicted-crypto-week-02", "a", "agt_1"),
            bind.compute_bind_nonce("predicted-crypto-week-02", "a", "agt_2"))


if __name__ == "__main__":
    unittest.main()
