# -*- coding: utf-8 -*-
"""
Turso (libSQL) database client for IGYR Institute Panel data:
- institute_results (Upload Result, All Tabulation, Manage Drafts, Institute Dashboard)
- institute_settings (Institute Settings: logo, signature, custom institute preferences)

Uses Turso's Hrana over HTTPS v2/pipeline API via standard library urllib.request
so it runs cleanly on Python 3.9 / Render without native C dependencies.
Credentials (TURSO_DATABASE_URL, TURSO_AUTH_TOKEN) are read strictly from
environment variables or local .env files.
"""

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime

_INIT_LOCK = threading.Lock()
_SCHEMA_READY = False
_MIGRATION_CHECKED = False


def load_local_env(base_dir=None):
    """Load key=value pairs from .env into os.environ without overriding existing env vars."""
    search_dirs = []
    if base_dir:
        search_dirs.append(os.path.abspath(base_dir))
        search_dirs.append(os.path.abspath(os.path.join(base_dir, "..")))
    here = os.path.dirname(os.path.abspath(__file__))
    search_dirs.append(here)
    search_dirs.append(os.path.abspath(os.path.join(here, "..")))

    seen = set()
    for folder in search_dirs:
        env_path = os.path.join(folder, ".env")
        if env_path in seen or not os.path.isfile(env_path):
            continue
        seen.add(env_path)
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = val
        except Exception as err:
            print("⚠️ Warning reading .env file:", err)


def _get_pipeline_endpoint():
    raw_url = (os.environ.get("TURSO_DATABASE_URL") or "").strip()
    token = (os.environ.get("TURSO_AUTH_TOKEN") or "").strip()
    if not raw_url or not token:
        return None, None

    if raw_url.startswith("libsql://"):
        http_url = "https://" + raw_url[len("libsql://"):]
    elif raw_url.startswith("wss://"):
        http_url = "https://" + raw_url[len("wss://"):]
    elif raw_url.startswith("ws://"):
        http_url = "http://" + raw_url[len("ws://"):]
    else:
        http_url = raw_url

    endpoint = http_url.rstrip("/") + "/v2/pipeline"
    return endpoint, token


def is_turso_configured():
    endpoint, token = _get_pipeline_endpoint()
    return bool(endpoint and token)


def _encode_arg(val):
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    return {"type": "text", "value": str(val)}


def _decode_cell(cell):
    if not isinstance(cell, dict):
        return cell
    ctype = cell.get("type")
    if ctype == "null":
        return None
    if ctype == "integer":
        try:
            return int(cell.get("value"))
        except Exception:
            return cell.get("value")
    if ctype == "float":
        try:
            return float(cell.get("value"))
        except Exception:
            return cell.get("value")
    return cell.get("value")


def execute_pipeline(statements, timeout=20):
    """Execute one or more SQL statements against Turso v2/pipeline."""
    endpoint, token = _get_pipeline_endpoint()
    if not endpoint or not token:
        raise RuntimeError("Turso database credentials are not configured.")

    requests_list = []
    for sql, args in statements:
        stmt = {"sql": sql}
        if args:
            stmt["args"] = [_encode_arg(a) for a in args]
        requests_list.append({"type": "execute", "stmt": stmt})
    requests_list.append({"type": "close"})

    req = urllib.request.Request(
        endpoint,
        data=json.dumps({"requests": requests_list}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Turso HTTP {http_err.code}: {err_body}")

    results_out = []
    for item in payload.get("results", []):
        if item.get("type") == "error":
            err_msg = item.get("error", {}).get("message", "Unknown Turso SQL error")
            raise RuntimeError(f"Turso SQL error: {err_msg}")
        if item.get("type") == "ok":
            exec_res = item.get("response", {}).get("result")
            if exec_res is not None:
                cols = [c.get("name") for c in exec_res.get("cols", [])]
                rows = []
                for raw_row in exec_res.get("rows", []):
                    decoded = [_decode_cell(c) for c in raw_row]
                    rows.append(dict(zip(cols, decoded)))
                results_out.append(rows)
    return results_out


def execute_sql(sql, args=None, timeout=20):
    res = execute_pipeline([(sql, args or [])], timeout=timeout)
    return res[0] if res else []


def ensure_turso_schema():
    """Create Turso tables & indexes idempotently."""
    global _SCHEMA_READY
    if _SCHEMA_READY or not is_turso_configured():
        return _SCHEMA_READY

    with _INIT_LOCK:
        if _SCHEMA_READY:
            return True
        stmts = [
            (
                """
                CREATE TABLE IF NOT EXISTS institute_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    inst_id TEXT NOT NULL,
                    exam TEXT NOT NULL,
                    roll TEXT,
                    reg TEXT,
                    vid TEXT,
                    status TEXT DEFAULT 'DRAFT',
                    hide_notice INTEGER DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT
                )
                """,
                [],
            ),
            ("CREATE INDEX IF NOT EXISTS idx_inst_res_inst_exam ON institute_results (inst_id, exam)", []),
            ("CREATE INDEX IF NOT EXISTS idx_inst_res_vid ON institute_results (vid)", []),
            ("CREATE INDEX IF NOT EXISTS idx_inst_res_roll ON institute_results (roll)", []),
            ("CREATE INDEX IF NOT EXISTS idx_inst_res_reg ON institute_results (reg)", []),
            (
                """
                CREATE TABLE IF NOT EXISTS institute_settings (
                    inst_id TEXT PRIMARY KEY,
                    logo TEXT,
                    signature TEXT,
                    payload_json TEXT,
                    updated_at TEXT
                )
                """,
                [],
            ),
            (
                """
                CREATE TABLE IF NOT EXISTS turso_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """,
                [],
            ),
        ]
        execute_pipeline(stmts)
        _SCHEMA_READY = True
        return True


def migrate_mongo_to_turso_if_needed(institutes_col=None, results_col=None):
    """One-time safe copy of existing MongoDB results & institute logos/signatures into Turso."""
    global _MIGRATION_CHECKED
    if _MIGRATION_CHECKED or not is_turso_configured():
        return

    ensure_turso_schema()
    with _INIT_LOCK:
        if _MIGRATION_CHECKED:
            return
        meta_rows = execute_sql("SELECT value FROM turso_meta WHERE key = ?", ["migrated_from_mongo_v1"])
        if meta_rows and meta_rows[0].get("value") == "1":
            _MIGRATION_CHECKED = True
            return

        # 1. Migrate results if Turso institute_results is currently empty
        count_rows = execute_sql("SELECT COUNT(*) AS cnt FROM institute_results")
        turso_res_count = int(count_rows[0].get("cnt", 0)) if count_rows else 0
        if turso_res_count == 0 and results_col is not None:
            try:
                mongo_results = list(results_col.find({}, {"_id": 0}))
                if mongo_results:
                    _insert_results_batches(mongo_results)
                    print(f"✅ Migrated {len(mongo_results)} existing results from MongoDB to Turso.")
            except Exception as err:
                print("⚠️ Turso result migration warning:", err)

        # 2. Migrate institute logos & signatures if Turso institute_settings is empty
        sett_count_rows = execute_sql("SELECT COUNT(*) AS cnt FROM institute_settings")
        turso_sett_count = int(sett_count_rows[0].get("cnt", 0)) if sett_count_rows else 0
        if turso_sett_count == 0 and institutes_col is not None:
            try:
                mongo_insts = list(institutes_col.find({}, {"_id": 0, "id": 1, "logo": 1, "signature": 1}))
                now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
                stmts = []
                for inst in mongo_insts:
                    inst_id = str(inst.get("id") or "").strip()
                    if not inst_id:
                        continue
                    logo = inst.get("logo")
                    signature = inst.get("signature")
                    if logo or signature:
                        stmts.append((
                            """
                            INSERT INTO institute_settings (inst_id, logo, signature, payload_json, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(inst_id) DO UPDATE SET
                                logo = COALESCE(excluded.logo, institute_settings.logo),
                                signature = COALESCE(excluded.signature, institute_settings.signature),
                                updated_at = excluded.updated_at
                            """,
                            [inst_id, logo, signature, json.dumps({}), now_str],
                        ))
                if stmts:
                    for i in range(0, len(stmts), 25):
                        execute_pipeline(stmts[i:i + 25])
                    print(f"✅ Migrated {len(stmts)} institute settings from MongoDB to Turso.")
            except Exception as err:
                print("⚠️ Turso institute settings migration warning:", err)

        execute_sql(
            """
            INSERT INTO turso_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            ["migrated_from_mongo_v1", "1"],
        )
        _MIGRATION_CHECKED = True


def _insert_results_batches(results_list):
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    stmts = []
    for item in results_list:
        if not isinstance(item, dict):
            continue
        clean = {k: v for k, v in item.items() if k != "_id"}
        stmts.append((
            """
            INSERT INTO institute_results (inst_id, exam, roll, reg, vid, status, hide_notice, payload_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                str(clean.get("instId") or ""),
                str(clean.get("exam") or ""),
                str(clean.get("roll") or ""),
                str(clean.get("reg") or ""),
                str(clean.get("vid") or ""),
                str(clean.get("status") or "DRAFT"),
                1 if clean.get("hideNotice") else 0,
                json.dumps(clean),
                now_str,
            ],
        ))
    # Keep batch sizes modest for records that may include base64 student photos
    for i in range(0, len(stmts), 20):
        execute_pipeline(stmts[i:i + 20], timeout=30)


def get_all_results(results_col=None, institutes_col=None):
    """Fetch all institute results from Turso (falling back to MongoDB only if Turso is unconfigured)."""
    if not is_turso_configured():
        return list(results_col.find({}, {"_id": 0})) if results_col is not None else []

    migrate_mongo_to_turso_if_needed(institutes_col=institutes_col, results_col=results_col)
    rows = execute_sql("SELECT payload_json FROM institute_results ORDER BY id ASC", timeout=30)
    parsed = []
    for row in rows:
        raw = row.get("payload_json")
        if raw:
            try:
                parsed.append(json.loads(raw))
            except Exception:
                pass
    return parsed


def replace_all_results(results_list, results_col=None):
    """Replace all institute results in Turso (used by Upload Result, Manage Drafts, Delete Exam)."""
    if not is_turso_configured():
        if results_col is not None:
            results_col.delete_many({})
            clean_list = [{k: v for k, v in r.items() if k != "_id"} for r in (results_list or []) if isinstance(r, dict)]
            if clean_list:
                results_col.insert_many(clean_list)
        return

    ensure_turso_schema()
    global _MIGRATION_CHECKED
    _MIGRATION_CHECKED = True

    execute_pipeline([
        ("DELETE FROM institute_results", []),
        (
            "INSERT INTO turso_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ["migrated_from_mongo_v1", "1"],
        ),
    ])
    if results_list:
        _insert_results_batches(results_list)


def update_exam_notice_visibility(inst_id, exam, hide_notice, results_col=None):
    """Update hideNotice and enforce PUBLISHED status for a specific institute exam."""
    if not is_turso_configured():
        if results_col is not None:
            results_col.update_many(
                {"instId": inst_id, "exam": exam},
                {"$set": {"hideNotice": bool(hide_notice), "status": "PUBLISHED"}},
            )
        return

    ensure_turso_schema()
    rows = execute_sql(
        "SELECT id, payload_json FROM institute_results WHERE inst_id = ? AND exam = ?",
        [inst_id, exam],
    )
    if not rows:
        return
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    stmts = []
    for row in rows:
        try:
            doc = json.loads(row.get("payload_json") or "{}")
        except Exception:
            doc = {}
        doc["hideNotice"] = bool(hide_notice)
        doc["status"] = "PUBLISHED"
        stmts.append((
            "UPDATE institute_results SET hide_notice = ?, status = 'PUBLISHED', payload_json = ?, updated_at = ? WHERE id = ?",
            [1 if hide_notice else 0, json.dumps(doc), now_str, row["id"]],
        ))
    for i in range(0, len(stmts), 25):
        execute_pipeline(stmts[i:i + 25])


def heal_hidden_drafts_to_published(results_col=None):
    """Startup self-healing: ensure records with hideNotice=True are marked PUBLISHED."""
    if not is_turso_configured():
        if results_col is not None:
            results_col.update_many({"hideNotice": True, "status": "DRAFT"}, {"$set": {"status": "PUBLISHED"}})
        return

    ensure_turso_schema()
    rows = execute_sql("SELECT id, payload_json FROM institute_results WHERE hide_notice = 1 AND status = 'DRAFT'")
    if not rows:
        return
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    stmts = []
    for row in rows:
        try:
            doc = json.loads(row.get("payload_json") or "{}")
        except Exception:
            doc = {}
        doc["status"] = "PUBLISHED"
        stmts.append((
            "UPDATE institute_results SET status = 'PUBLISHED', payload_json = ?, updated_at = ? WHERE id = ?",
            [json.dumps(doc), now_str, row["id"]],
        ))
    for i in range(0, len(stmts), 25):
        execute_pipeline(stmts[i:i + 25])


def find_result_by_query(clean_query, results_col=None, institutes_col=None):
    """Look up a single result by VID, Roll Number, or Registration Number (case-insensitive)."""
    if not clean_query:
        return None
    if not is_turso_configured():
        return None

    migrate_mongo_to_turso_if_needed(institutes_col=institutes_col, results_col=results_col)
    q_lower = str(clean_query).strip().lower()
    rows = execute_sql(
        """
        SELECT payload_json FROM institute_results
        WHERE LOWER(vid) = ? OR LOWER(roll) = ? OR LOWER(reg) = ?
        LIMIT 1
        """,
        [q_lower, q_lower, q_lower],
    )
    if not rows:
        return None
    try:
        return json.loads(rows[0].get("payload_json") or "{}")
    except Exception:
        return None


def get_all_institute_settings(institutes_col=None, results_col=None):
    """Return map of inst_id -> {logo, signature, ...} stored in Turso."""
    if not is_turso_configured():
        return {}

    migrate_mongo_to_turso_if_needed(institutes_col=institutes_col, results_col=results_col)
    rows = execute_sql("SELECT inst_id, logo, signature, payload_json FROM institute_settings")
    out = {}
    for row in rows:
        inst_id = row.get("inst_id")
        if not inst_id:
            continue
        entry = {}
        if row.get("payload_json"):
            try:
                parsed = json.loads(row["payload_json"])
                if isinstance(parsed, dict):
                    entry.update(parsed)
            except Exception:
                pass
        entry["logo"] = row.get("logo")
        entry["signature"] = row.get("signature")
        out[inst_id] = entry
    return out


def get_institute_settings(inst_id, institutes_col=None, results_col=None):
    if not inst_id or not is_turso_configured():
        return None
    migrate_mongo_to_turso_if_needed(institutes_col=institutes_col, results_col=results_col)
    rows = execute_sql(
        "SELECT inst_id, logo, signature, payload_json FROM institute_settings WHERE inst_id = ? LIMIT 1",
        [str(inst_id).strip()],
    )
    if not rows:
        return None
    row = rows[0]
    entry = {"inst_id": row["inst_id"], "logo": row.get("logo"), "signature": row.get("signature")}
    if row.get("payload_json"):
        try:
            parsed = json.loads(row["payload_json"])
            if isinstance(parsed, dict):
                entry.update(parsed)
        except Exception:
            pass
    return entry


def upsert_institute_settings(inst_id, logo=None, signature=None, remove_logo=False, remove_signature=False, extra_payload=None):
    """Save or update an institute's logo, signature, and settings inside Turso."""
    if not inst_id or not is_turso_configured():
        return False

    ensure_turso_schema()
    clean_id = str(inst_id).strip()
    existing = get_institute_settings(clean_id) or {}

    new_logo = None if remove_logo else (logo if logo is not None else existing.get("logo"))
    new_sig = None if remove_signature else (signature if signature is not None else existing.get("signature"))

    merged_extra = {}
    for k, v in existing.items():
        if k not in ("inst_id", "logo", "signature"):
            merged_extra[k] = v
    if isinstance(extra_payload, dict):
        for k, v in extra_payload.items():
            if k not in ("inst_id", "logo", "signature"):
                merged_extra[k] = v

    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    execute_sql(
        """
        INSERT INTO institute_settings (inst_id, logo, signature, payload_json, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(inst_id) DO UPDATE SET
            logo = excluded.logo,
            signature = excluded.signature,
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """,
        [clean_id, new_logo, new_sig, json.dumps(merged_extra), now_str],
    )
    return True


def merge_institute_settings_list(institutes_list, institutes_col=None, results_col=None):
    """Merge Turso institute_settings (logo, signature, etc.) onto institute objects from MongoDB."""
    if not institutes_list or not is_turso_configured():
        return institutes_list
    try:
        settings_map = get_all_institute_settings(institutes_col=institutes_col, results_col=results_col)
    except Exception as err:
        print("⚠️ Turso institute settings merge warning:", err)
        return institutes_list

    for inst in institutes_list:
        if not isinstance(inst, dict):
            continue
        inst_id = inst.get("id")
        if inst_id and inst_id in settings_map:
            s = settings_map[inst_id]
            inst["logo"] = s.get("logo")
            inst["signature"] = s.get("signature")
            for k, v in s.items():
                if k not in ("logo", "signature", "inst_id"):
                    inst[k] = v
    return institutes_list
