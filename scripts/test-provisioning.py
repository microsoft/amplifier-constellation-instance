#!/usr/bin/env python3
"""Default runtime boundary checks, without downloads or real provider credentials."""
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("provision", ROOT / "scripts/provision-backend.py")
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)
native_spec = importlib.util.spec_from_file_location("native_provision", ROOT / "scripts/provision-native.py")
native = importlib.util.module_from_spec(native_spec)
native_spec.loader.exec_module(native)


class NativeDownloadTests(unittest.TestCase):
    def fixture(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            entry = tarfile.TarInfo("agent-runtime")
            entry.size = len(b"fixture")
            tar.addfile(entry, io.BytesIO(b"fixture"))
        data = archive.getvalue()
        lock = {"repository": "example/runtime", "version": "0.7.0", "assets": [{
            "platform": "linux-aarch64", "asset": "runtime.tar.gz",
            "asset_sha256": hashlib.sha256(data).hexdigest(),
            "binary_sha256": hashlib.sha256(b"fixture").hexdigest(),
        }]}
        return data, lock

    def test_public_release_does_not_require_github_cli_authentication(self):
        data, lock = self.fixture()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(native, "platform_key", return_value="linux-aarch64"), \
                mock.patch.object(native.shutil, "which", return_value="gh"), \
                mock.patch.object(native.subprocess, "run") as command, \
                mock.patch.object(native.urllib.request, "urlopen", return_value=io.BytesIO(data)):
            binary = native.obtain(lock, Path(directory), "agent-runtime")
            self.assertEqual(binary.read_bytes(), b"fixture")
            command.assert_not_called()

    def test_authenticated_fallback_still_requires_the_pinned_checksum(self):
        _, lock = self.fixture()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(native, "platform_key", return_value="linux-aarch64"), \
                mock.patch.object(native.shutil, "which", return_value="gh"), \
                mock.patch.object(native.urllib.request, "urlopen", side_effect=native.urllib.error.HTTPError(
                    "https://github.com/example/runtime", 404, "Not found", {}, None)), \
                mock.patch.object(native.subprocess, "run", side_effect=lambda *a, **kw:
                    (Path(directory) / "runtime.tar.gz").write_bytes(b"corrupt")):
            with self.assertRaisesRegex(ValueError, "archive checksum mismatch"):
                native.obtain(lock, Path(directory), "agent-runtime")


class ProvisioningTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Windows requires explicit account connection")
    def test_owner_account_is_copied_once_without_shared_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            owner = root / "owner"
            provider = root / "instance/backend/provider"
            provision.private_dir(owner / ".codex")
            provision.private_dir(provider)
            source = owner / ".codex/auth.json"
            source.write_text(json.dumps({"tokens": {"access_token": "test-only-original"}}))
            (owner / ".codex/config.toml").write_text("private_owner_configuration = true")
            self.assertTrue(provision.copy_owner_account(provider, True, owner))
            target = provider / "auth.json"
            self.assertNotEqual(source.stat().st_ino, target.stat().st_ino)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertFalse((provider / "config.toml").exists())
            target.write_text(json.dumps({"tokens": {"access_token": "test-only-refreshed"}}))
            self.assertFalse(provision.copy_owner_account(provider, True, owner))
            self.assertIn("test-only-original", source.read_text())
            self.assertIn("test-only-refreshed", target.read_text())
            self.assertNotIn("test-only", (provider / "account-source.json").read_text())

    @unittest.skipIf(os.name == "nt", "Windows requires explicit account connection")
    def test_account_reuse_opt_out_and_source_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            owner = root / "owner"
            provider = root / "provider"
            provision.private_dir(owner / ".codex")
            provision.private_dir(provider)
            external = root / "other-account.json"
            external.write_text('{"OPENAI_API_KEY":"test-only"}')
            (owner / ".codex/auth.json").symlink_to(external)
            self.assertFalse(provision.copy_owner_account(provider, True, owner))
            (owner / ".codex/auth.json").unlink()
            (owner / ".codex/auth.json").write_text(external.read_text())
            self.assertFalse(provision.copy_owner_account(provider, False, owner))
            self.assertFalse((provider / "auth.json").exists())

    def test_rejects_unrecognized_or_oversized_account_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            provision.private_dir(root / ".codex")
            provision.private_dir(root / "provider")
            source = root / ".codex/auth.json"
            for content in ('{"tokens":{}}', '{invalid', '"not-a-cache"', 'x' * (1024 * 1024 + 1)):
                source.write_text(content)
                self.assertFalse(provision.copy_owner_account(root / "provider", True, root))

    def archive(self, root, name, kind=None):
        archive = root / "package.tgz"
        with tarfile.open(archive, "w:gz") as target:
            entry = tarfile.TarInfo(name)
            if kind:
                entry.type = kind
                entry.linkname = "/tmp/elsewhere"
                target.addfile(entry)
            else:
                entry.size = 7
                entry.mode = 0o7777
                target.addfile(entry, io.BytesIO(b"fixture"))
        return archive

    def test_extraction_rejects_path_traversal_links_and_privileged_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, kind in (("../escaped", None), ("/absolute", None), ("link", tarfile.SYMTYPE), ("hardlink", tarfile.LNKTYPE)):
                with self.assertRaises(ValueError):
                    provision.extract_files(self.archive(root, name, kind), root / "output", lambda name: name)
            provision.extract_files(self.archive(root, "safe"), root / "output", lambda name: name)
            if os.name != "nt":
                self.assertEqual((root / "output/safe").stat().st_mode & 0o7777, 0o700)

    def test_pins_approve_only_expected_publishers_and_platforms(self):
        lock = json.loads((ROOT / "scripts/backend-lock.json").read_text())
        self.assertEqual(lock["node_version"], "22.24.0")
        self.assertEqual(lock["bundle"], f"codex-{lock['codex_version']}-acp-{lock['acp_version']}-node-22.24.0")
        self.assertEqual(set(lock["platforms"]), {"linux-arm64", "linux-x64", "darwin-arm64", "darwin-x64", "win32-arm64", "win32-x64"})
        for platform_key, platform_entry in lock["platforms"].items():
            node = platform_entry["node"]
            self.assertIn("/v22.24.0/node-v22.24.0-", node["url"], platform_key)
            self.assertTrue(node["integrity"].startswith("sha256-"), platform_key)
            self.assertEqual(len(node["integrity"].split("-", 1)[1]), 64, platform_key)
        for package in [lock["acp"]] + [platform[name] for platform in lock["platforms"].values() for name in ("codex", "node")]:
            self.assertTrue(package["url"].startswith(("https://nodejs.org/", "https://registry.npmjs.org/")))
            algorithm, checksum = package["integrity"].split("-", 1)
            decoded = bytes.fromhex(checksum) if algorithm == "sha256" else base64.b64decode(checksum)
            self.assertEqual(len(decoded), hashlib.new(algorithm).digest_size)

    def _build_fixture_archives(self, root, lock, key):
        archives = {}
        node_prefix = "node-v" + lock["node_version"] + "-" + key.replace("win32", "win") + "/"
        if os.name == "nt":
            node_archive = root / "node.zip"
            with zipfile.ZipFile(node_archive, "w") as source:
                source.writestr(node_prefix + "node.exe", b"node-fixture-binary")
                source.writestr(node_prefix + "LICENSE", b"node-license")
            archives[lock["platforms"][key]["node"]["url"]] = node_archive
        else:
            node_archive = root / "node.tgz"
            with tarfile.open(node_archive, "w:gz") as target:
                for rel, data, mode in ((node_prefix + "bin/node", b"node-fixture-binary", 0o755), (node_prefix + "LICENSE", b"node-license", 0o644)):
                    entry = tarfile.TarInfo(rel)
                    entry.size = len(data)
                    entry.mode = mode
                    target.addfile(entry, io.BytesIO(data))
            archives[lock["platforms"][key]["node"]["url"]] = node_archive

        codex_prefix = "package/vendor/" + lock["platforms"][key]["target"] + "/"
        suffix = ".exe" if os.name == "nt" else ""
        codex_archive = root / "codex.tgz"
        with tarfile.open(codex_archive, "w:gz") as target:
            for rel, data, mode in (
                (codex_prefix + "bin/codex" + suffix, b"codex-fixture-binary", 0o755),
                (codex_prefix + "bin/codex-code-mode-host" + suffix, b"host-fixture-binary", 0o755),
            ):
                entry = tarfile.TarInfo(rel)
                entry.size = len(data)
                entry.mode = mode
                target.addfile(entry, io.BytesIO(data))
        archives[lock["platforms"][key]["codex"]["url"]] = codex_archive

        acp_archive = root / "acp.tgz"
        with tarfile.open(acp_archive, "w:gz") as target:
            for rel, data in (
                ("package/dist/index.js", b"console.log('acp');"),
                ("package/package.json", b"{}"),
                ("package/LICENSE", b"license"),
                ("package/README.md", b"# acp"),
            ):
                entry = tarfile.TarInfo(rel)
                entry.size = len(data)
                entry.mode = 0o644
                target.addfile(entry, io.BytesIO(data))
        archives[lock["acp"]["url"]] = acp_archive
        return archives

    def _run_provision_with_fixtures(self, home, lock, archives):
        def fake_download(item, destination):
            destination.write_bytes(archives[item["url"]].read_bytes())

        def fake_run(argv, **kwargs):
            executable = Path(argv[0]).name.lower()
            stdout = ("v" + lock["node_version"]) if executable.startswith("node") else ("codex-cli " + lock["codex_version"])
            return mock.Mock(stdout=stdout + "\n", returncode=0)

        with mock.patch.object(provision, "download", side_effect=fake_download), \
                mock.patch.object(provision.subprocess, "run", side_effect=fake_run):
            return provision.provision(home, lock, False)

    def test_reinstall_repairs_missing_node_only_and_fails_closed_on_tampering(self):
        lock = json.loads((ROOT / "scripts/backend-lock.json").read_text())
        key = provision.platform_key()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "instance"
            home.mkdir()
            (home / "config.json").write_text("{}")
            archives = self._build_fixture_archives(root, lock, key)

            first = self._run_provision_with_fixtures(home, lock, archives)
            self.assertTrue(first["installed"])
            second = self._run_provision_with_fixtures(home, lock, archives)
            self.assertFalse(second["installed"])

            runtime = home / "backend/runtime" / lock["bundle"]
            node_path, codex_path, _, _ = provision.runtime_paths(runtime)

            # Removing only the bundled Node executable allows a clean verified reinstall.
            node_path.unlink()
            self.assertTrue(provision.missing_node_only_runtime(runtime, lock))

            # If download fails mid-repair, the incomplete directory stays untouched.
            with mock.patch.object(provision, "download", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    provision.provision(home, lock, False)
            self.assertTrue(runtime.is_dir())
            self.assertFalse(node_path.exists())

            repaired = self._run_provision_with_fixtures(home, lock, archives)
            self.assertTrue(repaired["installed"])
            self.assertEqual(node_path.read_bytes(), b"node-fixture-binary")
            self.assertEqual([p.name for p in runtime.parent.iterdir()], [lock["bundle"]])

            # A tampered remaining file still fails closed (no download attempted).
            node_path.unlink()
            codex_path.write_bytes(b"tampered-codex")
            self.assertFalse(provision.missing_node_only_runtime(runtime, lock))
            with mock.patch.object(provision, "download") as download_mock:
                with self.assertRaisesRegex(ValueError, "incomplete or modified"):
                    provision.provision(home, lock, False)
                download_mock.assert_not_called()

            # Restore codex and verify an unexpected file also fails closed.
            codex_path.write_bytes(b"codex-fixture-binary")
            self.assertTrue(provision.missing_node_only_runtime(runtime, lock))
            extra = runtime / "unexpected.txt"
            extra.write_text("extra")
            self.assertFalse(provision.missing_node_only_runtime(runtime, lock))
            with mock.patch.object(provision, "download") as download_mock:
                with self.assertRaisesRegex(ValueError, "incomplete or modified"):
                    provision.provision(home, lock, False)
                download_mock.assert_not_called()
            extra.unlink()

            # An unexpected file under node/, acp/, or codex/bin/ also fails closed.
            for extra_rel in ("node/bin/extra", "acp/extra.js", "codex/bin/extra"):
                extra_file = runtime / extra_rel
                extra_file.write_text("extra")
                self.assertFalse(provision.missing_node_only_runtime(runtime, lock), extra_rel)
                extra_file.unlink()

            # Unexpected directories at top level or under node/, acp/, or codex/bin/ fail closed.
            for extra_dir_rel in ("extra-top", "node/extra-dir", "acp/extra-dir", "codex/bin/extra-dir"):
                extra_dir = runtime / extra_dir_rel
                extra_dir.mkdir()
                self.assertFalse(provision.missing_node_only_runtime(runtime, lock), extra_dir_rel)
                extra_dir.rmdir()

            # Absent runtime returns False without error.
            self.assertFalse(provision.missing_node_only_runtime(runtime.parent / "absent-bundle", lock))

            # Stray engine-update.json in a non-update-codex-* folder fails closed even when allow_update_marker=True.
            stray_marker = runtime / "engine-update.json"
            stray_marker.write_text(json.dumps({"kind": "codex", "engine": "codex", "bundle": lock["bundle"]}))
            self.assertFalse(provision.missing_node_only_runtime(runtime, lock, allow_update_marker=False))
            self.assertFalse(provision.missing_node_only_runtime(runtime, lock, allow_update_marker=True))
            stray_marker.unlink()

            # Updater-managed update-codex-* directory validates engine-update.json strictly.
            updater_runtime = runtime.parent / ("update-" + lock["bundle"] + "-abcd1234")
            runtime.rename(updater_runtime)
            update_marker = updater_runtime / "engine-update.json"
            update_marker.write_text(json.dumps({"kind": "codex", "version": lock["bundle"]}))
            self.assertFalse(provision.missing_node_only_runtime(updater_runtime, lock, allow_update_marker=False))
            self.assertTrue(provision.missing_node_only_runtime(updater_runtime, lock, allow_update_marker=True))
            update_marker.write_text(json.dumps({"engine": "codex", "bundle": lock["bundle"]}))
            self.assertTrue(provision.missing_node_only_runtime(updater_runtime, lock, allow_update_marker=True))
            for bad_payload in (
                "{not-json",
                "[]",
                "{}",
                json.dumps({"kind": "codex"}),
                json.dumps({"version": lock["bundle"]}),
                json.dumps({"engine": "codex"}),
                json.dumps({"bundle": lock["bundle"]}),
                json.dumps({"bundle": "other-bundle"}),
                json.dumps({"version": "other-bundle"}),
                json.dumps({"engine": "claude"}),
                json.dumps({"kind": "claude"}),
            ):
                update_marker.write_text(bad_payload)
                self.assertFalse(provision.missing_node_only_runtime(updater_runtime, lock, allow_update_marker=True), bad_payload)
            update_marker.unlink()
            update_marker.mkdir()
            self.assertFalse(provision.missing_node_only_runtime(updater_runtime, lock, allow_update_marker=True))
            update_marker.rmdir()
            if os.name != "nt":
                update_marker.symlink_to(updater_runtime / "runtime.json")
                self.assertFalse(provision.missing_node_only_runtime(updater_runtime, lock, allow_update_marker=True))
                update_marker.unlink()
            updater_runtime.rename(runtime)

            # Traversal errors during os.walk must fail closed rather than being ignored.
            real_walk = os.walk

            def failing_walk(top, followlinks=False, onerror=None):
                if onerror is not None:
                    onerror(PermissionError("unreadable directory"))
                return iter(())

            with mock.patch.object(provision.os, "walk", side_effect=failing_walk):
                self.assertFalse(provision.missing_node_only_runtime(runtime, lock))
            self.assertIs(os.walk, real_walk)

            if os.name != "nt":
                link = runtime / "codex/bin/link"
                link.symlink_to(codex_path)
                self.assertFalse(provision.missing_node_only_runtime(runtime, lock))
                link.unlink()

                dir_link = runtime / "codex/link-dir"
                dir_link.symlink_to(runtime / "codex/bin")
                self.assertFalse(provision.missing_node_only_runtime(runtime, lock))
                dir_link.unlink()

    def test_repair_swap_rollback_and_preserved_backup(self):
        lock = json.loads((ROOT / "scripts/backend-lock.json").read_text())
        key = provision.platform_key()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "instance"
            home.mkdir()
            (home / "config.json").write_text("{}")
            archives = self._build_fixture_archives(root, lock, key)

            self._run_provision_with_fixtures(home, lock, archives)
            runtime = home / "backend/runtime" / lock["bundle"]
            node_path = provision.runtime_paths(runtime)[0]
            node_path.unlink()

            # If swap-in fails and rollback succeeds, original incomplete runtime is restored cleanly.
            real_replace = Path.replace
            calls = []

            def fail_swap_allow_rollback(self_path, target):
                calls.append((self_path, target))
                if self_path.name == "build" and target == runtime:
                    raise OSError("simulated swap failure")
                return real_replace(self_path, target)

            with mock.patch.object(Path, "replace", fail_swap_allow_rollback):
                with self.assertRaisesRegex(OSError, "simulated swap failure"):
                    self._run_provision_with_fixtures(home, lock, archives)
            self.assertEqual(len(calls), 3)
            self.assertTrue(runtime.is_dir())
            self.assertFalse(node_path.exists())
            self.assertEqual([p.name for p in runtime.parent.iterdir()], [lock["bundle"]])

            # If BOTH swap-in and rollback fail, backup is preserved outside scratch and clean install still recovers.
            def fail_swap_and_rollback(self_path, target):
                if target == runtime:
                    raise OSError("simulated target lock failure")
                return real_replace(self_path, target)

            with mock.patch.object(Path, "replace", fail_swap_and_rollback):
                with self.assertRaisesRegex(RuntimeError, "previous runtime preserved at"):
                    self._run_provision_with_fixtures(home, lock, archives)
            self.assertFalse(runtime.exists())
            backups = [p for p in runtime.parent.iterdir() if p.name.startswith(f".{runtime.name}.backup-")]
            self.assertEqual(len(backups), 1)
            self.assertTrue((backups[0] / "runtime.json").is_file())
            self.assertEqual([p for p in runtime.parent.iterdir() if p.name.startswith(".provision-")], [])

            # Subsequent clean install succeeds immediately while runtime is absent.
            recovered = self._run_provision_with_fixtures(home, lock, archives)
            self.assertTrue(recovered["installed"])
            self.assertEqual(node_path.read_bytes(), b"node-fixture-binary")

    def test_windows_zip_extraction_and_platform_detection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "node.zip"
            with zipfile.ZipFile(archive, "w") as source:
                source.writestr("node/node.exe", b"fixture")
            provision.extract_zip(archive, root / "out", lambda name: "bin/node.exe")
            self.assertEqual((root / "out/bin/node.exe").read_bytes(), b"fixture")
            for name in ("../escape", "C:/escape", "folder\\escape"):
                with zipfile.ZipFile(archive, "w") as source:
                    entry = zipfile.ZipInfo(name)
                    entry.filename = name  # preserve raw malicious separators on Windows
                    source.writestr(entry, b"bad")
                with self.assertRaises(ValueError):
                    provision.extract_zip(archive, root / "out", lambda name: name)
        for system, machine, expected in (("Windows", "AMD64", "win32-x64"), ("Darwin", "arm64", "darwin-arm64"), ("Linux", "aarch64", "linux-arm64")):
            with mock.patch.object(provision.platform, "system", return_value=system), mock.patch.object(provision.platform, "machine", return_value=machine):
                self.assertEqual(provision.platform_key(), expected)

    def test_download_rejects_corruption_and_other_hosts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaises(ValueError):
                provision.download({"url": "https://other.example/runtime", "integrity": "sha256-no"}, root / "one")
            response = io.BytesIO(b"changed-runtime")
            response.url = "https://nodejs.org/fixed-release"
            with mock.patch.object(provision.urllib.request, "urlopen", return_value=response):
                with self.assertRaises(ValueError):
                    provision.download({"url": response.url, "integrity": "sha256-" + "0" * 64}, root / "two")


if __name__ == "__main__":
    unittest.main()
