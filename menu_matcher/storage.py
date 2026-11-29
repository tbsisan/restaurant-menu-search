"""Append-only SQLite audit store; source records are never merged or overwritten."""
import hashlib
import json
import sqlite3
from pathlib import Path


def save_run(path, report):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    encoded=json.dumps(report,sort_keys=True,ensure_ascii=False)
    run_id=hashlib.sha256(encoded.encode()).hexdigest()
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript('''
          CREATE TABLE IF NOT EXISTS matcher_runs(
            id TEXT PRIMARY KEY, restaurant_id TEXT NOT NULL, version TEXT NOT NULL,
            report_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
          CREATE TABLE IF NOT EXISTS item_links(
            run_id TEXT NOT NULL REFERENCES matcher_runs(id),
            left_source TEXT NOT NULL, left_id TEXT NOT NULL,
            right_source TEXT NOT NULL, right_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('accepted','review','rejected')),
            evidence_json TEXT NOT NULL,
            PRIMARY KEY(run_id,left_id,right_id));
          CREATE INDEX IF NOT EXISTS item_links_lookup ON item_links(left_source,left_id,status);
        ''')
        db.execute('INSERT OR IGNORE INTO matcher_runs(id,restaurant_id,version,report_json) VALUES(?,?,?,?)',
                   (run_id,report['restaurant_id'],report['version'],encoded))
        db.executemany('INSERT OR IGNORE INTO item_links VALUES(?,?,?,?,?,?,?)',
                       [(run_id,*[report['sources'][0],p['left_id'],report['sources'][1],p['right_id']],p['status'],json.dumps(p)) for p in report['candidates']])
    return run_id
