"""Tests for the catalog build and the Windows scan helpers.

Plain `unittest`, no fixtures or third-party packages. Run from the repo root:

    python -m unittest discover -s tools/tests

Everything here is pure logic, so it runs on any OS (the Windows scan imports
`winreg` lazily for exactly this reason).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build_catalog as bc  # noqa: E402
from scan import windows as sw  # noqa: E402
from icons import backfill  # noqa: E402


class NormalizeName(unittest.TestCase):
    def test_vendor_and_edition_noise_is_dropped(self):
        self.assertEqual(
            bc.normalize_name("Microsoft Visual Studio Code (User)"),
            bc.normalize_name("Visual Studio Code"),
        )

    def test_trailing_year_is_dropped(self):
        self.assertEqual(
            bc.normalize_name("Visual Studio Community 2022"),
            bc.normalize_name("Visual Studio"),
        )

    def test_a_name_that_is_a_number_survives(self):
        self.assertEqual(bc.normalize_name("2048"), "2048")

    def test_a_glued_trailing_app_is_dropped_but_short_names_are_not(self):
        self.assertEqual(bc.normalize_name("ResponsivelyApp"), bc.normalize_name("Responsively App"))
        self.assertEqual(bc.normalize_name("Snapp"), "snapp")

    def test_locale_tags_are_dropped(self):
        self.assertEqual(bc.normalize_name("Foo en-US"), bc.normalize_name("Foo"))


class GuessBins(unittest.TestCase):
    def test_windows_guess_needs_winget_and_a_plain_executable_name(self):
        self.assertEqual(bc.guess_windows_bin({"windows_winget": "x"}, "git"), "git.exe")
        # A package id is not an executable name: present but empty, so the app
        # is still known to exist on Windows and can be found by name.
        self.assertEqual(bc.guess_windows_bin({"windows_winget": "x"}, "dbeaver-ce"), "")
        # No winget id: not a Windows app, the slot stays absent.
        self.assertIsNone(bc.guess_windows_bin({}, "git"))
        self.assertNotIn("windows", bc.build_bin({}, "git", "git"))
        self.assertEqual(bc.build_bin({"windows_winget": "x"}, "dbeaver-ce", "dbeaver")["windows"], "")

    def test_macos_guess_title_cases_the_brew_slug(self):
        self.assertEqual(
            bc.guess_macos_bin({"macos_brew": "visual-studio-code"}), "Visual Studio Code"
        )
        self.assertIsNone(bc.guess_macos_bin({}))

    def test_overrides_win_over_guesses(self):
        out = bc.build_bin({"windows_winget": "x"}, "code", "visual-studio-code")
        self.assertEqual(out["windows"], "Code.exe")

    def test_codex_resolves_its_windows_exe_instead_of_an_empty_slot(self):
        # "codex-bin" is a package id, so the heuristic falls back to ""; the
        # override is what makes the tile launch the real CLI.
        self.assertEqual(bc.guess_windows_bin({"windows_winget": "x"}, "codex-bin"), "")
        out = bc.build_bin({"windows_winget": "x"}, "codex-bin", "codex")
        self.assertEqual(out["windows"], "codex.exe")


class DedupeKey(unittest.TestCase):
    def test_entries_found_by_name_are_never_duplicates_of_each_other(self):
        camera = {"id": "win-camera", "bin": {"windows": ""}}
        photos = {"id": "win-photos", "bin": {"windows": ""}}
        self.assertNotEqual(bc.dedupe_key(camera), bc.dedupe_key(photos))

    def test_entries_sharing_a_binary_still_collide(self):
        a = {"id": "a", "bin": {"linux": "gimp"}}
        b = {"id": "b", "bin": {"linux": "gimp", "windows": "gimp.exe"}}
        self.assertEqual(bc.dedupe_key(a), bc.dedupe_key(b))


class MergeWindowsScan(unittest.TestCase):
    def setUp(self):
        self.curated = {
            "id": "gimp",
            "name": "GIMP",
            "vendor": "",
            "category": "Graphics",
            "bin": {"linux": "gimp"},
            "icon": "gimp.png",
            "hidden": False,
            "cli": False,
        }
        self.by_bin = {"gimp": self.curated}

    def scan(self, **kw):
        entry = {"id": "win-gimp", "name": "GIMP 3.0.4 (x64)", "bin": r"C:\GIMP\gimp.exe",
                 "category": "Utilities"}
        entry.update(kw)
        return entry

    def test_matches_curated_entry_by_name_and_keeps_its_name_and_category(self):
        new = bc.merge_system_scan(self.by_bin, [self.scan(name="GIMP")], "windows")
        self.assertEqual(new, 0)
        self.assertEqual(self.curated["bin"]["windows"], r"C:\GIMP\gimp.exe")
        self.assertEqual(self.curated["bin"]["linux"], "gimp")  # other OS slot preserved
        self.assertEqual(self.curated["category"], "Graphics")
        self.assertEqual(self.curated["name"], "GIMP")

    def test_matches_by_executable_basename(self):
        self.curated["bin"]["windows"] = "gimp.exe"
        new = bc.merge_system_scan(self.by_bin, [self.scan(name="Something Else")], "windows")
        self.assertEqual(new, 0)
        self.assertEqual(self.curated["bin"]["windows"], r"C:\GIMP\gimp.exe")

    def test_unmatched_app_becomes_a_new_entry(self):
        new = bc.merge_system_scan(
            self.by_bin,
            [self.scan(id="win-foo", name="Foo", bin=r"C:\Foo\foo.exe", category="Office")],
            "windows",
        )
        self.assertEqual(new, 1)
        added = self.by_bin[r"C:\Foo\foo.exe"]
        self.assertEqual((added["id"], added["category"]), ("win-foo", "Office"))

    def test_excluded_ids_are_skipped(self):
        excluded = next(iter(bc.EXCLUDED_IDS))
        new = bc.merge_system_scan(self.by_bin, [self.scan(id=excluded)], "windows")
        self.assertEqual(new, 0)
        self.assertNotIn("windows", self.curated["bin"])

    def test_cli_flag_is_never_cleared_by_a_scan(self):
        self.curated["cli"] = True
        bc.merge_system_scan(self.by_bin, [self.scan(name="GIMP")], "windows")
        self.assertTrue(self.curated["cli"])


class ScanCreatedIds(unittest.TestCase):
    def test_a_new_entry_gets_the_plain_slug_unless_a_curated_id_owns_it(self):
        taken = {"id": "foo", "name": "Foo Curated", "vendor": "", "category": "Office",
                 "bin": {"linux": "foo"}, "icon": "foo.png", "hidden": False, "cli": False}
        by_bin = {"foo": taken}
        scanned = {"id": "foo", "name": "Foo Scanned", "bin": r"C:\Foo\foo.exe", "category": "Utilities"}
        bc.merge_system_scan(by_bin, [scanned], "windows")
        added = by_bin[r"C:\Foo\foo.exe"]
        self.assertEqual(added["id"], "foo-windows")
        self.assertEqual(added["icon"], "foo-windows.png")
        # ...and a free slug is used as is, with no `win-` prefix.
        free = {"id": "bar", "name": "Bar", "bin": r"C:\Bar\bar.exe", "category": "Utilities"}
        bc.merge_system_scan(by_bin, [free], "windows")
        self.assertEqual(by_bin[r"C:\Bar\bar.exe"]["id"], "bar")


class StartMenuLookup(unittest.TestCase):
    """The build-time lookup must pick the same Start Menu entry the running app
    will (`norm_app_name` in lib.rs), or a shipped icon would be the wrong app's."""

    def test_names_meet_like_the_rust_side(self):
        for catalog, start in [
            ("Microsoft Excel", "Excel"), ("QGIS", "QGIS Desktop 4.2.0"), ("VirtualBox", "Oracle VirtualBox"),
            ("GIMP", "GIMP 3.2.6"), ("Node.js", "Node.js"), ("MPC-HC", "MPC-HC x64"),
            ("Visual Studio", "Visual Studio 2022"), ("Windows Terminal", "Terminal"),
        ]:
            self.assertEqual(backfill.norm_app_name(catalog), backfill.norm_app_name(start), f"{catalog} / {start}")
        self.assertNotEqual(backfill.norm_app_name("Notepad++"), backfill.norm_app_name("Notepad"))
        self.assertNotEqual(backfill.norm_app_name("Calculator"), backfill.norm_app_name("Calculator Suite"))
        self.assertEqual(backfill.norm_app_name("2048"), "2048")

    def test_known_folder_app_ids_expand(self):
        self.assertEqual(
            backfill.expand_start_app_id(r"{6D809377-6AF0-444B-8957-A3773F02200E}\Inkscape\bin\inkscape.exe"),
            r"%ProgramW6432%\Inkscape\bin\inkscape.exe",
        )
        self.assertEqual(backfill.expand_start_app_id("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
                         "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")


class ShrinkIcons(unittest.TestCase):
    @unittest.skipUnless(shutil.which("magick"), "needs ImageMagick")
    def test_oversized_icons_are_capped_and_small_ones_left_alone(self):
        import struct
        with tempfile.TemporaryDirectory() as tmp:
            big, small = Path(tmp, "big.png"), Path(tmp, "small.png")
            subprocess.run(["magick", "-size", "512x256", "xc:red", str(big)], check=True)
            subprocess.run(["magick", "-size", "64x64", "xc:blue", str(small)], check=True)
            before = small.read_bytes()
            with mock.patch.object(bc, "ICONS_DIR", Path(tmp)):
                self.assertEqual(bc.shrink_icons(), 1)
            w, h = struct.unpack(">II", big.read_bytes()[16:24])
            self.assertEqual((w, h), (128, 64))  # aspect ratio kept, longest side capped
            self.assertEqual(small.read_bytes(), before)


class PlaceScanIcons(unittest.TestCase):
    def test_places_staged_icons_and_prunes_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            icons, cache = Path(tmp, "icons"), Path(tmp, "cache")
            icons.mkdir()
            cache.mkdir()
            (cache / "staged.png").write_bytes(b"new")
            (icons / "orphan.png").write_bytes(b"old")
            (icons / "kept.png").write_bytes(b"keep")
            (icons / "category").mkdir()  # fallback glyphs live here; never pruned
            entries = [
                {"id": "a", "icon": "a.png", "_scan_icon": "staged.png"},
                {"id": "kept", "icon": "kept.png"},
            ]
            with mock.patch.object(bc, "ICONS_DIR", icons), mock.patch.object(bc, "ICON_CACHE", cache):
                placed, pruned = bc.place_scan_icons(entries)
            self.assertEqual((placed, pruned), (1, 1))
            self.assertEqual((icons / "a.png").read_bytes(), b"new")
            self.assertFalse((icons / "orphan.png").exists())
            self.assertTrue((icons / "kept.png").exists())
            self.assertTrue((icons / "category").is_dir())
            self.assertNotIn("_scan_icon", entries[0])


class ScanHelpers(unittest.TestCase):
    def test_clean_name_strips_version_and_arch_noise(self):
        self.assertEqual(sw.clean_name("7-Zip 26.03 (x64)"), "7-Zip")
        self.assertEqual(sw.clean_name("Golden Cheetah v3.8 (64bit)"), "Golden Cheetah")
        # A bare year is part of the product name.
        self.assertEqual(sw.clean_name("Microsoft Office Home 2024"), "Microsoft Office Home 2024")

    def test_clean_name_strips_install_scope_and_taglines(self):
        self.assertEqual(sw.clean_name("WinMerge x64 (Current user, 64-bit)"), "WinMerge")
        self.assertEqual(sw.clean_name("Tesseract-OCR - open source OCR engine"), "Tesseract-OCR")
        # A dash followed by a version is left for the version patterns, and a
        # dangling dash must not survive them.
        self.assertEqual(sw.clean_name("Foo Runtime - 1.2.3"), "Foo Runtime")

    def test_clean_name_drops_release_channel_tags(self):
        self.assertEqual(sw.clean_name("PowerToys (Preview) x64"), "PowerToys")
        self.assertEqual(sw.clean_name("Foo (Beta)"), "Foo")
        # A parenthesised part that is not a channel tag stays.
        self.assertEqual(sw.clean_name("Lucas Chess (R)"), "Lucas Chess (R)")

    @unittest.skipUnless(shutil.which("magick"), "needs ImageMagick")
    def test_ico_is_converted_to_a_real_png_at_its_largest_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            ico, png = str(Path(tmp, "a.ico")), Path(tmp, "a.png")
            # A two-frame icon: 16px red, 64px blue.
            subprocess.run(["magick", "-size", "16x16", "xc:red", "-size", "64x64", "xc:blue", ico], check=True)
            self.assertTrue(sw.ico_to_png(ico, png))
            data = png.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            width = int.from_bytes(data[16:20], "big")
            self.assertGreaterEqual(width, 64)  # the big frame, not the 16px one
        self.assertFalse(sw.ico_to_png(str(Path(tmp, "missing.ico")), Path(tmp, "b.png")))

    def test_guess_category_covers_dev_tools_named_without_word_breaks(self):
        self.assertEqual(sw.guess_category("ResponsivelyApp"), "Development")
        self.assertEqual(sw.guess_category("Inno Setup"), "Development")
        self.assertEqual(sw.guess_category("Some Unknown Thing"), "Utilities")

    def test_runtimes_and_updates_are_not_apps(self):
        self.assertTrue(sw.is_non_app("OpenAL"))
        self.assertTrue(sw.is_non_app("Microsoft .NET Runtime - 10.0.12 (x64)"))
        self.assertTrue(sw.is_non_app("Microsoft Visual C++ 2015-2022 Redistributable"))
        self.assertFalse(sw.is_non_app("Visual Studio Code"))

    def test_extract_exe_path_strips_resource_index_and_rejects_non_exe(self):
        self.assertEqual(sw.extract_exe_path(r'"C:\A\a.exe",0'), r"C:\A\a.exe")
        self.assertEqual(sw.extract_exe_path(r"C:\A\a.exe,-101"), r"C:\A\a.exe")
        self.assertIsNone(sw.extract_exe_path(r"C:\A\a.ico"))

    def test_collapse_env_only_rewrites_per_user_prefixes(self):
        env = {"LOCALAPPDATA": r"C:\Users\me\AppData\Local", "APPDATA": r"C:\Users\me\AppData\Roaming",
               "USERPROFILE": r"C:\Users\me"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(
                sw.collapse_env(r"C:\Users\me\AppData\Local\Programs\X\x.exe"),
                r"%LOCALAPPDATA%\Programs\X\x.exe",
            )
            self.assertEqual(sw.collapse_env(r"c:\users\ME\.bun\bin\bun.exe"), r"%USERPROFILE%\.bun\bin\bun.exe")
            self.assertEqual(sw.collapse_env(r"C:\Program Files\X\x.exe"), r"C:\Program Files\X\x.exe")

    def test_installer_executables_are_recognised(self):
        for bad in (r"C:\Steam\uninstall.exe", r"C:\O\unins000.exe", r"C:\C\uninst.exe",
                    r"C:\Users\me\AppData\Local\Package Cache\{guid}\python-3.13-amd64.exe",
                    r"C:\X\FooSetup.exe"):
            self.assertTrue(sw.is_installer_exe(bad), bad)
        for good in (r"C:\Steam\steam.exe", r"C:\Program Files\Inno Setup 7\ISIDE.exe"):
            self.assertFalse(sw.is_installer_exe(good), good)

    def test_find_real_exe_skips_installers_and_needs_a_name_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("uninstall.exe", "steamwebhelper_setup.exe", "Steam.exe", "other.exe"):
                Path(tmp, name).write_bytes(b"")
            found = sw.find_real_exe([tmp], "Steam")
            self.assertEqual(Path(found).name, "Steam.exe")
            self.assertIsNone(sw.find_real_exe([tmp], "Unrelated App"))
            # An exact name beats an alphabetically earlier prefix match.
            for name in ("PowerToys.ActionRunner.exe", "PowerToys.exe"):
                Path(tmp, name).write_bytes(b"")
            self.assertEqual(Path(sw.find_real_exe([tmp], "PowerToys")).name, "PowerToys.exe")
            self.assertIsNone(sw.find_real_exe(["", str(Path(tmp, "missing"))], "Steam"))


class CatalogIntegrity(unittest.TestCase):
    """The committed catalog must satisfy the invariants SPEC.md promises."""

    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(bc.OUT.read_text(encoding="utf-8"))

    def test_ids_are_unique_and_categories_valid(self):
        ids = [e["id"] for e in self.catalog]
        self.assertEqual(len(ids), len(set(ids)))
        valid = {"Development", "Education", "Graphics", "Internet", "Games",
                 "Multimedia", "Office", "Science", "System", "Utilities"}
        self.assertFalse([e["id"] for e in self.catalog if e["category"] not in valid])

    def test_renamed_ids_are_recorded_and_never_collide_with_live_ids(self):
        ids = {e["id"] for e in self.catalog}
        for entry in self.catalog:
            for old in entry.get("aka", []):
                self.assertNotIn(old, ids, f"{old} is both an old and a current id")
        by_id = {e["id"]: e for e in self.catalog}
        self.assertIn("win-powertoys-preview", by_id["powertoys"]["aka"])
        # The `win-` prefix is gone from every id (and so from every icon file name),
        # and each Windows-only entry remembers the id it used to have.
        self.assertEqual([i for i in ids if i.startswith("win-")], [])
        self.assertIn("win-camera", by_id["camera"]["aka"])

    def test_hand_corrections_win_and_the_office_suite_is_not_an_app(self):
        by_id = {e["id"]: e for e in self.catalog}
        self.assertNotIn("microsoft-office-home-2024", by_id)
        for app_id, category in bc.CATEGORY_OVERRIDES.items():
            if app_id in by_id:
                self.assertEqual(by_id[app_id]["category"], category, app_id)
        for app_id, name in bc.NAME_OVERRIDES.items():
            if app_id in by_id:
                self.assertEqual(by_id[app_id]["name"], name, app_id)
        # Notepad++ is a code editor; Windows Notepad is a separate, simpler tile.
        self.assertEqual(by_id["notepadplusplus"]["category"], "Development")

    def test_terminal_only_tools_are_listed_as_cli_and_gui_apps_are_not(self):
        by_id = {e["id"]: e for e in self.catalog}
        # These print usage and exit (or have no window), so they need the terminal.
        for tool in ("git", "bun", "pandoc", "nmap", "starship", "deno", "nodejs"):
            if tool in by_id:
                self.assertTrue(by_id[tool]["cli"], tool)
        # Console-subsystem exes that are really GUI apps must stay ordinary tiles.
        for gui in ("darktable", "scrcpy", "ultrastar-deluxe"):
            if gui in by_id:
                self.assertFalse(by_id[gui]["cli"], gui)

    def test_apps_that_exist_on_windows_only_by_name_are_in_the_catalog(self):
        by_id = {e["id"]: e for e in self.catalog}
        # Real Windows apps found through the Start Menu; they were once lost by
        # the duplicate-binary pass, and Notepad++ once overwrote Notepad.
        for app_id in ("camera", "photos", "adguard", "wintoys",
                       "raindrop", "affinity-photo", "affinity-designer",
                       "minecraft-launcher", "moblo-3d", "adobe-acrobat",
                       "notepad", "notepadplusplus", "wsl", "davinci-resolve"):
            self.assertIn(app_id, by_id, app_id)
        self.assertNotIn("notepad++", by_id["notepad"]["bin"].get("windows", "").lower())
        self.assertTrue(by_id["powershell"]["cli"])
        self.assertTrue(by_id["wsl"]["cli"])

    def test_asset_paths_in_the_frontend_match_real_files_exactly(self):
        # Windows and macOS ignore case, Linux does not: a path that differs from the
        # file name only by case works on a Windows dev machine and 404s in the Linux
        # build (it happened once, with `CLI-tool.png` vs `cli-tool.png`).
        import re
        main_js = (bc.ROOT / "src" / "main.js").read_text(encoding="utf-8")
        for path in set(re.findall(r"assets/icons/category/[A-Za-z0-9_.-]+\.png", main_js)):
            folder, name = Path(bc.ROOT / "src" / path).parent, Path(path).name
            self.assertIn(name, os.listdir(folder), f"{path} does not match a file name exactly")
        for category in ("Development", "Education", "Games", "Graphics", "Internet",
                         "Multimedia", "Office", "Science", "System", "Utilities"):
            self.assertIn(f"{category}.png", os.listdir(bc.ROOT / "src/assets/icons/category"))

    def test_no_orphan_icons_and_none_named_wrongly(self):
        referenced = {e["icon"] for e in self.catalog}
        on_disk = {p.name for p in bc.ICONS_DIR.iterdir() if p.is_file()}
        self.assertEqual(on_disk - referenced, set(), "icon files no entry references")

    def test_no_machine_specific_or_installer_launch_paths(self):
        for e in self.catalog:
            windows = e["bin"].get("windows", "")
            self.assertNotIn("\\users\\", windows.lower(), e["id"])
            self.assertFalse(sw.is_installer_exe(windows) if "\\" in windows else False, e["id"])


if __name__ == "__main__":
    unittest.main()
