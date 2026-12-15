"""gawk behaviour corpus for agos-sandbox (docs/security/SANDBOX_GAWK.md).

Each case: (id, args, stdin, files). ``args`` is the gawk argv after the program name; ``files`` are written to the
working directory first. The expected stdout/exit of every case is in ``expected.json``, recorded from Debian's gawk
1:5.2.1 (what agos-sandbox shipped) and from the 5.4.2 build, so a difference between the two is a reviewed entry, never
a silent change. Keep cases deterministic: fixed TZ, fixed timestamps, no randomness, no network, LC_ALL=C.UTF-8.
"""

ARABIC = "مرحبا بالعالم\nAGOS جاهز\n"
CSV = 'name,qty,note\n"Smith, J",3,"said ""hi"""\nعلي,10,\n'
LOG = "2026-12-15 10:00:01 ERROR db timeout\n2026-12-15 10:00:02 INFO ok\n2026-12-15 10:00:03 ERROR disk full\n"

CASES = [
    # ---- core language and gawk extensions user code relies on ----
    ("print-fields", ["{print $2, NF}"], "a b c\nd e\n", {}),
    ("ofs-rebuild", ["BEGIN{OFS=\"-\"}{$1=$1; print}"], "a b  c\n", {}),
    ("gensub-backref", ['{print gensub(/([a-z]+)-([0-9]+)/, "\\\\2:\\\\1", "g")}'], "ab-12 cd-34\n", {}),
    ("gensub-nth", ['{print gensub(/o/, "0", 2)}'], "foo boo\n", {}),
    ("sub-gsub-amp", ['{gsub(/[aeiou]/, "<&>"); print}'], "banana\n", {}),
    ("match-array", ['{if (match($0, /([0-9]+)-([0-9]+)/, m)) print m[1], m[2], RSTART, RLENGTH}'], "x 10-20 y\n", {}),
    ("split-seps", ['{n=split($0, a, /[,;]/, s); for(i=1;i<=n;i++) printf "%s|%s ", a[i], s[i]; print ""}'],
     "a,b;c\n", {}),
    ("patsplit", ['{n=patsplit($0, a, /[0-9]+/); for(i=1;i<=n;i++) print a[i]}'], "a1b22c333\n", {}),
    ("fpat", ['BEGIN{FPAT="([^,]*)|(\\"[^\\"]+\\")"}{print NF; print $2}'], 'a,"b,c",d\n', {}),
    ("csv-mode", ["--csv", "{print NF \": \" $1 \" / \" $3}"], CSV, {}),
    ("asort", ['{a[NR]=$1} END{n=asort(a); for(i=1;i<=n;i++) print a[i]}'], "pear\napple\nfig\n", {}),
    ("asorti", ['{a[$1]=NR} END{n=asorti(a, b); for(i=1;i<=n;i++) print b[i]}'], "pear\napple\nfig\n", {}),
    ("sorted-in", ['BEGIN{PROCINFO["sorted_in"]="@val_num_desc"} {a[$1]=$2} END{for(k in a) print k, a[k]}'],
     "x 3\ny 10\nz 7\n", {}),
    ("length-array", ['{a[$0]} END{print length(a)}'], "a\nb\na\n", {}),
    ("strftime-utc", ['BEGIN{print strftime("%Y-%m-%d %H:%M:%S %a", 1765792800, 1)}'], "", {}),
    ("mktime", ['BEGIN{print mktime("2026 12 15 10 00 00", 1)}'], "", {}),
    ("systime-type", ['BEGIN{t=systime(); print (t > 1700000000) ? "ok" : "bad"}'], "", {}),
    ("bitwise", ['BEGIN{print and(12,10), or(12,10), xor(12,10), lshift(1,10), rshift(1024,3), (compl(0) > 0)}'],
     "", {}),
    ("strtonum", ['BEGIN{print strtonum("0x1F"), strtonum("017"), strtonum("12")}'], "", {}),
    ("printf-formats", ['BEGIN{printf "%5.2f|%-4s|%04d|%x|%e|%c\\n", 3.14159, "ab", 42, 255, 12345.678, 65}'],
     "", {}),
    ("int-math", ['BEGIN{print int(-3.7), 7%3, -7%3, 2^10, sqrt(16), exp(0), log(1)}'], "", {}),
    ("unary-plus-numeric", ['{x = +$1; print (x == 10) ? "num" : "str", typeof(x)}'], "10\n", {}),
    ("typeof", ['BEGIN{a[1]; print typeof(1), typeof("s"), typeof(a), typeof(u), typeof(/re/)}'], "", {}),
    ("beginfile-endfile", ['BEGINFILE{print "start", FILENAME} ENDFILE{print "end", FNR}', "f1.txt", "f2.txt"],
     "", {"f1.txt": "1\n2\n", "f2.txt": "3\n"}),
    ("include", ["-f", "main.awk"], "q\n", {"lib.awk": "function twice(x){return x x}\n",
                                           "main.awk": "@include \"lib.awk\"\n{print twice($0)}\n"}),
    ("getline-file", ['BEGIN{while((getline l < "d.txt") > 0) n++; print n}'], "", {"d.txt": "a\nb\nc\n"}),
    ("rs-regex", ['BEGIN{RS="[0-9]+"}{print NR": "$0" RT="RT}'], "a1b22c", {}),
    ("rs-paragraph", ['BEGIN{RS=""}{print NR": "NF}'], "a b\nc\n\n\nd\n", {}),
    ("ignorecase", ['BEGIN{IGNORECASE=1} /agos/{print "hit:" $0}'], "AGOS up\nother\n", {}),
    ("tolower-utf8", ['{print toupper($0), length($0)}'], "straße\n", {}),
    ("arabic-length-substr", ['{print length($1), substr($1, 1, 3)}'], ARABIC, {}),
    ("arabic-regex", ['/^مرحبا/{print "ar"} /جاهز$/{print "end"}'], ARABIC, {}),
    ("log-aggregate", ['$3=="ERROR"{c++; m=m $4 " "} END{print c, m}'], LOG, {}),
    ("exit-code", ['BEGIN{exit 3}'], "", {}),
    ("division-by-zero-runtime", ['{print 1/$1}'], "0\n", {}),
    ("intdiv0-parse-time", ['BEGIN{x=0; if (0) print 1/0; print "ok"}'], "", {}),
    # ---- extensions (@load), library files (@include from AWKPATH) and arbitrary precision (-M, MPFR) ----
    ("mpfr-bignum", ["-M", "BEGIN{print 2^100; printf \"%.30f\\n\", 1/3}"], "", {}),
    ("load-ordchr", ['@load "ordchr"; BEGIN{print ord("A"), chr(66)}'], "", {}),
    ("load-intdiv", ['@load "intdiv"; BEGIN{intdiv(17, 5, r); print r["quotient"], r["remainder"]}'], "", {}),
    ("load-readfile", ['@load "readfile"; BEGIN{print length(readfile("d.txt"))}'], "", {"d.txt": "abc\n"}),
    ("load-filefuncs", ['@load "filefuncs"; BEGIN{stat("d.txt", s); print s["size"], s["type"]}'], "",
     {"d.txt": "abcd\n"}),
    ("include-libjoin", ['@include "join"\nBEGIN{a[1]="x"; a[2]="y"; print join(a, 1, 2, "-")}'], "", {}),
    ("include-libround", ['@include "round"\nBEGIN{print round(2.5), round(3.5), round(-1.5)}'], "", {}),
    # ---- regular expressions (MinRX is the default matcher from 5.4.0) ----
    ("re-interval", ['{print ($0 ~ /^a{2,3}$/) ? "y" : "n"}'], "a\naa\naaa\naaaa\n", {}),
    ("re-classes", ['{gsub(/[[:digit:]]+/, "#"); gsub(/[[:space:]]+/, "_"); print}'], "a 12  b\t3\n", {}),
    ("re-alpha-utf8", ['{gsub(/[[:alpha:]]/, "x"); print}'], "ab1ç\n", {}),
    ("re-gnu-ops", ['{gsub(/\\y/, "|"); print}'], "foo bar\n", {}),
    ("re-word-angle", ['{gsub(/\\<b/, "B"); print}'], "bob abc bar\n", {}),
    ("re-s-w", ['{gsub(/\\s+/, " "); n=gsub(/\\w+/, "W"); print n, $0}'], "a  b\tc_1\n", {}),
    ("re-alternation-longest", ['{match($0, /a|ab|abc/); print RLENGTH}'], "abcd\n", {}),
    ("re-submatch-posix", ['{match($0, /(a|ab)(c|bcd)(d*)/, m); print m[1] "|" m[2] "|" m[3]}'], "abcd\n", {}),
    ("re-star-empty", ['{print gsub(/x*/, "-"), $0}'], "abc\n", {}),
    ("re-backslash-dot", ['{print ($0 ~ /^[0-9]+\\.[0-9]+$/) ? "dec" : "no"}'], "3.14\n3x14\n", {}),
    ("re-dynamic", ['BEGIN{r="^[A-Z]{3}-[0-9]+$"} {print ($0 ~ r)}'], "ABC-12\nAB-1\n", {}),
    ("re-bracket-special", ['{gsub(/[]^-]/, "."); print}'], "a]b^c-d\n", {}),
    ("re-anchor-gsub", ['{gsub(/^ +| +$/, ""); print "[" $0 "]"}'], "  pad  \n", {}),
    ("re-case-ignorecase-class", ['BEGIN{IGNORECASE=1} {print gsub(/[a-c]/, "")}'], "AbCd\n", {}),
    ("re-backref-in-pattern", ['{print ($0 ~ /(ab)\\1/) ? "y" : "n"}'], "abab\n", {}),
    ("re-plus-question", ['{print match($0, /colou?r+/), RLENGTH}'], "the colorrr\n", {}),
    ("re-newline-in-record", ['BEGIN{RS=""} {print gsub(/\\n/, "/")}'], "a\nb\nc\n", {}),
]
