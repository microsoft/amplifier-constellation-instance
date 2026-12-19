#!/usr/bin/env python3
"""Unit tests for scripts/sync-native-runtime-lock.py and .github/workflows/sync-runtime-lock.yml."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('sync_native_runtime_lock', ROOT / 'scripts/sync-native-runtime-lock.py')
SYNC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SYNC)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_release(
    ver: str = '0.15.22',
    *,
    bad_sums: bool = False,
    bad_gh_digest: bool = False,
    missing_archive_digest: bool = False,
    missing_meta_digest: bool = False,
    missing_sums_digest: bool = False,
    hash_seed: int = 1,
):
    assets = []
    blobs: dict[int, bytes] = {}
    sums_lines = []
    next_id = 1
    for idx, (platform, ext) in enumerate(SYNC.PLATFORMS):
        archive = f'agent-runtime-{ver}-{platform}.{ext}'
        asset_sha = f'{(idx + hash_seed) % 16:x}' * 64
        bin_sha = f'{(idx + 7 + hash_seed) % 16:x}' * 64
        meta_obj = {
            'schema': 1,
            'version': ver,
            'platform': platform,
            'filename': archive,
            'sha256': asset_sha,
            'binary': {'binary_sha256': bin_sha},
        }
        meta_bytes = json.dumps(meta_obj).encode('utf-8')
        meta_id = next_id
        next_id += 1
        blobs[meta_id] = meta_bytes
        meta_digest = None if (missing_meta_digest and idx == 0) else 'sha256:' + _sha256(meta_bytes)
        assets.append({'id': meta_id, 'name': f'{archive}.json', 'digest': meta_digest})
        if missing_archive_digest and idx == 0:
            gh_digest = None
        else:
            gh_digest = 'sha256:' + ('0' * 64 if bad_gh_digest and idx == 0 else asset_sha)
        assets.append({'id': next_id, 'name': archive, 'digest': gh_digest})
        next_id += 1
        sums_sha = ('f' * 64) if (bad_sums and idx == 0) else asset_sha
        sums_lines.append(f'{sums_sha}  {archive}')

    sums_bytes = ('\n'.join(sums_lines) + '\n').encode('utf-8')
    sums_id = next_id
    blobs[sums_id] = sums_bytes
    sums_digest = None if missing_sums_digest else 'sha256:' + _sha256(sums_bytes)
    assets.append({'id': sums_id, 'name': 'SHA256SUMS', 'digest': sums_digest})
    release = {'tag_name': f'v{ver}', 'draft': False, 'prerelease': False, 'assets': assets}

    def raw_api(*args):
        asset_id = int(args[1].rsplit('/', 1)[-1])
        return blobs[asset_id]

    return release, raw_api


class SyncNativeRuntimeLockTests(unittest.TestCase):
    def test_sync_updates_lock_and_is_idempotent(self):
        release, raw_api = _fake_release('0.15.22')
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / 'native-runtime-lock.json'
            lock.write_text(json.dumps({'version': '0.15.21', 'repository': SYNC.DEFAULT_SOURCE_REPO, 'assets': []}) + '\n')

            dry = SYNC.sync_lock(lock, dry_run=True, api=lambda *a: [release], raw_api=raw_api)
            self.assertEqual(dry['status'], 'dry_run_update_available')
            self.assertEqual(json.loads(lock.read_text())['version'], '0.15.21')

            updated = SYNC.sync_lock(lock, api=lambda *a: [release], raw_api=raw_api)
            self.assertEqual(updated['status'], 'updated')
            self.assertEqual(updated['version'], '0.15.22')
            written = json.loads(lock.read_text())
            self.assertEqual(written['version'], '0.15.22')
            self.assertEqual(len(written['assets']), 6)
            self.assertEqual([a['platform'] for a in written['assets']], [p for p, _ in SYNC.PLATFORMS])
            self.assertEqual(list(Path(td).glob('*.tmp')), [])

            again = SYNC.sync_lock(lock, api=lambda *a: [release], raw_api=raw_api)
            self.assertEqual(again['status'], 'up_to_date')

    def test_discover_selects_highest_semver_and_normalizes_explicit_tag(self):
        backport, _ = _fake_release('0.14.9')
        newest, _ = _fake_release('0.15.23')
        prerelease = {'tag_name': 'v0.16.0-rc1', 'draft': False, 'prerelease': True, 'assets': []}
        chosen = SYNC.discover_release(api=lambda *a: [backport, prerelease, newest])
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen['tag_name'], 'v0.15.23')

        seen_paths: list[str] = []

        def tag_api(*args):
            seen_paths.append(args[1])
            return newest

        exact = SYNC.discover_release(tag='0.15.23', api=tag_api)
        self.assertEqual(exact['tag_name'], 'v0.15.23')
        self.assertEqual(seen_paths, [f'repos/{SYNC.DEFAULT_SOURCE_REPO}/releases/tags/v0.15.23'])

    def test_discover_paginates_to_find_highest_stable_on_page_two(self):
        page1 = [
            {'tag_name': f'v0.16.0-rc{i}', 'draft': False, 'prerelease': True, 'assets': []}
            for i in range(100)
        ]
        newest, _ = _fake_release('0.15.24')
        older, _ = _fake_release('0.15.21')
        pages = {1: page1, 2: [older, newest]}
        seen_paths: list[str] = []

        def paged_api(*args):
            seen_paths.append(args[1])
            page = int(args[1].split('page=')[-1])
            return pages.get(page, [])

        chosen = SYNC.discover_release(api=paged_api)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen['tag_name'], 'v0.15.24')
        self.assertEqual(len(seen_paths), 2)

    def test_sync_refuses_downgrade_same_version_drift_and_missing_or_bad_digests(self):
        older, raw_old = _fake_release('0.15.20')
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / 'native-runtime-lock.json'
            lock.write_text(json.dumps({'version': '0.15.21', 'repository': SYNC.DEFAULT_SOURCE_REPO, 'assets': []}) + '\n')
            with self.assertRaisesRegex(ValueError, 'Refusing downgrade'):
                SYNC.sync_lock(lock, api=lambda *a: [older], raw_api=raw_old)

            # Same version with different hashes must be rejected unless explicitly allowed.
            rel_a, raw_a = _fake_release('0.15.22', hash_seed=1)
            rel_b, raw_b = _fake_release('0.15.22', hash_seed=2)
            SYNC.sync_lock(lock, api=lambda *a: [rel_a], raw_api=raw_a)
            with self.assertRaisesRegex(ValueError, 'Refusing same-version digest drift'):
                SYNC.sync_lock(lock, api=lambda *a: [rel_b], raw_api=raw_b)
            forced = SYNC.sync_lock(
                lock,
                allow_same_version_drift=True,
                api=lambda *a: [rel_b],
                raw_api=raw_b,
            )
            self.assertEqual(forced['status'], 'updated')

        for label, kwargs, pattern in (
            ('bad_sums', {'bad_sums': True}, 'SHA256SUMS disagrees'),
            ('bad_gh_digest', {'bad_gh_digest': True}, 'GitHub release asset digest disagrees'),
            ('missing_archive_digest', {'missing_archive_digest': True}, 'missing or malformed GitHub asset digest'),
            ('missing_meta_digest', {'missing_meta_digest': True}, 'missing or malformed GitHub asset digest'),
            ('missing_sums_digest', {'missing_sums_digest': True}, 'missing or malformed GitHub asset digest'),
        ):
            with self.subTest(case=label):
                rel, raw = _fake_release('0.15.22', **kwargs)
                with self.assertRaisesRegex(ValueError, pattern):
                    SYNC.build_lock_from_release(rel, raw_api=raw)

    def test_check_cli_exit_codes_are_non_mutating(self):
        release, raw_api = _fake_release('0.15.22')
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / 'native-runtime-lock.json'
            lock.write_text(json.dumps({'version': '0.15.21', 'repository': SYNC.DEFAULT_SOURCE_REPO, 'assets': []}) + '\n')
            with mock.patch.object(SYNC, 'gh_json', return_value=[release]), \
                 mock.patch.object(SYNC, 'gh_raw', side_effect=raw_api), \
                 mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                rc = SYNC.main(['--lock-path', str(lock), '--check'])
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(out.getvalue())['status'], 'update_available')
            self.assertEqual(json.loads(lock.read_text())['version'], '0.15.21')

            SYNC.sync_lock(lock, api=lambda *a: [release], raw_api=raw_api)
            with mock.patch.object(SYNC, 'gh_json', return_value=[release]), \
                 mock.patch.object(SYNC, 'gh_raw', side_effect=raw_api), \
                 mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                rc2 = SYNC.main(['--lock-path', str(lock), '--check'])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(out.getvalue())['status'], 'up_to_date')

    def test_open_pr_for_update_refuses_dirty_tree_and_existing_branch(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(['git', 'init', '-b', 'main'], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
            scripts_dir = repo / 'scripts'
            scripts_dir.mkdir()
            lock = scripts_dir / 'native-runtime-lock.json'
            other = repo / 'README.md'
            lock.write_text('{"version": "0.15.21"}\n', encoding='utf-8')
            other.write_text('hello\n', encoding='utf-8')
            subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, stdout=subprocess.DEVNULL)

            # Unrelated staged change must be refused BEFORE mutating the lockfile.
            release, raw_api = _fake_release('0.15.22')
            original_lock = lock.read_text(encoding='utf-8')
            other.write_text('modified\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True)
            with mock.patch.object(SYNC, 'gh_json', return_value=[release]), \
                 mock.patch.object(SYNC, 'gh_raw', side_effect=raw_api):
                with self.assertRaisesRegex(RuntimeError, 'unrelated working tree/index change'):
                    SYNC.main(['--lock-path', str(lock), '--open-pr'])
            self.assertEqual(lock.read_text(encoding='utf-8'), original_lock)

            # Existing local branch must not be clobbered and must leave the lockfile untouched.
            subprocess.run(['git', 'reset', 'HEAD', 'README.md'], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(['git', 'checkout', '--', 'README.md'], cwd=repo, check=True)
            subprocess.run(['git', 'branch', 'sync/runtime-v0.15.22'], cwd=repo, check=True)
            with mock.patch.object(SYNC, 'gh_json', return_value=[release]), \
                 mock.patch.object(SYNC, 'gh_raw', side_effect=raw_api):
                with self.assertRaisesRegex(RuntimeError, 'already exists'):
                    SYNC.main(['--lock-path', str(lock), '--open-pr'])
            self.assertEqual(lock.read_text(encoding='utf-8'), original_lock)

    def test_workflow_pins_actions_is_idempotent_and_avoids_token_in_url(self):
        wf = (ROOT / '.github/workflows/sync-runtime-lock.yml').read_text(encoding='utf-8')
        uses = re.findall(r'uses:\s*([^\s#]+)', wf)
        self.assertGreaterEqual(len(uses), 2)
        for ref in uses:
            self.assertRegex(ref, r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$')
        self.assertIn('persist-credentials: false', wf)
        self.assertNotIn('secrets.', wf)
        self.assertNotIn('x-access-token:${GH_TOKEN}@', wf)
        self.assertNotIn('--force-with-lease', wf)
        self.assertIn('git fetch --quiet --depth 1 origin "refs/heads/${branch}"', wf)
        self.assertIn('http.https://github.com/.extraheader', wf)


if __name__ == '__main__':
    unittest.main()
