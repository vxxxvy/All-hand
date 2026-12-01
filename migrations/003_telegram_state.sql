-- 003_telegram_state.sql — durable Telegram conversation state (app/tg_state.py).
-- Additive only: creates one new table and its indexes. No existing table or row is changed.
-- Idempotent: safe to run twice. Requires nothing from 001/002.
-- Rollback: 003_telegram_state.down.sql (drops only this table).
-- DO NOT apply to production without the owner's explicit approval.
--
-- Version compatibility
-- - New code, table missing (migration not applied yet): app/tg_state.py detects it and keeps the same state in a
--   SQLite file on the data volume; /health shows telegram_state.backend = "sqlite" with reason
--   "migration_003_not_applied". Apply this file, then restart the app, to move to Postgres (rows already in the
--   SQLite file are not copied: they are short-lived conversation pointers).
-- - Old code, table present: the table is ignored.
--
-- Rows hold no secret: secrets go to the vault; owner answers are AES-GCM ciphertext in `sealed`.

create table if not exists public.telegram_state (
  key text primary key,                 -- e.g. upd:<bot>:<update_id>, pending:<chat>, ask:<qid>, plan:<run>
  kind text not null check (kind in ('update','pair','pending','ask','plan','clarify','watch')),
  owner text not null default '',       -- sha256 of the owner's client key ('' only for update dedupe tokens)
  chat_id bigint,
  run_id text,
  status text not null,
  payload jsonb not null default '{}'::jsonb,  -- non-secret metadata only
  sealed text,                          -- AES-256-GCM ciphertext of the owner's free-text answers
  rev text not null,                    -- changes on every write; conditional updates compare it
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  expires_at timestamptz
);
create index if not exists telegram_state_kind_status on public.telegram_state (kind, status);
create index if not exists telegram_state_run on public.telegram_state (run_id);
create index if not exists telegram_state_owner_kind on public.telegram_state (owner, kind);
create index if not exists telegram_state_expires on public.telegram_state (expires_at);
alter table public.telegram_state enable row level security;
-- RLS is enabled with no policies, like public.runs and public.memories: only the service key (server side) can
-- read or write. Grants follow the database's existing defaults for the role PostgREST uses with that key.

-- PostgREST caches the schema: make the new table visible without restarting it.
notify pgrst, 'reload schema';
