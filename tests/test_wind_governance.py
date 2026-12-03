from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
import unittest

from beaconpermit.desk import PermitDesk
from beaconpermit.fixtures import load_settings, stage_initial
from beaconpermit.gust_observations.contracts import GustObservationsFeature, GustObservationsObservation
from beaconpermit.gust_observations.review import assess_evidence, build_retest_scope
from beaconpermit.server import Service
from beaconpermit.storage import Problem


BASE = 1_800_000_000
QUERY_AT = BASE + 1_000
SAMPLE_AT = QUERY_AT - 120
RECEIVED_LOW = QUERY_AT - 100
RECEIVED_HIGH = QUERY_AT - 90
WITHDRAW_AT = QUERY_AT + 100
LATE_AT = WITHDRAW_AT + 10


def entrance(ref, title='步道入场', detail='步道入场', flags=(), capacity=5):
    return {
        'operation': 'upsert', 'sequence': 1, 'identifier': ref,
        'title': title, 'detail': detail, 'source': f'register-{ref}',
        'district': '北区', 'category': '入口分区甲', 'partner': 'compatible-primer',
        'tags': ['步道入场', '海岸游径'], 'audience': ['public'],
        'opens': BASE, 'closes': BASE + 10_000_000,
        'capacity': capacity, 'wind_grade': 4.0, 'fallback': 40.0,
        'quality': 0.9, 'flags': list(flags),
    }


class TestWindCorrectionRetestScope(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = {
            **load_settings(),
            'candidate_limit': 2,
            'per_channel': 2,
        }
        self.path = Path(self.temporary.name) / 'wind-governance.sqlite3'
        self.desk = PermitDesk(self.path, self.settings, clock=lambda: QUERY_AT)
        self.low_shared = {
            'identifier': 'gate-alpha', 'field': 'gust_kmh', 'sampled': SAMPLE_AT,
            'received': RECEIVED_LOW, 'schema': 2, 'unit': 'km/h', 'value': 47.0,
            'origin': 'meter-shared',
        }
        self.high_conflict = {
            'identifier': 'gate-alpha', 'field': 'gust_kmh', 'sampled': SAMPLE_AT,
            'received': RECEIVED_HIGH, 'schema': 2, 'unit': 'km/h', 'value': 49.0,
            'origin': 'meter-alpha',
        }
        self.shared_neighbor = {
            'identifier': 'gate-beta', 'field': 'gust_kmh', 'sampled': SAMPLE_AT,
            'received': RECEIVED_LOW, 'schema': 2, 'unit': 'km/h', 'value': 42.0,
            'origin': 'meter-shared',
        }
        self.safe_rescue = {
            'identifier': 'gate-gamma', 'field': 'gust_kmh', 'sampled': SAMPLE_AT,
            'received': RECEIVED_LOW, 'schema': 2, 'unit': 'km/h', 'value': 20.0,
            'origin': 'meter-independent',
        }
        self.scenario = {
            'catalog': {'draft': 'wind-governance', 'expected_generation': 0, 'changes': [
                entrance('gate-alpha'), entrance('gate-beta'),
                entrance('gate-gamma', title='步道入场备用安全口', detail='步道入场 独立测风'),
            ]},
            'publication': {'draft': 'wind-governance', 'effective_at': BASE},
            'lexicon': {'expected_generation': 0, 'effective_at': BASE, 'entries': [
                {'source': '栈道通行', 'target': '步道入场', 'priority': 20},
            ]},
            'policy': {'expected_generation': 0, 'effective_at': BASE, 'rules': []},
            'observations': {'expected_generation': 0, 'effective_at': BASE, 'rows': [
                self.low_shared, self.high_conflict, self.shared_neighbor, self.safe_rescue,
            ]},
        }
        self.assertTrue(stage_initial(self.desk, self.scenario))
        self.query = {
            'request_id': 'boundary-query', 'subject': 'retest-demo', 'text': '栈道通行',
            'at': QUERY_AT, 'amount': 2, 'wind_grade': 4.0, 'limit': 4,
        }
        self.high_record_id = GustObservationsObservation.read(self.high_conflict).record_id

    def evidence(self, receipt, identifier):
        return next(item for item in receipt['wind_review']['evidence']
                    if item['identifier'] == identifier)

    def test_receipt_gives_corrected_basis_scope_and_broad_rescue(self):
        receipt = self.desk.search(self.query, 'reader')

        self.assertEqual(receipt['outcome'], 'entrances_open')
        self.assertEqual([item['identifier'] for item in receipt['trail_entrances']], ['gate-gamma'])
        expansion = receipt['details']['recall_expansion']
        self.assertEqual(expansion['trigger'], 'first_batch_wind_blocked')
        self.assertEqual(expansion['initial_match_count'], 2)
        self.assertEqual(expansion['initial_rejected_refs'], ['gate-alpha', 'gate-beta'])
        self.assertEqual(expansion['rescued_refs'], ['gate-gamma'])
        self.assertEqual(receipt['retrieval']['diagnostics']['recall_profile'], 'broad_wind_rescue')

        review = receipt['wind_review']
        self.assertEqual(review['pending_retest'], ['gate-alpha', 'gate-beta'])
        by_source = {group['source_key']: group for group in review['scope_groups']}
        self.assertEqual(set(by_source), {'meter-alpha', 'meter-shared'})
        shared = by_source['meter-shared']
        self.assertEqual(shared['entrance_refs'], ['gate-alpha', 'gate-beta'])
        self.assertEqual(shared['pending_refs'], ['gate-alpha', 'gate-beta'])
        beta_member = next(member for member in shared['members'] if member['identifier'] == 'gate-beta')
        self.assertEqual(beta_member['relation'], 'shared_source')
        self.assertEqual(beta_member['action'], 'hold_shared_source_unverified')

        alpha = self.evidence(receipt, 'gate-alpha')
        self.assertEqual(alpha['wind_status'], 'split_on_stop_line')
        self.assertTrue(alpha['local_retest_required'])
        self.assertEqual([reading['corrected_value'] for reading in alpha['correction_readings']], [47.0, 49.0])
        self.assertEqual({reading['source_key'] for reading in alpha['correction_readings']},
                         {'meter-shared', 'meter-alpha'})
        beta = self.evidence(receipt, 'gate-beta')
        self.assertTrue(beta['scope_hold'])
        self.assertEqual(beta['correction_readings'][0]['source_key'], 'meter-shared')

        gamma = receipt['trail_entrances'][0]
        self.assertEqual(gamma['identifier'], 'gate-gamma')
        self.assertEqual(gamma['signals']['corrected_value'], 20.0)
        self.assertEqual(gamma['signals']['wind_review']['status'], 'below_stop_line')
        self.assertEqual(gamma['signals']['correction']['method'],
                         'schema_unit_correction_then_recent_decay_weighted_smoothing')
        self.assertEqual(receipt['binding']['query_editions']['observations']['generation'], 1)

    def test_http_interface_exposes_receipt_withdrawal_and_frozen_replay(self):
        with Service(('127.0.0.1', 0), self.desk, 'operator-key', {'reader': 'reader-key'}) as service:
            thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            site = 'http://127.0.0.1:' + str(service.server_port)

            def call(method, path, payload=None, token=None):
                headers = {'Content-Type': 'application/json'}
                if token:
                    headers['Authorization'] = 'Bearer ' + token
                data = json.dumps(payload).encode() if payload is not None else None
                request = Request(site + path, data=data, headers=headers, method=method)
                try:
                    with urlopen(request, timeout=5) as response:
                        return response.status, json.load(response)
                except HTTPError as error:
                    with error:
                        return error.code, json.load(error)

            try:
                status, receipt = call('POST', '/api/permit', self.query)
                self.assertEqual(status, 200)
                self.assertEqual(receipt['wind_review']['pending_retest'], ['gate-alpha', 'gate-beta'])
                self.assertEqual(receipt['trail_entrances'][0]['identifier'], 'gate-gamma')

                status, denied = call('POST', '/api/admin/wind_withdrawal', {
                    'expected_generation': 1, 'effective_at': WITHDRAW_AT,
                    'record_id': self.high_record_id,
                })
                self.assertEqual(status, 401)
                self.assertEqual(denied['error'], 'unauthenticated')

                status, withdrawn = call('POST', '/api/admin/wind_withdrawal', {
                    'expected_generation': 1, 'effective_at': WITHDRAW_AT,
                    'record_id': self.high_record_id,
                }, token='operator-key')
                self.assertEqual(status, 200)
                self.assertEqual(withdrawn['rejected'], [])
                self.desk.clock = lambda: WITHDRAW_AT

                status, frozen = call('GET', '/api/permit/receipt?request_id=boundary-query&mode=frozen',
                                      token='reader-key')
                self.assertEqual(status, 200)
                self.assertEqual(frozen['replay']['mode'], 'frozen_original_receipt')
                self.assertEqual([item['identifier'] for item in frozen['trail_entrances']], ['gate-gamma'])

                status, changed = call('GET', '/api/permit/receipt?request_id=boundary-query',
                                      token='reader-key')
                self.assertEqual(status, 409)
                self.assertEqual(changed['error'], 'edition_changed')
            finally:
                service.shutdown()
                thread.join(timeout=2)

    def test_withdrawn_record_late_copy_and_retry_cannot_revive_and_history_replays(self):
        original = self.desk.search(self.query, 'reader')
        self.assertEqual([item['identifier'] for item in original['trail_entrances']], ['gate-gamma'])

        withdrawal = self.desk.manage('wind_withdrawal', {
            'expected_generation': 1,
            'effective_at': WITHDRAW_AT,
            'record_id': self.high_record_id,
            'reason': 'recalled_conflicting_sensor',
        })
        self.assertEqual(withdrawal['stored'], 3)
        self.assertEqual(withdrawal['withdrawals'], 1)
        self.assertEqual(withdrawal['rejected'], [])

        self.desk.clock = lambda: WITHDRAW_AT
        after_withdrawal = self.desk.search(
            dict(self.query, request_id='after-withdrawal', at=WITHDRAW_AT), 'reader')
        alpha_after = self.evidence(after_withdrawal, 'gate-alpha')
        self.assertEqual([reading['record_id'] for reading in alpha_after['correction_readings']],
                         [GustObservationsObservation.read(self.low_shared).record_id])
        self.assertEqual(after_withdrawal['wind_review']['pending_retest'], ['gate-alpha', 'gate-beta'])

        late_first = self.desk.manage('observations', {
            'expected_generation': 2,
            'effective_at': WITHDRAW_AT + 5,
            'rows': [self.high_conflict],
        })
        self.assertEqual(late_first['stored'], 3)
        self.assertEqual(late_first['rejected'], [{'row': 1, 'reason': 'withdrawn_observation'}])

        late_retry = self.desk.manage('observations', {
            'expected_generation': 3,
            'effective_at': LATE_AT,
            'rows': [self.high_conflict],
        })
        self.assertEqual(late_retry['stored'], 3)
        self.assertEqual(late_retry['rejected'], [{'row': 1, 'reason': 'withdrawn_observation'}])

        with self.desk.ledger.transaction() as journal:
            snapshot = journal.edition('observations').value
        self.assertEqual(len(snapshot['rows']), 3)
        self.assertEqual(snapshot['withdrawals'][0]['record_id'], self.high_record_id)
        self.assertFalse(any(row['value'] == 49.0 and row['origin'] == 'meter-alpha'
                            for row in snapshot['rows']))

        self.desk.clock = lambda: LATE_AT
        late_query = self.desk.search(
            dict(self.query, request_id='late-query', at=LATE_AT), 'reader')
        self.assertEqual([item['identifier'] for item in late_query['trail_entrances']], ['gate-gamma'])
        alpha_late = self.evidence(late_query, 'gate-alpha')
        self.assertNotIn(self.high_record_id,
                         [reading['record_id'] for reading in alpha_late['correction_readings']])

        with self.assertRaises(Problem) as stale:
            self.desk.receipt('reader', 'boundary-query')
        self.assertEqual(stale.exception.code, 'edition_changed')

        frozen = self.desk.receipt('reader', 'boundary-query', mode='frozen')
        self.assertEqual(frozen['replay']['mode'], 'frozen_original_receipt')
        self.assertEqual([item['identifier'] for item in frozen['trail_entrances']], ['gate-gamma'])
        frozen_alpha = next(item for item in frozen['wind_review']['evidence']
                           if item['identifier'] == 'gate-alpha')
        self.assertEqual([reading['corrected_value'] for reading in frozen_alpha['correction_readings']],
                         [47.0, 49.0])

        replay = self.desk.search(dict(self.query, request_id='historical-replay'), 'reader')
        self.assertEqual(replay['binding']['query_editions']['observations']['generation'], 1)
        self.assertEqual(replay['outcome'], 'entrances_open')
        self.assertEqual([item['identifier'] for item in replay['trail_entrances']], ['gate-gamma'])
        self.assertEqual(replay['wind_review']['pending_retest'], ['gate-alpha', 'gate-beta'])
        self.assertEqual(replay['details']['recall_expansion']['rescued_refs'], ['gate-gamma'])


class TestRetestScopePrecision(unittest.TestCase):
    def reading(self, ref, source, value, sampled=SAMPLE_AT):
        return {
            'record_id': f'{ref}-{source}-{sampled}', 'identifier': ref,
            'sampled': sampled, 'received': sampled + 1, 'schema': 2, 'unit': 'km/h',
            'raw_value': value, 'corrected_value': value, 'unit_factor': 1.0,
            'origin': source, 'source_id': None, 'source_key': source,
        }

    def test_shared_source_is_traced_but_independent_corroboration_avoids_blanket_hold(self):
        settings = load_settings()
        split_readings = [
            self.reading('gate-a', 'meter-shared', 47.0),
            self.reading('gate-a', 'meter-alpha', 49.0),
        ]
        review_a = assess_evidence(49.0, split_readings, settings)
        features = {
            'gate-a': GustObservationsFeature(
                49.0, 'weighted', 120, None, (), 49.0,
                {'readings': split_readings, 'conservative_value_kmh': 49.0}, review_a),
            'gate-b': GustObservationsFeature(
                42.0, 'weighted', 120, None, (), 42.0,
                {'readings': [self.reading('gate-b', 'meter-shared', 42.0),
                              self.reading('gate-b', 'meter-independent', 20.0)],
                 'conservative_value_kmh': 42.0},
                {'status': 'below_stop_line', 'retest_required': False, 'local_hold': False,
                 'margin_to_stop_line_kmh': 6.0, 'boundary_groups': [], 'implicated_source_keys': []}),
            'gate-c': GustObservationsFeature(
                20.0, 'weighted', 120, None, (), 20.0,
                {'readings': [self.reading('gate-c', 'meter-independent', 20.0)],
                 'conservative_value_kmh': 20.0},
                {'status': 'below_stop_line', 'retest_required': False, 'local_hold': False,
                 'margin_to_stop_line_kmh': 28.0, 'boundary_groups': [], 'implicated_source_keys': []}),
        }
        entries = [
            SimpleNamespace(entrance_ref='gate-a', inspection_markers=()),
            SimpleNamespace(entrance_ref='gate-b', inspection_markers=()),
            SimpleNamespace(entrance_ref='gate-c', inspection_markers=()),
        ]

        enriched, scope = build_retest_scope(features, entries, settings)

        self.assertEqual(scope['pending_retest'], ['gate-a'])
        shared_group = next(group for group in scope['scope_groups']
                            if group['source_key'] == 'meter-shared')
        self.assertEqual(shared_group['entrance_refs'], ['gate-a', 'gate-b'])
        self.assertEqual(shared_group['pending_refs'], ['gate-a'])
        beta = next(member for member in shared_group['members'] if member['identifier'] == 'gate-b')
        self.assertEqual(beta['action'], 'keep_open_with_independent_corroboration')
        self.assertEqual(beta['independent_safe_sources'], ['meter-independent'])
        self.assertFalse(enriched['gate-b'].review['scope_hold'])
        self.assertTrue(enriched['gate-a'].review['scope_hold'])
        self.assertNotIn('gate-c', [ref for group in scope['scope_groups'] for ref in group['entrance_refs']])


if __name__ == '__main__':
    unittest.main()
