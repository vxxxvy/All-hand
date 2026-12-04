-- 007_key_inventory_snapshot.sql — a consistency proof for the key inventory's paged PostgREST reads
-- (app/key_authority.py pgrest_scan, app/key_migration.py; PR #504 review round 3, HIGH).
--
-- Why: the inventory reads telegram_state and run_effects page by page (PostgREST db-max-rows caps every response).
-- Each page is its own statement and its own snapshot. Comparing row counts before and after does not prove that
-- the rows read form one consistent state: a row already read can be rewritten, or a row deleted while another is
-- inserted behind the cursor, without the count changing. A closure certificate built on such a read could say
-- "nothing depends on the legacy key" while something does.
--
-- What: two read-only SQL functions.
-- - agos_row_digest(<table row>) — a PostgREST computed field: sha256 (hex) of the whole row (to_jsonb), every
--   column, selected next to the columns of each page (select=key,...,agos_row_digest). The digest and the columns
--   come from the same row version (same statement).
-- - agos_scan_fingerprint(p_table) — in ONE statement (one MVCC snapshot): the row count and
--   sha256( concat over rows ordered by key COLLATE "C" of hex(sha256(key)) || agos_row_digest(row) ).
--   Only the two inventoried tables are accepted (a fixed CASE, no dynamic SQL); any other name returns null.
-- The client recomputes the same aggregate from the (key, digest) pairs it read. Fingerprint before the read =
-- aggregate of the rows read = fingerprint after the read proves the rows read are exactly the table's committed
-- state at both instants (up to SHA-256 collisions): no row changed, appeared or disappeared in between in a way
-- the read could miss. Anything else is an IncompleteRead (a blocker; no certificate, the migration writes nothing).
--
-- Additive only: two functions, no table or row is changed. Idempotent (create or replace). Security invoker: the
-- caller's own SELECT privilege on the table applies. EXECUTE for service_role only.
-- Rollback: 007_key_inventory_snapshot.down.sql (drops the functions; the inventory then fails closed with
-- "no consistency fingerprint", it never falls back to the count-only check).
-- DO NOT apply to production without the owner's explicit approval.

create or replace function public.agos_row_digest(t public.telegram_state) returns text
language sql stable security invoker set search_path = pg_catalog, public
as $$ select encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex') $$;

create or replace function public.agos_row_digest(t public.run_effects) returns text
language sql stable security invoker set search_path = pg_catalog, public
as $$ select encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex') $$;

create or replace function public.agos_scan_fingerprint(p_table text) returns jsonb
language sql stable security invoker set search_path = pg_catalog, public
as $$
  select case p_table
    when 'telegram_state' then (
      select jsonb_build_object('table', p_table, 'rows', count(*), 'snapshot', pg_current_snapshot()::text,
        'digest', encode(sha256(convert_to(coalesce(string_agg(
          encode(sha256(convert_to(t.key, 'UTF8')), 'hex') || public.agos_row_digest(t), ''
          order by t.key collate "C"), ''), 'UTF8')), 'hex'))
      from public.telegram_state t)
    when 'run_effects' then (
      select jsonb_build_object('table', p_table, 'rows', count(*), 'snapshot', pg_current_snapshot()::text,
        'digest', encode(sha256(convert_to(coalesce(string_agg(
          encode(sha256(convert_to(t.key, 'UTF8')), 'hex') || public.agos_row_digest(t), ''
          order by t.key collate "C"), ''), 'UTF8')), 'hex'))
      from public.run_effects t)
  end
$$;

revoke all on function public.agos_row_digest(public.telegram_state) from public;
revoke all on function public.agos_row_digest(public.run_effects) from public;
revoke all on function public.agos_scan_fingerprint(text) from public;
do $$
declare r text;
begin
  foreach r in array array['service_role', 'anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on function public.agos_row_digest(public.telegram_state) from %I', r);
      execute format('revoke all on function public.agos_row_digest(public.run_effects) from %I', r);
      execute format('revoke all on function public.agos_scan_fingerprint(text) from %I', r);
    end if;
  end loop;
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant execute on function public.agos_row_digest(public.telegram_state) to service_role;
    grant execute on function public.agos_row_digest(public.run_effects) to service_role;
    grant execute on function public.agos_scan_fingerprint(text) to service_role;
  end if;
end
$$;

notify pgrst, 'reload schema';
