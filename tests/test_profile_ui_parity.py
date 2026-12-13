import re
import unittest
from pathlib import Path
from typing import get_args

from app.main import InputCreate
from app.output_registry import (
    OUTPUT_PROFILES,
    RDS_OUTPUT_PROFILES,
)


class ProfileUiParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_js = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(encoding="utf-8")

    def _options(self, anchor):
        start = self.app_js.index(anchor)
        end = self.app_js.index("</select></label>", start)
        return set(re.findall(r'<option value="([^"]+)"', self.app_js[start:end]))

    def test_input_selector_matches_every_backend_input_type(self):
        backend = set(get_args(InputCreate.model_fields["input_type"].annotation))
        frontend = self._options('<label>Connector type<select name="input_type"')
        self.assertEqual(frontend, backend)

    def test_general_output_selector_matches_only_general_profiles(self):
        frontend = self._options('<label>Output profile<select name="output_type"')
        self.assertEqual(frontend, set(OUTPUT_PROFILES))

    def test_rds_output_selector_matches_every_dedicated_rds_profile(self):
        frontend = self._options('<label>Encoder profile<select name="encoder_profile"')
        self.assertEqual(frontend, set(RDS_OUTPUT_PROFILES))

    def test_general_output_transport_defaults_match_registry(self):
        match = re.search(r"const profileTransports=\{([^}]+)\};", self.app_js)
        self.assertIsNotNone(match, "General output profile transport map is missing.")
        frontend = dict(re.findall(r'([a-z0-9_]+):"([^"]+)"', match.group(1)))
        backend = {key: profile.default_transport for key, profile in OUTPUT_PROFILES.items()}
        self.assertEqual(frontend, backend)

    def test_rds_output_form_submits_selected_profile_and_audemat_protocol(self):
        self.assertIn('encoder_profile=String(f.get("encoder_profile")||"uecp_rds_encoders")', self.app_js)
        self.assertIn('encoder_profile,station_id:', self.app_js)
        self.assertIn('encoder_profile==="audemat_fmb80_fmb50"?"audemat_ascii"', self.app_js)

    def test_audemat_rds_ui_defaults_to_udp(self):
        self.assertIn('profile==="audemat_fmb80_fmb50"?"udp"', self.app_js)
        self.assertIn('selectedProfile==="audemat_fmb80_fmb50"?"udp":"tcp"', self.app_js)

    def test_input_form_does_not_reference_sync_local_hook_outside_sync(self):
        self.assertNotIn('classList.toggle("hidden",hook||bc);form.onsubmit=saveInput;', self.app_js)
        self.assertIn('classList.toggle("hidden",hook||rb||ml||ms||nk||po||sk||rz||rn||rv||ss||av||ax||zn||zf||wo||xd||myt)', self.app_js)


if __name__ == "__main__":
    unittest.main()
