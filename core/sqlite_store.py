"""SQLite persistence for the local demo; one connection per operation."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from core.learning import calibrate_feedback_weights, weight_feedback_is_eligible
from core.priority import normalize_order, normalize_tree


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    event_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    level TEXT CHECK(level IN ('普通','高','紧急')),
    order_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS predictions (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    prediction_id TEXT NOT NULL UNIQUE,
    event_id TEXT NOT NULL REFERENCES orders(event_id),
    user_id TEXT NOT NULL,
    score REAL NOT NULL CHECK(score BETWEEN 0 AND 1),
    confidence REAL CHECK(confidence BETWEEN 0 AND 1),
    push_type TEXT NOT NULL CHECK(push_type IN ('emergency','personal','device_group')),
    model_version TEXT NOT NULL,
    predicted_at TEXT NOT NULL,
    request_json TEXT NOT NULL,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_predictions_order ON predictions(event_id, sequence);
CREATE INDEX IF NOT EXISTS idx_predictions_user ON predictions(user_id, event_id, sequence);
CREATE TABLE IF NOT EXISTS feedback (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id TEXT NOT NULL UNIQUE,
    prediction_id TEXT NOT NULL REFERENCES predictions(prediction_id),
    action TEXT NOT NULL CHECK(action IN ('confirm','correct')),
    reviewer TEXT NOT NULL,
    comment TEXT NOT NULL,
    corrected_score REAL CHECK(corrected_score BETWEEN 0 AND 1),
    corrected_push_type TEXT CHECK(corrected_push_type IN ('emergency','personal','device_group')),
    created_at TEXT NOT NULL,
    CHECK((action = 'confirm' AND corrected_score IS NULL AND corrected_push_type IS NULL)
       OR (action = 'correct' AND (corrected_score IS NOT NULL OR corrected_push_type IS NOT NULL)))
);
CREATE INDEX IF NOT EXISTS idx_feedback_prediction ON feedback(prediction_id, sequence);
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    responsible_units TEXT NOT NULL DEFAULT '[]',
    base_profile_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS behaviors (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    behavior_id TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    action_type TEXT NOT NULL,
    event_id TEXT,
    query_content TEXT,
    stay_sec REAL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_behaviors_user ON behaviors(user_id, occurred_at);
CREATE TABLE IF NOT EXISTS llm_cache (
    cache_key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS term_candidates (
    term TEXT NOT NULL,
    category TEXT NOT NULL,
    hits INTEGER NOT NULL,
    example_span TEXT NOT NULL,
    last_event_id TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
    PRIMARY KEY (term, category)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings_history (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    value_json TEXT,
    reviewer TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS custom_terms (
    term TEXT NOT NULL,
    category TEXT NOT NULL,
    code TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (term, category)
);
CREATE TABLE IF NOT EXISTS agent_runs (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    prediction_id TEXT NOT NULL REFERENCES predictions(prediction_id),
    user_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL,
    recommendation TEXT,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_prediction ON agent_runs(prediction_id, sequence);
CREATE TABLE IF NOT EXISTS dispatch_runs (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dispatch_runs_event ON dispatch_runs(event_id, sequence);
CREATE TABLE IF NOT EXISTS urgency_runs (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    event_id TEXT NOT NULL,
    level TEXT,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_urgency_runs_event ON urgency_runs(event_id, sequence);
CREATE TABLE IF NOT EXISTS shift_runs (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consult_runs (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consult_runs_event ON consult_runs(event_id, sequence);
CREATE TABLE IF NOT EXISTS profiles (
    user_id TEXT PRIMARY KEY REFERENCES users(user_id),
    profile_json TEXT NOT NULL,
    behavior_count INTEGER NOT NULL,
    computed_at TEXT NOT NULL
);
"""

INTEREST_BUCKETS = ('device_interests', 'mfr_interests', 'fault_interests', 'keyword_interests')


def decode(value):
    return normalize_tree(json.loads(value))


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _emergency_delivery(record, previous):
    """Project an incident into the local inbox. Never change the assessed level or model votes."""
    status = record["suspected_emergency"]["status"]
    prior = (previous or {}).get("delivery") or {}
    sent = set(prior.get("recipient_ids", []))
    targets = set()
    if status != "rejected":
        for person in record.get("people", []):
            if (person.get("relation") == "own_unit" or person.get("currently_pushed")
                    or person.get("decision") in ("must", "reference")):
                targets.add(person["user_id"])
        if status == "confirmed":
            targets.update(record["suspected_emergency"].get("additional_user_ids", []))
    return {"status": status, "recipient_ids": sorted(sent | targets),
            "first_ids": prior.get("first_ids", sorted(targets) if status == "pending" else []),
            "new_ids": sorted(targets - sent)}


class SQLiteOrderStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.executescript(SCHEMA)
            # Migrate once, atomically with the backfill. Ordinary reviews never close a duty case.
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_emergencies'").fetchone():
                conn.execute("""CREATE TABLE pending_emergencies (
                    event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE REFERENCES dispatch_runs(run_id))""")
                conn.execute("""INSERT INTO pending_emergencies(event_id, run_id)
                    SELECT event_id, run_id FROM dispatch_runs
                    WHERE sequence IN (
                        SELECT MAX(sequence) FROM dispatch_runs
                        WHERE json_extract(result_json, '$.suspected_emergency.status')
                              IN ('pending','confirmed','rejected') GROUP BY event_id)
                    AND json_extract(result_json, '$.suspected_emergency.status')='pending'""")
        self._migrate_priorities()

    def _migrate_priorities(self):
        """Transactional orders-table migration; immutable prediction history stays intact."""
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='orders'").fetchone()[0]
            if '一般' not in sql and '建议' not in sql and 'NOT NULL CHECK' not in sql:
                return
            backup = self.path.with_name(self.path.name + '.before-priority-v2.bak')
            if not backup.exists():
                dst = sqlite3.connect(backup)
                try: conn.backup(dst)
                finally: dst.close()
            conn.execute('PRAGMA foreign_keys=OFF')
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("CREATE TABLE orders_v2 (event_id TEXT PRIMARY KEY,title TEXT NOT NULL,content TEXT NOT NULL,level TEXT CHECK(level IN ('普通','高','紧急')),order_json TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)")
            for row in conn.execute('SELECT * FROM orders').fetchall():
                order = normalize_order(decode(row[4]))
                conn.execute('INSERT INTO orders_v2 VALUES (?,?,?,?,?,?,?)', (row[0],row[1],row[2],order['level'],encode(order),row[5],row[6]))
            conn.execute('DROP TABLE orders')
            conn.execute('ALTER TABLE orders_v2 RENAME TO orders')
            if conn.execute('PRAGMA foreign_key_check').fetchall():
                raise RuntimeError('Priority migration foreign-key validation failed')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def save(self, request, result):
        self.save_many([(request, result)])

    def save_many(self, items):
        """Save (request, result) pairs in one transaction."""
        with self.connection() as conn:
            for request, result in items:
                self._save(conn, request, result)

    @staticmethod
    def _save(conn, request, result):
        order = normalize_order(request['order'])
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET title=excluded.title,
            content=excluded.content, level=excluded.level,
            order_json=excluded.order_json, updated_at=excluded.updated_at
            WHERE orders.order_json IS NOT excluded.order_json""",
            (order['event_id'], order['title'], order['content'], order['level'], encode(order), now, now))
        conn.execute("""INSERT INTO predictions
            (prediction_id,event_id,user_id,score,confidence,push_type,model_version,
             predicted_at,request_json,result_json) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (result['prediction_id'], order['event_id'], result['user_id'], result['score'],
             result['confidence'], result['push_type'], result['model_version'],
             result['predicted_at'], encode(request), encode(result)))

    def feedback(self, prediction_id, body, *, weight_defaults=None):
        record = dict(body, feedback_id=str(uuid4()), prediction_id=prediction_id,
                      created_at=datetime.now(timezone.utc).isoformat())
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            prediction = conn.execute('SELECT request_json, result_json FROM predictions WHERE prediction_id=?',
                                      (prediction_id,)).fetchone()
            if prediction is None:
                raise KeyError(prediction_id)
            conn.execute("""INSERT INTO feedback
                (feedback_id,prediction_id,action,reviewer,comment,corrected_score,corrected_push_type,created_at)
                VALUES (?,?,?,?,?,?,?,?)""", tuple(record[k] for k in (
                    'feedback_id','prediction_id','action','reviewer','comment',
                    'corrected_score','corrected_push_type','created_at')))
            if weight_defaults is not None:
                request = decode(prediction['request_json'])
                sample = dict(request, result=decode(prediction['result_json']), feedback=record)
                record['weight_update'] = self._learn_feedback_weights(conn, sample, weight_defaults)
        return record

    def _learn_feedback_weights(self, conn, sample, defaults):
        role = sample['profile'].get('role') or ''
        key = f'weights:role:{role}' if role else 'weights'
        current = self._get_setting(conn, key)[0] or self._get_setting(conn, 'weights')[0] or defaults
        if not weight_feedback_is_eligible(sample):
            return dict(status='not_applicable', role=role or None, weights=current, samples=0)

        anchor_key = f'feedback-weight-anchor:{key}'
        saved_anchor, _ = self._get_setting(conn, anchor_key)
        anchor = saved_anchor or current
        suggested, count = calibrate_feedback_weights(self._reviewed_samples(conn, role=role), current, anchor)
        if suggested == current:
            return dict(status='unchanged', role=role or None, weights=current, samples=count)

        feedback = sample['feedback']
        if saved_anchor is None:
            conn.execute('INSERT INTO settings VALUES (?,?,?)',
                         (anchor_key, encode(anchor), feedback['created_at']))
        note = f"人工反馈自动校准（{count} 条有效样本），反馈 {feedback['feedback_id']}"
        self._set_setting(conn, key, suggested, feedback['reviewer'], note)
        return dict(status='updated', role=role or None, weights=suggested, samples=count)


    def list(self, user_id, offset, limit):
        where = 'WHERE user_id=?' if user_id is not None else ''
        params = (user_id,) if user_id is not None else ()
        with self.connection() as conn:
            # Use a consistent read snapshot for count, page and histories.
            conn.execute('BEGIN')
            total = conn.execute(f'SELECT COUNT(DISTINCT event_id) FROM predictions {where}', params).fetchone()[0]
            page = conn.execute(f"""SELECT event_id, MAX(sequence) AS latest
                FROM predictions {where} GROUP BY event_id ORDER BY latest DESC LIMIT ? OFFSET ?""",
                (*params, limit, offset)).fetchall()
            items = []
            for row in page:
                history_rows = conn.execute('SELECT * FROM predictions WHERE event_id=?'
                    + (' AND user_id=?' if user_id is not None else '') + ' ORDER BY sequence',
                    (row['event_id'], *params)).fetchall()
                history = []
                for prediction in history_rows:
                    reviews = conn.execute('SELECT * FROM feedback WHERE prediction_id=? ORDER BY sequence',
                                           (prediction['prediction_id'],)).fetchall()
                    feedback = [{k: r[k] for k in r.keys() if k != 'sequence'} for r in reviews]
                    history.append(dict(**decode(prediction['request_json']),
                                        result=decode(prediction['result_json']), feedback=feedback))
                latest = history[-1]
                # Reviews apply only to the specific prediction. A later prediction is pending again.
                review = latest['feedback'][-1] if latest['feedback'] else None
                effective = dict(score=latest['result']['score'], push_type=latest['result']['push_type'],
                                 source='model', review_status='pending')
                if review:
                    effective.update(source='human', review_status=review['action'])
                    for field in ('score', 'push_type'):
                        value = review['corrected_' + field]
                        if value is not None:
                            effective[field] = value
                run = conn.execute("""SELECT result_json, created_at, run_id FROM agent_runs WHERE prediction_id=?
                    ORDER BY sequence DESC LIMIT 1""", (latest['result']['prediction_id'],)).fetchone()
                agent = None
                if run:
                    r = decode(run['result_json'])
                    agent = {k: r.get(k) for k in ('status', 'recommendation', 'recommendation_label',
                                                    'suggested_score', 'confidence')}
                    agent.update(run_id=run['run_id'], created_at=run['created_at'])
                items.append(dict(order=latest['order'], latest_prediction=latest['result'],
                                  history=history, latest_feedback=review, effective_result=effective,
                                  agent_review=agent))
        return dict(items=items, total=total, offset=offset, limit=limit, storage='sqlite')

    # ── 用户、行为与画像（原 PostgreSQL 模块 2/3 的 SQLite 版） ──────────────

    @staticmethod
    def _user_row(row):
        base = decode(row['base_profile_json'])
        return dict(user_id=row['user_id'], name=row['name'], role=row['role'],
                    responsible_units=decode(row['responsible_units']),
                    **{b: base.get(b, {}) for b in INTEREST_BUCKETS},
                    created_at=row['created_at'], updated_at=row['updated_at'])

    def upsert_user(self, user, *, overwrite=True):
        """Create or update a user. Base interests act as the profile floor."""
        now = datetime.now(timezone.utc).isoformat()
        base = encode({b: user.get(b) or {} for b in INTEREST_BUCKETS})
        values = (user['user_id'], user.get('name') or '', user.get('role') or '',
                  encode(list(user.get('responsible_units') or [])), base, now, now)
        with self.connection() as conn:
            if overwrite:
                conn.execute("""INSERT INTO users VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, role=excluded.role,
                    responsible_units=excluded.responsible_units,
                    base_profile_json=excluded.base_profile_json, updated_at=excluded.updated_at""", values)
                conn.execute('DELETE FROM profiles WHERE user_id=?', (user['user_id'],))
            else:
                conn.execute('INSERT OR IGNORE INTO users VALUES (?,?,?,?,?,?,?)', values)
        return self.get_user(user['user_id'])

    def get_user(self, user_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM users WHERE user_id=?', (user_id,)).fetchone()
        return self._user_row(row) if row else None

    def list_users(self):
        with self.connection() as conn:
            rows = conn.execute('SELECT * FROM users ORDER BY created_at, user_id').fetchall()
        return [self._user_row(r) for r in rows]

    def event_tags(self, event_id, user_id=None):
        """Tags from the latest stored prediction of an order (prefer this user's)."""
        with self.connection() as conn:
            row = None
            if user_id is not None:
                row = conn.execute("""SELECT result_json FROM predictions WHERE event_id=? AND user_id=?
                    ORDER BY sequence DESC LIMIT 1""", (event_id, user_id)).fetchone()
            if row is None:
                row = conn.execute("""SELECT result_json FROM predictions WHERE event_id=?
                    ORDER BY sequence DESC LIMIT 1""", (event_id,)).fetchone()
        if row is None:
            return None
        return [{'code': t['code'], 'category': t.get('category')} for t in decode(row['result_json'])['tags']]

    def add_behavior(self, body):
        if self.get_user(body['user_id']) is None:
            raise KeyError(body['user_id'])
        tags = body.get('tags')
        if not tags and body.get('event_id'):
            tags = self.event_tags(body['event_id'], body['user_id']) or []
        now = datetime.now(timezone.utc).isoformat()
        record = dict(behavior_id=str(uuid4()), user_id=body['user_id'], action_type=body['action_type'],
                      event_id=body.get('event_id'), query_content=body.get('query_content'),
                      stay_sec=body.get('stay_sec'), tags=tags or [],
                      occurred_at=body.get('occurred_at') or now, created_at=now)
        with self.connection() as conn:
            conn.execute("""INSERT INTO behaviors (behavior_id,user_id,action_type,event_id,query_content,
                stay_sec,tags_json,occurred_at,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (record['behavior_id'], record['user_id'], record['action_type'], record['event_id'],
                 record['query_content'], record['stay_sec'], encode(record['tags']),
                 record['occurred_at'], now))
            conn.execute('DELETE FROM profiles WHERE user_id=?', (body['user_id'],))
        return record

    def list_behaviors(self, user_id, days=None, limit=None):
        sql, params = 'SELECT * FROM behaviors WHERE user_id=?', [user_id]
        if days is not None:
            sql += ' AND occurred_at >= ?'
            params.append((datetime.now(timezone.utc) - timedelta(days=days)).isoformat())
        sql += ' ORDER BY occurred_at DESC, sequence DESC'
        if limit is not None:
            sql += ' LIMIT ?'
            params.append(limit)
        with self.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(behavior_id=r['behavior_id'], user_id=r['user_id'], action_type=r['action_type'],
                     event_id=r['event_id'], query_content=r['query_content'], stay_sec=r['stay_sec'],
                     tags=decode(r['tags_json']), occurred_at=r['occurred_at'],
                     created_at=r['created_at']) for r in rows]

    def save_profile(self, profile, behavior_count):
        now = datetime.now(timezone.utc).isoformat()
        with self.connection() as conn:
            conn.execute("""INSERT INTO profiles VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                profile_json=excluded.profile_json, behavior_count=excluded.behavior_count,
                computed_at=excluded.computed_at""", (profile['user_id'], encode(profile), behavior_count, now))
        return dict(profile=profile, behavior_count=behavior_count, computed_at=now)

    def cached_profile(self, user_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM profiles WHERE user_id=?', (user_id,)).fetchone()
        if row is None:
            return None
        return dict(profile=decode(row['profile_json']), behavior_count=row['behavior_count'],
                    computed_at=row['computed_at'])

    def all_orders(self):
        with self.connection() as conn:
            rows = conn.execute('SELECT order_json FROM orders ORDER BY created_at, event_id').fetchall()
        return [decode(r['order_json']) for r in rows]

    def latest_result(self, user_id, event_id):
        with self.connection() as conn:
            row = conn.execute("""SELECT result_json FROM predictions WHERE user_id=? AND event_id=?
                ORDER BY sequence DESC LIMIT 1""", (user_id, event_id)).fetchone()
        return decode(row['result_json']) if row else None

    def latest_results_for(self, user_id):
        """event_id -> latest result for one user, in one query (batch rescoring)."""
        with self.connection() as conn:
            rows = conn.execute("""SELECT p.event_id, p.result_json FROM predictions p
                JOIN (SELECT event_id, MAX(sequence) AS s FROM predictions WHERE user_id=? GROUP BY event_id) m
                ON m.event_id = p.event_id AND m.s = p.sequence""", (user_id,)).fetchall()
        return {r['event_id']: decode(r['result_json']) for r in rows}

    def latest_for_event(self, event_id):
        """user_id -> latest result for one order."""
        with self.connection() as conn:
            rows = conn.execute("""SELECT p.user_id, p.result_json FROM predictions p
                JOIN (SELECT user_id, MAX(sequence) AS s FROM predictions WHERE event_id=? GROUP BY user_id) m
                ON m.user_id = p.user_id AND m.s = p.sequence""", (event_id,)).fetchall()
        return {r['user_id']: decode(r['result_json']) for r in rows}

    # ── 大模型结果缓存与新词候选 ─────────────────────────────────────────────

    def llm_cache_get(self, key):
        with self.connection() as conn:
            row = conn.execute('SELECT value_json FROM llm_cache WHERE cache_key=?', (key,)).fetchone()
        return decode(row['value_json']) if row else None

    def llm_cache_set(self, key, value):
        with self.connection() as conn:
            conn.execute('INSERT OR REPLACE INTO llm_cache VALUES (?,?,?)',
                         (key, encode(value), datetime.now(timezone.utc).isoformat()))

    def llm_cache_count(self):
        with self.connection() as conn:
            return conn.execute('SELECT COUNT(*) FROM llm_cache').fetchone()[0]

    def add_term_candidates(self, event_id, terms):
        now = datetime.now(timezone.utc).isoformat()
        with self.connection() as conn:
            for t in terms:
                conn.execute("""INSERT INTO term_candidates
                    (term,category,hits,example_span,last_event_id,first_seen,last_seen)
                    VALUES (?,?,1,?,?,?,?) ON CONFLICT(term,category) DO UPDATE SET
                    hits = hits + (excluded.last_event_id != term_candidates.last_event_id),
                    last_event_id=excluded.last_event_id, last_seen=excluded.last_seen""",
                    (t['term'], t['category'], t['span'], event_id, now, now))

    def list_term_candidates(self, status=None):
        sql = 'SELECT * FROM term_candidates'
        params = ()
        if status:
            sql += ' WHERE status=?'
            params = (status,)
        sql += ' ORDER BY hits DESC, last_seen DESC'
        with self.connection() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ── 相似检索、人工结论、设置 ──────────────────────────────────────────

    def orders_version(self):
        """Changes only when an order is added or its content changes (not on every new prediction)."""
        with self.connection() as conn:
            row = conn.execute('SELECT COUNT(*) AS n, MAX(updated_at) AS t FROM orders').fetchone()
        return (row['n'], row['t'])

    def latest_tags_by_event(self):
        """event_id -> set of tag codes from the latest prediction of each order."""
        with self.connection() as conn:
            rows = conn.execute("""SELECT p.event_id, p.result_json FROM predictions p
                JOIN (SELECT event_id, MAX(sequence) AS s FROM predictions GROUP BY event_id) m
                ON m.event_id = p.event_id AND m.s = p.sequence""").fetchall()
        return {r['event_id']: {t['code'] for t in decode(r['result_json'])['tags']} for r in rows}

    def feedback_summary(self, event_ids, user_id=None, exclude_user=None):
        """Human review outcome per order. ``user_id``: only reviews of that user's pushes;
        ``exclude_user``: only reviews of other users' pushes. ``event_ids=None``: all orders."""
        if event_ids is not None and not event_ids:
            return {}
        where, params = ['1=1'], []
        if event_ids is not None:
            where.append(f"p.event_id IN ({','.join('?' * len(event_ids))})")
            params += list(event_ids)
        if user_id is not None:
            where, params = where + ['p.user_id=?'], params + [user_id]
        elif exclude_user is not None:
            where, params = where + ['p.user_id<>?'], params + [exclude_user]
        with self.connection() as conn:
            rows = conn.execute(f"""SELECT p.event_id, p.user_id, p.score AS model_score, f.action,
                    f.corrected_score, f.corrected_push_type, f.comment, f.reviewer, f.created_at
                FROM feedback f JOIN predictions p ON p.prediction_id = f.prediction_id
                WHERE {' AND '.join(where)} ORDER BY f.sequence""", tuple(params)).fetchall()
        out = {}
        for r in rows:
            s = out.setdefault(r['event_id'], {'confirm': 0, 'correct': 0, 'latest': None})
            s[r['action']] += 1
            s['latest'] = {k: r[k] for k in ('user_id', 'action', 'model_score', 'corrected_score',
                                               'corrected_push_type', 'comment', 'reviewer', 'created_at')}
        return out

    def get_prediction(self, prediction_id):
        with self.connection() as conn:
            row = conn.execute('SELECT request_json, result_json FROM predictions WHERE prediction_id=?',
                               (prediction_id,)).fetchone()
        if row is None:
            return None
        return dict(request=decode(row['request_json']), result=decode(row['result_json']))

    # ── 反馈学习（第 5 步） ───────────────────────────────────────────────

    def reviewed_samples(self, user_id=None):
        """Each prediction that has feedback, with its latest feedback."""
        with self.connection() as conn:
            return self._reviewed_samples(conn, user_id)

    @staticmethod
    def _reviewed_samples(conn, user_id=None, *, role=None):
        filters, params = [], []
        if user_id:
            filters.append('p.user_id=?')
            params.append(user_id)
        if role is not None:
            filters.append("COALESCE(json_extract(p.request_json, '$.profile.role'), '')=?")
            params.append(role)
        where = ''.join(f' AND {part}' for part in filters)
        rows = conn.execute(f"""SELECT p.request_json, p.result_json, f.action, f.corrected_score,
                f.corrected_push_type, f.comment, f.reviewer, f.created_at, f.feedback_id,
                f.sequence AS feedback_sequence
            FROM predictions p JOIN feedback f ON f.prediction_id = p.prediction_id
            WHERE f.sequence = (SELECT MAX(sequence) FROM feedback WHERE prediction_id = p.prediction_id)
            {where} ORDER BY p.sequence""", params).fetchall()
        out = []
        for r in rows:
            req = decode(r['request_json'])
            out.append(dict(order=req['order'], profile=req['profile'], weights=req.get('weights'),
                            result=decode(r['result_json']), feedback_sequence=r['feedback_sequence'],
                            feedback={k: r[k] for k in ('feedback_id', 'action', 'corrected_score',
                                                         'corrected_push_type', 'comment', 'reviewer',
                                                         'created_at')}))
        return out

    @staticmethod
    def _get_setting(conn, key):
        row = conn.execute('SELECT value_json, updated_at FROM settings WHERE key=?', (key,)).fetchone()
        return (decode(row['value_json']), row['updated_at']) if row else (None, None)

    def get_setting(self, key):
        with self.connection() as conn:
            return self._get_setting(conn, key)

    @staticmethod
    def _set_setting(conn, key, value, reviewer, note):
        now = datetime.now(timezone.utc).isoformat()
        encoded = encode(value) if value is not None else None
        if encoded is None:
            conn.execute('DELETE FROM settings WHERE key=?', (key,))
        else:
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?,?)', (key, encoded, now))
        conn.execute('INSERT INTO settings_history (key,value_json,reviewer,note,created_at) VALUES (?,?,?,?,?)',
                     (key, encoded, reviewer, note, now))

    def set_setting(self, key, value, reviewer, note=''):
        with self.connection() as conn:
            self._set_setting(conn, key, value, reviewer, note)
            if key == 'weights' or key.startswith('weights:role:'):
                conn.execute('DELETE FROM settings WHERE key=?', (f'feedback-weight-anchor:{key}',))


    def setting_history(self, key, limit=20):
        with self.connection() as conn:
            rows = conn.execute('SELECT * FROM settings_history WHERE key=? ORDER BY sequence DESC LIMIT ?',
                                (key, limit)).fetchall()
        return [dict(value=decode(r['value_json']) if r['value_json'] else None, reviewer=r['reviewer'],
                     note=r['note'], created_at=r['created_at']) for r in rows]

    def review_term(self, term, category, status, reviewer, code=None):
        now = datetime.now(timezone.utc).isoformat()
        with self.connection() as conn:
            cur = conn.execute('UPDATE term_candidates SET status=? WHERE term=? AND category=?',
                               (status, term, category))
            if cur.rowcount == 0:
                raise KeyError(term)
            if status == 'accepted':
                conn.execute('INSERT OR REPLACE INTO custom_terms VALUES (?,?,?,?,?)',
                             (term, category, code, reviewer, now))
            else:
                conn.execute('DELETE FROM custom_terms WHERE term=? AND category=?', (term, category))

    def custom_terms(self):
        with self.connection() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM custom_terms ORDER BY created_at').fetchall()]

    def latest_results(self):
        """(user_id, event_id) -> latest prediction result."""
        with self.connection() as conn:
            rows = conn.execute("""SELECT p.user_id, p.event_id, p.result_json FROM predictions p
                JOIN (SELECT user_id, event_id, MAX(sequence) AS s FROM predictions GROUP BY user_id, event_id) m
                ON m.user_id = p.user_id AND m.event_id = p.event_id AND m.s = p.sequence""").fetchall()
        return {(r['user_id'], r['event_id']): decode(r['result_json']) for r in rows}

    # ── 审核助手 Agent 运行记录 ─────────────────────────────────────────────

    def save_agent_run(self, prediction_id, user_id, event_id, result):
        record = dict(result, run_id=str(uuid4()), prediction_id=prediction_id,
                      created_at=datetime.now(timezone.utc).isoformat())
        with self.connection() as conn:
            conn.execute("""INSERT INTO agent_runs (run_id,prediction_id,user_id,event_id,status,recommendation,
                result_json,created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (record['run_id'], prediction_id, user_id, event_id, record['status'],
                 record.get('recommendation'), encode(record), record['created_at']))
        return record

    def latest_agent_run(self, prediction_id):
        with self.connection() as conn:
            row = conn.execute("""SELECT result_json FROM agent_runs WHERE prediction_id=?
                ORDER BY sequence DESC LIMIT 1""", (prediction_id,)).fetchone()
        return decode(row['result_json']) if row else None

    def save_dispatch_run(self, event_id, result, *, resolve_run_id=None, replace_pending_id=None):
        """Persist the order review and its shared risk assessment in one transaction."""
        record = dict(result, run_id=str(uuid4()), event_id=event_id,
                      created_at=datetime.now(timezone.utc).isoformat())
        with self.connection() as conn:
            state = (record.get("suspected_emergency") or {}).get("status")
            if state == "pending" or resolve_run_id is not None or replace_pending_id is not None:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("""SELECT r.run_id, r.result_json FROM pending_emergencies p
                                      JOIN dispatch_runs r ON p.run_id=r.run_id WHERE p.event_id=?""",
                                   (event_id,)).fetchone()
                # A human decision or a newer review wins over a slow red-lane completion.
                if replace_pending_id is not None and (not row or row["run_id"] != replace_pending_id):
                    return None
                if state in ("pending", "confirmed", "rejected"):
                    record["delivery"] = _emergency_delivery(record, decode(row["result_json"]) if row else None)
            if resolve_run_id is not None:
                # Compare and close in the same transaction as the immutable decision record.
                closed = conn.execute("DELETE FROM pending_emergencies WHERE event_id=? AND run_id=?",
                                      (event_id, resolve_run_id))
                if not closed.rowcount:
                    return None
                record["suspected_emergency"] = dict(record["suspected_emergency"], source_run_id=resolve_run_id)
            urgency = record.get('urgency')
            if record.get('engine') == 'openjiuwen_order' and urgency and not urgency.get('run_id'):
                # Duty confirmation reuses the linked risk record without running the agent again.
                record['urgency'] = dict(urgency, run_id=record['run_id'], event_id=event_id,
                                         created_at=record['created_at'])
                self._insert_urgency(conn, record['urgency'])
            conn.execute('INSERT INTO dispatch_runs (run_id,event_id,status,result_json,created_at) VALUES (?,?,?,?,?)',
                         (record['run_id'], event_id, record['status'], encode(record), record['created_at']))
            if (record.get("suspected_emergency") or {}).get("status") == "pending":
                conn.execute("""INSERT INTO pending_emergencies(event_id, run_id) VALUES (?, ?)
                              ON CONFLICT(event_id) DO UPDATE SET run_id=excluded.run_id""",
                             (event_id, record["run_id"]))
        return record

    def emergency_inbox(self):
        """One current delivery per order, independent of the latest 200 reviews and prediction history."""
        with self.connection() as conn:
            rows = conn.execute("""SELECT event_id, json_extract(result_json,'$.delivery') AS delivery
                FROM dispatch_runs WHERE sequence IN (
                    SELECT MAX(sequence) FROM dispatch_runs
                    WHERE json_type(result_json, '$.delivery')='object' GROUP BY event_id)
                ORDER BY sequence DESC""").fetchall()
        return {r["event_id"]: decode(r["delivery"]) for r in rows}

    def pending_reviews(self, event_id=None):
        """Active duty queue is independent of the recent review history and its page size."""
        sql = """SELECT r.result_json FROM pending_emergencies p
                 JOIN dispatch_runs r ON r.run_id=p.run_id"""
        params = ()
        if event_id is not None:
            sql += " WHERE p.event_id=?"
            params = (event_id,)
        with self.connection() as conn:
            return [decode(row[0]) for row in conn.execute(sql + " ORDER BY r.sequence DESC", params)]

    def latest_dispatch_run(self, event_id):
        with self.connection() as conn:
            row = conn.execute('SELECT result_json FROM dispatch_runs WHERE event_id=? ORDER BY sequence DESC LIMIT 1',
                               (event_id,)).fetchone()
        return decode(row['result_json']) if row else None

    def save_urgency_run(self, event_id, result):
        """紧急程度智能体的判断（一条工单一次）。"""
        record = dict(result, run_id=str(uuid4()), event_id=event_id,
                      created_at=datetime.now(timezone.utc).isoformat())
        with self.connection() as conn:
            self._insert_urgency(conn, record)
        return record

    @staticmethod
    def _insert_urgency(conn, record):
        conn.execute('INSERT INTO urgency_runs (run_id,event_id,level,result_json,created_at) VALUES (?,?,?,?,?)',
                     (record['run_id'], record['event_id'], record.get('level'), encode(record), record['created_at']))

    def latest_urgency_run(self, event_id):
        with self.connection() as conn:
            row = conn.execute('SELECT result_json FROM urgency_runs WHERE event_id=? ORDER BY sequence DESC LIMIT 1',
                               (event_id,)).fetchone()
        return decode(row['result_json']) if row else None

    def urgency_events(self):
        with self.connection() as conn:
            return {r[0] for r in conn.execute('SELECT DISTINCT event_id FROM urgency_runs').fetchall()}

    def save_shift_run(self, result):
        """值班长报告（一个班次一次）。"""
        record = dict(result, run_id=str(uuid4()), created_at=datetime.now(timezone.utc).isoformat())
        with self.connection() as conn:
            conn.execute('INSERT INTO shift_runs (run_id,status,result_json,created_at) VALUES (?,?,?,?)',
                         (record['run_id'], record['status'], encode(record), record['created_at']))
        return record

    def save_consult_run(self, event_id, result):
        """多专业会诊（一条缺陷一次）。"""
        record = dict(result, run_id=str(uuid4()), event_id=event_id, created_at=datetime.now(timezone.utc).isoformat())
        with self.connection() as conn:
            conn.execute('INSERT INTO consult_runs (run_id,event_id,status,result_json,created_at) VALUES (?,?,?,?,?)',
                         (record['run_id'], event_id, record['status'], encode(record), record['created_at']))
        return record

    def latest_consult_run(self, event_id):
        with self.connection() as conn:
            row = conn.execute('SELECT result_json FROM consult_runs WHERE event_id=? ORDER BY sequence DESC LIMIT 1',
                               (event_id,)).fetchone()
        return decode(row['result_json']) if row else None

    def latest_shift_run(self):
        with self.connection() as conn:
            row = conn.execute('SELECT result_json FROM shift_runs ORDER BY sequence DESC LIMIT 1').fetchone()
        return decode(row['result_json']) if row else None

    def latest_dispatch_runs(self, limit=200):
        """Latest role-dispatch run of each order, newest first."""
        with self.connection() as conn:
            rows = conn.execute("""SELECT d.result_json FROM dispatch_runs d
                JOIN (SELECT event_id, MAX(sequence) AS s FROM dispatch_runs GROUP BY event_id) m
                ON m.event_id = d.event_id AND m.s = d.sequence ORDER BY d.sequence DESC LIMIT ?""", (limit,)).fetchall()
        return [decode(r['result_json']) for r in rows]

    def dispatched_events(self):
        with self.connection() as conn:
            return {r[0] for r in conn.execute('SELECT DISTINCT event_id FROM dispatch_runs').fetchall()}

    def feedback_rows(self, event_ids):
        """Latest review of every (order, user) push among event_ids: who reviewed what, how."""
        if not event_ids:
            return []
        marks = ','.join('?' * len(event_ids))
        with self.connection() as conn:
            rows = conn.execute(f"""SELECT p.event_id, p.user_id, p.score AS model_score, f.action, f.corrected_score,
                    f.comment FROM feedback f JOIN predictions p ON p.prediction_id = f.prediction_id
                WHERE p.event_id IN ({marks}) ORDER BY f.sequence""", tuple(event_ids)).fetchall()
        latest = {}
        for r in rows:
            latest[(r['event_id'], r['user_id'])] = dict(r)
        return list(latest.values())

    def agent_run_stats(self, user_id=None):
        sql = 'SELECT status, recommendation, COUNT(*) AS n FROM agent_runs'
        params = ()
        if user_id:
            sql += ' WHERE user_id=?'
            params = (user_id,)
        with self.connection() as conn:
            return [dict(r) for r in conn.execute(sql + ' GROUP BY 1,2', params).fetchall()]
