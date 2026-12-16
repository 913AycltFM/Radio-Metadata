import unittest

from app.output_registry import (
    OUTPUT_PROFILES,
    OUTPUT_PROFILE_TYPES,
    RDS_OUTPUT_PROFILES,
    RDS_OUTPUT_PROFILE_TYPES,
)
from app.outputs import OUTPUT_ADAPTERS
from app.rds.drivers import RDS_DRIVER_HANDLERS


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

    def test_general_output_ui_profiles_and_default_transports_match_registry(self):
        from pathlib import Path
        import re

        app_js = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(encoding="utf-8")
        selector_start = app_js.index('<select name="output_type"')
        selector_end = app_js.index("</select>", selector_start)
        ui_profiles = set(re.findall(
            r'<option value="([a-z0-9_]+)"',
            app_js[selector_start:selector_end],
        ))
        self.assertEqual(ui_profiles, OUTPUT_PROFILE_TYPES)

        mapping_start = app_js.index("const profileTransports={")
        mapping_end = app_js.index("};profileSelector.onchange", mapping_start)
        ui_transports = dict(re.findall(
            r'([a-z0-9_]+):"([a-z]+)"',
            app_js[mapping_start:mapping_end],
        ))
        self.assertEqual(set(ui_transports), OUTPUT_PROFILE_TYPES)
        for profile_id, profile in OUTPUT_PROFILES.items():
            with self.subTest(profile_id=profile_id):
                self.assertEqual(ui_transports[profile_id], profile.default_transport)

    def test_only_verified_rds_drivers_are_marked_implemented(self):
        self.assertEqual(RDS_OUTPUT_PROFILES["uecp_rds_encoders"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["2wcom_c02_rds"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["orban_optimod"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["breakawayone_rds"].adapter_status, "implemented")
        self.assertEqual(RDS_OUTPUT_PROFILES["audemat_fmb80_fmb50"].adapter_status, "implemented")
        for profile_id, profile in RDS_OUTPUT_PROFILES.items():
            if profile_id not in {"uecp_rds_encoders", "2wcom_c02_rds", "audemat_fmb80_fmb50", "breakawayone_rds", "orban_optimod"}:
                with self.subTest(profile_id=profile_id):
                    self.assertEqual(profile.adapter_status, "planned")

    def test_implemented_general_profiles_have_a_delivery_handler(self):
        explicit_handlers = {
            "npr_composer_playlist",
            "odr_padenc_itel",
            "orban_opticodec",
            "streams",
            "track_history_xml_html",
            "send_email",
            "telegram_chat_message",
            "groupme_chat_message",
        }
        registered = set(OUTPUT_ADAPTERS.profile_ids()) | explicit_handlers
        implemented = {
            profile_id for profile_id, profile in OUTPUT_PROFILES.items()
            if profile.adapter_status == "implemented"
        }
        self.assertEqual(implemented, registered)

    def test_implemented_rds_profiles_have_a_registered_driver(self):
        implemented = {
            profile_id for profile_id, profile in RDS_OUTPUT_PROFILES.items()
            if profile.adapter_status == "implemented"
        }
        self.assertEqual(implemented, set(RDS_DRIVER_HANDLERS))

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

    def test_general_and_rds_output_forms_cover_registry_and_model_fields(self):
        import ast
        from pathlib import Path
        import re

        root = Path(__file__).resolve().parents[1]
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        main_py = ast.parse((root / "app" / "main.py").read_text(encoding="utf-8"))

        model_fields = {}
        for node in main_py.body:
            if isinstance(node, ast.ClassDef) and node.name in {"OutputCreate", "RDSOutput"}:
                model_fields[node.name] = {
                    item.target.id for item in node.body
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
                }

        self.assertEqual(set(model_fields), {"OutputCreate", "RDSOutput"})

        save_output_start = app_js.index("function saveOutput")
        save_output_end = app_js.index("\nasync function deleteOutput", save_output_start)
        save_output_source = app_js[save_output_start:save_output_end]
        for field in model_fields["OutputCreate"]:
            with self.subTest(model="OutputCreate", field=field):
                self.assertIn(field, save_output_source)

        save_rds_start = app_js.index("function saveRdsOutput")
        save_rds_end = app_js.index("\nasync function deleteRdsOutput", save_rds_start)
        save_rds_source = app_js[save_rds_start:save_rds_end]
        for field in model_fields["RDSOutput"]:
            with self.subTest(model="RDSOutput", field=field):
                self.assertIn(field, save_rds_source)

        rds_selector_start = app_js.index('<select name="encoder_profile"')
        rds_selector_end = app_js.index("</select>", rds_selector_start)
        rds_ui_profiles = set(re.findall(
            r'<option value="([a-z0-9_]+)"',
            app_js[rds_selector_start:rds_selector_end],
        ))
        self.assertEqual(rds_ui_profiles, RDS_OUTPUT_PROFILE_TYPES)


if __name__ == "__main__":
    unittest.main()
