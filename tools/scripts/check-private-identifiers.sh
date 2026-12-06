#!/bin/sh
# Fail when a tracked file, or a tracked file's name, holds something that should stay private.
#
# Usage: sh scripts/check-private-identifiers.sh [CHECKOUT [REVISION]]
#
# Without REVISION the tracked files in the working tree are checked; with one, that commit's tree
# (use the commit you are about to publish).
#
# Generic checks, built in: home folders with a real-looking account name, checkout paths on a
# drive letter, tailnet host names that are not documentation examples, e-mail addresses other than
# hello@hearwire.com and example domains, private key and token shapes, default Windows computer
# names, Apple team and bundle identifiers that are not the documented ones, and backup or log files.
#
# Your own words (computer, account, device and folder names) never belong in this repository.
# They are read at run time from the file named by HEARWIRE_PRIVATE_PATTERNS, else from
# ~/.config/hearwire/private-identifiers.txt when it exists: one extended regular expression per
# line, blank lines and lines starting with "#" ignored, matched without regard to case and without
# word boundaries against file contents and file names.
#
# tools/scripts/private-identifiers-allow.txt lists legitimate hits, one "PATH REGEX" pair per line: the
# hit is ignored when it is in PATH and its flagged text matches REGEX (case is ignored).
# Exit status: 0 clean, 1 something found, 2 the check could not run.
set -u
LC_ALL=C
export LC_ALL

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 2
repo=${1:-$here/../..}
rev=${2:-}
cd -- "$repo" 2>/dev/null || { echo "Cannot enter $repo" >&2; exit 2; }
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || { echo "Not a git checkout: $repo" >&2; exit 2; }
if [ -n "$rev" ]; then
    git rev-parse --verify --quiet "$rev^{tree}" >/dev/null || { echo "Unknown revision: $rev" >&2; exit 2; }
fi
allow=tools/scripts/private-identifiers-allow.txt

work=$(mktemp -d 2>/dev/null) || { echo "Cannot create a temporary folder" >&2; exit 2; }
trap 'rm -rf "$work"' EXIT
trap 'exit 2' HUP INT TERM

if [ -n "$rev" ]; then
    git -c core.quotePath=false ls-tree -r --name-only "$rev" > "$work/names" || exit 2
    git show "$rev:$allow" > "$work/allow" 2>/dev/null || : > "$work/allow"
else
    git -c core.quotePath=false ls-files > "$work/names" || exit 2
    if [ -f "$allow" ]; then cp "$allow" "$work/allow" || exit 2; else : > "$work/allow"; fi
fi
: > "$work/hits"

# The owner's own patterns, from outside the repository.
owner=
if [ -n "${HEARWIRE_PRIVATE_PATTERNS:-}" ]; then
    owner=$HEARWIRE_PRIVATE_PATTERNS
    [ -f "$owner" ] && [ -r "$owner" ] || { echo "Cannot read HEARWIRE_PRIVATE_PATTERNS file: $owner" >&2; exit 2; }
elif [ -n "${HOME:-}" ] && [ -f "$HOME/.config/hearwire/private-identifiers.txt" ]; then
    owner=$HOME/.config/hearwire/private-identifiers.txt
fi
if [ -n "$owner" ]; then
    tr -d '\r' < "$owner" | sed 's/[[:space:]]*$//' | grep -v -E '^[[:space:]]*(#|$)' > "$work/owner"
    [ "$?" -le 1 ] || { echo "Cannot read $owner" >&2; exit 2; }
    if [ ! -s "$work/owner" ]; then
        echo "The private pattern file $owner has no patterns: running the generic checks only."
        owner=
    fi
else
    echo "No private pattern file (HEARWIRE_PRIVATE_PATTERNS or ~/.config/hearwire/private-identifiers.txt): running the generic checks only."
fi

# scan LABEL MODE PATTERNS EXCLUDE
#   MODE: "i" ignore case, "s" case-sensitive; add "n" to check file names only, or "b" to read
#   binary files too (the generic shapes are short enough to match random bytes, so they skip them).
#   EXCLUDE: an extended regex; a hit whose flagged text (lower-cased) matches it is not reported.
scan() {
    label=$1 mode=$2 patterns=$3 exclude=$4
    : > "$work/raw"
    case $mode in *i*) icase=-i ;; *) icase= ;; esac
    case $mode in *b*) text=-a ;; *) text=-I ;; esac
    case $mode in
        *n*) ;;
        *)
            if [ -n "$rev" ]; then
                git grep -n -o $text -E $icase -f "$patterns" "$rev" -- . > "$work/grep"
            else
                git grep -n -o $text -E $icase -f "$patterns" -- . > "$work/grep"
            fi
            status=$?
            [ "$status" -le 1 ] || { echo "git grep failed ($status)" >&2; exit 2; }
            HW_PREFIX=${rev:+$rev:} awk '{
                p = ENVIRON["HW_PREFIX"]
                if (p != "" && substr($0, 1, length(p)) == p) $0 = substr($0, length(p) + 1)
                print
            }' "$work/grep" >> "$work/raw"
            ;;
    esac
    grep -E $icase -f "$patterns" "$work/names" > "$work/named"
    status=$?
    [ "$status" -le 1 ] || { echo "grep failed ($status)" >&2; exit 2; }
    while IFS= read -r name; do
        printf '%s\n' "$name" | grep -o -E $icase -f "$patterns" | while IFS= read -r found; do
            printf '%s:(file name):%s\n' "$name" "$found"
        done
    done < "$work/named" >> "$work/raw"
    HW_LABEL=$label HW_EXCLUDE=$exclude HW_ALLOW=$work/allow awk '
        BEGIN {
            label = ENVIRON["HW_LABEL"]; exclude = tolower(ENVIRON["HW_EXCLUDE"]); file = ENVIRON["HW_ALLOW"]
            while ((getline line < file) > 0) {
                sub(/\r$/, "", line); sub(/^[ \t]+/, "", line)
                if (line == "" || substr(line, 1, 1) == "#") continue
                split(line, part, /[ \t]+/)
                rest = substr(line, length(part[1]) + 1); sub(/^[ \t]+/, "", rest); sub(/[ \t]+$/, "", rest)
                n++; path[n] = part[1]; text[n] = tolower(rest)
            }
        }
        {
            i = index($0, ":"); where = substr($0, i + 1); file = substr($0, 1, i - 1)
            j = index(where, ":"); found = substr(where, j + 1); where = substr(where, 1, j - 1)
            low = tolower(found)
            if (exclude != "" && low ~ exclude) next
            for (k = 1; k <= n; k++) if (path[k] == file && (text[k] == "" || low ~ text[k])) next
            if ((file, where, found) in seen) next
            seen[file, where, found] = 1
            printf "%s:%s: %s: %s\n", file, where, label, found
        }' "$work/raw" >> "$work/hits"
}

pattern() { cat > "$work/$1"; }

pattern home <<'EOF'
(/users|/home|[a-z]:(\\|/)+users)(\\|/)+[^\\/"'`<>|:*? ]+
EOF
scan "home folder with an account name" i "$work/home" \
    '(users|home)(\\|/)+(me|you|a|b|x|a\$b|alice|bob|carol|dev|mac|some|someone|user|username|name|owner|example|runner|public|shared|default|guest|test)$'

pattern drive <<'EOF'
(^|[^a-z0-9\\])[d-z]:(\\|/)+[a-z0-9_.$-]+
(^|[^a-z0-9\\])[a-z]:(\\|/)+(hearwire[^\\/"' ]*|voice)([\\/"' ]|$)
EOF
scan "checkout path on a drive letter" i "$work/drive" ''

pattern tailnet <<'EOF'
[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net
EOF
scan "tailnet host name" i "$work/tailnet" \
    '(^|\.)(example|owner|tailnet|my-tailnet|someone-else|original-tailnet|new-tailnet|laptop-one|laptop-two|other|label|hub)\.ts\.net$'

pattern email <<'EOF'
[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+
EOF
scan "e-mail address" i "$work/email" \
    '^hello@hearwire\.com$|^git@github\.com$|@(.+\.)?(example|test|invalid|localhost)$|@[0-9.]+$|@example\.(com|net|org)$|@(.+\.)?(example|owner|tailnet|my-tailnet)\.ts\.net$'

pattern secret <<'EOF'
-----begin [a-z ]*private key-----
(ghp|gho|ghu|ghs|ghr)_[a-z0-9]{30,}
github_pat_[a-z0-9_]{30,}
sk-ant-[a-z0-9_-]{20,}
sk-[a-z0-9]{32,}
xox[abprs]-[a-z0-9-]{10,}
akia[0-9a-z]{16}
tskey-[a-z]+-[a-z0-9-]{10,}
aiza[0-9a-z_-]{35}
EOF
scan "private key or token" i "$work/secret" ''

pattern computer <<'EOF'
(DESKTOP|LAPTOP)-[A-Z0-9]{7}([^A-Za-z0-9]|$)
EOF
scan "default Windows computer name" s "$work/computer" ''

pattern team <<'EOF'
(DEVELOPMENT_TEAM|TeamIdentifier|[Tt]eam ?(ID|Id|id)|teamID|team_id)[^A-Za-z0-9]{1,6}[A-Z0-9]{10}([^A-Za-z0-9]|$)
EOF
scan "Apple team identifier" s "$work/team" ''

pattern bundle <<'EOF'
(^|[^a-z0-9_.])(com|io|dev|org)\.[a-z0-9-]+\.[a-z0-9-]+(\.[a-z0-9-]+)*
EOF
scan "bundle identifier" i "$work/bundle" '(com|io|dev|org)\.(hearwire|apple|example)\.'

pattern files <<'EOF'
\.(bak|log|orig|rej)$
\.log\.[0-9]+$
(^|/)\.ds_store$
EOF
scan "backup or log file" in "$work/files" ''

if [ -n "$owner" ]; then
    cp "$work/owner" "$work/own" || exit 2
    scan "word from the private pattern file" ib "$work/own" ''
fi

if [ -s "$work/hits" ]; then
    cat "$work/hits"
    echo "Private details found in tracked files or file names. Replace them with neutral names," >&2
    echo "or add a \"PATH REGEX\" line to $allow if the hit is legitimate." >&2
    exit 1
fi
echo "No private details found in tracked files or file names."
