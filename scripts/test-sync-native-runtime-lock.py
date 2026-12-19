#!/usr/bin/env python3
"""Unit tests for scripts/sync-native-runtime-lock.py and .github/workflows/sync-runtime-lock.yml."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('sync_native_runtime_lock', ROOT / 'scripts/sync-native-runtime-lock.py')
SYNC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SYNC)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_release(ver: str = '0.15.22', *, bad_sums: bool = False, bad_gh_digest: bool = False):
    assets = []
    blobs: dict[int, bytes] = {}
    sums_lines = []
    next_id = 1
    for idx, (platform, ext) in enumerate(SYNC.PLATFORMS):
        archive = f'agent-runtime-{ver}-{platform}.{ext}'
        asset_sha = f'{idx + 1:x}' * 64
        bin_sha = f'{idx + 8:x}' * 64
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
        assets.append({'id': meta_id, 'name': f'{archive}.json', 'digest': 'sha256:' + _sha256(meta_bytes)})
        gh_digest = 'sha256:' + ('0' * 64 if bad_gh_digest and idx == 0 else asset_sha)
        assets.append({'id': next_id, 'name': archive, 'digest': gh_digest})
        next_id += 1
        sums_sha = ('f' * 64) if (bad_sums and idx == 0) else asset_sha
        sums_lines.append(f'{sums_sha}  {archive}')

    sums_bytes = ('\n'.join(sums_lines) + '\n').encode('utf-8')
    sums_id = next_id
    blobs[sums_id] = sums_bytes
    assets.append({'id': sums_id, 'name': 'SHA256SUMS', 'digest': 'sha256:' + _sha256(sums_bytes)})
    release = {'tag_name': f'v{ver}', 'draft': False, 'prerelease': False, 'assets': assets}

    def raw_api(*args):
        # args: ('api', 'repos/.../releases/assets/<id>', '-H', ...)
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

            again = SYNC.sync_lock(lock, api=lambda *a: [release], raw_api=raw_api)
            self.assertEqual(again['status'], 'up_to_date')

    def test_sync_refuses_downgrade_and_digest_mismatches(self):
        older, raw_old = _fake_release('0.15.20')
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / 'native-runtime-lock.json'
            lock.write_text(json.dumps({'version': '0.15.21', 'repository': SYNC.DEFAULT_SOURCE_REPO, 'assets': []}) + '\n')
            with self.assertRaisesRegex(ValueError, 'Refusing downgrade'):
                SYNC.sync_lock(lock, api=lambda *a: [older], raw_api=raw_old)

        bad_sums, raw_bad_sums = _fake_release('0.15.22', bad_sums=True)
        with self.assertRaisesRegex(ValueError, 'SHA256SUMS disagrees'):
            SYNC.build_lock_from_release(bad_sums, raw_api=raw_bad_sums)

        bad_gh, raw_bad_gh = _fake_release('0.15.22', bad_gh_digest=True)
        with self.assertRaisesRegex(ValueError, 'GitHub release asset digest disagrees'):
            SYNC.build_lock_from_release(bad_gh, raw_api=raw_bad_gh)

    def test_workflow_pins_actions_and_avoids_secrets(self):
        wf = (ROOT / '.github/workflows/sync-runtime-lock.yml').read_text(encoding='utf-8')
        uses = re.findall(r'uses:\s*([^\s#]+)', wf)
        self.assertGreaterEqual(len(uses), 2)
        for ref in uses:
            self.assertRegex(ref, r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$')
        self.assertIn('persist-credentials: false', wf)
        self.assertNotIn('secrets.', wf)


if __name__ == '__main__':
    unittest.main()
