"""Offline tests for deployment_keys: ids at the source, one unique label per deployment downstream.

  cd k360-org-report/scripts && python3 -m unittest test_deployment_keys

Cloud Tracker names are not unique: over 30 days the billing index holds more distinct deployment.id values
than deployment.name values. Everything downstream is keyed by the name, so the name must be unique before it
is used as a key. The id is the key at the source and the label is derived from it.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from deployment_keys import Labeler, relabel_buckets  # noqa: E402

A = "a" * 32
B = "b" * 32
C = "c" * 32


def made(*pairs) -> Labeler:
    labeler = Labeler()
    for dep_id, name in pairs:
        labeler.register(dep_id, name)
    labeler.finalize()
    return labeler


class LabelTests(unittest.TestCase):
    def test_a_unique_name_is_its_own_label(self):
        labeler = made((A, "prod"), (B, "staging"))
        self.assertEqual(labeler.label(A), "prod")
        self.assertEqual(labeler.label(B), "staging")

    def test_two_ids_sharing_a_name_each_get_a_suffix_from_their_id(self):
        labeler = made((A, "prod"), (B, "prod"), (C, "other"))
        self.assertEqual(labeler.label(A), "prod [aaaaaaaa]")
        self.assertEqual(labeler.label(B), "prod [bbbbbbbb]")
        self.assertEqual(labeler.label(C), "other")

    def test_the_labels_do_not_depend_on_the_order_the_ids_were_seen(self):
        one = made((A, "prod"), (B, "prod"))
        two = made((B, "prod"), (A, "prod"))
        self.assertEqual((one.label(A), one.label(B)), (two.label(A), two.label(B)))

    def test_a_rename_is_one_deployment_under_its_latest_name(self):
        labeler = Labeler()
        labeler.register(A, "old name")
        labeler.register(A, "new name")       # the pre-pass sends each id's latest name last
        labeler.finalize()
        self.assertEqual(labeler.label(A), "new name")
        self.assertEqual(labeler.ids(), {"new name": A})

    def test_an_id_with_no_name_has_no_label(self):
        labeler = made((A, "prod"))
        self.assertIsNone(labeler.label(B))
        self.assertIsNone(labeler.label(B, ""))
        self.assertIsNone(labeler.label("", "prod"))

    def test_an_id_the_pre_pass_missed_takes_its_name_unless_another_id_holds_it(self):
        labeler = made((A, "prod"), (B, "staging"))
        self.assertEqual(labeler.label(C, "qa"), "qa")
        self.assertEqual(labeler.label(C, "qa"), "qa")                       # stable on the second call
        self.assertEqual(labeler.label("d" * 32, "prod"), "prod [dddddddd]")   # A already holds "prod"
        self.assertEqual(labeler.label(A), "prod")

    def test_a_late_id_never_takes_a_plain_name_the_pre_pass_suffixed(self):
        labeler = made((A, "prod"), (B, "prod"))
        self.assertEqual(labeler.label(C, "prod"), "prod [cccccccc]")

    def test_the_label_to_id_map_is_one_to_one(self):
        labeler = made((A, "prod"), (B, "prod"), (C, "other"))
        ids = labeler.ids()
        self.assertEqual(len(ids), len(set(ids.values())))
        self.assertEqual(ids["other"], C)

    def test_the_base_name_and_collisions_are_recoverable_from_a_label(self):
        labeler = made((A, "prod"), (B, "prod"), (C, "other"))
        self.assertEqual(labeler.base_name("prod [aaaaaaaa]"), "prod")
        self.assertTrue(labeler.collided("prod [aaaaaaaa]"))
        self.assertEqual(labeler.base_name("other"), "other")
        self.assertFalse(labeler.collided("other"))


class RelabelTests(unittest.TestCase):
    def agg(self):
        def bucket(dep_id, name, ecu):
            return {"key": dep_id, "doc_count": 1, "ecu": {"value": ecu},
                    "dep_name": {"buckets": [{"key": name}] if name else []}}
        return {"buckets": [bucket(A, "prod", 10.0), bucket(B, "prod", 5.0), bucket(C, None, 1.0)], "sum_other_doc_count": 0}

    def test_every_bucket_key_becomes_the_unique_label_and_keeps_its_id(self):
        labeler = made((A, "prod"), (B, "prod"))
        agg = relabel_buckets(self.agg(), labeler)
        self.assertEqual([b["key"] for b in agg["buckets"]], ["prod [aaaaaaaa]", "prod [bbbbbbbb]"])
        self.assertEqual([b["deployment_id"] for b in agg["buckets"]], [A, B])
        self.assertEqual([b["ecu"]["value"] for b in agg["buckets"]], [10.0, 5.0])

    def test_a_bucket_with_no_name_is_dropped_as_the_name_terms_always_dropped_it(self):
        agg = relabel_buckets(self.agg(), made((A, "prod"), (B, "staging")))
        self.assertNotIn(C, [b["deployment_id"] for b in agg["buckets"]])

    def test_other_keys_of_the_aggregation_are_kept(self):
        agg = relabel_buckets(self.agg(), made((A, "prod")))
        self.assertEqual(agg["sum_other_doc_count"], 0)

    def test_an_empty_or_missing_aggregation_is_returned_as_it_is(self):
        self.assertEqual(relabel_buckets({}, Labeler())["buckets"], [])
        self.assertEqual(relabel_buckets(None, Labeler())["buckets"], [])


if __name__ == "__main__":
    unittest.main()
