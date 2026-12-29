"""CUSIP succession: the reviewed map, its loader, and the finder that proposes entries."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import build_database
import find_cusip_changes as finder


class SuccessorMapTests(unittest.TestCase):
    def load(self, successors: dict[str, str]) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "successors.json"
            path.write_text(json.dumps({"successors": {old: {"cusip": new} for old, new in successors.items()}}))
            return build_database.load_cusip_successors(path)[0]

    def test_chains_resolve_to_the_current_cusip(self) -> None:
        self.assertEqual(self.load({"N72482123": "N72482149", "N72482149": "N72482206"}),
                         {"N72482123": "N72482206", "N72482149": "N72482206"})

    def test_cycles_and_malformed_cusips_are_rejected(self) -> None:
        for bad in ({"30231G102": "30231G102"}, {"30231G102": "30233Q108", "30233Q108": "30231G102"},
                    {"30231G102": "30233q108"}, {"30231G": "30233Q108"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "CUSIP successor map"):
                self.load(bad)

    def test_committed_map_is_reviewed_and_consistent(self) -> None:
        payload = json.loads(build_database.CUSIP_SUCCESSORS.read_text(encoding="utf-8"))
        resolved, _ = build_database.load_cusip_successors()
        self.assertEqual(resolved["30231G102"], "30233Q108")  # Exxon Mobil
        self.assertEqual(resolved["438516106"], "438516205")  # Honeywell, not its aerospace spin-off
        accepted = {(old, entry["cusip"]) for old, entry in payload["successors"].items()}
        ruled_out = {(entry["old"], entry["new"]) for entry in payload["not_successors"]}
        self.assertFalse(accepted & ruled_out)
        self.assertTrue(all(entry["reason"] for entry in payload["not_successors"]))


class FinderTests(unittest.TestCase):
    OLD, NEW, SPIN, OTHER = 1, 2, 3, 4
    SECURITIES = {
        OLD: ("438516106", "HONEYWELL INTL INC COM E", "COM", ""),
        NEW: ("438516205", "HONEYWELL INTL INC", "COM", "HON"),
        SPIN: ("43849R105", "HONEYWELL AEROSPACE INC", "COM", "HONA"),
        OTHER: ("G77676123", "SAFEGUARD ACQUISITION CORP", "UNIT 01/01/2030", ""),
    }

    def test_reverse_split_with_a_spin_off_yields_one_successor(self) -> None:
        previous = {m: {self.OLD: 100.0} for m in range(10)}
        current = {m: {self.NEW: 50.0, **({self.SPIN: 50.0} if m else {})} for m in range(10)}
        items = finder.compare(previous, current, 5)
        self.assertEqual({(i["old"], i["new"], i["moved"], i["share_ratio"]) for i in items},
                         {(self.OLD, self.NEW, 10, 0.5), (self.OLD, self.SPIN, 9, 0.5)})
        likely, rejected = finder.classify(items, self.SECURITIES)
        self.assertEqual([i["new"][0] for i in likely], ["438516205"])
        self.assertEqual([i["new"][0] for i in rejected], ["43849R105"])

    def test_established_security_is_not_a_successor(self) -> None:
        """Holders switching into a stock that was already widely held is a trade or a merger."""
        previous = {**{m: {self.OLD: 1.0} for m in range(10)}, **{m: {self.NEW: 1.0} for m in range(10, 30)}}
        current = {m: {self.NEW: 1.0} for m in range(30)}
        self.assertEqual(finder.compare(previous, current, 5), [])

    def test_unit_separation_is_ignored(self) -> None:
        shares = ("G77676107", "SAFEGUARD ACQUISITION CORP", "CL A ORD SHS", "")
        self.assertTrue(finder.is_unit_separation(self.SECURITIES[self.OTHER], shares))
        carnival = ("143658300", "CARNIVAL CORP COMMON STOCK E", "UNIT", "")
        self.assertFalse(finder.is_unit_separation(carnival, ("G2004J103", "CARNIVAL CORP LTD", "COMMON SHARES", "")))

    def test_names_agree_ignores_suffixes_but_not_different_issuers(self) -> None:
        self.assertTrue(finder.names_agree("Exxon Mobil Corp Com", "EXXONMOBIL HOLDINGS CORP"))
        self.assertFalse(finder.names_agree("WESTROCK CO COM", "SMURFIT WESTROCK PLC"))


if __name__ == "__main__":
    unittest.main()
