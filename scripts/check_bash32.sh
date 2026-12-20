#!/bin/sh
# Bash 3.2 portability check. macOS ships bash 3.2 as /bin/bash, so every script a
# maintainer runs by hand must work there, not just parse.
#
#   make check-bash32     (runs this inside the pinned bash:3.2 image)
#
# 1. `bash -n` on every *.sh in the repo.
# 2. Runs deploy/terraform/bootstrap-state.sh under bash 3.2 with a stub `aws` on PATH.
#    `bash -n` alone is not enough: bash-4-only expansions such as ${var,,} are runtime
#    errors ("bad substitution"), not parse errors.
#
# POSIX sh on purpose: the bash:3.2 image is Alpine (busybox sh, no Python).
# No AWS calls: the stub answers every `aws` invocation.
set -eu

cd "$(dirname "$0")/.."

case "$(bash -c 'echo "$BASH_VERSION"')" in
  3.2.*) ;;
  *)
    echo "error: bash is $(bash -c 'echo "$BASH_VERSION"'), want 3.2; run 'make check-bash32'" >&2
    exit 2
    ;;
esac

failures=0
fail() {
  echo "FAIL: $*" >&2
  failures=$((failures + 1))
}

# 1. Syntax of every shell script (vendored and generated trees excluded).
scripts=$(find . -name '*.sh' \
  ! -path './.git/*' ! -path './.venv/*' ! -path '*/.terraform/*' ! -path '*/node_modules/*' | sort)
for f in $scripts; do
  if bash -n "$f"; then echo "ok   bash -n $f"; else fail "bash -n $f"; fi
done

# 2. Runtime: bootstrap-state.sh against a stub aws.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT INT TERM
mkdir "$tmp/bin"
cat >"$tmp/bin/aws" <<'STUB'
#!/bin/sh
echo "$*" >>"$FAKE_AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 000000000000 ;;
  "s3control get-public-access-block") printf '%s\n' "$FAKE_PAB" ;;
esac
exit 0
STUB
chmod +x "$tmp/bin/aws"

tab=$(printf '\t')

# run_bootstrap <case-name> <tab-separated read-back>; sets $status, writes $tmp/<case>.{out,err,log}
run_bootstrap() {
  : >"$tmp/$1.log"
  set +e
  PATH="$tmp/bin:$PATH" FAKE_AWS_LOG="$tmp/$1.log" FAKE_PAB="$2" \
    bash deploy/terraform/bootstrap-state.sh lab-state-example >"$tmp/$1.out" 2>"$tmp/$1.err"
  status=$?
  set -e
}

# Case: all four settings true -> exits 0, account work first, then the bucket work.
run_bootstrap all-true "True${tab}True${tab}True${tab}True"
if [ "$status" -ne 0 ]; then
  fail "all-true: exit $status: $(cat "$tmp/all-true.err")"
elif ! sed -n 1p "$tmp/all-true.log" | grep -q '^sts get-caller-identity' \
  || ! sed -n 2p "$tmp/all-true.log" | grep -q '^s3control put-public-access-block --account-id 000000000000' \
  || ! sed -n 3p "$tmp/all-true.log" | grep -q '^s3control get-public-access-block --account-id 000000000000' \
  || ! grep -q '^s3api put-bucket-policy' "$tmp/all-true.log"; then
  fail "all-true: unexpected aws calls: $(cat "$tmp/all-true.log")"
else
  echo "ok   bootstrap-state.sh all settings true"
fi

# expect_refusal <case-name> <read-back> <setting the error must name>
expect_refusal() {
  run_bootstrap "$1" "$2"
  if [ "$status" -eq 0 ]; then
    fail "$1: exited 0, want non-zero"
  elif ! grep -q "Block Public Access $3 is" "$tmp/$1.err"; then
    fail "$1: error does not name $3: $(cat "$tmp/$1.err")"
  elif grep -q '^s3api' "$tmp/$1.log"; then
    fail "$1: touched the bucket after a failed read-back"
  else
    echo "ok   bootstrap-state.sh refuses ($1)"
  fi
}

expect_refusal one-false "True${tab}True${tab}False${tab}True" BlockPublicPolicy
expect_refusal missing "True${tab}True" BlockPublicPolicy

# 3. Runtime: stream_model_to_s3.sh against a stub curl, which serves files from a folder,
#    and a stub aws, which keeps the bucket in a folder. busybox's sha256sum is the hasher.
mkdir "$tmp/stream" "$tmp/stream/bin" "$tmp/stream/served"
cat >"$tmp/stream/bin/curl" <<'STUB'
#!/bin/sh
for url; do :; done
cat "$FAKE_SERVED/${url##*/}" 2>/dev/null || exit 22
STUB
cat >"$tmp/stream/bin/aws" <<'STUB'
#!/bin/sh
echo "$*" >>"$FAKE_AWS_LOG"
key() { echo "$FAKE_S3/${1#s3://}"; }
case "$2" in
  cp) dst=$(key "$4"); mkdir -p "${dst%/*}"; if [ "$3" = - ]; then cat >"$dst"; else cat "$3" >"$dst"; fi ;;
  mv) dst=$(key "$4"); mkdir -p "${dst%/*}"; mv "$(key "$3")" "$dst" ;;
  rm) rm -f "$(key "$3")" ;;
  *) exit 1 ;;
esac
STUB
chmod +x "$tmp/stream/bin/curl" "$tmp/stream/bin/aws"
rev=0123abcd0123abcd0123abcd0123abcd0123abcd
printf '{"model_type": "fictional"}\n' >"$tmp/stream/served/config.json"
printf 'The quick brown fox' >"$tmp/stream/served/weights.bin"
{
  echo "# source: https://models.example.com/fictional/resolve/$rev"
  for f in config.json weights.bin; do
    echo "$(sha256sum "$tmp/stream/served/$f" | cut -d' ' -f1)  $f"
  done
} >"$tmp/stream/model.sha256"

# run_stream <case-name>; sets $status, writes $tmp/stream/<case>.{err,log} and the bucket <case>/
run_stream() {
  mkdir "$tmp/stream/$1"
  : >"$tmp/stream/$1.log"
  set +e
  PATH="$tmp/stream/bin:$PATH" FAKE_SERVED="$tmp/stream/served" FAKE_S3="$tmp/stream/$1" \
    FAKE_AWS_LOG="$tmp/stream/$1.log" TMPDIR="$tmp/stream" \
    bash scripts/stream_model_to_s3.sh "$tmp/stream/model.sha256" "s3://lab-weights-example/models/fictional/$rev" \
    >/dev/null 2>"$tmp/stream/$1.err"
  status=$?
  set -e
}

sed 1d "$tmp/stream/model.sha256" >"$tmp/stream/want-sums"
dest="$tmp/stream/good/lab-weights-example/models/fictional/$rev"
run_stream good
objects=$(cd "$tmp/stream/good" && find . -type f | sort | tr '\n' ' ')
want="./lab-weights-example/models/fictional/$rev/SHA256SUMS ./lab-weights-example/models/fictional/$rev/config.json ./lab-weights-example/models/fictional/$rev/weights.bin "
if [ "$status" -ne 0 ]; then
  fail "stream_model_to_s3.sh: exit $status: $(cat "$tmp/stream/good.err")"
elif [ "$objects" != "$want" ] \
  || ! cmp -s "$dest/weights.bin" "$tmp/stream/served/weights.bin" \
  || ! cmp -s "$dest/SHA256SUMS" "$tmp/stream/want-sums"; then
  fail "stream_model_to_s3.sh: wrong bucket contents: $objects"
else
  echo "ok   stream_model_to_s3.sh streams, checks and lists every file"
fi

printf 'The quick brown cat' >"$tmp/stream/served/weights.bin"
dest="$tmp/stream/bad/lab-weights-example/models/fictional/$rev"
run_stream bad
if [ "$status" -eq 0 ]; then
  fail "stream_model_to_s3.sh: a wrong download exited 0"
elif [ -e "$dest/weights.bin" ] || [ -e "$dest/SHA256SUMS" ] || [ -e "$dest.incoming/weights.bin" ]; then
  fail "stream_model_to_s3.sh: a wrong download was kept: $(find "$tmp/stream/bad" -type f)"
else
  echo "ok   stream_model_to_s3.sh keeps no wrong download"
fi

if [ "$failures" -ne 0 ]; then
  echo "$failures bash 3.2 check(s) failed" >&2
  exit 1
fi
echo "bash 3.2 checks passed"
