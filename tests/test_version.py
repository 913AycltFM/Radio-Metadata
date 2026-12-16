import unittest

from app.version import __version__


class VersionTests(unittest.TestCase):
    def test_version_is_current_alpha_for_stable_one_zero_release(self):
        self.assertEqual(__version__, "1.0.0-alpha.4")


if __name__ == "__main__":
    unittest.main()
