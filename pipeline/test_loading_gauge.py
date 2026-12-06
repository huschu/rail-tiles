"""Loading gauge codes and the fit table.

Run: python3 -m unittest discover -s pipeline -p 'test_*.py'  (or `make test`)
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import classify as C
import geometry as G
import loading_gauge as LG
import manifest
from build_region import emit_zoom, loading_gauge_of, raw_poly, segment_chain
from test_segments import BASE, LAT, arc, chained, emitted, extent_m, way

def gauges(ways, z):
    """(profile, start m, end m) of each sub-chain at zoom z, south to north."""
    return sorted(((s["loading_gauge"], *extent_m(s)) for s in segment_chain(chained(ways), z, LAT)),
                  key=lambda t: t[1])


class Table(unittest.TestCase):
    def test_no_pair_is_both_admitted_and_rejected(self):
        for track, vehicles in LG.TABLE["admits"].items():
            self.assertFalse(set(vehicles) & set(LG.TABLE["rejects"].get(track, ())), track)

    def test_admits_is_transitive(self):
        for track, vehicles in LG.TABLE["admits"].items():
            for v in vehicles:
                for inner in LG.TABLE["admits"].get(v, ()):
                    self.assertTrue(LG.admits(track, inner), (track, v, inner))

    def test_a_profile_inside_another_rejects_it(self):
        for track, vehicles in LG.TABLE["admits"].items():
            for v in vehicles:
                self.assertIs(LG.admits(v, track), False, (v, track))

    def test_aliases_name_profiles_not_other_aliases(self):
        for alias, code in LG.TABLE["aliases"].items():
            self.assertNotIn(code, LG.TABLE["aliases"], alias)


class Fit(unittest.TestCase):
    def test_spellings_of_one_profile_share_a_code(self):
        self.assertEqual({LG.code("PPI"), LG.code("TSI_G1"), LG.code("G1")}, {"G1"})
        self.assertEqual(LG.code("UIC_B+"), LG.code("TSI_GB1"))

    def test_unknown_value_stays_as_tagged(self):
        self.assertEqual(LG.code(" W6A,  W7 "), "W6A, W7")
        self.assertEqual(LG.code("yes"), "yes")
        self.assertIsNone(LG.code(""))

    def test_case_does_not_matter_for_a_known_profile(self):
        self.assertEqual(LG.code("tsi_gc"), "GC")
        self.assertEqual(LG.code("ebv 1"), "EBV 1")

    def test_list_of_ranked_profiles_is_the_one_admitting_the_rest(self):
        self.assertEqual(LG.code("TSI_GA;TSI_GB"), "GB")
        self.assertEqual(LG.code("G1, GC"), "GC")
        self.assertEqual(LG.code("TSI_G2;TSI_GB"), "TSI_G2;TSI_GB")
        self.assertEqual(LG.code("TSI_GA;W8"), "TSI_GA;W8")

    def test_uic_c_is_not_ranked(self):
        # The OSM wiki lists both TSI_G2 and TSI_GC under UIC_C.
        self.assertEqual(LG.code("UIC_C"), "UIC_C")
        self.assertIsNone(LG.admits("UIC_C", "GB"))

    def test_g2_and_gb_do_not_fit_each_other(self):
        self.assertIs(LG.admits("G2", "GB"), False)
        self.assertIs(LG.admits("GB", "G2"), False)
        self.assertIs(LG.admits("G2", "GA"), True)

    def test_nsw_widths_are_its_named_outlines(self):
        self.assertEqual({LG.code("2970"), LG.code("2.97m"), LG.code("2.97M")}, {"NSW Narrow"})
        self.assertEqual(LG.code("3200"), "NSW Wide")
        self.assertIs(LG.admits("NSW Wide", "NSW Medium"), True)
        self.assertIs(LG.admits("NSW Medium", "NSW Extended Medium"), False)
        self.assertIsNone(LG.admits("NSW Wide", "GC"))

    def test_families_are_not_compared(self):
        self.assertIsNone(LG.admits("GC", "EBV 1"))
        self.assertIsNone(LG.admits("EBV 4", "G1"))

    def test_narrowed_takes_tighter_profiles_and_ignores_unranked_ones(self):
        self.assertEqual(LG.narrowed("GC", ["GB", None, "GA", "GB"]), "GA")
        self.assertEqual(LG.narrowed("GA", ["GC"]), "GA")
        self.assertEqual(LG.narrowed("GC", ["EBV 3", "yes"]), "GC")
        self.assertIsNone(LG.narrowed("GC", ["G2", "GB"]))
        self.assertIsNone(LG.narrowed("GC", ["GB", "G2"]))

    def test_shared_takes_the_tagged_track_when_the_other_has_none(self):
        self.assertEqual(LG.shared(None, [None, "GC", "G1"]), "G1")
        self.assertEqual(LG.shared("GC", []), "GC")
        self.assertIsNone(LG.shared(None, [None]))

    def test_way_reads_the_tag_through_its_aliases(self):
        self.assertEqual(loading_gauge_of(dict(BASE, loading_gauge="TSI_GC")), "GC")
        planned = {"railway": "construction", "construction:railway": "rail",
                   "loading_gauge": "TSI_GA", "construction:loading_gauge": "TSI_GC"}
        self.assertEqual(loading_gauge_of(planned), "GC")
        self.assertEqual(C.emit_props(BASE, None, loading_gauge="GC")["loading_gauge"], "GC")
        self.assertNotIn("loading_gauge", C.emit_props(BASE, None))


class AlongALine(unittest.TestCase):
    """z6 at 48° N: runs under ~1.2 km merge into a neighbour."""

    def test_short_tight_stretch_sets_the_whole_run(self):
        ways = [way("wA", 0, 20000, loading_gauge="TSI_GC"), way("wB", 20000, 20030, loading_gauge="PPI"),
                way("wC", 20030, 40000, loading_gauge="TSI_GC")]
        self.assertEqual(gauges(ways, 6), [("G1", 0, 40000)])

    def test_tight_stretch_keeps_its_extent_where_it_resolves(self):
        ways = [way("wA", 0, 20000, loading_gauge="TSI_GC"), way("wB", 20000, 23000, loading_gauge="PPI"),
                way("wC", 23000, 40000, loading_gauge="TSI_GC")]
        self.assertEqual(gauges(ways, 6),
                         [("GC", 0, 20000), ("G1", 20000, 23000), ("GC", 23000, 40000)])

    def test_short_untagged_gap_does_not_unset_the_run(self):
        ways = [way("wA", 0, 20000, loading_gauge="TSI_GC"), way("wB", 20000, 20030),
                way("wC", 20030, 40000, loading_gauge="TSI_GC")]
        self.assertEqual(gauges(ways, 6), [("GC", 0, 40000)])

    def test_short_tagged_stretch_does_not_tag_an_untagged_line(self):
        ways = [way("wA", 0, 20000), way("wB", 20000, 20030, loading_gauge="TSI_GC"),
                way("wC", 20030, 40000)]
        self.assertEqual(gauges(ways, 6), [(None, 0, 40000)])

    def test_short_stretch_the_table_cannot_rank_changes_nothing(self):
        for odd in ("EBV 3", "yes", "W6A, W7"):
            ways = [way("wA", 0, 20000, loading_gauge="TSI_GC"), way("wB", 20000, 20030, loading_gauge=odd),
                    way("wC", 20030, 40000, loading_gauge="TSI_GC")]
            self.assertEqual(gauges(ways, 6), [("GC", 0, 40000)], odd)

    def test_tight_stretch_sets_its_run_whatever_else_cuts_the_line(self):
        ways = [way("wA", 0, 10000, loading_gauge="TSI_GC"), way("wB", 10000, 20000, loading_gauge="TSI_GC"),
                way("wC", 20000, 20030, loading_gauge="PPI"), way("wD", 20030, 40000, loading_gauge="TSI_GC")]
        ways[0]["props"]["maxspeed"] = "100"
        ways[2]["props"][C.ROUTE_SET] = frozenset({"r1"})
        self.assertEqual(gauges(ways, 6), [("G1", 0, 10000), ("G1", 10000, 20000),
                                           ("G1", 20000, 20030), ("G1", 20030, 40000)])

    def test_runs_that_end_up_with_one_profile_are_one_feature(self):
        ways = [way("wA", 0, 10000, loading_gauge="TSI_GC"), way("wB", 10000, 10030, loading_gauge="PPI"),
                way("wC", 10030, 20000, loading_gauge="TSI_GC"), way("wD", 20000, 25000, loading_gauge="PPI")]
        self.assertEqual(gauges(ways, 6), [("G1", 0, 25000)])


def raw_emitted(ways, z):
    return [f["properties"] for f in emit_zoom([raw_poly(w) for w in ways], z, LAT, is_chain=False)]


def drawn(feats):
    return [(f["osm_id"], f.get("loading_gauge"), f.get("absorbed")) for f in feats]


class ParallelTracks(unittest.TestCase):
    """Two tracks a few metres apart are drawn as one up to z14."""

    def test_a_tag_on_one_track_does_not_keep_both_drawn(self):
        for z in (7, 11):
            ways = [arc("wA", 3000, loading_gauge="TSI_GC"), arc("wB", 3008)]
            self.assertEqual(drawn(emitted(ways, z)), [("wA", "GC", "wB")], z)

    def test_untagged_survivor_takes_the_profile_of_the_track_it_absorbed(self):
        ways = [arc("wNone", 3000), arc("wTag", 3004, loading_gauge="TSI_GC", maxspeed="x")]
        self.assertEqual(drawn(raw_emitted(ways, 13)), [("wNone", "GC", "wTag")])
        ways = [arc("wNone", 3000), arc("wTag", 3008, loading_gauge="TSI_GC", maxspeed="x")]
        self.assertEqual(drawn(emitted(ways, 11)), [("wNone", "GC", "wTag")])

    def test_survivor_takes_the_tighter_profile(self):
        ways = [arc("wWide", 3000, loading_gauge="TSI_GC"),
                arc("wTight", 3004, loading_gauge="PPI", maxspeed="x")]
        self.assertEqual(drawn(raw_emitted(ways, 13)), [("wWide", "G1", "wTight")])

    def test_survivor_keeps_its_profile_beside_one_the_table_cannot_rank(self):
        ways = [arc("wA", 3000, loading_gauge="TSI_GC"),
                arc("wB", 3004, loading_gauge="UIC_C", maxspeed="x")]
        self.assertEqual(drawn(raw_emitted(ways, 13)), [("wA", "GC", "wB")])

    def test_tracks_are_drawn_apart_above_the_collapse(self):
        ways = [arc("wNone", 3000), arc("wTag", 3004, loading_gauge="TSI_GC")]
        self.assertEqual(sorted(drawn(raw_emitted(ways, 15))),
                         [("wNone", None, None), ("wTag", "GC", None)])


class Manifest(unittest.TestCase):
    def test_manifest_carries_the_table(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "europe-t.pmtiles"), "wb") as f:
                f.write(b"PMTiles\x03" + bytes(119))
            out = os.path.join(d, "manifest.json")
            argv = ["manifest.py", "--archives-dir", d, "--tag", "t", "--base-url", "https://example.org",
                    "--build-id", "b", "--osm-timestamp", "o", "--out", out]
            with unittest.mock.patch.object(sys, "argv", argv), contextlib.redirect_stderr(io.StringIO()):
                manifest.main()
            with open(out) as f:
                self.assertEqual(json.load(f)["loadingGauges"], LG.TABLE)


if __name__ == "__main__":
    unittest.main()
