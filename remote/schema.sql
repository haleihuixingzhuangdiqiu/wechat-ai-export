PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=2000;
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
CREATE TABLE sources(
  account_id TEXT NOT NULL, chat_id TEXT NOT NULL, bound_root TEXT NOT NULL,
  anchor_svr TEXT, epoch TEXT, auth_state TEXT NOT NULL DEFAULT 'UNVERIFIED',
  baseline_s INTEGER, scan_hi_s INTEGER, gap_s INTEGER, cursor TEXT,
  paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1)),
  voice_fence INTEGER NOT NULL DEFAULT 0 CHECK(voice_fence IN (0,1)),
  away_until_ms INTEGER, away_scope TEXT,
  PRIMARY KEY(account_id,chat_id)
);
CREATE TABLE inbox(
  msg_id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  svr_id TEXT CHECK(svr_id IS NULL OR (svr_id GLOB '[1-9]*'
    AND svr_id NOT GLOB '*[^0-9]*')),
  shard TEXT CHECK(shard IS NULL OR length(shard)>0),
  local_id INTEGER CHECK(local_id BETWEEN 1 AND 4294967295),
  sort_seq TEXT NOT NULL, create_s INTEGER NOT NULL, msg_type INTEGER NOT NULL,
  sender_id TEXT NOT NULL, is_self INTEGER NOT NULL CHECK(is_self IN (0,1)),
  body_sha TEXT NOT NULL, body_ref TEXT, disposition TEXT NOT NULL,
  seen_ms INTEGER NOT NULL, merged_into INTEGER REFERENCES inbox(msg_id),
  FOREIGN KEY(account_id,chat_id) REFERENCES sources(account_id,chat_id),
  CHECK(svr_id IS NOT NULL OR (shard IS NOT NULL AND local_id IS NOT NULL)
    OR disposition IN ('OBSERVED','QUARANTINE','BASELINE','MERGED','SUSPECT','ECHO'))
);
CREATE UNIQUE INDEX inbox_svr ON inbox(account_id,chat_id,svr_id)
  WHERE svr_id IS NOT NULL;
CREATE UNIQUE INDEX inbox_local ON inbox(account_id,chat_id,shard,local_id)
  WHERE shard IS NOT NULL AND local_id IS NOT NULL;
CREATE INDEX inbox_window ON inbox(account_id,chat_id,create_s,local_id);
CREATE TABLE tasks(
  task_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  origin_msg INTEGER UNIQUE REFERENCES inbox(msg_id), mode TEXT NOT NULL
    CHECK(mode IN ('remote','desktop','away')),
  cwd TEXT NOT NULL, workspace TEXT NOT NULL, model TEXT NOT NULL,
  conversation_id TEXT UNIQUE, state TEXT NOT NULL, cancel_ms INTEGER,
  focus_until_ms INTEGER, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
  FOREIGN KEY(account_id,chat_id) REFERENCES sources(account_id,chat_id)
);
CREATE UNIQUE INDEX one_focus ON tasks(account_id,chat_id) WHERE focus_until_ms IS NOT NULL;
CREATE TABLE turns(
  turn_id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(task_id),
  seq INTEGER NOT NULL, input_msg INTEGER UNIQUE REFERENCES inbox(msg_id),
  callback_id TEXT UNIQUE REFERENCES decisions(decision_id),
  conversation_id TEXT, state TEXT NOT NULL, write_root TEXT,
  owner_epoch TEXT, pid INTEGER, pgid INTEGER, start_identity TEXT,
  started_ms INTEGER, deadline_ms INTEGER, exited_ms INTEGER, exit_code INTEGER,
  result_ref TEXT, UNIQUE(task_id,seq), UNIQUE(task_id,turn_id)
);
CREATE UNIQUE INDEX one_live_turn ON turns(task_id)
  WHERE state IN ('STARTING','RUNNING','STOPPING','UNCERTAIN');
CREATE UNIQUE INDEX one_writer ON turns(write_root)
  WHERE write_root IS NOT NULL AND state IN ('STARTING','RUNNING','STOPPING','UNCERTAIN');
CREATE TABLE decisions(
  decision_id TEXT PRIMARY KEY NOT NULL, request_id TEXT NOT NULL UNIQUE,
  task_id TEXT NOT NULL, turn_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK(version>0), question_ref TEXT NOT NULL,
  options_json TEXT NOT NULL, multiple INTEGER NOT NULL CHECK(multiple IN (0,1)),
  route TEXT NOT NULL CHECK(route IN ('SOCKET','HANDOFF','CALLBACK','HOLD')),
  state TEXT NOT NULL CHECK(state IN ('PENDING','ANSWERED','DELIVERING','CONSUMED',
    'EXPIRED','CANCELLED','REJECTED','UNCERTAIN')),
  wait_until_ms INTEGER, expires_ms INTEGER NOT NULL, handoff_ms INTEGER,
  answer_msg INTEGER UNIQUE REFERENCES inbox(msg_id), selected_json TEXT,
  delivery_id TEXT UNIQUE, consumed_ms INTEGER,
  FOREIGN KEY(task_id,turn_id) REFERENCES turns(task_id,turn_id),
  UNIQUE(turn_id,version)
);
CREATE TABLE outbox(
  out_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
  task_id TEXT REFERENCES tasks(task_id), turn_id TEXT REFERENCES turns(turn_id),
  decision_id TEXT REFERENCES decisions(decision_id), cause_msg INTEGER REFERENCES inbox(msg_id),
  logical_key TEXT NOT NULL, part INTEGER NOT NULL CHECK(part>0),
  kind TEXT NOT NULL, priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 3),
  depends_on TEXT REFERENCES outbox(out_id), marker TEXT NOT NULL UNIQUE,
  payload_ref TEXT NOT NULL, payload_sha TEXT NOT NULL, payload_bytes INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('PENDING','SENDING','ACCEPTED','RECONCILED',
    'UNKNOWN','BLOCKED','FAILED','CANCELLED')),
  created_ms INTEGER NOT NULL, due_ms INTEGER NOT NULL, accepted_ms INTEGER,
  echo_msg INTEGER UNIQUE REFERENCES inbox(msg_id), receipt_svr TEXT, error_code TEXT,
  FOREIGN KEY(account_id,chat_id) REFERENCES sources(account_id,chat_id),
  UNIQUE(account_id,chat_id,logical_key,part)
);
CREATE INDEX ready_out ON outbox(state,priority,due_ms,created_ms);
CREATE UNIQUE INDEX out_svr ON outbox(account_id,chat_id,receipt_svr)
  WHERE receipt_svr IS NOT NULL;
CREATE TABLE attempts(
  out_id TEXT NOT NULL REFERENCES outbox(out_id), attempt INTEGER NOT NULL,
  epoch TEXT NOT NULL, start_ms INTEGER NOT NULL, finish_ms INTEGER,
  outcome TEXT NOT NULL, retry_ms INTEGER, PRIMARY KEY(out_id,attempt)
);
CREATE TABLE leases(
  batch TEXT PRIMARY KEY NOT NULL, owner_epoch TEXT NOT NULL, kind TEXT NOT NULL,
  relative_path TEXT NOT NULL UNIQUE, out_id TEXT REFERENCES outbox(out_id),
  not_before_ms INTEGER NOT NULL, state TEXT NOT NULL
);
PRAGMA user_version=1;
COMMIT;
