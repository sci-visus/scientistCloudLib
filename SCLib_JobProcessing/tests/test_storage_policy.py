"""Quota, rate, consent, and S3 inventory checks. No MongoDB and no network."""

import unittest

from SCLib_StoragePolicy import (
    consent_is_current,
    counts_as_local,
    inventory_problems,
    monthly_usd,
    quota_headroom,
    stored_bytes,
)


class StoragePolicyTests(unittest.TestCase):
    def test_monthly_cost_is_ten_dollars_per_decimal_terabyte(self):
        self.assertEqual(monthly_usd(10 ** 12, 10), 10.0)
        self.assertEqual(monthly_usd(5 * 10 ** 11, 10), 5.0)
        self.assertEqual(monthly_usd(0, 10), 0.0)

    def test_quota_headroom(self):
        self.assertEqual(quota_headroom(70, 20, 100), 10)
        self.assertLess(quota_headroom(90, 20, 100), 0)

    def test_stored_bytes_prefers_local_bytes_then_gib(self):
        self.assertEqual(stored_bytes({"local_bytes": 50}), 50)
        self.assertEqual(stored_bytes({"total_size": 1}), 1024 ** 3)

    def test_moved_dataset_does_not_count_as_local(self):
        self.assertFalse(counts_as_local({"storage_backend": "s3", "s3_verify": {"file_count": 1}}))
        self.assertTrue(counts_as_local({"storage_backend": "local", "total_size": 2}))
        self.assertTrue(counts_as_local({"storage_backend": "s3"}))

    def test_consent_is_stale_when_rate_or_destination_changes(self):
        from SCLib_StoragePolicy import rate_version, usd_per_tb_month
        good = {
            "rate_version": rate_version(),
            "usd_per_tb_month": usd_per_tb_month(),
            "endpoint": "https://s3.example",
            "bucket": "lab",
        }
        self.assertTrue(consent_is_current(good, "https://s3.example", "lab"))
        self.assertFalse(consent_is_current(good, "https://other.example", "lab"))
        self.assertFalse(consent_is_current(good, "https://s3.example", "other"))
        changed = dict(good, rate_version="old")
        self.assertFalse(consent_is_current(changed, "https://s3.example", "lab"))

    def test_inventory_requires_size_and_checksum(self):
        local = {"upload/a.bin": {"size": 3, "sha256": "abc"}}
        self.assertEqual(
            inventory_problems(local, {})["missing"],
            ["upload/a.bin"],
        )
        self.assertEqual(
            inventory_problems(local, {"upload/a.bin": {"size": 2, "sha256": "abc"}})["mismatched"],
            ["upload/a.bin"],
        )
        self.assertEqual(
            inventory_problems(local, {"upload/a.bin": {"size": 3, "sha256": "nope"}})["mismatched"],
            ["upload/a.bin"],
        )
        clear = inventory_problems(local, {"upload/a.bin": {"size": 3, "sha256": "abc"}})
        self.assertEqual(clear["missing"], [])
        self.assertEqual(clear["mismatched"], [])


if __name__ == "__main__":
    unittest.main()
