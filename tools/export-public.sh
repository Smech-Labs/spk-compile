#!/bin/bash
# Export ONE squashed release commit from this (internal, GitLab) tree to a
# clone of the public GitHub repo, without the internal history.
#
#   tools/export-public.sh --github ~/src/spk-compile [--date 2026-11-30T12:00:00+02:00]
#                          [--title "SmechOS RC4"] [--notes notes.md] [--commit] [--push]
#
# Default is a dry run: it syncs the tracked files (minus .public-exclude) into
# the GitHub clone's working tree and shows the result, then stops. --commit
# makes the single commit (author/committer Smech, both dates = --date, two
# Claude co-author lines); --push also pushes it to origin/main.
set -euo pipefail
SRC=$(cd "$(dirname "$0")/.." && pwd)
GH="" DATE="2026-11-30T12:00:00+02:00" TITLE="SmechOS RC4" NOTES="" MODE=dry-run
while [ $# -gt 0 ]; do
  case "$1" in
    --github) GH=$2; shift 2;;   --date) DATE=$2; shift 2;;
    --title) TITLE=$2; shift 2;; --notes) NOTES=$2; shift 2;;
    --commit) MODE=commit; shift;; --push) MODE=push; shift;;
    *) echo "unknown option: $1" >&2; exit 2;;
  esac
done
[ -n "$GH" ] && [ -d "$GH/.git" ] || { echo "--github must point at a clone of the public repo" >&2; exit 2; }
[ -z "$(git -C "$SRC" status --porcelain)" ] || { echo "internal tree has uncommitted changes; commit first" >&2; exit 1; }
[ -z "$(git -C "$GH" status --porcelain)" ] || { echo "GitHub clone is not clean" >&2; exit 1; }

# Only committed files, so build output, out/ and stray files never leak.
STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
git -C "$SRC" archive HEAD | tar -x -C "$STAGE"
# Excluded paths are neither copied nor deleted on the GitHub side.
rsync -a --delete --exclude=.git --exclude-from="$SRC/.public-exclude" "$STAGE"/ "$GH"/

# Refuse to publish private details (relay host/IP, tokens, private repo, ...).
PAT='server\.smech\.xyz|2\.28\.38\.91|glpat-|gldt-|BEGIN OPENSSH PRIVATE KEY|smech-labs-private|smech-cr-deploy|2014\.stefanandreiionut'
if grep -rIlE "$PAT" --exclude-dir=.git "$GH" >/dev/null; then
  echo "ABORT: private pattern found in the export:" >&2
  grep -rIlE "$PAT" --exclude-dir=.git "$GH" >&2
  git -C "$GH" checkout -- . && git -C "$GH" clean -fdq
  exit 1
fi

git -C "$GH" add -A
echo "== export of $(git -C "$SRC" rev-parse --short HEAD) into $GH:"
git -C "$GH" diff --cached --stat | tail -5
[ "$MODE" = dry-run ] && { echo "(dry run: changes are staged in $GH, nothing committed; 'git -C $GH reset --hard' to discard)"; exit 0; }

MSG=$(mktemp)
{ echo "$TITLE"; echo
  if [ -n "$NOTES" ]; then cat "$NOTES"; echo; fi
  echo "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
  echo "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"; } > "$MSG"
GIT_AUTHOR_NAME="Smech" GIT_AUTHOR_EMAIL="smech@smech.xyz" GIT_AUTHOR_DATE="$DATE" \
GIT_COMMITTER_NAME="Smech" GIT_COMMITTER_EMAIL="smech@smech.xyz" GIT_COMMITTER_DATE="$DATE" \
  git -C "$GH" commit -q -F "$MSG"
rm -f "$MSG"
git -C "$GH" log -1 --format='%h %an <%ae> %ad%n%B' --date=iso
[ "$MODE" = push ] && git -C "$GH" push origin HEAD:main
exit 0
