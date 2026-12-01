-- 003_telegram_state.sql — durable Telegram conversation state (app/tg_state.py).
-- Additive only: creates one new table and its indexes. No existing table or row is changed.
-- Idempotent: safe to run twice. Requires nothing from 001/002.
-- Rollback: 003_telegram_state.down.sql (drops only this table).
-- DO NOT apply to production without the owner's explicit approval.
--
-- Version compatibility
-- - New code, table missing (migration not applied yet): app/tg_state.py detects it and keeps the same state in a
--   SQLite file on the data volume; /health shows telegram_state.backend = "sqlite" with reason
--   "migration_003_not_applied". Apply this file, then restart the app: on its first successful Postgres check the
--   app copies every SQLite row (open questions, plans, watches, unprocessed updates, unsent messages) into this
--   table, verifies each key arrived, and only then renames the file to <file>.migrated-<time> (kept as evidence).
--   If the copy fails the app refuses to use either store (fails closed) instead of starting from an empty table.
-- - Old code, table present: the table is ignored.
--
-- Rows hold no secret: secrets go to the vault; owner answers, stored Telegram updates and queued messages are
-- AES-GCM ciphertext in `sealed` (erased once processed / sent).

create table if not exists public.telegram_state (
  key text primary key,                 -- e.g. upd:<bot>:<update_id>, pending:<chat>, ask:<qid>, plan:<run>
  kind text not null check (kind in ('update','pair','pending','ask','plan','clarify','watch','outbox')),
  owner text not null default '',       -- sha256 of the owner's client key ('' only for update dedupe tokens)
  chat_id bigint,
  run_id text,
  status text not null,
  payload jsonb not null default '{}'::jsonb,  -- non-secret metadata only
  sealed text,                          -- AES-256-GCM ciphertext of the owner's free-text answers
  rev text not null,                    -- changes on every write; conditional updates compare it
  attempts int not null default 0,      -- inbox / outbox: processing or send attempts so far
  next_at timestamptz,                  -- inbox / outbox: lease end or next retry time
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  expires_at timestamptz
);
create index if not exists telegram_state_kind_status on public.telegram_state (kind, status);
create index if not exists telegram_state_run on public.telegram_state (run_id);
create index if not exists telegram_state_owner_kind on public.telegram_state (owner, kind);
create index if not exists telegram_state_expires on public.telegram_state (expires_at);
create index if not exists telegram_state_due on public.telegram_state (kind, status, next_at);
alter table public.telegram_state enable row level security;
-- RLS is enabled with no policies, like public.runs and public.memories: only the service key (server side) can
-- read or write. Grants are explicit, not left to the database's defaults: the role PostgREST uses with the service
-- key (service_role, which bypasses RLS) gets exactly select/insert/update/delete -- everything it may have received
-- through default privileges (truncate, references, trigger, ...) is revoked first; the public roles get nothing.
-- PUBLIC is revoked too: a grant to PUBLIC is inherited by every role (anon, authenticated and service_role
-- included), so revoking only the named roles would leave whatever default privileges gave PUBLIC in place.
-- PUBLIC always exists; each named role is touched only if it exists, so the migration also applies on a plain
-- Postgres.
revoke all on table public.telegram_state from public;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant usage on schema public to service_role;
    revoke all on table public.telegram_state from service_role;
    grant select, insert, update, delete on public.telegram_state to service_role;
  end if;
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke all on public.telegram_state from anon;
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    revoke all on public.telegram_state from authenticated;
  end if;
end
$$;

-- PostgREST caches the schema: make the new table visible without restarting it.
notify pgrst, 'reload schema';
