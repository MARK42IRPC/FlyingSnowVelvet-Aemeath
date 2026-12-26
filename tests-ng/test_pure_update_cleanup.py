"""Compatibility overlays and native handoff from the installed app directory."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from lib.core.event.center import Event, EventCenter, EventType
from lib.script import update_manager
from lib.script.app import update_installer as installer, update_locks, workbench_helper_entry


SITE = Path("runtime/python311/Lib/site-packages")
OLD = Path("tokenizers/tokenizers.cp311-win_amd64.pyd")
NEW = Path("tokenizers/tokenizers.pyd")
DECODERS = Path("tokenizers/decoders/__init__.py")
INFO = Path("tokenizers-0.15.0.dist-info")
MARKER = b"FSV-OFFLINE-PAYLOAD-2\n"


class UpdateCleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "install"
        self.app = self.root / "app"
        self.site = self.root / SITE
        self.app.mkdir(parents=True)
        self.site.mkdir(parents=True)
        self.marker = self.root / ".fsv-install-root"
        self.marker.write_bytes(MARKER)
        self.archive = self.base / "resource.zip"
        self.pending = self.base / "pending"
        self.enterContext(patch.object(installer, "pending_overlay_root", return_value=self.pending))
        self.enterContext(patch.object(installer, "_PROJECT_ROOT", self.app))
        # Substitute small fixtures for the four files shipped in pre3 through pre6V2.
        self.legacy = {OLD: b"old pyd", INFO / "METADATA": b"old", INFO / "WHEEL": b"wheel", INFO / "REQUESTED": b""}
        self.assertEqual(set(self.legacy), set(installer._OLD_TOKENIZERS_FILES))
        self.enterContext(patch.object(installer, "_OLD_TOKENIZERS_FILES", {
            name: hashlib.sha256(data).hexdigest() for name, data in self.legacy.items()
        }))
        self.current = {NEW: b"new pyd", DECODERS: b"DecodeStream = decoders.DecodeStream\n"}

    def write_site(self, files):
        for name, data in files.items():
            path = self.site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def write_archive(self, files):
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(".fsv-install-root", MARKER)
            for name, data in files.items():
                bundle.writestr(name.as_posix(), data)

    def test_overlay_cleans_only_confirmed_obsolete_files(self):
        self.write_site(self.legacy)
        self.write_site({INFO / "notes.txt": b"keep", Path("tokenizers/extra.pyd"): b"custom"})
        user = self.app / "resc/user/settings.json"
        user.parent.mkdir(parents=True)
        user.write_bytes(b"keep")
        self.write_archive({SITE / name: data for name, data in self.current.items()})
        outcome = installer.install_resource_bundle(self.archive, self.app)
        self.assertEqual(outcome.locked, ())
        for item in self.legacy:
            self.assertFalse((self.site / item).exists())
        self.assertEqual((self.site / NEW).read_bytes(), self.current[NEW])
        self.assertEqual((self.site / INFO / "notes.txt").read_bytes(), b"keep")
        self.assertEqual((self.site / "tokenizers/extra.pyd").read_bytes(), b"custom")
        self.assertEqual(user.read_bytes(), b"keep")

    def test_first_start_after_old_client_overlay_repairs_even_without_pending_manifest(self):
        self.write_site({**self.legacy, **self.current})
        self.assertEqual(installer.apply_pending_overlay(), ())
        self.assertFalse((self.site / OLD).exists())
        self.assertFalse((self.site / INFO).exists())
        self.assertFalse(self.pending.exists())
        self.assertEqual(installer.apply_pending_overlay(), ())
        self.assertEqual((self.site / NEW).read_bytes(), self.current[NEW])

    def test_same_size_stale_updater_and_tokenizers_are_replaced_before_cleanup(self):
        self.write_site(self.legacy)
        self.write_site({name: b"x" * len(data) for name, data in self.current.items()})
        updater = self.app / "FSVUpdater.exe"
        updater.write_bytes(b"old")
        self.write_archive({
            Path("app/FSVUpdater.exe"): b"new",
            **{SITE / name: data for name, data in self.current.items()},
        })
        outcome = installer.install_resource_bundle(self.archive, self.app)
        self.assertEqual(outcome.locked, ())
        self.assertEqual(updater.read_bytes(), b"new")
        for name, data in self.current.items():
            self.assertEqual((self.site / name).read_bytes(), data)
        self.assertFalse((self.site / OLD).exists())

    def test_partial_or_dual_extension_bundle_does_not_trigger_cleanup(self):
        self.write_site({**self.legacy, **self.current})
        for files in ({NEW: b"new"}, {**self.current, OLD: self.legacy[OLD]}):
            with self.subTest(files=list(files)):
                self.write_archive({SITE / name: data for name, data in files.items()})
                installer.install_resource_bundle(self.archive, self.app)
                self.assertEqual((self.site / OLD).read_bytes(), self.legacy[OLD])

    def test_incomplete_or_unmarked_install_and_modified_files_are_left_alone(self):
        self.write_site(self.legacy)
        for files in ({}, {NEW: b"new"}, {**self.current, NEW: b""}, {**self.current, DECODERS: b"old"}):
            self.write_site(files)
            installer.apply_pending_overlay()
            self.assertTrue((self.site / OLD).exists())
        self.write_site(self.current)
        self.marker.unlink()
        installer.apply_pending_overlay()
        self.assertTrue((self.site / OLD).exists())
        self.marker.write_bytes(b"other")
        installer.apply_pending_overlay()
        self.assertTrue((self.site / OLD).exists())
        self.marker.write_bytes(MARKER)
        self.write_site({OLD: b"custom", INFO / "METADATA": b"changed"})
        installer.apply_pending_overlay()
        self.assertEqual((self.site / OLD).read_bytes(), b"custom")
        self.assertEqual((self.site / INFO / "METADATA").read_bytes(), b"changed")

    def test_locked_replacement_waits_for_pending_overlay_then_cleans(self):
        self.write_site(self.legacy)
        self.write_archive({SITE / name: data for name, data in self.current.items()})
        copy = installer.shutil.copy2

        def lock_new(source, target, *args, **kwargs):
            if target == self.site / NEW:
                raise PermissionError("locked")
            return copy(source, target, *args, **kwargs)

        with (
            patch.object(installer, "RESOURCE_OVERLAY_RETRY_DELAY", 0),
            patch.object(installer.shutil, "copy2", side_effect=lock_new),
        ):
            outcome = installer.install_resource_bundle(self.archive, self.app)
            self.assertEqual(outcome.locked, ((SITE / NEW).as_posix(),))
            self.assertTrue((self.site / OLD).exists())
            installer.defer_overlay_leftovers(outcome, self.root)
            self.assertEqual(installer.apply_pending_overlay(), ())
            self.assertTrue((self.site / OLD).exists())
        self.assertEqual(installer.apply_pending_overlay(), outcome.locked)
        self.assertFalse((self.site / OLD).exists())
        self.assertEqual((self.site / NEW).read_bytes(), self.current[NEW])

    def test_locked_obsolete_file_retries_on_next_start(self):
        self.write_site({**self.legacy, **self.current})
        with patch.object(Path, "unlink", side_effect=PermissionError("locked")), self.assertLogs("app", level="WARNING"):
            installer.apply_pending_overlay()
        self.assertTrue((self.site / OLD).exists())
        installer.apply_pending_overlay()
        self.assertFalse((self.site / OLD).exists())

    def test_cleanup_does_not_follow_redirected_package_directory(self):
        self.write_site({**self.legacy, **self.current})
        package = self.site / "tokenizers"
        external = self.base / "external"
        package.rename(external)
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(external), str(package))
            self.addCleanup(package.rmdir)
        else:
            package.symlink_to(external, target_is_directory=True)
        installer.apply_pending_overlay()
        self.assertEqual((external / OLD.name).read_bytes(), self.legacy[OLD])

    def install_release(self):
        updates = self.base / "updates"
        state = self.app / "resc/user/update_state.json"
        manager = update_manager.UpdateManager(state_path=state)
        data = self.archive.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        release = update_manager.ReleaseInfo(
            "pre7", datetime(2026, 12, 1, tzinfo=timezone.utc), "resources.zip", "unused",
            archive_sha256=digest, kind="resources",
        )

        def download(_release, destination):
            destination.parent.mkdir(parents=True)
            destination.write_bytes(data)
            return digest

        with (
            patch.object(update_manager, "_PROJECT_ROOT", self.app),
            patch.object(update_manager, "_STAGING_ROOT", updates),
            patch.object(installer, "_updater_workspace_root", return_value=updates),
            patch.object(manager, "_download_release", side_effect=download),
            patch.object(update_locks, "release_install_directory_locks", return_value=update_locks.LockReleaseReport()),
        ):
            return manager.install_release(release, launch_installer=False)

    def test_installed_app_hands_off_whole_tree_without_cleaning_its_download(self):
        (self.app / "启动飞行雪绒.exe").write_bytes(b"launcher")
        (self.app / "FSVUpdater.exe").write_bytes(b"updater")
        self.write_archive({Path("app/data"): b"new"})
        self.assertEqual(installer.updater_executable(self.app), self.app / "FSVUpdater.exe")
        self.assertTrue(installer.can_hand_off_to_updater(self.app))
        self.assertFalse(installer.can_hand_off_to_updater(self.root / "unrelated"))
        with patch.object(installer, "launch_update_handoff") as launch:
            result = self.install_release()
        self.assertEqual(result.reason, "update_handoff")
        launch.assert_called_once()
        command = launch.call_args.args[0]
        self.assertEqual(command[1:3], ["--update-mode", "update"])
        self.assertEqual(Path(command[command.index("--update-target") + 1]), self.root)
        self.assertEqual(Path(command[command.index("--update-resource") + 1]).read_bytes(), self.archive.read_bytes())
        self.assertFalse((self.app / "data").exists())

    def test_invalid_marker_prevents_native_directory_replacement(self):
        (self.app / "FSVUpdater.exe").write_bytes(b"updater")
        self.marker.write_bytes(b"unrelated")
        self.assertFalse(installer.can_hand_off_to_updater(self.app))

    def test_workbench_helper_exits_on_handoff_and_unsubscribes(self):
        center = EventCenter()
        app = Mock()

        def run():
            center.publish(Event(EventType.APP_QUIT, {"restart": True}))
            app.exit.assert_not_called()
            center.publish(Event(EventType.APP_QUIT, {"exit_code": 0}))
            return 0

        app.exec_.side_effect = run
        with patch("lib.core.event.center.get_event_center", return_value=center):
            self.assertEqual(workbench_helper_entry._run_helper_event_loop(app), 0)
        center.publish(Event(EventType.APP_QUIT, {"exit_code": 1}))
        app.exit.assert_called_once_with(0)

    def test_overlay_installing_updater_for_first_time_does_not_claim_handoff(self):
        self.write_archive({Path("app/FSVUpdater.exe"): b"updater"})
        with patch.object(installer, "launch_update_handoff") as launch:
            result = self.install_release()
        launch.assert_not_called()
        self.assertEqual(result.reason, "resources_installed")
        self.assertTrue(installer.can_hand_off_to_updater(self.app))
