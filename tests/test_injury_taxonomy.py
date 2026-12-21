"""
tests/test_injury_taxonomy.py
-----------------------------
Unit tests for canonical injury vocabulary and mapping logic.
"""

import unittest
from trainer.injury_taxonomy import (
    ARTICULAR_JOINTS,
    CONTRACTILE_MUSCLES,
    CANONICAL_REGIONS,
    resolve_canonical_region,
)


class TestInjuryTaxonomy(unittest.TestCase):
    def test_canonical_regions_match_contraindications_schema(self):
        """All 9 articular joints and 5 contractile muscles must be defined."""
        self.assertEqual(len(ARTICULAR_JOINTS), 9)
        self.assertEqual(len(CONTRACTILE_MUSCLES), 5)
        self.assertIn("lumbar_spine", CANONICAL_REGIONS)
        self.assertIn("shoulder_glenohumeral", CANONICAL_REGIONS)
        self.assertIn("knee_patellofemoral", CANONICAL_REGIONS)
        self.assertIn("hamstrings", CANONICAL_REGIONS)

    def test_resolve_canonical_region_aliases(self):
        """Arbitrary form inputs map accurately to canonical keys."""
        self.assertEqual(resolve_canonical_region("shoulder"), "shoulder_glenohumeral")
        self.assertEqual(
            resolve_canonical_region("right_shoulder"), "shoulder_glenohumeral"
        )
        self.assertEqual(resolve_canonical_region("knee"), "knee_patellofemoral")
        self.assertEqual(
            resolve_canonical_region("patellar tendon"), "knee_patellofemoral"
        )
        self.assertEqual(resolve_canonical_region("lower back"), "lumbar_spine")
        self.assertEqual(resolve_canonical_region("low_back"), "lumbar_spine")
        self.assertEqual(resolve_canonical_region("upper_back"), "thoracic_spine")
        self.assertEqual(resolve_canonical_region("hamstring"), "hamstrings")
        self.assertEqual(resolve_canonical_region("quads"), "quadriceps")
        self.assertEqual(resolve_canonical_region("achilles"), "calves_achilles")
        self.assertIsNone(resolve_canonical_region("unknown_xyz"))


if __name__ == "__main__":
    unittest.main()
