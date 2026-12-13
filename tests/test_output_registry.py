import unittest

from app.output_registry import (
    OUTPUT_PROFILES,
    OUTPUT_PROFILE_TYPES,
    RDS_OUTPUT_PROFILES,
    RDS_OUTPUT_PROFILE_TYPES,
)


class OutputRegistryTests(unittest.TestCase):
    def test_general_and_rds_profiles_are_disjoint(self):
        self.assertFalse(OUTPUT_PROFILE_TYPES & RDS_OUTPUT_PROFILE_TYPES)

    def test_every_general_profile_has_complete_registry_metadata(self):
        self.assertEqual(OUTPUT_PROFILE_TYPES, frozenset(OUTPUT_PROFILES))
        for profile_id, profile in OUTPUT_PROFILES.items():
            with self.subTest(profile_id=profile_id):
                self.assertEqual(profile.profile_id, profile_id)
                self.assertTrue(profile.label)
                self.assertTrue(profile.default_transport)
                self.assertEqual(profile.section, "outputs")
                self.assertIn(profile.adapter_status, {"implemented", "generic", "planned"})

    def test_every_rds_profile_stays_in_rds_outputs(self):
        self.assertEqual(RDS_OUTPUT_PROFILE_TYPES, frozenset(RDS_OUTPUT_PROFILES))
        for profile_id, profile in RDS_OUTPUT_PROFILES.items():
            with self.subTest(profile_id=profile_id):
                self.assertEqual(profile.profile_id, profile_id)
                self.assertEqual(profile.section, "rds_outputs")

    def test_only_verified_rds_drivers_are_marked_implemented(self):
        self.assertEqual(RDS_OUTPUT_PROFILES["uecp_rds_encoders"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["2wcom_c02_rds"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["orban_optimod"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["breakawayone_rds"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["deva_smartgen_rds"].adapter_status, "implemented")
        for profile_id, profile in RDS_OUTPUT_PROFILES.items():
            if profile_id not in {"uecp_rds_encoders", "2wcom_c02_rds", "audemat_fmb80_fmb50", "breakawayone_rds", "deva_smartgen_rds", "orban_optimod"}:
                with self.subTest(profile_id=profile_id):
                    self.assertEqual(profile.adapter_status, "planned")

    def test_unimplemented_vendor_profiles_are_not_marked_implemented(self):
        planned_profiles = {
            "all_in_media_radio_app_api",
            "breakawayone_hd_cores",
            "fraunhofer_dab_drm",
            "xperi_ibiquity_hd_radio",
        }
        for profile_id in planned_profiles:
            with self.subTest(profile_id=profile_id):
                self.assertEqual(OUTPUT_PROFILES[profile_id].adapter_status, "planned")


if __name__ == "__main__":
    unittest.main()
