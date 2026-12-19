#!/usr/bin/env python3
"""Sync scripts/native-runtime-lock.json from published Constellation Runtime releases.

Pulls public release metadata (`agent-runtime-<ver>-<platform>.{tar.gz,zip}.json`
and `SHA256SUMS`) from `microsoft/amplifier-constellation-runtime` via `gh api`,
cross-verifies every digest against GitHub Release asset digests and `SHA256SUMS`,
enforces monotonic SemVer progression, and updates `scripts/native-runtime-lock.json`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


DEFAULT_SOURCE_REPO = 'microsoft/amplifier-constellation-runtime'
DEFAULT_LOCK_PATH = Path(__file__).resolve().parent / 'native-runtime-lock.json'
PLATFORMS = (
    ('linux-aarch64', 'tar.gz'),
    ('linux-x86_64', 'tar.gz'),
    ('windows-aarch64', 'zip'),
    ('windows-x86_64', 'zip'),
    ('macos-aarch64', 'tar.gz'),
    ('macos-x86_64', 'tar.gz'),
)
TAG_RE = re.compile(r'^v([0-9]+)\.([0-9]+)\.([0-9]+)$')
SHA256_RE = re.compile(r'^[0-9a-f]{64}$')


def parse_semver(value: str) -> tuple[int, int, int]:
    tag = value if value.startswith('v') else f'v{value}'
    match = TAG_RE.fullmatch(tag)
    if not match:
        raise ValueError(f'Expected stable SemVer (e.g. 0.15.21 or v0.15.21), got {value!r}')
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def gh_raw(*args: str) -> bytes:
    return subprocess.check_output(['gh', *args])


def gh_json(*args: str):
    return json.loads(gh_raw(*args).decode('utf-8'))


def _verify_asset_digest(data: bytes, asset: dict, label: str) -> None:
    expected = asset.get('digest')
    if expected is None:
        return
    if not isinstance(expected, str) or not expected.startswith('sha256:') or not SHA256_RE.fullmatch(expected[7:]):
        raise ValueError(f'{label}: malformed GitHub asset digest {expected!r}')
    actual = 'sha256:' + hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise ValueError(f'{label}: SHA-256 digest mismatch ({actual} != {expected})')


def _parse_sha256sums(raw: bytes) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in raw.decode('utf-8').splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2 or not SHA256_RE.fullmatch(parts[0]):
            raise ValueError(f'SHA256SUMS: malformed line {line!r}')
        sums[parts[1]] = parts[0]
    return sums


def discover_release(source_repo: str = DEFAULT_SOURCE_REPO, tag: str | None = None, *, api=gh_json) -> dict | None:
    if tag:
        parse_semver(tag)
        rel = api('api', f'repos/{source_repo}/releases/tags/{tag}')
        if rel.get('tag_name') != tag or rel.get('draft') is not False or rel.get('prerelease') is not False:
            raise ValueError(f'Expected published stable release for {tag}')
        return rel
    releases = api('api', f'repos/{source_repo}/releases?per_page=20')
    if not isinstance(releases, list):
        raise ValueError('Unexpected releases response from GitHub API')
    for rel in releases:
        if (
            isinstance(rel, dict)
            and isinstance(rel.get('tag_name'), str)
            and TAG_RE.fullmatch(rel['tag_name'])
            and rel.get('draft') is False
            and rel.get('prerelease') is False
        ):
            return rel
    return None


def build_lock_from_release(
    release: dict,
    *,
    source_repo: str = DEFAULT_SOURCE_REPO,
    raw_api=gh_raw,
) -> dict:
    """Download and cross-verify all 6 Runtime platform metadata files into the lock schema."""
    tag = str(release.get('tag_name') or '')
    parse_semver(tag)
    ver = tag[1:]
    if release.get('draft') is not False or release.get('prerelease') is not False:
        raise ValueError(f'Refusing draft or prerelease {tag}')

    by_name: dict[str, dict] = {}
    for row in release.get('assets') or []:
        if isinstance(row, dict) and isinstance(row.get('name'), str):
            by_name[row['name']] = row

    sums_asset = by_name.get('SHA256SUMS')
    if sums_asset is None or not isinstance(sums_asset.get('id'), int):
        raise ValueError(f'{tag}: missing SHA256SUMS release asset')
    sums_raw = raw_api(
        'api',
        f'repos/{source_repo}/releases/assets/{sums_asset["id"]}',
        '-H',
        'Accept: application/octet-stream',
    )
    _verify_asset_digest(sums_raw, sums_asset, 'SHA256SUMS')
    sums = _parse_sha256sums(sums_raw)

    locked_assets: list[dict] = []
    for platform, ext in PLATFORMS:
        archive_name = f'agent-runtime-{ver}-{platform}.{ext}'
        meta_name = f'{archive_name}.json'
        archive_asset = by_name.get(archive_name)
        meta_asset = by_name.get(meta_name)
        if archive_asset is None or meta_asset is None or not isinstance(meta_asset.get('id'), int):
            raise ValueError(f'{tag}: missing {archive_name} or {meta_name}')

        meta_raw = raw_api(
            'api',
            f'repos/{source_repo}/releases/assets/{meta_asset["id"]}',
            '-H',
            'Accept: application/octet-stream',
        )
        _verify_asset_digest(meta_raw, meta_asset, meta_name)
        meta = json.loads(meta_raw.decode('utf-8'))

        asset_sha = meta.get('sha256')
        bin_sha = (meta.get('binary') or {}).get('binary_sha256') if isinstance(meta.get('binary'), dict) else None
        if (
            meta.get('version') != ver
            or meta.get('platform') != platform
            or meta.get('filename') != archive_name
            or not isinstance(asset_sha, str)
            or not SHA256_RE.fullmatch(asset_sha)
            or not isinstance(bin_sha, str)
            or not SHA256_RE.fullmatch(bin_sha)
        ):
            raise ValueError(f'{meta_name}: invalid metadata fields')

        if sums.get(archive_name) != asset_sha:
            raise ValueError(f'{archive_name}: SHA256SUMS disagrees with {meta_name}')
        gh_digest = archive_asset.get('digest')
        if gh_digest is not None and gh_digest != f'sha256:{asset_sha}':
            raise ValueError(f'{archive_name}: GitHub release asset digest disagrees with {meta_name}')

        locked_assets.append({
            'platform': platform,
            'binary_sha256': bin_sha,
            'asset': archive_name,
            'asset_sha256': asset_sha,
        })

    return {
        'version': ver,
        'repository': source_repo,
        'assets': locked_assets,
    }


def sync_lock(
    lock_path: Path = DEFAULT_LOCK_PATH,
    *,
    source_repo: str = DEFAULT_SOURCE_REPO,
    tag: str | None = None,
    dry_run: bool = False,
    api=gh_json,
    raw_api=gh_raw,
) -> dict:
    release = discover_release(source_repo, tag=tag, api=api)
    if release is None:
        return {'status': 'no_release', 'sourceRepo': source_repo}

    desired = build_lock_from_release(release, source_repo=source_repo, raw_api=raw_api)
    desired_text = json.dumps(desired, indent=2) + '\n'

    current_version: str | None = None
    current_text: str | None = None
    if lock_path.is_file():
        current_text = lock_path.read_text(encoding='utf-8')
        current_data = json.loads(current_text)
        current_version = current_data.get('version')
        if current_version:
            if parse_semver(desired['version']) < parse_semver(current_version):
                raise ValueError(
                    f"Refusing downgrade from {current_version} to {desired['version']}"
                )

    if current_text == desired_text:
        return {
            'status': 'up_to_date',
            'version': desired['version'],
            'previousVersion': current_version,
            'lockPath': str(lock_path),
        }

    if dry_run:
        return {
            'status': 'dry_run_update_available',
            'version': desired['version'],
            'previousVersion': current_version,
            'lockPath': str(lock_path),
        }

    lock_path.write_text(desired_text, encoding='utf-8')
    return {
        'status': 'updated',
        'version': desired['version'],
        'previousVersion': current_version,
        'lockPath': str(lock_path),
    }


def open_pr_for_update(lock_path: Path, *, version: str, previous_version: str | None) -> dict:
    repo_root = lock_path.resolve().parents[1]
    branch = f'sync/runtime-v{version}'
    subprocess.run(['git', 'checkout', '-B', branch], cwd=repo_root, check=True)
    subprocess.run(['git', 'add', str(lock_path.relative_to(repo_root))], cwd=repo_root, check=True)
    subprocess.run(
        ['git', 'commit', '-m', f'chore(runtime): sync native-runtime-lock.json to v{version}'],
        cwd=repo_root,
        check=True,
    )
    subprocess.run(['git', 'push', '-u', 'origin', branch], cwd=repo_root, check=True)
    title = f'chore(runtime): sync native-runtime-lock.json to v{version}'
    body = (
        f'Automated sync of `scripts/native-runtime-lock.json` from '
        f'`{previous_version or "none"}` to Constellation Runtime `v{version}` '
        f'(all 6 platform metadata JSON files verified against `SHA256SUMS` and GitHub Release digests).'
    )
    pr_url = subprocess.check_output(
        ['gh', 'pr', 'create', '--draft', '--head', branch, '--base', 'main', '--title', title, '--body', body],
        cwd=repo_root,
        text=True,
    ).strip()
    return {'branch': branch, 'pr': pr_url}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', default='', help='Optional exact Runtime tag (e.g. v0.15.22); defaults to latest')
    parser.add_argument('--source-repo', default=DEFAULT_SOURCE_REPO)
    parser.add_argument('--lock-path', type=Path, default=DEFAULT_LOCK_PATH)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--open-pr', action='store_true', help='Commit to sync/runtime-v<ver>, push, and open draft PR')
    args = parser.parse_args(argv)

    result = sync_lock(
        args.lock_path,
        source_repo=args.source_repo,
        tag=args.tag.strip() or None,
        dry_run=args.dry_run,
    )
    if args.open_pr and result.get('status') == 'updated':
        result.update(open_pr_for_update(args.lock_path, version=result['version'], previous_version=result.get('previousVersion')))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
