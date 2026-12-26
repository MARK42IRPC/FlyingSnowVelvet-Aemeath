"""Windows updater contracts that cannot be exercised by launching an elevated EXE in CI."""

from pathlib import Path
import unittest


class NativeUpdateCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.source = (root / "installer/windows/src/updater.c").read_text(encoding="utf-8-sig")
        cls.run_update = cls.source.split("static int run_update(", 1)[1]

    def test_first_option_is_not_skipped(self):
        # CommandLineToArgvW starts at argv[0]. The wWinMain tail omits the EXE.
        self.assertIn("CommandLineToArgvW(GetCommandLineW(), &argc)", self.source)
        self.assertIn("for (index = 1; index < argc; ++index)", self.source)
        self.assertIn('wcscmp(argument, L"--update-mode")', self.source)

    def test_only_marked_extractions_can_be_reclaimed_before_user_data_moves(self):
        sweep = self.source.split("static void cleanup_orphan_staging(", 1)[1].split(
            "static BOOL preserve_user_data(", 1
        )[0]
        self.assertIn("FSV_UPDATE_STAGING_MARKER", sweep)
        self.assertIn("FILE_ATTRIBUTE_REPARSE_POINT", sweep)
        self.assertLess(sweep.index("!is_regular_file(marker)"), sweep.index("delete_tree(candidate)"))
        self.assertIn("GetLastError() == ERROR_INVALID_PARAMETER", sweep)
        self.assertLess(self.run_update.index("!DeleteFileW(staging_marker)"),
                        self.run_update.index("!preserve_user_data("))
        self.assertIn('L"%ls.fsv-previous-*", install_root', self.source)

    def test_verified_tree_replaces_the_install_and_failure_restores_settings_first(self):
        steps = [
            "sha256_file_matches(", "fsv_extract_zip(", "marker_ready(staging)",
            "preserve_user_data(", "replace_install_directory(", "copy_state_file(",
        ]
        positions = [self.run_update.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        failure = self.run_update.split("\nfailure:\n", 1)[1]
        self.assertLess(failure.index("rollback_preserved_user("), failure.index("delete_tree(staging)"))
