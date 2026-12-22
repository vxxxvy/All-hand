#!/usr/bin/env bash
# Collation regression check of agos-pgvector against a recorded golden fact sheet (owner decision 2026-12-18,
# option 1; reference changed 2026-12-22).
#
#   sudo bash tests/integration/pg_collation_parity.sh [out_dir]
#   sudo UPDATE_GOLDEN=1 bash tests/integration/pg_collation_parity.sh   # re-record (a reviewed change)
#
# Why a golden file: production does not run the image this script used to compare with (5b07d56d); it runs
# b513c485 (Debian 12, glibc 2.36) and moves onto agos-pgvector itself by pg_dump/pg_restore (deploy/BACKUPS.md).
# Running an upstream image here would make it a direct use and keep its unfixed findings blocking
# (docs/security/VULN_POLICY.md 3a). The golden sheet tests/integration/pg_collation_golden.txt was recorded from
# agos-pgvector; any change of sorting, character classes, time zones or manifest hashes fails until re-recorded.
#
# The fact sheet is collected in a container with --network none:
#   - image id + repo digests; versions of every package that defines sorting, character classes or time zones
#   - sha256 of the compiled locale archive and of the glibc locale sources (en_US, iso14651_t1_common, i18n_ctype,
#     the UTF-8 charmap), `locale -a`, LANG, `locale -k LC_COLLATE` under en_US.utf8
#   - from a running server initialised exactly like production (docker-entrypoint, LANG=en_US.utf8):
#     server_version, datcollate/datctype/datlocprovider/datcollversion, pg_database_collation_actual_version,
#     the libc collations in pg_collation with their versions and actual versions
#   - sort probes, md5 of the ordered text: every Unicode scalar value (U+0001..U+10FFFF, no surrogates) as a
#     one-character string under the default collation and under "en_US.utf8"; upper()/lower() of each (LC_CTYPE);
#     a mixed corpus (case, accents, Arabic, digits, punctuation, spaces, the shapes of the round-trip tables);
#     the exact expression of deploy/backup-manifest.sql (string_agg(t::text ... order by t::text)) on tables
#     shaped like it_blob, it_requests and it_vectors with deterministic content.
# The sheet must equal the golden one line for line, except the image identity lines. Any other difference fails.
# Writes <out_dir>/parity_built.txt, parity.diff and parity_receipt.txt (+ .sha256).
set -euo pipefail
DOCKER="${DOCKER:-docker}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$(mkdir -p "${1:-/tmp/pg-parity}" && cd "${1:-/tmp/pg-parity}" && pwd)"
GOLDEN="$ROOT/tests/integration/pg_collation_golden.txt"
PG_BUILT=agos-pgvector:test
P=pg-parity
cleanup() { $DOCKER rm -f $P-built >/dev/null 2>&1 || true; }
trap cleanup EXIT

$DOCKER build --progress=plain --network host -t $PG_BUILT -f "$ROOT/deploy/pgvector/Dockerfile" "$ROOT/deploy/pgvector" \
  > "${TMPDIR:-/tmp}/agos-pgvector.build.log" 2>&1 || { tail -n 80 "${TMPDIR:-/tmp}/agos-pgvector.build.log" >&2; exit 1; }

PKGS="libc6 libc-bin locales libc-l10n libicu76 tzdata postgresql-17 postgresql-client-17 postgresql-common libpq5"
FILES="/usr/lib/locale/locale-archive /usr/share/i18n/locales/en_US /usr/share/i18n/locales/iso14651_t1_common /usr/share/i18n/locales/i18n_ctype /usr/share/i18n/locales/translit_combining /usr/share/i18n/charmaps/UTF-8.gz"

SQL=$(cat <<'SQL'
select 'pg server_version '||current_setting('server_version');
select 'pg server_encoding '||current_setting('server_encoding')||' lc_collate '||datcollate||' lc_ctype '||datctype||' provider '||datlocprovider::text||' datcollversion '||coalesce(datcollversion,'-')||' actual '||coalesce(pg_database_collation_actual_version(oid),'-') from pg_database where datname=current_database();
select 'pg template1 '||datcollate||' '||datctype||' '||datlocprovider::text||' '||coalesce(datcollversion,'-') from pg_database where datname='template1';
select 'pg libc collations '||count(*)||' md5 '||md5(string_agg(collname||'|'||coalesce(collcollate,'')||'|'||coalesce(collctype,'')||'|'||coalesce(collversion,'')||'|'||coalesce(pg_collation_actual_version(oid),''), E'\n' order by collname collate "C")) from pg_collation where collprovider='c';
select 'pg collation en_US.utf8 version '||coalesce(collversion,'-')||' actual '||coalesce(pg_collation_actual_version(oid),'-') from pg_collation where collname='en_US.utf8';
create temp table cp as select chr(g) as s from generate_series(1, 1114111) g where g not between 55296 and 57343;
select 'sort codepoints n='||count(*)||' default '||md5(string_agg(s, '' order by s)) from cp;
select 'sort codepoints en_US.utf8 '||md5(string_agg(s, '' order by s collate "en_US.utf8")) from cp;
select 'ctype upper '||md5(string_agg(upper(s), '' order by s collate "C"))||' lower '||md5(string_agg(lower(s), '' order by s collate "C"))||' initcap '||md5(string_agg(initcap(s||'x'), '' order by s collate "C")) from cp;
select 'ctype regex alpha '||count(*) filter (where s ~ '^[[:alpha:]]$')||' upper '||count(*) filter (where s ~ '^[[:upper:]]$')||' digit '||count(*) filter (where s ~ '^[[:digit:]]$')||' space '||count(*) filter (where s ~ '^[[:space:]]$')||' ilike '||count(*) filter (where s ilike 'a') from cp;
create temp table mixed as
  select x as s from unnest(array['a','A','b','B','á','Á','ä','å','æ','ß','ss','œ','ø','ı','İ','i','I','-a','a-','_a','.a',' a','a b','ab','a  b','Ab','aB','co-op','coop','co op','10','9','09','1.5','1,5','½','²','٣','٠','عربي','طلب 1','طلب 10','طلب 2','ـطلب','آ','أ','إ','ا','ء','ة','ه','ى','ي','ﻻ','é','e','E','ê','è','ë','ñ','n','ǆ','Ǆ','ǅ','ﬁ','fi','ㄱ','가','中','日本','😀','👍🏽','#','@','$','!','?','*','(',')','[a]','{a}','"a"','''a''','`a`','a\b','a/b','a|b','~','^','x'||chr(160)||'y','x'||chr(8203)||'y','x'||chr(173)||'y']) x
  union all select 'n' || g from generate_series(1, 3000) g
  union all select 'طلب ' || g from generate_series(1, 3000) g
  union all select md5(g::text) from generate_series(1, 3000) g
  union all select upper(md5(g::text)) from generate_series(1, 500) g;
select 'sort mixed n='||count(*)||' '||md5(string_agg(s, E'\n' order by s))||' desc '||md5(string_agg(s, E'\n' order by s desc)) from mixed;
select 'compare pairs '||md5(string_agg(case when a.s < b.s then '<' when a.s > b.s then '>' else '=' end, '' order by a.s collate "C", b.s collate "C")) from (select s from mixed order by s collate "C" limit 120) a, (select s from mixed order by s collate "C" limit 120) b;
create temp table t_blob as select g as id, decode(md5(g::text) || md5((g+1)::text), 'hex') as b from generate_series(1, 3000) g;
create temp table t_req as select g::bigint as id, jsonb_build_object('k', g, 'arabic', 'طلب ' || g) as body, timestamptz '2026-12-18 00:00:00+00' + g * interval '1 second' as at from generate_series(1, 4000) g;
create extension if not exists vector;
create temp table t_vec as select g as id, array[(g % 97) / 97.0, (g % 89) / 89.0, (g % 83) / 83.0]::vector(3) as emb, 'n' || g as note from generate_series(1, 2500) g;
select 'manifest-expr it_blob '||md5(string_agg(t::text, E'\n' order by t::text)) from t_blob t;
select 'manifest-expr it_requests '||md5(string_agg(t::text, E'\n' order by t::text)) from t_req t;
select 'manifest-expr it_vectors '||md5(string_agg(t::text, E'\n' order by t::text)) from t_vec t;
select 'btree index order '||md5(string_agg(s, E'\n' order by s)) from (select s from mixed order by s) q;
SQL
)

sheet() {  # sheet NAME IMAGE -> fact sheet on stdout
  local name=$1 img=$2 c=$P-$1
  echo "image $name ref $img"
  echo "image $name id $($DOCKER image inspect --format '{{.Id}}' "$img")"
  echo "image $name repodigests $($DOCKER image inspect --format '{{join .RepoDigests ","}}' "$img")"
  $DOCKER run --rm --network none --entrypoint sh "$img" -c "
    set -eu
    echo \"env LANG=\$LANG\"
    for p in $PKGS; do echo \"pkg \$p \$(dpkg-query -W -f='\${Version}' \$p 2>/dev/null || echo absent)\"; done
    for f in $FILES; do if [ -e \$f ]; then echo \"file \$(sha256sum \$f)\"; else echo \"file absent \$f\"; fi; done
    echo \"locale -a: \$(locale -a | sort | tr '\n' ' ')\"
    LC_ALL=en_US.utf8 locale -k LC_COLLATE | sed 's/^/LC_COLLATE /'
    LC_ALL=en_US.utf8 locale -k LC_CTYPE | grep -v '^ctype-map-names\|^charmap' | sed 's/^/LC_CTYPE /' | md5sum | sed 's/^/LC_CTYPE keywords md5 /'
    echo \"ldd \$(ldd --version | head -n 1)\"
  "
  $DOCKER rm -f "$c" >/dev/null 2>&1 || true
  $DOCKER run -d --name "$c" --network none -e POSTGRES_PASSWORD=fakepw -e POSTGRES_USER=agos_admin -e POSTGRES_DB=agos "$img" >/dev/null
  for _ in $(seq 90); do
    $DOCKER logs "$c" 2>&1 | grep -q 'init process complete' && $DOCKER exec "$c" pg_isready -q -U agos_admin && break; sleep 1
  done
  printf '%s\n' "$SQL" | $DOCKER exec -i "$c" psql -X -At -q -v ON_ERROR_STOP=1 -U agos_admin -d agos
  $DOCKER rm -f "$c" >/dev/null
}

sheet built "$PG_BUILT" > "$OUT/parity_built.txt"
if [ "${UPDATE_GOLDEN:-0}" = 1 ]; then
  { echo "# golden collation fact sheet of agos-pgvector (tests/integration/pg_collation_parity.sh, UPDATE_GOLDEN=1)"
    grep -v '^image ' "$OUT/parity_built.txt"; } > "$GOLDEN"
  echo "golden re-recorded: $GOLDEN ($(grep -vc '^#' "$GOLDEN") facts)"; exit 0
fi
grep -v '^#' "$GOLDEN" > "$OUT/.p"; grep -v '^image ' "$OUT/parity_built.txt" > "$OUT/.b"
R="$OUT/parity_receipt.txt"
{
  echo "# AGOS collation parity receipt at=$(date -u +%Y%m%dT%H%M%SZ) commit=${GITHUB_SHA:-$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)}"
  echo "## runner: $(uname -srm); docker $($DOCKER version --format '{{.Server.Version}}' 2>/dev/null)"
  echo "golden $(sha256sum "$GOLDEN" | cut -d' ' -f1) tests/integration/pg_collation_golden.txt"; grep '^image ' "$OUT/parity_built.txt"
  echo "## facts compared: $(wc -l < "$OUT/.p") (golden) vs $(wc -l < "$OUT/.b") (built)"
} > "$R"
rc=0
if diff -u "$OUT/.p" "$OUT/.b" > "$OUT/parity.diff"; then
  echo "RESULT OK identical ($(wc -l < "$OUT/.p") facts)" >> "$R"
else
  echo "RESULT FAILED $(sed 1,2d "$OUT/parity.diff" | grep -c '^[-+]') differing lines" >> "$R"; cat "$OUT/parity.diff" >> "$R"; rc=1
fi
# a sheet that lost its probes would compare equal to another empty one: require every probe on both sides
for k in 'pkg libc6 ' 'pkg locales ' 'file ' 'LC_COLLATE ' 'pg server_version ' 'pg collation en_US.utf8 ' 'sort codepoints n=' \
         'sort codepoints en_US.utf8 ' 'ctype upper ' 'sort mixed n=' 'compare pairs ' 'manifest-expr it_blob ' \
         'manifest-expr it_requests ' 'manifest-expr it_vectors '; do
  grep -qF "$k" "$OUT/.p" && grep -qF "$k" "$OUT/.b" || { echo "RESULT FAILED probe missing: $k" >> "$R"; rc=1; }
done
grep -q '^pg server_encoding UTF8 lc_collate en_US.utf8 lc_ctype en_US.utf8 provider c ' "$OUT/.p" \
  || { echo "RESULT FAILED golden database is not en_US.utf8/libc as expected" >> "$R"; rc=1; }
rm -f "$OUT/.p" "$OUT/.b"
(cd "$OUT" && sha256sum parity_receipt.txt parity_built.txt > parity_receipt.txt.sha256)
cat "$R"
exit $rc
