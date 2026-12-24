"""Tests for client patching support: detecting a server-patched game and restoring it."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _tmp.name  # keep the real launcher config untouched
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import launcher_proto as lp  # noqa: E402

STOCK = {"pie-src.dll": b"MZ original pie-src", "FreeTypeInterop.dll": b"MZ original freetype",
         "core.dll": b"MZ core, never patched"}
PATCHED = {"pie-src.dll": b"MZ rebuilt " + "2.95.0.5840".encode("utf-16le") + b" PTCGO Revival mod",
           "FreeTypeInterop.dll": b"MZ rebuilt freetype"}


class ClientPatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_tmp.name))
        self.game = self.dir / "game"
        self.managed = lp.managed_dir(self.game)
        self.managed.mkdir(parents=True)
        for name, data in STOCK.items():
            (self.managed / name).write_bytes(data)
        self.store = self.dir / "client-stock"
        self.record = self.dir / "client-patches.json"

    def patch_game(self, with_backup=True):
        """What the Revival patch does: replace two files, keep the originals in orig5815/."""
        if with_backup:
            (self.managed / "orig5815").mkdir()
        for name, data in PATCHED.items():
            if with_backup:
                (self.managed / "orig5815" / name).write_bytes((self.managed / name).read_bytes())
            (self.managed / name).write_bytes(data)

    def files(self):
        return {name: (self.managed / name).read_bytes() for name in STOCK}

    def test_build_detection(self):
        self.assertEqual(lp.client_build(self.game), 5815)
        self.patch_game()
        self.assertEqual(lp.client_build(self.game), 5840)
        self.assertIsNone(lp.client_build(self.dir / "missing"))

    def test_original_is_captured_only_while_original(self):
        self.patch_game()
        self.assertFalse(lp.capture_stock_client(self.game, self.store))   # never keep patched files
        self.assertFalse(self.store.exists())
        lp.restore_stock_client(self.game, self.store)                     # from orig5815/
        self.assertTrue(lp.capture_stock_client(self.game, self.store))
        self.assertFalse(lp.capture_stock_client(self.game, self.store))   # once
        self.assertEqual((self.store / "core.dll").read_bytes(), STOCK["core.dll"])

    def test_other_server_gets_the_original_files_back(self):
        self.assertEqual(lp.sync_client_for_server(self.game, 5815, store=self.store, record=self.record), (5815, []))  # captures
        self.patch_game(with_backup=False)
        build, restored = lp.sync_client_for_server(self.game, 5815, store=self.store, record=self.record)
        self.assertEqual((build, sorted(restored)), (5815, ["FreeTypeInterop.dll", "pie-src.dll"]))
        self.assertEqual(self.files(), STOCK)
        self.assertEqual(sorted(p.name for p in self.managed.iterdir()), sorted(STOCK))  # no temp files left

    def test_server_without_manifest_also_gets_the_original(self):
        self.patch_game()
        build, restored = lp.sync_client_for_server(self.game, None, store=self.store, record=self.record)   # e.g. a plain Spirit
        self.assertEqual(build, 5815)
        self.assertEqual(self.files(), STOCK)

    def test_patching_server_keeps_its_patch(self):
        self.patch_game()
        self.assertEqual(lp.sync_client_for_server(self.game, 5840, store=self.store, record=self.record), (5840, []))
        self.assertEqual(lp.client_build(self.game), 5840)

    def sync(self, build, link=None):
        return lp.sync_client_for_server(self.game, build, link, store=self.store, record=self.record)

    def test_same_build_number_from_another_server(self):
        """Two servers announce build 5840 with different files: the patch is told apart by its link."""
        revival, other = "https://revival/patch/5840/client-{0}.zip", "https://other/patch/5840/client-{0}.zip"
        self.assertEqual(self.sync(5840, revival), (5815, []))   # stock: the game will update from Revival
        self.patch_game()                                         # ... which it does
        self.assertEqual(self.sync(5840, revival), (5840, []))   # Revival's own patch: kept
        self.assertEqual(lp.installed_patch(self.game, self.record), revival)
        build, restored = self.sync(5840, other)                 # same number, other files
        self.assertEqual(build, 5815)
        self.assertEqual(self.files(), STOCK)
        self.assertEqual(json.loads(self.record.read_text())["pending"]["link"], other)

    def test_unknown_patch_is_matched_by_number(self):
        self.patch_game()                                         # installed before the launcher knew
        self.assertIsNone(lp.installed_patch(self.game, self.record))
        self.assertEqual(self.sync(5840, "https://any/patch/5840/c-{0}.zip"), (5840, []))

    def test_pending_is_dropped_when_the_game_did_not_update(self):
        self.sync(5840, "https://revival/patch/5840/client-{0}.zip")
        self.sync(5815)                                           # never logged in there; went elsewhere
        data = json.loads(self.record.read_text())
        self.assertNotIn("pending", data)
        self.assertEqual(data["patches"], {})

    def test_client_change_for_server(self):
        revival = "https://revival/patch/5840/client-{0}.zip"
        change = lambda build, link=None: lp.client_change_for_server(self.game, build, link, self.record)
        self.assertEqual(change(5840, revival), "update")    # original game -> the server patches it
        self.assertIsNone(change(5815))
        self.assertIsNone(change(None))
        self.sync(5840, revival)
        self.patch_game()
        self.sync(5840, revival)                              # records Revival's patch
        self.assertIsNone(change(5840, revival))
        self.assertEqual(change(5840, "https://other/patch/5840/c-{0}.zip"), "restore")
        self.assertEqual(change(5815), "restore")
        self.assertEqual(change(None), "restore")

    def test_no_original_files_is_an_error(self):
        self.patch_game(with_backup=False)
        with self.assertRaisesRegex(OSError, "reset client update"):
            lp.sync_client_for_server(self.game, 5815, store=self.store, record=self.record)
        self.assertEqual(lp.client_build(self.game), 5840)   # untouched

    def test_a_bad_copy_is_refused(self):
        lp.capture_stock_client(self.game, self.store)
        self.patch_game(with_backup=False)
        (self.store / "pie-src.dll").write_bytes(b"corrupted")
        with self.assertRaises(OSError):
            lp.restore_stock_client(self.game, self.store)
        self.assertEqual((self.managed / "pie-src.dll").read_bytes(), PATCHED["pie-src.dll"])

    def test_server_client_build(self):
        with mock.patch.object(lp, "_fetch_json", return_value={"LatestWindowsClientVersion": 5840}):
            self.assertEqual(lp.server_client_build({"versionURL": "http://x/"}), 5840)
        with mock.patch.object(lp, "_fetch_json", side_effect=OSError("404")):
            self.assertIsNone(lp.server_client_build({"versionURL": "http://x/"}))
        with mock.patch.object(lp, "_fetch_json", return_value=["not", "a", "manifest"]):
            self.assertIsNone(lp.server_client_build({"versionURL": "http://x/"}))

    def test_server_patch_info(self):
        cases = (
            ({"LatestWindowsClientVersion": 5842,
              "WindowsClientDownloadLink": "https://x/patch/5842/client-{0}.zip"}, ("patching", 5842)),
            ({"LatestWindowsClientVersion": 5842}, ("broken", 5842)),          # stuck updating
            ({"LatestWindowsClientVersion": 5842, "WindowsClientDownloadLink": ""}, ("broken", 5842)),
            ({"LatestWindowsClientVersion": 5815}, None),                       # CompletePTCGO, GLC
            ({}, None),
        )
        for i, (manifest, expected) in enumerate(cases):
            server = {"versionURL": f"http://case{i}/"}
            with mock.patch.object(lp, "_fetch_json", return_value=manifest):
                self.assertEqual(lp.server_patch_info(server), expected, manifest)
        with mock.patch.object(lp, "_fetch_json", side_effect=OSError("404")):
            self.assertIsNone(lp.server_patch_info({"versionURL": "http://spirit/"}))   # no manifest
        self.assertEqual(lp.patch_warning(("patching", 5842))[1], "client patching")
        self.assertIn("5842", lp.patch_warning(("broken", 5842))[2])
        self.assertIsNone(lp.patch_warning(None))

    def test_server_patch_info_is_cached(self):
        server = {"versionURL": "http://cached/"}
        with mock.patch.object(lp, "_fetch_json", return_value={"LatestWindowsClientVersion": 5842}) as fetch:
            lp.server_patch_info(server)
            lp.server_patch_info(server)
            self.assertEqual(fetch.call_count, 1)
            lp.server_patch_info(server, max_age=0)
            self.assertEqual(fetch.call_count, 2)

    def test_updater_took_over(self):
        with mock.patch.object(lp, "bepinex_state", return_value="installed"), \
             mock.patch.object(lp, "other_game_running", return_value=True):
            self.assertTrue(lp.updater_took_over(self.game, 100.0, now=130.0))
            self.assertFalse(lp.updater_took_over(self.game, 100.0, now=100.0 + lp.UPDATER_WINDOW + 1))  # played
            self.assertFalse(lp.updater_took_over(None, 100.0, now=130.0))
        with mock.patch.object(lp, "bepinex_state", return_value="installed"), \
             mock.patch.object(lp, "other_game_running", return_value=False):
            self.assertFalse(lp.updater_took_over(self.game, 100.0, now=130.0))   # just closed
        with mock.patch.object(lp, "bepinex_state", return_value="missing"), \
             mock.patch.object(lp, "other_game_running", return_value=True):
            self.assertFalse(lp.updater_took_over(self.game, 100.0, now=130.0))   # no mods to lose

    @unittest.skipIf(lp.IS_WINDOWS or lp.IS_MAC, "ps-based check")
    def test_other_game_running(self):
        game = Path("/x/PokemonTradingCardGameOnline")
        ps = "args\nC:\\users\\me\\PokemonTradingCardGameOnline\\Refresher\\Refresher.exe -a x\n"
        with mock.patch.object(lp.subprocess, "run", return_value=mock.Mock(stdout=ps)):
            self.assertTrue(lp.other_game_running(game))
            self.assertFalse(lp.other_game_running(Path("/x/OtherInstall")))
        with mock.patch.object(lp.subprocess, "run", return_value=mock.Mock(stdout="args\nbash\n")):
            self.assertFalse(lp.other_game_running(game))


if __name__ == "__main__":
    unittest.main()
