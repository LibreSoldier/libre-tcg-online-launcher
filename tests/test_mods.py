"""Tests for the client mod helpers (no network: downloads use file:// URLs)."""
import hashlib
import io
import json
import os
import re
import shutil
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

    def mod(self, guid="libre.support", version="0.2.0", data=b"dll-0.2.0", name="Libre's Support Mod"):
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
        active = self.game / "BepInEx/plugins/libre.support/LibreTcgMod.dll"
        self.assertEqual(active.read_bytes(), b"dll-0.2.0")
        self.assertTrue(lp.plan_is_empty(lp.plan_mod_sync(server_a, self.game)))

        # A plugin the user added by hand is never touched
        own = self.game / "BepInEx/plugins/MyOwnPlugin.dll"
        own.write_bytes(b"mine")

        # Server without mods: launcher mods are disabled, not deleted
        plan = lp.plan_mod_sync(None, self.game)
        self.assertEqual(plan["disable"], ["libre.support"])
        self.assertFalse(lp.plan_needs_consent(plan))
        lp.apply_mod_sync(plan, self.game)
        self.assertFalse(active.exists())
        self.assertTrue((self.game / "BepInEx/plugins.disabled/libre.support/LibreTcgMod.dll").exists())

        # Back to server A: re-enabled from the cache, no new consent needed
        plan = lp.plan_mod_sync(server_a, self.game)
        self.assertFalse(lp.plan_needs_consent(plan))
        lp.apply_mod_sync(plan, self.game)
        self.assertTrue(active.exists())
        self.assertFalse((self.game / "BepInEx/plugins.disabled/libre.support").exists())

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
        self.assertEqual([m["guid"] for m in lp.desired_mods(server, key, self.prefs)], ["libre.support", "client.mod"])
        self.assertEqual([m["guid"] for m in lp.new_optional_offers(server, key, self.prefs)], ["opt.mod"])
        self.prefs.set_optional(key, "opt.mod", True)
        self.assertEqual([m["guid"] for m in lp.desired_mods(server, key, self.prefs)],
                         ["libre.support", "opt.mod", "client.mod"])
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
        R, S = lp.SERVER_REQUIRED, lp.SERVER_SUPPORTED
        self.assertEqual(lp.mod_origins("libre.support", [a, b, c], self.prefs, inv), (R, "A", "Yes"))
        self.assertEqual(lp.mod_origins("opt.mod", [a, b, c], self.prefs, inv), (S, "C", "No"))
        self.assertEqual(lp.mod_origins("nobody.mod", [a, b, c], self.prefs, inv), ("Server", "-", "-"))
        self.prefs.remember_list(lp.server_key(b), {"mods": [new]})  # B wants a newer version
        self.assertEqual(lp.mod_origins("libre.support", [a, b, c], self.prefs, inv), (R, "Multiple", "No"))
        lp.cache_mod(new)
        self.assertEqual(lp.mod_origins("libre.support", [a, b, c], self.prefs, lp.mod_inventory()),
                         (R, "Multiple", "Yes"))
        # C only supports it: still Required; the mod menu lists who requires and who supports
        self.prefs.remember_list(lp.server_key(c), {"mods": [dict(self.mod(), optional=True)]})
        self.assertEqual(lp.mod_origins("libre.support", [c, a, b], self.prefs, lp.mod_inventory()),
                         (R, "Multiple", "Yes"))
        self.assertEqual(lp.mod_origins("libre.support", [c], self.prefs, lp.mod_inventory()), (S, "C", "Yes"))
        uses = lp.mod_server_uses("libre.support", [c, a, b], self.prefs)
        self.assertEqual([(u["server"], u["required"], u["version"], u["on"]) for u in uses],
                         [("A", True, "0.2.0", True), ("B", True, "0.3.0", True), ("C", False, "0.2.0", False)])
        self.prefs.set_optional(lp.server_key(c), "libre.support", True)
        self.assertTrue(lp.mod_server_uses("libre.support", [c], self.prefs)[0]["on"])

    def test_inventory_and_status(self):
        old, new = self.mod(), self.mod(version="0.3.0", data=b"dll-0.3.0")
        self.assertEqual(lp.mod_status(new, lp.mod_inventory()), ("Not Installed", ""))
        lp.cache_mod(old)
        self.assertEqual(lp.mod_status(new, lp.mod_inventory()), ("Outdated", "0.2.0"))
        lp.cache_mod(new)
        self.assertEqual(lp.mod_status(new, lp.mod_inventory()), ("Installed", "0.3.0"))
        self.assertEqual(sorted(v["version"] for v in lp.mod_inventory()["libre.support"]), ["0.2.0", "0.3.0"])
        lp.apply_mod_sync(lp.plan_mod_sync([new], self.game), self.game)
        lp.forget_mod("libre.support", self.game)
        self.assertEqual(lp.mod_inventory(), {})
        self.assertFalse((self.game / "BepInEx/plugins/libre.support").exists())
        self.assertNotIn("libre.support", lp.read_mods_record(self.game))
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
        # Same layout the C# compiler emits for [BepInPlugin("libre.support", "Libre's Support Mod", "1.1.0")]
        blob = b"MZ junk \x01\x00\x0dlibre.support\x13Libre's Support Mod\x051.1.0\x00\x00 more"
        dll = self.files / "p.dll"
        dll.write_bytes(blob)
        self.assertEqual(lp.read_plugin_info(dll), ("libre.support", "Libre's Support Mod", "1.1.0"))
        dll.write_bytes(b"\x01\x00\x03abc\x03def\x03xyz")  # third string is not a version
        self.assertIsNone(lp.read_plugin_info(dll))
        repo = Path.home() / "Games/libre-tcg-mod"
        real = repo / "bin/Release/net471/LibreTcgMod.dll"
        if real.is_file() and (repo / "Plugin.cs").is_file():  # the built mod, whatever its version
            source = (repo / "Plugin.cs").read_text()
            name = re.search(r'Name = "([^"]+)"', source).group(1)
            version = re.search(r'Version = "([^"]+)"', source).group(1)
            self.assertEqual(lp.read_plugin_info(real), ("libre.support", name, version))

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



class NewGameWindowTest(unittest.TestCase):
    def test_same_server(self):
        a = {"name": "A", "hostname": "Example.org", "versionURL": "http://example.org:8010/"}
        self.assertTrue(lp.same_server(a, {"name": "B", "hostname": "example.org",
                                           "versionURL": "http://example.org:8010"}))
        self.assertFalse(lp.same_server(a, dict(a, hostname="other.org")))
        self.assertFalse(lp.same_server(a, dict(a, versionURL="http://example.org:8011/")))

    def test_active_mods_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            self.assertEqual(lp.active_mods_signature(game), frozenset())
            self.assertEqual(lp.active_mods_signature(None), frozenset())
            plugins = game / lp.BEPINEX_DIR / "plugins"
            (plugins / "a.mod").mkdir(parents=True)
            lp._write_mods_record(game, {"a.mod": {"sha256": "ABC"}, "b.mod": {"sha256": "def"}})
            # b.mod is in the record but not active (moved to plugins.disabled)
            self.assertEqual(lp.active_mods_signature(game), frozenset({("a.mod", "abc")}))


class ModDetailsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.saved = lp.LOGOS_DIR, lp.MODS_CACHE_DIR
        lp.LOGOS_DIR, lp.MODS_CACHE_DIR = self.dir / "logos", self.dir / "cache"

    def tearDown(self):
        lp.LOGOS_DIR, lp.MODS_CACHE_DIR = self.saved
        self.tmp.cleanup()

    def entry(self, **extra):
        return dict({"guid": "a.mod", "name": "A", "version": "1.0.0", "file": "A.dll",
                     "url": "https://example.org/A.dll", "sha256": "0" * 64}, **extra)

    def test_description_and_logo_validation(self):
        lp.validate_mods_list({"mods": [self.entry(description="Hi", logo="https://example.org/a.png")]})
        for bad in ({"logo": "file:///etc/passwd"}, {"logo": 5}, {"description": "x" * 2001}):
            with self.assertRaises(ValueError):
                lp.validate_mods_list({"mods": [self.entry(**bad)]})

    def test_fetch_mod_logo(self):
        png = self.dir / "a.png"
        rows = [bytes((200, 30, 30, 255)) * 128 for _ in range(128)]
        png.write_bytes(lp._png_from_rgba(128, 128, rows))
        text = self.dir / "a.txt"
        text.write_bytes(b"<html>not an image</html>")
        real = lp.urllib.request.urlopen
        lp.urllib.request.urlopen = lambda req, timeout: open(
            {"https://e.org/a.png": png, "https://e.org/a.txt": text}[req.full_url], "rb")
        try:
            path = lp.fetch_mod_logo("https://e.org/a.png")
            width, height, rgba = lp._png_to_rgba(path.read_bytes())   # cached already shrunk
            self.assertEqual((width, height, bytes(rgba[:4])), (lp.LOGO_SIZE, lp.LOGO_SIZE, bytes((200, 30, 30, 255))))
            self.assertEqual(lp.fetch_mod_logo("https://e.org/a.png"), path)  # cached
            with self.assertRaises(ValueError):
                lp.fetch_mod_logo("https://e.org/a.txt")
            with self.assertRaises(ValueError):
                lp.fetch_mod_logo("file:///etc/passwd")
        finally:
            lp.urllib.request.urlopen = real

    def test_config_and_folder(self):
        game = self.dir / "game"
        self.assertEqual(lp.mod_config_file(game, "a.mod"), game / "BepInEx/config/a.mod.cfg")
        self.assertIsNone(lp.mod_folder(game, "a.mod"))
        (lp.MODS_CACHE_DIR / "a.mod").mkdir(parents=True)
        self.assertEqual(lp.mod_folder(game, "a.mod"), lp.MODS_CACHE_DIR / "a.mod")
        (game / "BepInEx/plugins.disabled/a.mod").mkdir(parents=True)
        self.assertEqual(lp.mod_folder(game, "a.mod"), game / "BepInEx/plugins.disabled/a.mod")
        (game / "BepInEx/plugins/a.mod").mkdir(parents=True)
        self.assertEqual(lp.mod_folder(game, "a.mod"), game / "BepInEx/plugins/a.mod")


class DependenciesTest(unittest.TestCase):
    def test_manual_plugin(self):
        fixture = Path(__file__).parent / "fixtures" / "DepsTest.dll"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            folder = tmp / "whatever-name"
            folder.mkdir()
            shutil.copy(fixture, folder / "DepsTest.dll")
            dll, info = lp.manual_plugin(folder)
            self.assertEqual(dll, folder / "DepsTest.dll")
            self.assertEqual(info[0], "t.deps")
            self.assertEqual(lp.manual_plugin(folder / "DepsTest.dll")[1], info)  # a DLL right in plugins/
            (tmp / "empty").mkdir()
            self.assertIsNone(lp.manual_plugin(tmp / "empty"))
            (tmp / "notes.txt").write_text("x")
            self.assertIsNone(lp.manual_plugin(tmp / "notes.txt"))
            (tmp / "junk").mkdir()
            (tmp / "junk" / "a.dll").write_bytes(b"MZ not a plugin")
            self.assertEqual(lp.manual_plugin(tmp / "junk"), (tmp / "junk" / "a.dll", None))

    def test_remove_manual_mod(self):
        with tempfile.TemporaryDirectory() as game:
            plugins = Path(game) / lp.BEPINEX_DIR / "plugins"
            (plugins / "hand.mod").mkdir(parents=True)
            (plugins / "hand.mod" / "Hand.dll").write_bytes(b"x")
            (plugins / "Loose.dll").write_bytes(b"x")
            (plugins / "notes.txt").write_text("x")
            outside = Path(game) / "Other.dll"
            outside.write_bytes(b"x")
            lp.remove_manual_mod(game, plugins / "hand.mod")
            lp.remove_manual_mod(game, plugins / "Loose.dll")
            self.assertEqual(sorted(p.name for p in plugins.iterdir()), ["notes.txt"])
            for bad in (outside, plugins / "notes.txt", plugins / "hand.mod" / ".." / ".." / "Other.dll",
                        plugins / lp.MODS_RECORD):
                with self.assertRaises(ValueError):
                    lp.remove_manual_mod(game, bad)
            self.assertTrue(outside.exists())
            link = plugins / "link"
            link.symlink_to(Path(game))
            with self.assertRaises(ValueError):
                lp.remove_manual_mod(game, link)
            self.assertTrue(outside.exists())

    def test_read_plugin_dependencies(self):
        # tests/fixtures/DepsTest.dll is DepsTest.cs built against BepInEx 5.4.23
        dll = Path(__file__).parent / "fixtures" / "DepsTest.dll"
        self.assertEqual(lp.read_plugin_dependencies(dll),
                         [("libre.support", "1.1.0", True), ("hard.mod", None, True), ("soft.mod", None, False)])

    def test_description(self):
        fixtures = Path(__file__).parent / "fixtures"
        dll = fixtures / "DepsTest.dll"
        self.assertEqual(lp.read_assembly_description(dll), "A test plugin with every kind of dependency — café.")
        listed = {"guid": "t.deps", "description": "From the list"}
        self.assertEqual(lp.mod_description(listed, dll), "A test plugin with every kind of dependency — café.")
        self.assertEqual(lp.mod_description(listed, fixtures / "missing.dll"), "From the list")
        self.assertEqual(lp.mod_description({"guid": "x"}), "")

    def test_logo_link(self):
        dll = Path(__file__).parent / "fixtures" / "DepsTest.dll"
        self.assertEqual(lp.read_assembly_metadata(dll, "Logo"), "https://example.org/deps-test.png")
        self.assertIsNone(lp.read_assembly_metadata(dll, "Other"))
        listed = {"guid": "t.deps", "logo": "https://example.org/listed.png"}
        self.assertEqual(lp.mod_logo(listed, dll), "https://example.org/deps-test.png")
        self.assertEqual(lp.mod_logo(listed, dll.with_name("missing.dll")), "https://example.org/listed.png")
        self.assertIsNone(lp.mod_logo({"guid": "x", "logo": "file:///etc/passwd"}))

    def test_not_an_assembly(self):
        with tempfile.TemporaryDirectory() as tmp:
            junk = Path(tmp) / "junk.dll"
            for data in (b"", b"MZ" + b"\0" * 100, os.urandom(4096)):
                junk.write_bytes(data)
                self.assertEqual(lp.read_plugin_dependencies(junk), [])
            self.assertEqual(lp.read_plugin_dependencies(Path(tmp) / "missing.dll"), [])


class LogoTest(unittest.TestCase):
    def png(self, width, height, pixel):
        return lp._png_from_rgba(width, height, [bytes(pixel) * width for _ in range(height)])

    def test_shrink_keeps_shape_and_color(self):
        w, h, rgba = lp._png_to_rgba(lp.logo_png(self.png(300, 150, (10, 200, 30, 255)), 64))
        self.assertEqual((w, h), (64, 32))
        self.assertEqual(bytes(rgba[:4]), bytes((10, 200, 30, 255)))

    def test_small_logo_unchanged(self):
        w, h, _ = lp._png_to_rgba(lp.logo_png(self.png(40, 20, (1, 2, 3, 255)), 64))
        self.assertEqual((w, h), (40, 20))

    def test_transparent_edges_stay_clean(self):
        # left half transparent black, right half opaque white: averaged pixels on the
        # border must stay white (half transparent), not turn gray
        rows = [bytes((0, 0, 0, 0)) * 2 + bytes((255, 255, 255, 255)) * 2 for _ in range(4)]
        w, h, rgba = lp._png_to_rgba(lp.logo_png(lp._png_from_rgba(4, 4, rows), 1))
        self.assertEqual(bytes(rgba), bytes((255, 255, 255, 127)))

    def test_broken_or_huge(self):
        for data in (b"\x89PNG\r\n\x1a\n", b"\x89PNG\r\n\x1a\n" + b"\0" * 40, b"GIF89a"):
            with self.assertRaises(ValueError):
                lp.logo_png(data, 64)
        with self.assertRaises(ValueError):
            lp.logo_png(self.png(lp.PNG_MAX_SIDE + 1, 1, (0, 0, 0, 255)), 64)

if __name__ == "__main__":
    unittest.main()
