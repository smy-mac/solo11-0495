import json
import sqlite3
import io
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from types import SimpleNamespace
from pathlib import Path

from bridge_bearing_movement_service import history, observe
from bridge_bearing_movement_service.__main__ import main
from bridge_bearing_movement_service.service import mutate
from bridge_bearing_movement_service.storage import MIGRATIONS, Store, View, time


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'


def t(minute):
    return f'2030-01-01T00:{minute:02}:00Z'


class LedgerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'ledger.sqlite'
        self.known = t(40)
        self.store = Store(self.path, lambda: self.known)
        self.addCleanup(lambda: self.store.db.close())
        self.store.migrate()
        self.topology = json.loads((FIXTURES / 'topology.json').read_text())
        self.assertEqual(mutate(self.store, 'topology', 'configure', self.topology)['code'], 'OK')
        self.index = 0
        self.groups = [{'type': 'single', 'demand': 2}, {'type': 'tandem', 'demand': 3}]
        self.fixture('normal', 11)

    def fixture(self, case, stop=None):
        results = []
        for row in json.loads((FIXTURES / f'{case}.json').read_text())[:stop]:
            result = mutate(self.store, row['request'], row['command'], row['data'])
            self.assertEqual(result['code'], row['expect'], result)
            results.append(result)
        return results

    def run_cmd(self, command, minute, code='OK', key=None, **payload):
        self.index += 1
        result = mutate(self.store, key or f'test-{self.index}', command, {'at': t(minute), **payload})
        self.assertEqual(result['code'], code, result)
        return result

    def fact(self, kind, key):
        return View(self.store).get(kind, key)

    def record(self, span, minute, raw=12, temp=15, point=None, device=None):
        name = point or f'{span}-m'
        return self.run_cmd('observe record', minute, span=span, device=device or f'{span}-seat', point=name,
                            reading=f'{name}-{minute}', captured=t(minute), temperature=temp, raw=raw,
                            baseline=f'{name}-base', source='测试采集见证')

    def reserve(self, trip, minute, start, end, route, code='OK', groups=None, vehicle=None):
        return self.run_cmd('traffic reserve', minute, code, trip=trip, vehicle=vehicle or trip, groups=groups or self.groups,
                            direction='forward', route=route, start=t(start), end=t(end))

    def order(self, span, minute=2):
        return self.run_cmd('repair open', minute, order=span, device=f'{span}-seat', crew='crew1')

    def witnessed(self, command, minute, code='OK', operator='crew1', **payload):
        return self.run_cmd(command, minute, code, receipt=f'w-{self.index+1}', operator=operator,
                            witness='observer', **payload)

    def step(self, span, minute, action, code='OK', **payload):
        return self.witnessed('repair step', minute, code, order=span, action=action, **payload)

    def transfer(self, span, minute, action, source, target, amount, **extra):
        return self.step(span, minute, action, **{'from': source, 'to': target, 'amount': amount}, **extra)

    def part(self, span, minute, series='S', code='OK', operator='crew1'):
        return self.witnessed('repair accept-part', minute, code, order=span, part=f'part-{span}',
                              series=series, interface='I', generation='G', operator=operator)

    def replacement(self, span, minute, **extra):
        self.step(span, minute, 'remove', part=f'original:{span}-seat', **extra)
        self.step(span, minute + 1, 'install', part=f'part-{span}', **extra)

    def unload_and_lower(self, span, minute, amount, **extra):
        unloaded = self.transfer(span, minute, 'unload', 'J', 'Q', amount, **extra)
        self.transfer(span, minute+1, 'lower', 'Q', 'P', 100, position='P',
                      unload_receipt=unloaded['evidence'][0], **extra)
        self.step(span, minute+2, 'release', point='J', **extra)
        self.assertEqual(self.fact('support', span)['occupied'], {'Q': span})
        self.step(span, minute+3, 'release', point='Q', **extra)
        state = self.fact('support', span)
        self.assertEqual(state['shares'], {'P': 100, 'J': 0, 'Q': 0})
        self.assertEqual(state['occupied'], {})

    def test_late_correction_withdraws_two_promises_and_replays_original(self):
        self.order('A')
        self.part('A', 3)
        self.transfer('A', 4, 'lift', 'P', 'J', 100)
        self.replacement('A', 5)
        self.unload_and_lower('A', 7, 100)
        self.record('A', 11)
        submit = self.witnessed('repair submit', 12, order='A')
        reservation = self.reserve('future', 13, 18, 22, ['A-main'])
        self.reserve('independent', 13, 18, 22, ['A-aux'])
        corrected = self.run_cmd('observe correct-baseline', 14, point='A-m', version='A-better',
                                 replaces='A-m-base', low=10, high=20, start=t(10), end=t(15), offset=6,
                                 reason='见证下更正偏移', witness='reviewer')
        for seq, work in ((reservation['seq'], 2), (corrected['seq'], 6)):
            sliced = history.explain(View(self.store), time(t(13)), known=time(t(40)), seq=seq)
            self.assertEqual(sliced['recomputed']['devices']['A-seat']['points'][0]['work'], work)
            self.assertEqual(sliced['original']['decision']['devices']['A-seat']['points'][0]['work'], 2)
        self.assertEqual(self.fact('reading', 'A-m-11')['baseline'], 'A-m-base')
        self.assertEqual(self.fact('installation', 'A-seat')['part'], 'part-A')
        self.assertEqual(self.fact('repair', 'A')['status'], 'needs_review')
        self.assertEqual(self.fact('acceptance', submit['receipt'])['status'], 'awaiting_acceptance')
        self.assertEqual(self.fact('trip', 'future')['status'], 'needs_reschedule')
        query = history.query(View(self.store), 'traffic', None, time(t(14)))
        self.assertEqual(set(query['promises']), {'independent'})
        self.assertEqual([d['action'] for d in query['dispositions'] if d['trip'] == 'independent'], ['granted'])
        rejected = self.reserve('new', 14, 18, 22, ['A-main'], 'LANE_BLOCKED')
        self.assertIn('WORK_EXCEEDED', [x['reason'] for x in rejected['evidence']['lanes']['A-main']['reasons']])
        self.run_cmd('observe correct-baseline', 15, 'BASELINE_BRANCH', point='A-m', version='fork',
                     replaces='A-m-base', low=15, high=20, start=t(10), end=t(15), offset=8,
                     reason='重叠', witness='reviewer')
        self.record('A', 16)
        renewed = self.witnessed('repair submit', 16, order='A')
        self.assertNotEqual(renewed['receipt'], submit['receipt'])
        self.assertEqual(self.fact('trip', 'future')['status'], 'needs_reschedule')
        self.witnessed('repair accept', 17, order='A', operator='reviewer')
        review = self.run_cmd('traffic review', 17, trip='future')
        self.assertEqual(self.fact('trip', 'future')['promise'], review['request'])
        self.assertEqual(self.fact('repair', 'A')['status'], 'accepted')

    def test_interrupted_lift_handover_preserves_shares_and_other_isolation(self):
        self.order('B')
        self.transfer('B', 3, 'lift', 'P', 'J', 40)
        self.part('B', 4, 'bad', 'PART_MISMATCH')
        self.step('B', 5, 'remove', 'SEAT_LOADED', part='original:B-seat')
        self.step('B', 6, 'pause', reason='等候合格替件')
        self.part('B', 7)
        self.assertEqual(self.fact('support', 'B')['shares'], {'P': 60, 'J': 40, 'Q': 0})
        report = history.query(View(self.store), 'repair', 'B', time(t(7)))
        signed = report['snapshots']['B']
        self.assertEqual(signed['qualified_part'], 'part-B')
        self.assertIn('install', signed['unfinished'])
        self.transfer('B', 7, 'lift', 'P', 'Q', 60, code='CREW', operator='crew2')
        self.witnessed('repair handover', 8, 'HANDOVER_REVISION', order='B', operator='crew2',
                       snapshot={**signed, 'revision': signed['revision']-1})
        self.witnessed('repair handover', 8, order='B', operator='crew2', snapshot=signed)
        self.transfer('B', 9, 'lift', 'P', 'Q', 60, code='CREW')
        self.transfer('B', 9, 'lift', 'P', 'Q', 60, operator='crew2')
        self.replacement('B', 10, operator='crew2')
        self.unload_and_lower('B', 12, 40, operator='crew2')
        self.run_cmd('repair open', 16, order='other', device='AB-joint', crew='crew1')
        self.step('other', 17, 'service-joint', 'JOINT_SCOPE', spans=['B'], work='仅记录单跨')
        self.step('other', 17, 'begin')
        self.record('B', 18)
        self.witnessed('repair submit', 19, order='B', operator='crew2')
        self.witnessed('repair accept', 20, 'REVIEWER', order='B', operator='crew1')
        self.witnessed('repair accept', 20, order='B', operator='reviewer')
        condition = observe.evaluate(View(self.store), time(t(20)))
        self.assertEqual(condition['lanes']['B-main']['capacity'], 6)
        self.assertEqual(condition['lanes']['B-aux']['reasons'][0]['reason'], 'REPAIR_ISOLATION')
        report = history.query(View(self.store), 'repair', 'B', time(t(20)))
        self.assertEqual(report['handovers'][0]['support']['B']['shares']['J'], 40)
        self.assertEqual(report['installations']['B-seat']['part'], 'part-B')

    def test_overstaying_vehicle_holds_repair_until_complete_exit(self):
        self.order('C')
        self.part('C', 3)
        self.transfer('C', 4, 'lift', 'P', 'J', 100)
        self.replacement('C', 5)
        capacity = observe.evaluate(View(self.store), time(t(7)))['lanes']['C-aux']['capacity']
        self.assertEqual(capacity, 5)
        self.reserve('waiting', 7, 8, 9, ['C-aux'])
        self.reserve('elsewhere', 7, 8, 9, ['A-main'])
        self.witnessed('traffic enter', 8, trip='waiting')
        self.witnessed('traffic enter', 8, trip='elsewhere')
        self.run_cmd('traffic cancel', 10, 'TRIP_STATE', trip='waiting')
        self.reserve('new', 10, 11, 13, ['C-aux'], 'ACTUAL_OCCUPANCY')
        self.transfer('C', 10, 'unload', 'J', 'Q', 100, code='VEHICLE_ON_BRIDGE')
        self.assertEqual(self.fact('support', 'C')['shares']['J'], 100)
        self.record('C', 11, raw=30, point='c-j', device='C-joint')
        query = history.query(View(self.store), 'traffic', None, time(t(11)))
        self.assertEqual(query['occupancy'], {'waiting': ['C-aux'], 'elsewhere': ['A-main']})
        self.assertEqual([p['action'] for p in query['dispositions'] if p['trip'] == 'waiting'], ['granted', 'coordination'])
        self.witnessed('traffic exit', 12, 'EXIT_PENDING', trip='waiting')
        self.witnessed('traffic clear-segment', 12, trip='waiting', lane='C-aux')
        self.transfer('C', 12, 'unload', 'J', 'Q', 100, code='VEHICLE_ON_BRIDGE')
        exited = self.witnessed('traffic exit', 13, trip='waiting')
        self.run_cmd('traffic exit', 14, 'EXIT_PENDING', trip='waiting', receipt=exited['receipt'],
                     operator='crew1', witness='observer')
        self.assertEqual(history.query(View(self.store), 'traffic', None, time(t(14)))['occupancy'], {'elsewhere': ['A-main']})
        self.unload_and_lower('C', 14, 100)
        self.record('C', 18)
        self.witnessed('repair submit', 19, order='C')
        self.witnessed('repair accept', 20, order='C', operator='reviewer')
        self.assertEqual(self.fact('repair', 'C')['status'], 'accepted')

    def test_concurrent_multispan_reservations_and_touching_windows(self):
        barrier = threading.Barrier(2)

        def attempt(trip, route):
            with Store(self.path, lambda: self.known) as store:
                barrier.wait(timeout=5)
                return mutate(store, trip, 'traffic reserve', dict(at=t(3), trip=trip, vehicle=trip,
                              start=t(4), end=t(8), route=route, groups=self.groups, direction='forward'))

        with ThreadPoolExecutor(2) as pool:
            left = pool.submit(attempt, 'left', ['A-main', 'B-main'])
            right = pool.submit(attempt, 'right', ['B-main', 'C-main'])
            outcomes = [left.result(), right.result()]
        self.assertCountEqual([r['code'] for r in outcomes], ['OK', 'WINDOW_CONFLICT'])
        winner = next(r['id'] for r in outcomes if r['code'] == 'OK')
        loser = 'left' if winner == 'right' else 'right'
        self.assertIsNone(View(self.store).get('vehicle', loser, required=False))
        query = history.query(View(self.store), 'traffic', None, time(t(4)))
        self.assertEqual(set(query['promises']), {winner})
        self.assertEqual(len(query['promises'][winner]['route']), 2)
        self.reserve('free-segment', 4, 4, 8, ['A-main' if loser == 'left' else 'C-main'])
        self.reserve('touching', 4, 8, 9, ['B-main'])
        self.reserve('same-vehicle', 4, 8, 9, ['A-aux'], 'WINDOW_CONFLICT', vehicle='touching')

    def test_fixture_normal_and_failure_decisions_are_persisted(self):
        normal = self.fixture('normal')
        self.assertEqual(normal[-1]['after'], 'exited')
        self.assertEqual(self.fact('repair', 'joint-order')['status'], 'accepted')
        self.assertEqual(self.fact('trip', 'drive')['cleared'], 2)
        with self.subTest('同刻冲突与补证'):
            failure = self.fixture('failure')
            blocked = failure[12]['evidence']['lanes']['A-main']
            self.assertEqual(blocked['reasons'][0]['reason'], 'READING_CONFLICT')
            self.assertIn('conflicting', blocked['evidence'])
            self.assertEqual(failure[13]['affected_lanes']['A-main']['status'], 'eligible')
        self.assertEqual(self.fact('repair', 'bearing-order')['steps'], [])
        self.assertIsNone(View(self.store).get('support', 'B', required=False))
        self.assertIsNone(View(self.store).get('trip', 'loser', required=False))
        self.assertEqual(self.fact('trip', 'winner')['route'], ['A-main'])

    def test_bounds_and_tail_rejection_leave_no_prefix(self):
        self.record('B', 3, raw=15, temp=20)
        self.assertEqual(observe.evaluate(View(self.store), time(t(3)))['devices']['B-seat']['status'], 'exceeded')
        denied = self.reserve('tail', 3, 4, 6, ['A-main', 'B-main'], 'LANE_BLOCKED')
        self.assertEqual(denied['lane'], 'B-main')
        self.assertEqual(View(self.store).all('trip'), {})
        self.reserve('single', 3, 4, 6, ['A-main'])
        self.record('B', 4, raw=7)
        point = observe.evaluate(View(self.store), time(t(4)))['devices']['B-seat']['points'][0]
        self.assertEqual((point['status'], point['work']), ('within', -3))
        # Use a valid acquisition baseline outside every configured rule zone.
        self.run_cmd('observe baseline', 5, point='B-m', version='B-hot', low=30, high=40,
                     start=t(5), end=t(50), offset=10)
        self.run_cmd('observe record', 5, span='B', device='B-seat', point='B-m', reading='hot',
                     captured=t(5), temperature=30, raw=10, baseline='B-hot', source='温区边界')
        self.assertEqual(observe.evaluate(View(self.store), time(t(5)))['devices']['B-seat']['points'][0]['reason'],
                         'NO_TEMPERATURE_ZONE')
        self.reserve('expiry-edge-ok', 6, 28, 31, ['A-main'])
        self.reserve('expiry-edge', 6, 31, 32, ['A-main'], 'LANE_UNKNOWN')
        self.reserve('axle', 6, 8, 9, ['A-main'], 'AXLE_LIMIT', [{'type': 'single', 'demand': 4}])
        self.reserve('total', 6, 8, 9, ['A-main'], 'TOTAL_LIMIT', self.groups + [{'type': 'single', 'demand': 2}])

    def test_replay_and_commit_failure_reopen_and_retry(self):
        successful = dict(at=t(3), trip='persist', vehicle='vehicle', direction='forward', route=['A-main'],
                          start=t(4), end=t(8), groups=self.groups)
        ok = mutate(self.store, 'persist', 'traffic reserve', successful)
        self.assertEqual(ok['code'], 'OK')
        self.assertEqual(mutate(self.store, 'persist', 'traffic reserve', {
            **successful, 'start': '2030-01-01T08:04:00+08:00'}), ok)
        denied_data = {**successful, 'trip': 'denied', 'vehicle': 'another'}
        denied = mutate(self.store, 'denied', 'traffic reserve', denied_data)
        self.assertEqual(denied['code'], 'WINDOW_CONFLICT')
        self.assertEqual(mutate(self.store, 'denied', 'traffic reserve', denied_data), denied)
        self.assertEqual(mutate(self.store, 'denied', 'traffic reserve', {**denied_data, 'end': t(9)})['code'],
                         'REQUEST_CONFLICT')
        self.order('B')
        self.transfer('B', 3, 'lift', 'P', 'J', 40)
        payload = dict(at=t(4), order='B', action='lift', operator='crew1', witness='observer',
                       receipt='retry-receipt', amount=60, **{'from': 'P', 'to': 'J'})

        def fail():
            raise sqlite3.OperationalError('simulated commit I/O failure')

        with Store(self.path, lambda: self.known, before_commit=fail) as faulty:
            with self.assertRaises(sqlite3.OperationalError):
                mutate(faulty, 'retry', 'repair step', payload)
        with Store(self.path, lambda: self.known) as reopened:
            reopened.migrate()
            self.assertEqual(reopened.db.execute('PRAGMA user_version').fetchone()[0], len(MIGRATIONS))
            self.assertEqual(reopened.db.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(reopened.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            view = View(reopened)
            self.assertEqual(view.get('support', 'B')['shares']['J'], 40)
            self.assertIsNone(view.get('receipt', 'retry-receipt', required=False))
            self.assertIsNone(reopened.db.execute("SELECT id FROM requests WHERE id='retry'").fetchone())
            self.assertEqual(view.get('trip', 'persist')['status'], 'reserved')
            result = mutate(reopened, 'retry', 'repair step', payload)
            self.assertEqual(result['code'], 'OK')
            self.assertEqual(view.get('support', 'B')['shares']['J'], 100)
            self.assertEqual(mutate(reopened, 'retry', 'repair step', payload), result)

    def test_rules_boundary_and_immutable_versions(self):
        with Store(self.path.with_name('versions.sqlite'), lambda: self.known) as store:
            store.migrate()
            initial = {**self.topology, 'end': t(8)}
            registered = mutate(store, 'config1', 'configure', initial)
            next_version = json.loads(json.dumps(self.topology))
            next_version.update(version='new-rule', start=t(8))
            next_version['lanes']['A-main']['total'] = 4
            self.assertEqual(mutate(store, 'config2', 'configure', next_version)['code'], 'OK')
            self.assertEqual(mutate(store, 'overlap', 'configure', {
                **initial, 'version': 'overlap', 'end': t(9)})['code'], 'RULE_OVERLAP')
            self.assertEqual(mutate(store, 'immutable', 'configure', {
                **initial, 'start': '2000-01-01T00:00:00Z', 'end': '2020-01-01T00:00:00Z'})['code'], 'DUPLICATE')
            for item in json.loads((FIXTURES / 'normal.json').read_text())[:11]:
                self.assertEqual(mutate(store, item['request'], item['command'], item['data'])['code'], 'OK')
            payload = dict(at=t(4), trip='version-trip', vehicle='version-car', direction='forward',
                           route=['A-main'], start=t(5), end=t(9), groups=self.groups)
            denied = mutate(store, 'across', 'traffic reserve', payload)
            self.assertEqual(denied['code'], 'TOTAL_LIMIT')
            self.assertEqual(denied['evidence']['rule'], 'new-rule')
            self.assertEqual(mutate(store, 'before', 'traffic reserve', {**payload, 'end': t(8)})['code'], 'OK')
            under_old_knowledge = history.explain(View(store), time(t(8)), seq=registered['seq'])
            self.assertIsNone(under_old_knowledge['recomputed']['rule'])
            self.assertEqual(observe.evaluate(View(store), time(t(8)))['rule'], 'new-rule')

    def test_stale_physical_action_and_revoked_latest_reading(self):
        self.order('B')
        self.run_cmd('repair open', 3, order='joint', device='AB-joint', crew='crew1')
        self.step('joint', 6, 'begin')
        self.transfer('B', 5, 'lift', 'P', 'J', 40, code='STALE_SUPPORT')
        self.assertEqual(self.fact('repair', 'B')['steps'], [])
        self.assertIsNone(View(self.store).get('support', 'B', required=False))
        self.transfer('B', 6, 'lift', 'P', 'J', 40)
        self.record('B', 7, raw=18)
        decision = observe.evaluate(View(self.store), time(t(7)))
        self.assertEqual(decision['devices']['B-seat']['status'], 'exceeded')
        self.assertEqual(decision['devices']['B-seat']['isolation'], ['B'])
        self.run_cmd('observe validity', 8, point='B-m', valid=False, reason='见证撤销', witness='observer')
        revoked = observe.evaluate(View(self.store), time(t(8)))['devices']['B-seat']['points'][0]
        self.assertEqual(revoked['reason'], 'POINT_REVOKED')
        self.assertIn('B-m-7', revoked['evidence'])
        self.assertNotIn('B-m-initial', revoked['evidence'])

    def test_public_cli(self):
        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                try:
                    status = main(['--db', str(self.path.with_name('cli.sqlite')), *args])
                except SystemExit as exit_status:
                    status = exit_status.code
            return SimpleNamespace(returncode=status, stdout=output.getvalue())

        help_result = cli('repair', '--help')
        self.assertEqual(help_result.returncode, 0)
        self.assertIn('handover', help_result.stdout)
        self.assertEqual(cli('init').returncode, 0)
        demo = cli('demo')
        self.assertEqual(demo.returncode, 0, demo.stdout)
        self.assertEqual(json.loads(demo.stdout)['results'][-1]['code'], 'WINDOW_CONFLICT')
        query = cli('traffic', 'query', '--id', 'drive', '--at', t(12))
        self.assertEqual(json.loads(query.stdout)['records']['drive']['status'], 'exited')
        explanation = cli('explain', '--at', t(12), '--known-at', t(40))
        self.assertIn('original', json.loads(explanation.stdout))
        self.assertEqual(cli('traffic', 'cancel', '--request-id', 'unknown', '--data',
                             json.dumps({'trip': 'missing', 'at': t(13)})).returncode, 1)
        self.assertEqual(cli('explain', '--at', 'invalid-time').returncode, 2)
        path = self.path.with_name('cli.sqlite')
        path.write_text('invalid SQLite file')
        self.assertEqual(cli('init').returncode, 3)
