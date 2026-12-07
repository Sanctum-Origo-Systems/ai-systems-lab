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

if [ "$failures" -ne 0 ]; then
  echo "$failures bash 3.2 check(s) failed" >&2
  exit 1
fi
echo "bash 3.2 checks passed"
