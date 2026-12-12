"""Roll up reading-room losses and ambiguous score lines by source table.

A consolidation ("发放单" / reading loss order) consumes the durable reading
traces left by desk operators together with the currently published score
lines. Every source table ("来源表", the ``table`` field carried by each
crosswalk row) receives its own reading-loss verdict, while a failed inquiry
that collides across tables is only counted once in the overall loss total.

Orders are immutable: late reading traces join the next consolidation and a
re-read of an older order always returns its original scope and repair list.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import intake, projection, semantics

MAX_TABLES = 8
MAX_SCORE_LINES = 160
MAX_QUERIES = 40

# Outcomes that mean an inquiry could not be served without loss.
BLOCKED_OUTCOMES = frozenset((
    'notation_round_trip_loss',
    'score_context_needed',
    'music_token_unknown',
    'translation_table_incomplete',
))

# Source-table verdicts.
#   empty                 - the order itself sampled no inquiry at all
#   evidence_insufficient - inquiries were sampled, but none hit this table
#   clear                 - inquiries hit this table and none were blocked
#   degraded              - blocked inquiries or still-ambiguous score lines
STATUS_EMPTY = 'empty'
STATUS_INSUFFICIENT = 'evidence_insufficient'
STATUS_CLEAR = 'clear'
STATUS_DEGRADED = 'degraded'
PENDING_STATUSES = frozenset((STATUS_EMPTY, STATUS_INSUFFICIENT))

FULL = 'full_consolidation'
PARTIAL = 'partial_release'


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reading_batch(
        batch_id INTEGER PRIMARY KEY,
        scope TEXT NOT NULL,
        head_generation INTEGER NOT NULL,
        decision TEXT NOT NULL,
        status TEXT NOT NULL,
        query_capacity INTEGER NOT NULL,
        table_capacity INTEGER NOT NULL,
        line_capacity INTEGER NOT NULL,
        queries_consumed INTEGER NOT NULL,
        queries_blocked INTEGER NOT NULL,
        table_count INTEGER NOT NULL,
        line_count INTEGER NOT NULL,
        queued_queries INTEGER NOT NULL,
        queued_tables INTEGER NOT NULL,
        issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS reading_batch_table(
        batch_id INTEGER NOT NULL REFERENCES reading_batch(batch_id),
        table_name TEXT NOT NULL,
        sample_size INTEGER NOT NULL,
        blocked_queries INTEGER NOT NULL,
        ambiguous_lines INTEGER NOT NULL,
        status TEXT NOT NULL,
        findings TEXT NOT NULL,
        PRIMARY KEY(batch_id,table_name)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reading_batch_trace(
        batch_id INTEGER NOT NULL REFERENCES reading_batch(batch_id),
        trace TEXT NOT NULL,
        scope TEXT NOT NULL,
        generation INTEGER NOT NULL,
        outcome TEXT NOT NULL,
        blocked INTEGER NOT NULL,
        table_name TEXT NOT NULL,
        evidence TEXT NOT NULL,
        PRIMARY KEY(batch_id,trace,table_name)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reading_batch_ledger(
        batch_id INTEGER NOT NULL REFERENCES reading_batch(batch_id),
        trace TEXT NOT NULL,
        PRIMARY KEY(batch_id,trace)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS rollup_trace_lookup ON reading_batch_ledger(trace)')
    db.execute('CREATE INDEX IF NOT EXISTS rollup_batch_trace ON reading_batch_trace(batch_id,table_name,trace)')


def _pending_traces(db, scope, limit):
    """Oldest unconsumed reading traces for a scope, in stable trace order."""
    return db.execute('''SELECT t.trace,t.generation,t.result FROM reading_trace AS t
        WHERE t.scope=? AND NOT EXISTS(
            SELECT 1 FROM reading_batch_ledger AS b WHERE b.trace=t.trace
        ) ORDER BY t.trace LIMIT ?''', (scope, limit)).fetchall()


def _table_findings(rows):
    """Group currently ambiguous-score findings by the source tables involved."""
    grouped = {}
    _, findings = semantics.diagnose(rows)
    for finding in findings:
        for name in finding['tables']:
            grouped.setdefault(name, []).append(finding)
    return grouped


def _verdict(sample_size, blocked, ambiguous, sampled):
    # With no sampled inquiry at all, even tables carrying ambiguous score
    # lines still await evidence and hold the book rather than being issued.
    if sample_size == 0:
        return STATUS_EMPTY if not sampled else STATUS_INSUFFICIENT
    if blocked or ambiguous:
        return STATUS_DEGRADED
    return STATUS_CLEAR


def consolidate(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    if projection.head(db) == 0:
        raise ServiceError(409, 'no_publication', 'No source generation has been published')
    query_capacity = intake.integer(data.get('query_limit', MAX_QUERIES), 'query_limit', 1, MAX_QUERIES)
    table_capacity = intake.integer(data.get('table_limit', MAX_TABLES), 'table_limit', 1, MAX_TABLES)
    line_capacity = intake.integer(data.get('line_limit', MAX_SCORE_LINES), 'line_limit', 1, MAX_SCORE_LINES)

    traces = _pending_traces(db, scope, query_capacity)
    current = projection.view(db, projection.head(db), scope)
    head = projection.head(db)

    # First wave of source tables by stable name order; score lines in that
    # wave are themselves capped, with the remainder queued for later orders.
    # Tables already reported in an earlier wave of this scope are skipped so a
    # follow-up order advances instead of re-issuing the same wave.
    reported = {row[0] for row in db.execute('''SELECT DISTINCT t.table_name
        FROM reading_batch_table AS t JOIN reading_batch AS b ON b.batch_id=t.batch_id
        WHERE b.scope=?''', (scope,)).fetchall()}
    candidate_tables = sorted({row['table'] for row in current})
    unreported_tables = [name for name in candidate_tables if name not in reported]
    wave_tables = unreported_tables[:table_capacity]
    wave_set = set(wave_tables)
    wave_rows = [row for row in current if row['table'] in wave_set][:line_capacity]
    findings_by_table = _table_findings(wave_rows)

    # One id -> source table map resolves every evidence reference, including
    # conflicted symbol ids and traces whose target rows have since withdrawn.
    id_tables = {row['id']: row['table'] for row in current}
    all_tables = set(candidate_tables)
    # A round-trip loss is caused by a collision whose participants span tables;
    # every table behind a currently ambiguous location shares the blocked hit.
    ambiguous_tables = {name for names in findings_by_table.values()
                        for finding in names for name in finding['tables']}
    per_table = {name: {'sample': 0, 'blocked': 0} for name in wave_tables}
    evidence_rows = []
    blocked_traces = set()
    for item in traces:
        result = json.loads(item['result'])
        blocked = result['outcome'] in BLOCKED_OUTCOMES
        if blocked:
            blocked_traces.add(item['trace'])
        referenced = [*result.get('matches', []), *[{'id': identity} for identity in result.get('source_ids', [])],
                      *[{'id': identity} for identity in result.get('conflicted_symbols', [])]]
        tables = {row['table'] for row in referenced if 'table' in row}
        tables.update(id_tables.get(row['id']) for row in referenced if 'id' in row)
        if blocked:
            tables |= ambiguous_tables
        tables.discard(None)
        # Evidence keeps every source table hit in the scope; per-table verdicts
        # below are only assembled for the tables in the current wave.
        tables &= all_tables
        for name in sorted(tables):
            if name in per_table:
                per_table[name]['sample'] += 1
                if blocked:
                    per_table[name]['blocked'] += 1
            evidence_rows.append((item['trace'], scope, item['generation'], result['outcome'],
                                  1 if blocked else 0, name,
                                  encode({'query_outcome': result['outcome'],
                                          'source_ids': result.get('source_ids', []),
                                          'conflicted_symbols': result.get('conflicted_symbols', [])})))

    remaining_queries = max(0, db.execute('''SELECT count(*) FROM reading_trace AS t
        WHERE t.scope=? AND NOT EXISTS(
            SELECT 1 FROM reading_batch_ledger AS b WHERE b.trace=t.trace
        )''', (scope,)).fetchone()[0] - len(traces))
    queued_tables = len(unreported_tables) - len(wave_tables)

    table_reports = []
    for name in wave_tables:
        sample = per_table[name]['sample']
        blocked = per_table[name]['blocked']
        locations = sorted({finding['location'] for finding in findings_by_table.get(name, [])})
        verdict = _verdict(sample, blocked, len(locations), bool(traces))
        table_reports.append({'table': name, 'sample_queries': sample, 'blocked_queries': blocked,
                              'ambiguous_lines': len(locations), 'status': verdict, 'locations': locations,
                              '_findings': findings_by_table.get(name, [])})

    # The service issues only tables it can fully account for. A table still
    # awaiting evidence holds the book; queued capacity also forces another wave.
    pending = [item['table'] for item in table_reports if item['status'] in PENDING_STATUSES]
    issuable = [item['table'] for item in table_reports if item['status'] not in PENDING_STATUSES]
    complete = not pending and not queued_tables and remaining_queries == 0 and bool(issuable)
    decision = FULL if complete else PARTIAL

    batch_id = db.execute('SELECT COALESCE(MAX(batch_id),0)+1 FROM reading_batch').fetchone()[0]
    db.execute('''INSERT INTO reading_batch(batch_id,scope,head_generation,decision,status,
        query_capacity,table_capacity,line_capacity,queries_consumed,queries_blocked,
        table_count,line_count,queued_queries,queued_tables)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (batch_id, scope, head, decision, 'completed' if complete else 'partial',
                query_capacity, table_capacity, line_capacity, len(traces), len(blocked_traces),
                len(wave_tables), len(wave_rows), remaining_queries, queued_tables))
    for item in table_reports:
        db.execute('INSERT INTO reading_batch_table VALUES(?,?,?,?,?,?,?)',
                   (batch_id, item['table'], item['sample_queries'], item['blocked_queries'],
                    item['ambiguous_lines'], item['status'], encode(item['_findings'])))
    for item in traces:
        db.execute('INSERT INTO reading_batch_ledger VALUES(?,?)', (batch_id, item['trace']))
    for trace, scope_name, generation, outcome, blocked, name, evidence in evidence_rows:
        db.execute('INSERT INTO reading_batch_trace VALUES(?,?,?,?,?,?,?,?)',
                   (batch_id, trace, scope_name, generation, outcome, blocked, name, evidence))

    return _order_payload(db, batch_id)


def _load_order(db, batch_id):
    order = db.execute('SELECT * FROM reading_batch WHERE batch_id=?', (batch_id,)).fetchone()
    if order is None:
        raise ServiceError(404, 'order_missing', 'Reading loss order was not found')
    return order


def _order_payload(db, batch_id):
    order = _load_order(db, batch_id)
    rows = db.execute('''SELECT table_name,sample_size,blocked_queries,ambiguous_lines,status,findings
        FROM reading_batch_table WHERE batch_id=? ORDER BY table_name''', (batch_id,)).fetchall()
    table_reports = [{'table': row['table_name'], 'sample_queries': row['sample_size'],
                      'blocked_queries': row['blocked_queries'], 'ambiguous_lines': row['ambiguous_lines'],
                      'status': row['status'],
                      'locations': sorted({finding['location'] for finding in json.loads(row['findings'])})}
                     for row in rows]
    return {'order': order['batch_id'], 'scope': order['scope'], 'generation': order['head_generation'],
            'decision': order['decision'], 'status': order['status'],
            'capacity': {'tables': order['table_capacity'], 'score_lines': order['line_capacity'],
                         'queries': order['query_capacity']},
            'queries_consumed': order['queries_consumed'], 'total_blocked_queries': order['queries_blocked'],
            'table_count': order['table_count'], 'line_count': order['line_count'],
            'tables': table_reports,
            'issued_tables': [item['table'] for item in table_reports
                              if item['status'] not in PENDING_STATUSES],
            'pending_tables': [item['table'] for item in table_reports
                               if item['status'] in PENDING_STATUSES],
            'repair_lines': sorted({location for item in table_reports for location in item['locations']}),
            'queued': {'queries': order['queued_queries'], 'tables': order['queued_tables']}}


def read_order(db, data):
    batch_id = intake.integer(data.get('order'), 'order', 1)
    return _order_payload(db, batch_id)


def list_orders(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    after = intake.integer(data.get('after', 0), 'after')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT batch_id,scope,decision,status,queries_consumed,queries_blocked,
        table_count,line_count,queued_queries,queued_tables FROM reading_batch
        WHERE scope=? AND batch_id>? ORDER BY batch_id LIMIT ?''', (scope, after, limit + 1)).fetchall()
    orders = [dict(row) for row in rows[:limit]]
    return {'scope': scope, 'orders': orders,
            'next_after': orders[-1]['batch_id'] if len(rows) > limit else None}


def read_evidence(db, data):
    batch_id = intake.integer(data.get('order'), 'order', 1)
    _load_order(db, batch_id)
    table = data.get('table')
    if table is not None:
        intake.identifier(table, 'table')
    trace = data.get('trace')
    if trace is not None:
        intake.identifier(trace, 'trace')
    after = data.get('after')
    if after is not None:
        if not isinstance(after, dict) or not isinstance(after.get('trace'), str) or not isinstance(after.get('table'), str):
            raise ValueError('after must be an object with trace and table identifiers')
        intake.identifier(after['trace'], 'after.trace')
        intake.identifier(after['table'], 'after.table')
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    clauses = 'batch_id=?'
    params = [batch_id]
    if table is not None:
        clauses += ' AND table_name=?'
        params.append(table)
    if trace is not None:
        clauses += ' AND trace=?'
        params.append(trace)
    after_trace, after_table = (after['trace'], after['table']) if after else ('', '')
    params.extend((after_trace, after_table, limit + 1))
    rows = db.execute(f'''SELECT trace,table_name,generation,outcome,blocked,evidence
        FROM reading_batch_trace WHERE {clauses}
        AND (trace,table_name) > (?,?) ORDER BY trace,table_name LIMIT ?''',
                      tuple(params)).fetchall()
    items = [{'trace': row['trace'], 'table': row['table_name'], 'generation': row['generation'],
              'outcome': row['outcome'], 'blocked': bool(row['blocked']),
              'evidence': json.loads(row['evidence'])} for row in rows[:limit]]
    last = (rows[limit - 1]['trace'], rows[limit - 1]['table_name']) if len(rows) > limit else None
    return {'order': batch_id, 'evidence': items,
            'next_after': {'trace': last[0], 'table': last[1]} if last else None}
