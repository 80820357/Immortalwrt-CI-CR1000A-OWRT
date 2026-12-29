"""Exercise the workflow's post-defconfig check, not a reimplemented validator."""

from contextlib import nullcontext
import hashlib
from itertools import product
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

import yaml

from test_compatibility import REPO, SOURCE, copy_file, run_bash, vendor_package
from test_ppe_nss import REQUIRED, config


REQUIRED_PACKAGES = REQUIRED
TARGET = Path("bin/targets/qualcommax/ipq807x")
FIRMWARE = TARGET / "immortalwrt-qualcommax-ipq807x.manifest"
BASE_MANIFEST = "kernel - 6.18.66-r1\n" + "".join(f"{name} - 1.0-r1\n" for name in REQUIRED_PACKAGES)


def write_apk_index(root):
    index = root / TARGET / "packages/Packages.manifest"
    index.parent.mkdir(parents=True)
    index.write_text("Package: kmod-dsa-rtl9303-spi\nVersion: 20261123-r1\n", encoding="utf-8")


def workflow(name):
    return yaml.safe_load((REPO / ".github/workflows" / name).read_text(encoding="utf-8"))


class PpeSourceTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.wrt = self.root / "wrt"
        self.luci = vendor_package("luci-app-qca-ppe-qos") / "Makefile"
        self.recipes = [Path("package/qca-nss/nss-wifi-drv/Makefile"),
                        Path("package/qca-nss/nss-firmware/Makefile"), self.luci,
                        Path("package/network/config/qca-ppe-qos/Makefile")]
        for path in self.recipes:
            copy_file(SOURCE / path, self.wrt / path)
        run_bash("set -e\ngit init -q\ngit -c core.autocrlf=false add package", self.wrt, {})
        (self.wrt / ".config").write_text(config("YES"), encoding="utf-8")
        self.steps = {s["name"]: s.get("run") for s in workflow("WRT-CORE.yml")["jobs"]["core"]["steps"]}

    def record(self):
        order = list(self.steps)
        self.assertLess(order.index("Custom Settings"), order.index("Record PPE/NSS Sources"))
        self.assertLess(order.index("Record PPE/NSS Sources"), order.index("Prewarm Build Cache"))
        run_bash("set -e\n" + self.steps["Record PPE/NSS Sources"], self.root, {
            "RUNNER_TEMP": self.root.as_posix(), "WRT_CONFIG": "CR1000A-WIFI-YES",
            "WRT_BRANCH": "owrt", "WRT_REPO": "https://github.com/yjy116/immortalwrt.git",
            "WRT_HASH": "a" * 40,
        })

    def package_report(self):
        for name in ("package/openwrt-daede/ci/DAEDE-SOURCE.txt", "package/openwrt-honk/ci/HONK-SOURCE.txt",
                     "tmp/upnp-source/MINIUPNPD-SOURCE.txt"):
            path = self.wrt / name
            path.parent.mkdir(parents=True)
            path.touch()
        run_bash("set -e\n" + self.steps["Package Firmware"], self.root, {
            "RUNNER_TEMP": self.root.as_posix(), "WRT_CONFIG": "CR1000A-WIFI-YES", "WRT_TEST": "true",
        })
        return (self.wrt / "upload/PPE-NSS-SOURCE.txt").read_text(encoding="utf-8")

    def test_release_uses_tracked_recipes_not_untracked_feed_copies(self):
        copy_file(SOURCE / self.luci, self.wrt / "package/feeds/luci/luci-app-qca-ppe-qos/Makefile")
        self.record()
        report = self.package_report()
        self.assertIn("profile=CR1000A-WIFI-YES", report)
        self.assertIn("CONFIG_PACKAGE_luci-app-qca-ppe-qos=y", report)
        for path in self.recipes:
            digest = hashlib.sha256((SOURCE / path).read_bytes()).hexdigest()
            self.assertRegex(report, rf"(?m)^{digest} [ *]{re.escape(path.as_posix())}$")
        self.assertNotIn("package/feeds/", report)

    def test_missing_native_recipe_is_not_replaced_by_an_untracked_copy(self):
        run_bash('git rm -q --cached -- "$RECIPE"', self.wrt, {"RECIPE": self.luci.as_posix()})
        self.assert_invalid_provider()

    def test_ambiguous_native_recipe_is_rejected(self):
        copy_file(SOURCE / self.luci, self.wrt / "package/other/luci-app-qca-ppe-qos/Makefile")
        run_bash("git add package/other", self.wrt, {})
        self.assert_invalid_provider()

    def assert_invalid_provider(self):
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.record()
        self.assertIn("luci-app-qca-ppe-qos", error.exception.stdout + error.exception.stderr)
        self.assertFalse((self.root / "PPE-NSS-SOURCE.txt").exists())


class OwrtConfigTests(unittest.TestCase):
    def check_config(self, packages, mode="YES"):
        steps = workflow("WRT-CORE.yml")["jobs"]["core"]["steps"]
        settings = next(step["run"] for step in steps if step["name"] == "Custom Settings")
        validation = settings.split("make defconfig", 1)[1].split("\n", 1)[1]
        validation = validation.split('echo "BPF/LLVM', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            content = config(mode)
            for package in set(REQUIRED_PACKAGES) - set(packages):
                content = content.replace(f"CONFIG_PACKAGE_{package}=y\n", "")
            (root / ".config").write_text(content, encoding="utf-8")
            return run_bash(validation, root, {
                "GITHUB_WORKSPACE": REPO.as_posix(), "WRT_CONFIG": f"CR1000A-WIFI-{mode}",
            })

    def test_dsa_and_recovery_config_is_accepted(self):
        self.check_config(REQUIRED_PACKAGES)

    def test_no_defconfig_with_compiled_modules_is_accepted(self):
        self.check_config(REQUIRED_PACKAGES, "NO")

    def test_missing_native_packages_fail_with_explicit_package_name(self):
        for missing in REQUIRED_PACKAGES:
            with self.subTest(missing=missing):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    self.check_config(package for package in REQUIRED_PACKAGES if package != missing)
                self.assertIn(missing, error.exception.stdout)

    def test_legacy_support_cannot_substitute_for_owrt_driver(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.check_config(["cr1000a-support"])

    def check_release(self, root, mode):
        steps = workflow("WRT-CORE.yml")["jobs"]["core"]["steps"]
        packaging = next(step["run"] for step in steps if step["name"] == "Package Firmware")
        validation = packaging.split("if [[ $WRT_TEST != 'true' ]]; then", 1)[1]
        validation = validation.split("find ./bin/targets/ -iregex", 1)[0]
        environment = {
            "GITHUB_WORKSPACE": REPO.as_posix(), "WRT_CONFIG": f"CR1000A-WIFI-{mode}",
            "WRT_TARGET": "qualcommax", "WRT_SUBTARGET": "ipq807x", "GITHUB_ENV": "env",
        }
        run_bash("set -e\n" + validation, root, environment)
        return (root / "env").read_text(encoding="utf-8").splitlines()

    def test_release_checks_base_manifest_without_assuming_device_packages(self):
        manifest = BASE_MANIFEST
        scenarios = (None, manifest, manifest.replace("\nqca-ppe-qos - 1.0-r1\n", "\n"),
                     manifest.replace("kmod-dsa-rtl9303-spi - 1.0-r1\n", ""),
                     manifest + "kmod-ath11k - 1.0-r1\n")
        for mode, content in product(("YES", "NO"), scenarios):
            with self.subTest(mode=mode, content=content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / TARGET).mkdir(parents=True)
                if content is not None:
                    (root / FIRMWARE).write_text(content, encoding="utf-8")
                valid = content == manifest or (mode == "YES" and content == scenarios[-1])
                outcome = nullcontext() if valid else self.assertRaises(subprocess.CalledProcessError)
                with outcome:
                    self.check_release(root, mode)

    def test_apk_index_is_not_an_installed_package_manifest(self):
        for mode in ("YES", "NO"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                write_apk_index(root)
                (root / FIRMWARE).write_text(BASE_MANIFEST, encoding="utf-8")
                other = root / TARGET.parent / "ipq60xx/other.manifest"
                other.parent.mkdir()
                other.write_text(BASE_MANIFEST.replace("6.18.66", "6.18.65") + "luci-app-other - 1.0-r1\n",
                                 encoding="utf-8")
                values = self.check_release(root, mode)
                self.assertEqual(["WRT_KVER=6.18.66", "WRT_LIST=luci-app-qca-ppe-qos"],
                                 [line.strip() for line in values])

    def test_release_requires_target_manifest_even_when_apk_index_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_apk_index(root)
            with self.assertRaises(subprocess.CalledProcessError) as error:
                self.check_release(root, "NO")
            self.assertIn("No firmware manifest", error.exception.stdout)

    def test_scheduler_watches_fork_owrt_but_dispatches_ci_main(self):
        jobs = workflow("Auto-Build.yml")["jobs"]
        steps = jobs["check_updates"]["steps"]
        check = next(step for step in steps if step.get("id") == "check")
        self.assertEqual("yjy116/immortalwrt", check["env"]["SOURCE"])
        self.assertEqual("owrt", check["env"]["BRANCH"])
        dispatch = jobs["trigger_build"]["steps"][0]["run"]
        payload = shlex.split(dispatch.split("-d ", 1)[1])[0]
        self.assertEqual("main", json.loads(payload)["ref"])


if __name__ == "__main__":
    unittest.main()
