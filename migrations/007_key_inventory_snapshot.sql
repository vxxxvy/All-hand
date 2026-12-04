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
-- - agos_scan_fingerprint(p_table) — in ONE statement (one MVCC snapshot: a STABLE function runs every query on the
--   calling statement's snapshot): the row count and a hash CHAIN over the rows ordered by key COLLATE "C":
--     h0 = hex(sha256('')); h(i) = hex(sha256( h(i-1) || hex(sha256(key)) || agos_row_digest(row) ))
--   computed row by row in constant memory (review F2: a string_agg over all rows hits Postgres' 1 GB datum limit
--   at ~8.4M rows and would make the window impossible to close; the chain has no size limit, only time).
--   Only the two inventoried tables are accepted (a fixed CASE, no dynamic SQL); any other name returns null.
-- The client recomputes the same aggregate from the (key, digest) pairs it read. Fingerprint before the read =
-- aggregate of the rows read = fingerprint after the read proves the rows read are exactly the table's committed
-- state at both instants (up to SHA-256 collisions): no row changed, appeared or disappeared in between in a way
-- the read could miss. Precisely: the SET of rows read equals the set at both instants; a row changed and then
-- restored byte-identically in between is not seen, which is harmless here (the state certified is the state). Anything else is an IncompleteRead (a blocker; no certificate, the migration writes nothing).
--
-- Prerequisites: 003 (telegram_state). 006 (run_effects) is optional: if run_effects does not exist yet, its row
-- digest function is not created (review F3) and the effects inventory fails closed with "no consistency
-- fingerprint" until 006 is applied AND this file is applied again (idempotent). That blocking is intended: a
-- closure certificate needs a proven read of every store that is enabled.
-- Additive only: two functions, no table or row is changed. Idempotent (create or replace). Security invoker: the
-- caller's own SELECT privilege on the table applies. EXECUTE for service_role only.
-- Rollback: 007_key_inventory_snapshot.down.sql (drops the functions; the inventory then fails closed with
-- "no consistency fingerprint", it never falls back to the count-only check).
-- DO NOT apply to production without the owner's explicit approval.

create or replace function public.agos_row_digest(t public.telegram_state) returns text
language sql stable security invoker set search_path = pg_catalog, public
as $$ select encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex') $$;

do $$
begin
  if to_regclass('public.run_effects') is not null then
    execute $f$
      create or replace function public.agos_row_digest(t public.run_effects) returns text
      language sql stable security invoker set search_path = pg_catalog, public
      as $b$ select encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex') $b$
    $f$;
  end if;
end
$$;

-- plpgsql: the body is not bound to the tables at creation (a missing run_effects fails at call time: an error the
-- client treats as "no proof"). Static SQL only, no EXECUTE: p_table selects one of two fixed queries.
create or replace function public.agos_scan_fingerprint(p_table text) returns jsonb
language plpgsql stable security invoker set search_path = pg_catalog, public
as $$
declare
  h text := encode(sha256(''::bytea), 'hex');
  n bigint := 0;
  r record;
begin
  if p_table = 'telegram_state' then
    for r in select t.key as k, public.agos_row_digest(t) as d from public.telegram_state t
             order by t.key collate "C" loop
      h := encode(sha256(convert_to(h || encode(sha256(convert_to(r.k, 'UTF8')), 'hex') || r.d, 'UTF8')), 'hex');
      n := n + 1;
    end loop;
  elsif p_table = 'run_effects' then
    for r in select t.key as k, public.agos_row_digest(t) as d from public.run_effects t
             order by t.key collate "C" loop
      h := encode(sha256(convert_to(h || encode(sha256(convert_to(r.k, 'UTF8')), 'hex') || r.d, 'UTF8')), 'hex');
      n := n + 1;
    end loop;
  else
    return null;
  end if;
  return jsonb_build_object('table', p_table, 'rows', n, 'snapshot', pg_current_snapshot()::text, 'digest', h);
end
$$;

revoke all on function public.agos_row_digest(public.telegram_state) from public;
revoke all on function public.agos_scan_fingerprint(text) from public;
do $$
declare r text;
declare fx boolean := to_regclass('public.run_effects') is not null;
begin
  if fx then
    execute 'revoke all on function public.agos_row_digest(public.run_effects) from public';
  end if;
  foreach r in array array['service_role', 'anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on function public.agos_row_digest(public.telegram_state) from %I', r);
      execute format('revoke all on function public.agos_scan_fingerprint(text) from %I', r);
      if fx then
        execute format('revoke all on function public.agos_row_digest(public.run_effects) from %I', r);
      end if;
    end if;
  end loop;
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant execute on function public.agos_row_digest(public.telegram_state) to service_role;
    grant execute on function public.agos_scan_fingerprint(text) to service_role;
    if fx then
      execute 'grant execute on function public.agos_row_digest(public.run_effects) to service_role';
    end if;
  end if;
end
$$;

notify pgrst, 'reload schema';
