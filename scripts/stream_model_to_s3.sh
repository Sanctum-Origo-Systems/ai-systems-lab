#!/usr/bin/env bash
# Copy a model's files at a pinned revision straight from its source to S3, and check every
# one against its SHA-256 on the way. Nothing is kept on this machine.
#
#   stream_model_to_s3.sh MANIFEST s3://BUCKET/PREFIX/REVISION
#
# MANIFEST is the list scripts/fetch_model.py reads: a "# source: <url>" line that names the
# pinned revision, then the files as sha256sum prints them. The destination must end in that
# revision, the folder the EC2 GPU server reads.
#
# Fails closed. Each file is uploaded to a staging key next to the destination,
# s3://BUCKET/PREFIX/REVISION.incoming/NAME, and moved to its final key only once its
# checksum is right. A file that doesn't match is deleted, and the script stops. SHA256SUMS,
# the same list fetch_model.py writes, goes up last, so the destination holds it only after
# every file it names has been checked.
#
# Needs curl, the AWS CLI with credentials for the bucket, and sha256sum or shasum. Each run
# uploads every file again. Runs under bash 3.2 (the macOS /bin/bash); CI checks that with
# scripts/check_bash32.sh.
set -euo pipefail
export LC_ALL=C

usage="usage: stream_model_to_s3.sh MANIFEST s3://BUCKET/PREFIX/REVISION"

log() {
  printf '%s\n' "$1" >&2
}

fail() {
  log "error: $1"
  exit 1
}

if [ "$#" -ne 2 ]; then
  log "$usage"
  exit 2
fi
manifest="$1"
dest="${2%/}"

# ---------------------------------------------------------------------------
# Everything is checked before the first download.
# ---------------------------------------------------------------------------

if command -v sha256sum >/dev/null 2>&1; then
  hasher=(sha256sum)
elif command -v shasum >/dev/null 2>&1; then
  hasher=(shasum -a 256)
else
  fail "neither sha256sum nor shasum is installed"
fi

# The same rules as scripts/fetch_model.py. Plain names only: a manifest must not be able to
# write outside the destination.
source_line='^# source: (https://[^[:space:]]+/([0-9a-f]{40}))$'
entry_line='^([0-9a-f]{64})  ([A-Za-z0-9_-][A-Za-z0-9._-]*)$'
dest_pattern='^s3://[a-z0-9][a-z0-9.-]*[a-z0-9]/.+/([0-9a-f]{40})$'

[ -f "$manifest" ] || fail "$manifest: no such file"

source_url=""
revision=""
sources=0
names=()
sums=()
number=0
while IFS= read -r line || [ -n "$line" ]; do
  number=$((number + 1))
  if [[ "$line" =~ $source_line ]]; then
    source_url="${BASH_REMATCH[1]}"
    revision="${BASH_REMATCH[2]}"
    sources=$((sources + 1))
  elif [[ "$line" =~ $entry_line ]]; then
    sum="${BASH_REMATCH[1]}"
    name="${BASH_REMATCH[2]}"
    [ "$name" != SHA256SUMS ] || fail "$manifest:$number: $name can't be listed here"
    i=0
    while [ "$i" -lt "${#names[@]}" ]; do
      [ "${names[$i]}" != "$name" ] || fail "$manifest:$number: $name can't be listed here"
      i=$((i + 1))
    done
    names[${#names[@]}]="$name"
    sums[${#sums[@]}]="$sum"
  else
    case "$line" in
      "" | "#") ;;
      "# source:"*) fail "$manifest:$number: malformed line" ;;
      "#"*) ;;
      *) fail "$manifest:$number: malformed line" ;;
    esac
  fi
done <"$manifest"

if [ "$sources" -ne 1 ] || [ "${#names[@]}" -eq 0 ]; then
  fail "$manifest: needs one '# source: https://.../<40-digit commit>' and files"
fi

[[ "$dest" =~ $dest_pattern ]] || fail "the destination must be s3://BUCKET/PREFIX/<40-digit revision>, not $dest"
[ "${BASH_REMATCH[1]}" = "$revision" ] \
  || fail "the destination ends in ${BASH_REMATCH[1]}, but $manifest pins $revision"

staging="$dest.incoming"

# ---------------------------------------------------------------------------
# One file at a time: curl -> tee -> aws s3 cp, with the checksum read off the tee.
# ---------------------------------------------------------------------------

work="$(mktemp -d "${TMPDIR:-/tmp}/stream-model.XXXXXX")" || fail "could not create a temporary folder"
pending=""
hash_pid=""

cleanup() {
  if [ -n "$hash_pid" ]; then
    kill "$hash_pid" 2>/dev/null || true
  fi
  if [ -n "$pending" ]; then
    aws s3 rm "$pending" --only-show-errors || log "could not delete $pending: delete it by hand"
  fi
  rm -f "$work/fifo" "$work/sum" "$work/SHA256SUMS"
  rmdir "$work" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkfifo "$work/fifo" || fail "could not create a pipe in $work"

i=0
while [ "$i" -lt "${#names[@]}" ]; do
  name="${names[$i]}"
  expected="${sums[$i]}"
  log "streaming   $name"

  "${hasher[@]}" <"$work/fifo" >"$work/sum" &
  hash_pid=$!
  pending="$staging/$name"
  copied=1
  curl -fsSL --proto =https --proto-redir =https --connect-timeout 60 \
    --speed-limit 1 --speed-time 60 "$source_url/$name" \
    | tee "$work/fifo" \
    | aws s3 cp - "$pending" --only-show-errors \
    || copied=0
  hashed=1
  wait "$hash_pid" || hashed=0
  hash_pid=""
  [ "$copied" -eq 1 ] || fail "$name: the copy to $pending failed"
  [ "$hashed" -eq 1 ] || fail "$name: the checksum could not be computed"

  got=""
  read -r got _ <"$work/sum" || true
  [ "$got" = "$expected" ] || fail "$name: the download doesn't match its checksum; nothing was kept under its name"

  aws s3 mv "$pending" "$dest/$name" --only-show-errors || fail "$name: could not move $pending to $dest/$name"
  pending=""
  printf 'ok          %s\n' "$name"
  i=$((i + 1))
done

i=0
: >"$work/SHA256SUMS"
while [ "$i" -lt "${#names[@]}" ]; do
  printf '%s  %s\n' "${sums[$i]}" "${names[$i]}" >>"$work/SHA256SUMS"
  i=$((i + 1))
done
aws s3 cp "$work/SHA256SUMS" "$dest/SHA256SUMS" --only-show-errors || fail "could not upload $dest/SHA256SUMS"

printf '%s files in %s match %s\n' "${#names[@]}" "$dest" "${manifest##*/}"
