"""Production failure regressions using private, disposable updater state."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

import test_worker as fixtures
import test_participants as participants

w = fixtures.w
ROOT = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location('resilience_' + name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.target = self.root / 'state.json'
        self.target.write_bytes(b'original')

    def test_serialization_fsync_and_replace_failures_leave_no_temps(self):
        for module in (w, load('container_provider'), load('incus_provider')):
            for operation in ('dump', 'fsync', 'replace'):
                with self.subTest(module=module.__name__, operation=operation):
                    owner = module.json if operation == 'dump' else module.os
                    with patch.object(owner, operation, side_effect=OSError(28, 'fixture disk full')):
                        with self.assertRaises(OSError):
                            module.write(self.target, {'new': True})
                    self.assertEqual(list(self.root.glob('tmp*')), [])
                    self.assertEqual(self.target.read_bytes(), b'original')

    def test_unserializable_data_also_cleans_partial_json(self):
        with self.assertRaises(TypeError):
            w.write(self.target, {'bad': object()})
        self.assertEqual(list(self.root.glob('tmp*')), [])
        self.assertEqual(self.target.read_bytes(), b'original')

    def test_helper_publication_cleans_fsync_and_replace_failures(self):
        installer = load('install')
        files = {name: base64.b64encode(b'pass\n').decode() for name in w.HELPER_FILES}
        for operation in ('fsync', 'replace'):
            for publish in (lambda: installer.publish_helper(self.target, b'new'),
                            lambda: w.publish_helper_files(self.root, files)):
                with self.subTest(operation=operation, publish=publish):
                    with patch.object(w.os, operation, side_effect=OSError(28, 'fixture disk full')):
                        with self.assertRaises(OSError):
                            publish()
                    self.assertEqual(list(self.root.rglob('tmp*')), [])
                    self.assertEqual(self.target.read_bytes(), b'original')

    def test_failed_binary_copy_cleans_its_partial_file(self):
        def copy(source, target):
            target.write_bytes(b'partial')
            raise OSError(28, 'fixture disk full')
        with patch.object(w.shutil, 'copyfile', side_effect=copy):
            with self.assertRaises(OSError):
                w.Worker.replace(None, self.target, self.root / 'binary')
        self.assertEqual(list(self.root.glob('binary.update-*')), [])

    def test_stale_temp_pruning_is_age_name_and_symlink_scoped(self):
        updater = self.root / 'updater'
        nested = updater / 'engine'
        nested.mkdir(parents=True)
        now = 200000
        old = updater / 'tmpabcdefgh'
        recent = updater / 'tmp12345678'
        nested_old = nested / 'tmp01234567'
        unrelated = updater / 'tmp-owned-note'
        outside = self.root / 'outside'
        outside.mkdir()
        protected = outside / 'tmpabcdefgh'
        for path in (old, recent, nested_old, unrelated, protected):
            path.write_bytes(b'partial or empty')
            os.utime(path, (now - 90000, now - 90000))
        os.utime(recent, (now - 86399, now - 86399))
        if os.name != 'nt':
            (updater / 'tmpabcdabcd').symlink_to(protected)
            (updater / 'linked').symlink_to(outside, target_is_directory=True)
        w.prune_stale_temps(updater, now)
        self.assertFalse(old.exists())
        self.assertFalse(nested_old.exists())
        for path in (recent, unrelated, protected):
            self.assertTrue(path.exists())
        if os.name != 'nt':
            self.assertTrue((updater / 'tmpabcdabcd').is_symlink())


class ComponentIsolationTests(unittest.TestCase):
    setUp = fixtures.UpdateTests.setUp
    worker = fixtures.UpdateTests.worker

    def offer(self, component, channel, folder):
        candidate = folder / (component['id'] + '.candidate')
        candidate.write_bytes(b'new-' + component['id'].encode())
        return {'id': component['id'], 'available': True, 'version': '1.0.0',
                'target_version': '1.1.0', 'installed_sha256': w.digest(component['binary']),
                'sha256': w.digest(candidate)}

    def command(self, name, failure):
        source = (
            "import json,sys\n"
            "action=sys.argv[-1]\n"
            f"if action == {failure!r}:\n"
            " sys.stderr.write('ContinuityError: token=secret-fixture --private-path\\n')\n"
            " sys.exit(23)\n"
            "print(json.dumps({'version':'1.0.0','available':False}))\n"
        )
        return {'id': name, 'provider': 'command', 'protocol': 2,
                'commands': {action: [sys.executable, '-c', source, action]
                             for action in ('status', 'plan', 'apply', 'verify', 'rollback')}}

    def test_failed_status_or_plan_does_not_block_healthy_native_updates_or_rollback(self):
        runtime = self.home / 'agent-runtime'
        runtime.write_bytes(b'old-runtime')
        for failure in ('status', 'plan'):
            with self.subTest(failure=failure):
                self.binary.write_bytes(b'old-instance')
                runtime.write_bytes(b'old-runtime')
                obj = self.worker()
                obj.c['components'] += [{'id': 'runtime', 'kind': 'runtime', 'binary': str(runtime)},
                                        self.command('minecraft', failure)]
                obj.policy['install'] = 'when_idle'
                obj.save(last_check=0)
                with patch.object(w, 'candidate', side_effect=self.offer):
                    obj.tick()
                self.assertEqual(obj.state['state'], 'succeeded')
                self.assertEqual(self.binary.read_bytes(), b'new-instance')
                self.assertEqual(runtime.read_bytes(), b'new-runtime')
                broken = obj.state['components'][-1]
                self.assertFalse(broken['available'])
                self.assertEqual(broken['check_error']['stage'], failure)
                self.assertEqual(broken['check_error']['returncode'], 23)
                self.assertEqual(broken['check_error']['stderr'],
                                 'ContinuityError: [provider details withheld]')
                self.assertNotIn('secret-fixture', json.dumps(obj.state))
                plan = w.read(self.state / 'plans' / obj.state['plan_id'] / 'plan.json')
                self.assertEqual(plan['provider_attempts'], [])
                obj.apply(plan, obj.policy, rollback=True)
                self.assertEqual(self.binary.read_bytes(), b'old-instance')
                self.assertEqual(runtime.read_bytes(), b'old-runtime')

    def test_all_components_failed_is_the_only_component_check_failed_state(self):
        obj = self.worker()
        obj.c['components'] = [self.command('one', 'status'), self.command('two', 'plan')]
        obj.tick()
        self.assertEqual(obj.state['state'], 'check_failed')
        self.assertTrue(all(c['check_error'] and not c['available'] for c in obj.state['components']))
        self.assertEqual(len(obj.state['components']), 2)

    def test_no_offer_with_one_failed_provider_is_degraded_not_current(self):
        obj = self.worker()
        obj.c['components'].append(self.command('broken', 'plan'))
        with patch.object(w, 'candidate', return_value={'id': 'instance', 'available': False,
                                                       'installed_sha256': w.digest(self.binary)}):
            plan = obj.plan(obj.policy)
        self.assertEqual(obj.state['state'], 'degraded')
        obj.apply(plan, obj.policy)
        self.assertEqual(obj.state['state'], 'degraded')

    def test_unavailable_github_does_not_block_a_healthy_command_provider(self):
        obj = self.worker()
        command = self.command('other', 'never')
        obj.c['components'].append(command)
        with patch.object(w, 'candidate', side_effect=w.GitHubRateLimited(9999999999999)):
            obj.plan(obj.policy)
        self.assertEqual(obj.state['state'], 'degraded')
        self.assertEqual(obj.state['components'][0]['check_error']['code'], 'github_rate_limited')
        self.assertEqual(obj.state['github_retry_at_ms'], 0)
        self.assertNotIn('check_error', obj.state['components'][1])

    def test_timeout_diagnostics_do_not_publish_argv_or_stderr(self):
        error = subprocess.TimeoutExpired(['command', 'secret'], 90, stderr=b'private')
        self.assertEqual(w.check_error(error, 'plan'),
                         {'stage': 'plan', 'type': 'TimeoutExpired', 'code': 'command_timeout'})


class RecoveryTests(unittest.TestCase):
    setUp = fixtures.UpdateTests.setUp
    worker = fixtures.UpdateTests.worker
    plan = fixtures.UpdateTests.plan
    participant = participants.ParticipantTests.participant

    def setup_failure(self, failed_action='verify'):
        obj = self.worker()
        self.participant(obj)
        self.registration = obj.c
        w.write(self.path, self.registration)
        plan = self.plan(obj)
        self.events = []
        self.receipts = self.state / 'participant-failures'
        self.receipts.mkdir()
        for index in range(40):
            file = self.receipts / (str(index) + '.json')
            file.write_text('{}')
            os.utime(file, (index, index))

        def invoke(argv, timeout, env):
            action, outcome = argv[-1], env['CONSTELLATION_UPDATE_OUTCOME']
            self.events.append((action, outcome))
            if action == failed_action:
                (self.receipts / (str(uuid.uuid4()) + '.json')).write_text('{}')
                raise w.CommandFailed(1, b'Refused: token=private-fixture')
            return json.dumps({{'prepare': 'ready', 'verify': 'verified', 'restore': 'restored'}[action]:
                               True}).encode()
        return obj, plan, invoke

    def test_rollback_secondary_failure_backoff_survives_restarts_and_releases_degraded(self):
        obj, plan, invoke = self.setup_failure()
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(w, 'run', side_effect=invoke):
            with self.assertRaises(w.CommandFailed):
                obj.apply(plan, obj.policy)
            self.assertEqual(self.binary.read_bytes(), b'old-binary')
            for delay in (5, 15, 45, 120):
                tx = obj.state['transaction']
                deadline = tx['next_retry_at_ms'] / 1000
                self.assertEqual(deadline - clock.return_value, delay)
                before = list(self.events)
                clock.return_value = deadline - .001
                obj = self.worker()
                obj.policy['check_minutes'] = 0
                obj.tick()
                obj.tick()
                self.assertEqual(self.events, before)
                self.assertLessEqual(len(list(self.receipts.iterdir())), 25)
                clock.return_value = deadline
                obj.tick()
                self.assertLessEqual(len(list(self.receipts.iterdir())), 25)
            self.assertIsNone(obj.state['transaction'])
            self.assertEqual(obj.state['state'], 'degraded')
            self.assertEqual(obj.state['recovery_outcome'], 'rolled_back')
            warning = obj.state['participant_warnings'][0]
            self.assertEqual((warning['id'], warning['action'], warning['attempts']),
                             ('game', 'verify', 5))
            self.assertEqual(self.events.count(('verify', 'rolled_back')), 5)
            self.assertEqual(self.events[-1], ('restore', 'rolled_back'))
            before = list(self.events)
            obj.tick()
            self.assertEqual(self.events, before)

    def test_permanent_restore_ack_failure_does_not_revert_verified_release(self):
        obj, plan, invoke = self.setup_failure('restore')
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(w, 'run', side_effect=invoke):
            with self.assertRaises(w.CommandFailed):
                obj.apply(plan, obj.policy)
            for _ in range(4):
                clock.return_value = obj.state['transaction']['next_retry_at_ms'] / 1000
                obj.policy['check_minutes'] = 0
                obj.tick()
            self.assertIsNone(obj.state['transaction'])
            self.assertEqual(obj.state['state'], 'degraded')
            self.assertEqual(obj.state['participant_warnings'][0]['action'], 'restore')
            self.assertEqual(self.events.count(('restore', 'applied')), 5)
            self.assertEqual(self.binary.read_bytes(), b'new-binary')
            self.assertFalse(any(outcome == 'rolled_back' for _, outcome in self.events))

    def test_unsafe_core_never_releases_lock_and_retry_delay_caps_at_fifteen_minutes(self):
        obj, plan, invoke = self.setup_failure()
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(w, 'run', side_effect=invoke):
            with self.assertRaises(w.CommandFailed):
                obj.apply(plan, obj.policy)
            def unavailable(expected, scope=None):
                raise ValueError('core still down')
            obj.health = unavailable
            for _ in range(10):
                clock.return_value = obj.state['transaction']['next_retry_at_ms'] / 1000
                obj.tick()
            tx = obj.state['transaction']
            self.assertIsNotNone(tx)
            self.assertEqual(tx['next_retry_at_ms'] / 1000 - clock.return_value, 900)
            self.assertEqual(self.events.count(('verify', 'rolled_back')), 5)
            self.assertNotIn('participant_warnings', obj.state)
            obj.health = lambda expected, scope: None
            clock.return_value = tx['next_retry_at_ms'] / 1000
            obj.policy['check_minutes'] = 0
            obj.tick()
            self.assertIsNone(obj.state['transaction'])
            self.assertEqual(obj.state['state'], 'degraded')

    def test_partial_rollback_cannot_be_downgraded_to_participant_warning(self):
        obj, plan, invoke = self.setup_failure()
        obj.health = lambda *args: (_ for _ in ()).throw(ValueError('component unhealthy'))
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(w, 'run', side_effect=invoke):
            with self.assertRaises(ValueError):
                obj.apply(plan, obj.policy)
            for _ in range(8):
                clock.return_value = obj.state['transaction']['next_retry_at_ms'] / 1000
                obj.tick()
            self.assertEqual(obj.state['transaction']['phase'], 'cutover')
            self.assertEqual(obj.state['state'], 'recovery_required')
            self.assertNotIn('participant_warnings', obj.state)
            self.assertNotIn(('restore', 'rolled_back'), self.events)

    def test_corrupted_context_or_backup_never_bypasses_verification(self):
        for target in ('context', 'backup'):
            with self.subTest(target=target):
                # Each fixture has a distinct retained plan directory.
                if (self.state / 'plans' / '123').exists():
                    self.tear_down_fixture_plan()
                obj, plan, invoke = self.setup_failure()
                with patch.object(w.time, 'time', return_value=10000) as clock, \
                        patch.object(w, 'run', side_effect=invoke):
                    with self.assertRaises(w.CommandFailed):
                        obj.apply(plan, obj.policy)
                    tx = obj.state['transaction']
                    file = (Path(tx['directory']) / 'game.json' if target == 'context'
                            else self.state / 'plans' / '123' / 'instance.previous')
                    file.write_bytes(b'corrupt')
                    for _ in range(6):
                        clock.return_value = obj.state['transaction']['next_retry_at_ms'] / 1000
                        obj.tick()
                    self.assertIsNotNone(obj.state['transaction'])
                    self.assertNotIn('participant_warnings', obj.state)

    def tear_down_fixture_plan(self):
        # Test-owned temporary data only, for the next subcase.
        w.shutil.rmtree(self.state / 'plans')
        w.shutil.rmtree(self.receipts)
        (self.state / 'state.json').unlink()

    def test_restarted_applied_check_failure_rolls_back_before_restoration(self):
        obj = self.worker()
        participant = self.participant(obj)
        plan = self.plan(obj)
        # Stage real backups and verified component apply, then restart at the
        # durable boundary before any participant has been restored.
        obj.apply_components(plan, obj.policy)
        saved = w.read(self.state / 'plans' / plan['id'] / 'plan.json')
        directory = self.state / 'plans' / plan['id'] / 'transactions' / str(uuid.uuid4())
        file = directory / 'game.json'
        w.write(file, {'fixture': 'saved participant context'})
        tx = {'id': directory.name, 'plan_id': plan['id'], 'directory': str(directory),
              'phase': 'restoring_checks', 'outcome': 'applied', 'participants': [participant],
              'attempted': ['game'], 'restored': [], 'contexts': {'game': w.digest(file)}}
        obj.save(transaction=tx, state='verifying')
        events = []
        rolled_back_checks = 0
        def invoke(participant, action, transaction, outcome):
            nonlocal rolled_back_checks
            events.append((action, outcome))
            if action == 'verify' and outcome == 'applied':
                return False
            if action == 'verify' and outcome == 'rolled_back':
                rolled_back_checks += 1
                if rolled_back_checks == 1:
                    raise w.CommandFailed(4, b'Refused: temporarily disconnected')
            return True
        obj.participant_call = invoke
        obj.policy['check_minutes'] = 0
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(obj, 'rollback', wraps=obj.rollback) as rollback:
            obj.tick()
            self.assertEqual(obj.state['transaction']['phase'], 'restoring_checks')
            self.assertEqual(obj.state['transaction']['outcome'], 'rolled_back')
            clock.return_value = obj.state['transaction']['next_retry_at_ms'] / 1000
            obj.tick()
            # A secondary outage must not repeatedly restart a rolled-back core.
            self.assertEqual(rollback.call_count, 1)
        self.assertEqual(self.binary.read_bytes(), b'old-binary')
        self.assertEqual(events, [('verify', 'applied'), ('verify', 'rolled_back'),
                                  ('verify', 'rolled_back'), ('restore', 'rolled_back')])
        self.assertIsNone(obj.state['transaction'])
        self.assertIn('previous', saved)

    def test_degraded_release_rechecks_live_core_without_an_expired_restart_witness(self):
        obj, plan, invoke = self.setup_failure()
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(w, 'run', side_effect=invoke):
            with self.assertRaises(w.CommandFailed):
                obj.apply(plan, obj.policy)
            # Use actual health verification: the restored binary and core API
            # identity must match, but its process is now older than 90 seconds.
            obj.health = lambda expected, scope: w.Worker.health(obj, expected, scope)
            obj.api = lambda *args, **kwargs: {'instance_id': 'fixture', 'uptime_ms': 86400000}
            obj.policy['check_minutes'] = 0
            for _ in range(4):
                clock.return_value = obj.state['transaction']['next_retry_at_ms'] / 1000
                obj.tick()
            self.assertIsNone(obj.state['transaction'])
            self.assertEqual(obj.state['state'], 'degraded')
            self.assertEqual(w.digest(self.binary), plan['previous']['instance'])

    def test_legacy_transactionless_recovery_retries_then_self_heals(self):
        obj = self.worker()
        plan = self.plan(obj)
        folder = self.state / 'plans' / plan['id']
        (folder / 'instance.previous').write_bytes(b'old-binary')
        plan['previous'] = {'instance': w.digest(self.binary)}
        w.write(folder / 'plan.json', plan)
        self.binary.write_bytes(b'new-binary')
        obj.save(state='recovery_required', plan_id=plan['id'])
        obj.policy['check_minutes'] = 0
        with patch.object(w.time, 'time', return_value=10000) as clock, \
                patch.object(obj, 'health', side_effect=[ValueError('temporarily down'), None]) as health:
            obj.tick()
            self.assertEqual(obj.state['component_recovery']['next_retry_at_ms'], 10005000)
            obj.tick()
            self.assertEqual(health.call_count, 1)
            clock.return_value = 10005
            obj.tick()
            self.assertEqual(obj.state['state'], 'rolled_back')
            self.assertIsNone(obj.state['component_recovery'])
            self.assertEqual(self.binary.read_bytes(), b'old-binary')


class RetentionTests(unittest.TestCase):
    setUp = fixtures.UpdateTests.setUp
    worker = fixtures.UpdateTests.worker

    def test_keep_last_five_plans_and_all_live_rollback_and_discovery_dependencies(self):
        obj = self.worker()
        folders = []
        for index in range(15):
            folder = self.state / 'plans' / str(uuid.uuid4())
            folder.mkdir(parents=True)
            w.write(folder / 'plan.json', {'id': folder.name})
            folders.append(folder)
        # One older discovery receipt is the immutable proof of an active plan.
        w.write(folders[2] / 'plan.json', {'id': folders[2].name,
                                          'discovery_plan_id': folders[4].name})
        for index, folder in enumerate(folders):
            os.utime(folder, (index + 1, index + 1))
        obj.save(plan_id=folders[2].name, rollback_plan_id=folders[1].name,
                 transaction={'plan_id': folders[0].name})
        unrelated = self.state / 'plans' / 'owner-notes'
        unrelated.mkdir()
        obj.prune_plans()
        expected = {f.name for f in folders[-5:] + [folders[0], folders[1], folders[2], folders[4]]}
        self.assertEqual({p.name for p in (self.state / 'plans').iterdir() if p.name != 'owner-notes'},
                         expected)
        self.assertTrue(unrelated.exists())
        obj.save(plan_id=None, rollback_plan_id=None, transaction=None)
        obj.prune_plans()
        self.assertEqual({p.name for p in (self.state / 'plans').iterdir() if p.name != 'owner-notes'},
                         {f.name for f in folders[-5:]})

    def test_housekeeping_prunes_old_receipts_even_without_an_update_check(self):
        obj = self.worker()
        folder = self.state / 'participant-failures'
        folder.mkdir()
        for index in range(40):
            file = folder / (str(index) + '.json')
            file.write_text('{}')
            os.utime(file, (index, index))
        obj.policy['check_minutes'] = 0
        obj.tick()
        self.assertEqual({int(p.stem) for p in folder.iterdir()}, set(range(15, 40)))


if __name__ == '__main__':
    unittest.main()