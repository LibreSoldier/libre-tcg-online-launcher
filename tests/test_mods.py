"""Tests for the client mod helpers (no network: downloads use file:// URLs)."""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _tmp.name  # keep the real launcher config untouched
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import launcher_proto as lp  # noqa: E402


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ModsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_tmp.name))
        self.game = self.dir / "game"
        self.game.mkdir()
        (self.game / lp.GAME_EXE).write_bytes(b"exe")
        self.files = self.dir / "files"
        self.files.mkdir()
        lp.MODS_CACHE_DIR = self.dir / "cache"
        self.prefs = lp.ModPrefs(self.dir / "mods.json")
        # Fake BepInEx release
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name in ("winhttp.dll", "doorstop_config.ini", ".doorstop_version", "changelog.txt",
                         "BepInEx/core/BepInEx.Preloader.dll", "BepInEx/core/BepInEx.dll", "../evil.txt"):
                zf.writestr(name, f"content of {name}")
        zip_path = self.files / "BepInEx_win_x86_test.zip"
        zip_path.write_bytes(buf.getvalue())
        lp.BEPINEX_URL = zip_path.as_uri()
        lp.BEPINEX_SHA256 = sha(buf.getvalue())

    def mod(self, guid="libretcg.mod", version="0.2.0", data=b"dll-0.2.0", name="LibreTCG Mod"):
        path = self.files / f"{guid}-{version}.dll"
        path.write_bytes(data)
        return {"guid": guid, "name": name, "version": version, "file": "LibreTcgMod.dll",
                "url": path.as_uri(), "sha256": sha(data)}

    def test_validate_mods_list(self):
        good = {"mods": [dict(self.mod(), url="https://example.org/a.dll")]}
        self.assertIs(lp.validate_mods_list(good), good)
        for bad in ({"sha256": "x"}, {"file": "../a.dll"}, {"guid": "a b"}, {"url": "ftp://x/a.dll"}):
            with self.assertRaises(ValueError):
                lp.validate_mods_list({"mods": [dict(good["mods"][0], **bad)]})
        with self.assertRaises(ValueError):
            lp.validate_mods_list({"mods": good["mods"] * 2})

    def test_catch_all_answers_mean_no_mods(self):
        # Servers that answer every path with 200 (e.g. "{}" or an HTML page) have no mod list.
        for body in (b"{}", b"[]", b'{"motd": "hi"}', b"<html>not found</html>", b"", b"\xff\xfe"):
            self.assertIsNone(lp._parse_mods_json(body), body)
        self.assertEqual(lp._parse_mods_json(b'{"mods": []}'), {"mods": []})
        with self.assertRaises(ValueError):  # a real list that is broken is still an error
            lp._parse_mods_json(b'{"mods": [{"guid": "x"}]}')

    def test_download_rejects_wrong_hash(self):
        mod = self.mod()
        with self.assertRaises(OSError):
            lp.download_verified(mod["url"], "0" * 64, self.dir / "out.dll")
        self.assertFalse((self.dir / "out.dll").exists())
        self.assertFalse((self.dir / "out.dll.part").exists())

    def test_install_bepinex_only_expected_files_and_cfg(self):
        lp.install_bepinex(self.game)
        self.assertEqual(lp.bepinex_state(self.game), "installed")
        self.assertFalse((self.dir / "evil.txt").exists())
        cfg = (self.game / "BepInEx/config/BepInEx.cfg").read_text()
        self.assertIn("[Chainloader]", cfg)
        self.assertIn("HideManagerGameObject = true", cfg)

    def test_cfg_existing_value_is_switched_on(self):
        cfg = self.game / "BepInEx/config/BepInEx.cfg"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("[Chainloader]\n\nHideManagerGameObject = false\n\n[Logging]\nX = 1\n")
        lp._ensure_bepinex_cfg(self.game)
        text = cfg.read_text()
        self.assertIn("HideManagerGameObject = true", text)
        self.assertNotIn("= false", text)
        self.assertIn("[Logging]", text)

    def test_full_sync_cycle(self):
        mod = self.mod()
        server_a = [mod]
        plan = lp.plan_mod_sync(server_a, self.game)
        self.assertTrue(plan["bepinex"])
        self.assertTrue(lp.plan_needs_consent(plan))
        lp.apply_mod_sync(plan, self.game)
        active = self.game / "BepInEx/plugins/libretcg.mod/LibreTcgMod.dll"
        self.assertEqual(active.read_bytes(), b"dll-0.2.0")
        self.assertTrue(lp.plan_is_empty(lp.plan_mod_sync(server_a, self.game)))

        # A plugin the user added by hand is never touched
        own = self.game / "BepInEx/plugins/MyOwnPlugin.dll"
        own.write_bytes(b"mine")

        # Server without mods: launcher mods are disabled, not deleted
        plan = lp.plan_mod_sync(None, self.game)
        self.assertEqual(plan["disable"], ["libretcg.mod"])
        self.assertFalse(lp.plan_needs_consent(plan))
        lp.apply_mod_sync(plan, self.game)
        self.assertFalse(active.exists())
        self.assertTrue((self.game / "BepInEx/plugins.disabled/libretcg.mod/LibreTcgMod.dll").exists())

        # Back to server A: re-enabled from the cache, no new consent needed
        plan = lp.plan_mod_sync(server_a, self.game)
        self.assertFalse(lp.plan_needs_consent(plan))
        lp.apply_mod_sync(plan, self.game)
        self.assertTrue(active.exists())
        self.assertFalse((self.game / "BepInEx/plugins.disabled/libretcg.mod").exists())

        # Update: new version needs a download (consent) and reports the old version
        new = self.mod(version="0.3.0", data=b"dll-0.3.0")
        plan = lp.plan_mod_sync([new], self.game)
        self.assertEqual([(m["version"], old) for m, old in plan["install"]], [("0.3.0", "0.2.0")])
        self.assertTrue(lp.plan_needs_consent(plan))
        lp.apply_mod_sync(plan, self.game)
        self.assertEqual(active.read_bytes(), b"dll-0.3.0")
        self.assertEqual(own.read_bytes(), b"mine")

        # Remove: game folder back to the start, except the user's own plugin
        kept = lp.remove_bepinex(self.game)
        self.assertEqual(kept, ["MyOwnPlugin.dll"])
        self.assertEqual(lp.bepinex_state(self.game), "missing")
        left = sorted(str(p.relative_to(self.game)) for p in self.game.rglob("*"))
        self.assertEqual(left, ["BepInEx", "BepInEx/plugins", "BepInEx/plugins/MyOwnPlugin.dll", lp.GAME_EXE])

    def test_remove_without_own_plugins_leaves_nothing(self):
        lp.apply_mod_sync(lp.plan_mod_sync([self.mod()], self.game), self.game)
        self.assertEqual(lp.remove_bepinex(self.game), [])
        self.assertEqual([p.name for p in self.game.iterdir()], [lp.GAME_EXE])

    def test_desired_mods_and_optional_offers(self):
        req, opt = self.mod(), dict(self.mod(guid="opt.mod"), optional=True)
        client = self.mod(guid="client.mod")
        clash = dict(self.mod(guid="opt.mod", version="9"), name="client copy of opt.mod")
        server = {"mods": [req, opt]}
        key = lp.server_key({"versionURL": "http://h:8010"})
        self.assertEqual(key, "http://h:8010/")
        self.prefs.client = {"client.mod": client, "opt.mod": clash}
        self.assertEqual([m["guid"] for m in lp.desired_mods(server, key, self.prefs)], ["libretcg.mod", "client.mod"])
        self.assertEqual([m["guid"] for m in lp.new_optional_offers(server, key, self.prefs)], ["opt.mod"])
        self.prefs.set_optional(key, "opt.mod", True)
        self.assertEqual([m["guid"] for m in lp.desired_mods(server, key, self.prefs)],
                         ["libretcg.mod", "opt.mod", "client.mod"])
        self.assertEqual(lp.new_optional_offers(server, key, self.prefs), [])
        self.prefs.set_optional(key, "opt.mod", False)
        self.prefs.mark_offered(key, ["opt.mod"])
        self.assertEqual(lp.new_optional_offers(server, key, self.prefs), [])  # offered once only
        # Optional mods are per server; client mods everywhere; no server list -> client mods only
        self.assertEqual([m["guid"] for m in lp.desired_mods(None, "other", self.prefs)], ["client.mod", "opt.mod"])
        self.prefs.save()
        again = lp.ModPrefs(self.dir / "mods.json")
        self.assertEqual((again.client.keys(), again.offered), (self.prefs.client.keys(), self.prefs.offered))

    def test_disabled_client_mod_is_left_out_everywhere(self):
        self.prefs.client = {"client.mod": self.mod(guid="client.mod")}
        self.prefs.set_client_on("client.mod", False)
        self.assertEqual(lp.desired_mods({"mods": [self.mod()]}, "k", self.prefs), [self.mod()])
        self.assertEqual(lp.desired_mods(None, "k", self.prefs), [])
        self.prefs.save()
        again = lp.ModPrefs(self.dir / "mods.json")
        self.assertFalse(again.client_on("client.mod"))
        again.set_client_on("client.mod", True)
        self.assertEqual([m["guid"] for m in lp.desired_mods(None, "k", again)], ["client.mod"])

    def test_mod_origins(self):
        a, b, c = ({"name": n, "versionURL": f"http://{n}:8000/"} for n in ("A", "B", "C"))
        new = self.mod(version="0.3.0", data=b"dll-0.3.0")
        self.prefs.remember_list(lp.server_key(a), {"mods": [self.mod()]})
        self.prefs.remember_list(lp.server_key(b), None)
        self.prefs.remember_list(lp.server_key(c), {"mods": [dict(self.mod(guid="opt.mod"), optional=True)]})
        lp.cache_mod(self.mod())
        inv = lp.mod_inventory()
        self.assertEqual(lp.mod_origins("libretcg.mod", [a, b, c], self.prefs, inv), ("A", "Yes"))
        self.assertEqual(lp.mod_origins("opt.mod", [a, b, c], self.prefs, inv), ("C (optional)", "No"))
        self.assertEqual(lp.mod_origins("nobody.mod", [a, b, c], self.prefs, inv), ("-", "-"))
        self.prefs.remember_list(lp.server_key(b), {"mods": [new]})  # B wants a newer version
        self.assertEqual(lp.mod_origins("libretcg.mod", [a, b, c], self.prefs, inv), ("Multiple", "No"))
        lp.cache_mod(new)
        self.assertEqual(lp.mod_origins("libretcg.mod", [a, b, c], self.prefs, lp.mod_inventory()),
                         ("Multiple", "Yes"))

    def test_inventory_and_status(self):
        old, new = self.mod(), self.mod(version="0.3.0", data=b"dll-0.3.0")
        self.assertEqual(lp.mod_status(new, lp.mod_inventory()), ("Not Installed", ""))
        lp.cache_mod(old)
        self.assertEqual(lp.mod_status(new, lp.mod_inventory()), ("Outdated", "0.2.0"))
        lp.cache_mod(new)
        self.assertEqual(lp.mod_status(new, lp.mod_inventory()), ("Installed", "0.3.0"))
        self.assertEqual(sorted(v["version"] for v in lp.mod_inventory()["libretcg.mod"]), ["0.2.0", "0.3.0"])
        lp.apply_mod_sync(lp.plan_mod_sync([new], self.game), self.game)
        lp.forget_mod("libretcg.mod", self.game)
        self.assertEqual(lp.mod_inventory(), {})
        self.assertFalse((self.game / "BepInEx/plugins/libretcg.mod").exists())
        self.assertNotIn("libretcg.mod", lp.read_mods_record(self.game))
        with self.assertRaises(ValueError):
            lp.forget_mod("../x")

    def test_local_file_mod(self):
        src = self.files / "My Plugin.dll"
        src.write_bytes(b"local")
        mod = {"guid": "local.My-Plugin", "name": "My Plugin", "version": "local", "file": "My-Plugin.dll",
               "url": "file", "sha256": sha(b"local")}
        lp.cache_mod(mod, source_file=src)
        plan = lp.plan_mod_sync([mod], self.game)
        self.assertEqual(plan["download"], [])  # nothing to download, only BepInEx
        lp.apply_mod_sync(plan, self.game)
        self.assertEqual((self.game / "BepInEx/plugins/local.My-Plugin/My-Plugin.dll").read_bytes(), b"local")

    def test_read_plugin_info(self):
        # Same layout the C# compiler emits for [BepInPlugin("libretcg.mod", "LibreTCG Mod", "0.2.0")]
        blob = b"MZ junk \x01\x00\x0clibretcg.mod\x0cLibreTCG Mod\x050.2.0\x00\x00 more"
        dll = self.files / "p.dll"
        dll.write_bytes(blob)
        self.assertEqual(lp.read_plugin_info(dll), ("libretcg.mod", "LibreTCG Mod", "0.2.0"))
        dll.write_bytes(b"\x01\x00\x03abc\x03def\x03xyz")  # third string is not a version
        self.assertIsNone(lp.read_plugin_info(dll))
        real = Path.home() / "Games/libre-tcg-mod/bin/Release/net471/LibreTcgMod.dll"
        if real.is_file():
            self.assertEqual(lp.read_plugin_info(real), ("libretcg.mod", "LibreTCG Mod", "0.2.0"))

    def test_catalog_and_optional_validation(self):
        catalog = self.files / "catalog.json"
        entry = dict(self.mod(), url="https://example.org/a.dll", description="Bigger card zoom")
        catalog.write_text(json.dumps({"mods": [entry]}))
        self.assertEqual(lp.fetch_catalog(catalog.as_uri()), [entry])
        with self.assertRaises(ValueError):
            lp.validate_mods_list({"mods": [dict(entry, optional="yes")]})

    def test_wine_overrides(self):
        env = {"WINEDLLOVERRIDES": "d3d9=n"}
        lp._wine_dll_overrides(env, self.game)
        self.assertEqual(env["WINEDLLOVERRIDES"], "d3d9=n")  # BepInEx not installed
        lp.install_bepinex(self.game)
        lp._wine_dll_overrides(env, self.game)
        self.assertEqual(env["WINEDLLOVERRIDES"], "d3d9=n;winhttp=n,b")
        lp._wine_dll_overrides(env, self.game)
        self.assertEqual(env["WINEDLLOVERRIDES"], "d3d9=n;winhttp=n,b")
        env = {}
        lp._wine_dll_overrides(env, self.game)
        self.assertEqual(env["WINEDLLOVERRIDES"], "winhttp=n,b")


if __name__ == "__main__":
    unittest.main()
