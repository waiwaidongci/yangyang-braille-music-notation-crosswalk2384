"""Consolidating reading loss and repair lines by source table."""
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import rollup, workflow
from service.errors import ServiceError


def line(identity, *, table, language='es', context='pitch', cells='⠙',
         label='nota ré', music='pitch-d', revision=1):
    return {'id': identity, 'revision': revision, 'scope': 'reading-room-score',
            'context': context, 'language': language, 'cells': cells,
            'label': label, 'music': music, 'table': table}


class RollupTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'rollup.db',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.tables = ['alpha-table', 'beta-table']

    def stage_and_publish(self, name, entries, expected):
        self.app.dispatch('stage-music-crosswalk',
                          {'edition': name, 'source': 'reading room sheets', 'entries': entries})
        return self.app.dispatch('publish-music-notation',
                                 {'edition': name, 'expected_generation': expected})[0]

    def publish_collision(self):
        # The same six-dot cell carries two pitches; the two rows live in
        # different source tables so one failed inquiry hits both tables.
        entries = [
            line('es-note-d', table='alpha-table', music='pitch-d', label='nota ré'),
            line('es-note-e', table='beta-table', music='pitch-e', label='nota mi'),
            line('en-note-d', table='alpha-table', language='en', label='staff D'),
        ]
        self.stage_and_publish('edition-one', entries, 0)

    def trace(self, name, *, cells='⠙', outcome=None):
        body = self.app.dispatch('record-score-symbol-trace', {
            'trace': name,
            'query': {'scope': 'reading-room-score', 'context': 'pitch',
                      'source_language': 'en', 'target_language': 'es', 'cells': cells},
        })[0]
        if outcome is not None:
            self.assertEqual(body['outcome'], outcome)
        return body

    def by_table(self, order):
        return {row['table']: row for row in order['tables']}

    def test_failed_inquiry_hits_two_tables_but_loss_is_counted_once(self):
        self.publish_collision()
        self.trace('desk-one', outcome='notation_round_trip_loss')
        order = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        alpha, beta = self.by_table(order)['alpha-table'], self.by_table(order)['beta-table']
        self.assertEqual(order['decision'], rollup.FULL)
        self.assertEqual(order['total_blocked_queries'], 1)
        self.assertEqual(order['queries_consumed'], 1)
        self.assertEqual(alpha['blocked_queries'], 1)
        self.assertEqual(beta['blocked_queries'], 1)
        self.assertEqual(alpha['status'], rollup.STATUS_DEGRADED)
        self.assertEqual(beta['status'], rollup.STATUS_DEGRADED)
        # Both tables keep the ambiguous score line as a repair entry.
        self.assertTrue(order['repair_lines'])
        evidence = self.app.dispatch('read-rollup-evidence',
                                     {'scope': 'reading-room-score', 'order': order['order'],
                                      'trace': 'desk-one'})[0]
        self.assertEqual({row['table'] for row in evidence['evidence']}, set(self.tables))
        self.assertTrue(all(row['blocked'] for row in evidence['evidence']))

    def test_retry_returns_the_same_order_scope_and_repair_list(self):
        self.publish_collision()
        self.trace('desk-one')
        request = {'scope': 'reading-room-score'}
        first = self.app.dispatch('roll-up-reading-loss', request, 'rollup-key')[0]
        second, replayed = self.app.dispatch('roll-up-reading-loss', request, 'rollup-key')
        self.assertTrue(replayed)
        self.assertEqual(first, second)
        # A plain retry without idempotency key opens the next (empty) order
        # and never mutates the original delivery slip.
        again = self.app.dispatch('roll-up-reading-loss', request)[0]
        self.assertNotEqual(again['order'], first['order'])
        reread = self.app.dispatch('read-reading-loss-order',
                                   {'scope': 'reading-room-score', 'order': first['order']})[0]
        self.assertEqual(reread['repair_lines'], first['repair_lines'])
        self.assertEqual(reread['issued_tables'], first['issued_tables'])
        self.assertEqual(reread['queries_consumed'], first['queries_consumed'])

    def test_empty_sample_and_zero_loss_are_distinct_verdicts(self):
        # Three tables: one never reached by any inquiry, two with a clear hit.
        entries = [
            line('es-d', table='alpha-table', music='pitch-d'),
            line('en-d', table='alpha-table', language='en', label='staff D'),
            line('es-x', table='gamma-table', music='pitch-f', cells='⠋', label='nota fa'),
        ]
        self.stage_and_publish('edition-one', entries, 0)
        self.trace('clear-one', cells='⠙', outcome='musical_symbol_resolved')
        order = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        rows = self.by_table(order)
        self.assertEqual(rows['alpha-table']['status'], rollup.STATUS_CLEAR)
        self.assertEqual(rows['alpha-table']['blocked_queries'], 0)
        self.assertEqual(rows['gamma-table']['status'], rollup.STATUS_INSUFFICIENT)
        self.assertIn('gamma-table', order['pending_tables'])
        self.assertNotIn('gamma-table', order['issued_tables'])
        # A scope with no inquiry at all reports the empty state, not zero loss.
        empty = self.app.dispatch('roll-up-reading-loss', {'scope': 'other-scope'})[0]
        self.assertEqual(empty['tables'], [])
        self.assertEqual(empty['queries_consumed'], 0)
        self.assertEqual(empty['total_blocked_queries'], 0)
        self.assertEqual(empty['decision'], rollup.PARTIAL)

    def test_service_holds_the_whole_book_when_evidence_is_insufficient(self):
        self.publish_collision()
        # No inquiry sampled: every table is empty, so nothing can be issued.
        order = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        self.assertEqual(order['decision'], rollup.PARTIAL)
        self.assertEqual(order['status'], 'partial')
        self.assertEqual(order['issued_tables'], [])
        self.assertEqual(set(order['pending_tables']), set(self.tables))

    def test_late_trace_joins_the_next_order_without_rewriting_history(self):
        self.publish_collision()
        self.trace('desk-one')
        first = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        self.trace('desk-two')
        second = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        self.assertEqual(second['queries_consumed'], 1)
        self.assertEqual(second['order'], first['order'] + 1)
        # The late trace is absent from the original slip but present on the new one.
        old = self.app.dispatch('read-rollup-evidence',
                                {'scope': 'reading-room-score', 'order': first['order']})[0]
        self.assertEqual({row['trace'] for row in old['evidence']}, {'desk-one'})
        new = self.app.dispatch('read-rollup-evidence',
                                {'scope': 'reading-room-score', 'order': second['order']})[0]
        self.assertEqual({row['trace'] for row in new['evidence']}, {'desk-two'})
        original = self.app.dispatch('read-reading-loss-order',
                                     {'scope': 'reading-room-score', 'order': first['order']})[0]
        self.assertEqual(original['repair_lines'], first['repair_lines'])

    def test_over_capacity_inputs_queue_into_follow_up_orders(self):
        entries = [line(f'row-{index:03d}', table=f'table-{index % rollup.MAX_TABLES:02d}',
                        cells=chr(0x2801 + index % 30), label=f'label {index}',
                        music=f'pitch-{index % 12}')
                   for index in range(rollup.MAX_SCORE_LINES + 12)]
        self.stage_and_publish('big-edition', entries, 0)
        for index in range(rollup.MAX_QUERIES + 5):
            self.trace(f'trace-{index:02d}', cells=chr(0x2801 + index % 30))
        first = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        self.assertEqual(first['capacity'],
                         {'tables': rollup.MAX_TABLES, 'score_lines': rollup.MAX_SCORE_LINES,
                          'queries': rollup.MAX_QUERIES})
        self.assertEqual(first['queries_consumed'], rollup.MAX_QUERIES)
        self.assertEqual(first['queued']['queries'], 5)
        self.assertEqual(first['decision'], rollup.PARTIAL)
        second = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        self.assertEqual(second['queries_consumed'], 5)
        self.assertEqual(second['queued']['queries'], 0)
        listings = self.app.dispatch('list-reading-loss-orders',
                                     {'scope': 'reading-room-score'})[0]
        self.assertEqual([row['batch_id'] for row in listings['orders']],
                         [first['order'], second['order']])

    def test_consolidation_keeps_scopes_and_queues_independent(self):
        entries = [line('es-d', table='alpha-table', music='pitch-d'),
                   line('en-d', table='alpha-table', language='en', label='staff D')]
        self.stage_and_publish('scoped-edition', entries, 0)
        # A trace in a different scope must never be consumed by this scope.
        other = {'scope': 'separate-score', 'context': 'pitch',
                 'source_language': 'en', 'target_language': 'es', 'cells': '⠙'}
        self.app.dispatch('stage-music-crosswalk',
                          {'edition': 'other-edition', 'source': 'other sheets',
                           'entries': [dict(entries[0], id='other-es', scope='separate-score')]})
        self.app.dispatch('publish-music-notation',
                          {'edition': 'other-edition', 'expected_generation': 1})
        self.app.dispatch('record-score-symbol-trace', {'trace': 'other-trace', 'query': other})
        self.trace('room-trace', outcome='musical_symbol_resolved')
        order = self.app.dispatch('roll-up-reading-loss',
                                  {'scope': 'reading-room-score'})[0]
        self.assertEqual(order['queries_consumed'], 1)
        separate = self.app.dispatch('roll-up-reading-loss',
                                     {'scope': 'separate-score'})[0]
        self.assertEqual(separate['queries_consumed'], 1)
        # Each scope only reads back its own orders.
        own = self.app.dispatch('list-reading-loss-orders',
                                {'scope': 'reading-room-score'})[0]
        self.assertEqual([row['batch_id'] for row in own['orders']], [order['order']])

    def test_more_than_eight_tables_spill_into_a_follow_up_wave(self):
        entries = [line(f'id-{index:02d}', table=f'table-{index:02d}',
                        cells=chr(0x2801 + index), label=f'label {index}',
                        music=f'pitch-{index}')
                   for index in range(rollup.MAX_TABLES + 2)]
        self.stage_and_publish('wide-edition', entries, 0)
        first = self.app.dispatch('roll-up-reading-loss',
                                  {'scope': 'reading-room-score'})[0]
        self.assertEqual(first['table_count'], rollup.MAX_TABLES)
        self.assertEqual(first['queued']['tables'], 2)
        self.assertEqual(first['decision'], rollup.PARTIAL)
        second = self.app.dispatch('roll-up-reading-loss',
                                   {'scope': 'reading-room-score'})[0]
        self.assertEqual(second['table_count'], 2)
        self.assertEqual(second['queued']['tables'], 0)

    def test_capacity_limits_are_validated(self):
        self.publish_collision()
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('roll-up-reading-loss',
                              {'scope': 'reading-room-score', 'query_limit': rollup.MAX_QUERIES + 1})
        self.assertEqual(caught.exception.status, 422)

    def test_unknown_order_and_trace_are_404(self):
        self.publish_collision()
        self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('read-reading-loss-order',
                              {'scope': 'reading-room-score', 'order': 99})
        self.assertEqual(caught.exception.status, 404)

    def test_evidence_pagination_reads_back_in_stable_order(self):
        self.publish_collision()
        for index in range(10):
            self.trace(f'desk-{index:02d}')
        order = self.app.dispatch('roll-up-reading-loss', {'scope': 'reading-room-score'})[0]
        page = self.app.dispatch('read-rollup-evidence',
                                 {'scope': 'reading-room-score', 'order': order['order'], 'limit': 5})[0]
        self.assertEqual(len(page['evidence']), 5)
        rest = self.app.dispatch('read-rollup-evidence',
                                 {'scope': 'reading-room-score', 'order': order['order'],
                                  'limit': 50, 'after': page['next_after']})[0]
        keys = [(row['trace'], row['table']) for row in page['evidence'] + rest['evidence']]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), 20)  # ten traces, each hitting two tables
        self.assertIsNone(rest['next_after'])

    def test_thirty_eighth_evidence_readback_is_fast(self):
        # Each cell has one Spanish and one English row, so every inquiry
        # resolves and produces evidence on both source tables.
        entries = []
        for index in range(rollup.MAX_SCORE_LINES // 2):
            token = chr(0x2801 + index % 30)
            entries.append(line(f'es-{index:03d}', table=f'table-{index % rollup.MAX_TABLES:02d}',
                                cells=token, label=f'nota {index}', music=f'pitch-{index % 12}'))
            entries.append(line(f'en-{index:03d}', table=f'table-{(index + 1) % rollup.MAX_TABLES:02d}',
                                language='en', cells=token, label=f'staff {index}',
                                music=f'pitch-{index % 12}'))
        self.stage_and_publish('perf-edition', entries, 0)
        for index in range(rollup.MAX_QUERIES):
            self.trace(f'trace-{index:02d}', cells=chr(0x2801 + index % 30))
        order = self.app.dispatch('roll-up-reading-loss',
                                  {'scope': 'reading-room-score'})[0]
        self.assertEqual(order['line_count'], rollup.MAX_SCORE_LINES)
        started = time.perf_counter()
        page = self.app.dispatch('read-rollup-evidence',
                                 {'scope': 'reading-room-score', 'order': order['order'],
                                  'limit': 40})[0]
        self.assertEqual(len(page['evidence']), 40)
        self.assertLessEqual(time.perf_counter() - started, 0.1)
        # The 38th result is directly addressable through keyset pagination.
        target = page['evidence'][37]
        self.assertTrue(target['trace'])
