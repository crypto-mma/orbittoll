#!/usr/bin/env bash
# Fails if any tracked file leaks a local path, an email other than the
# noreply handle, a Stellar secret key, an em dash, or a committed .env.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

status=0
check() {
  local label="$1" pattern="$2"
  if git grep -nIP "$pattern" -- . ':!scripts/verify_hygiene.sh' >/dev/null; then
    echo "FAIL: $label"
    git grep -nIP "$pattern" -- . ':!scripts/verify_hygiene.sh' | head -5
    status=1
  else
    echo "ok:   no $label"
  fi
}

check "em dash (U+2014)" $'\xe2\x80\x94'
check "local home paths" '/(Users|home)/[A-Za-z0-9_.-]+'
check "Stellar secret keys" '\bS[A-Z2-7]{55}\b'
check "emails other than the noreply handle" '[A-Za-z0-9._%+-]+@(?!users\.noreply\.github\.com)[A-Za-z0-9.-]+\.[A-Za-z]{2,}'

if git ls-files --error-unmatch .env >/dev/null 2>&1; then
  echo "FAIL: .env is tracked"; status=1
else
  echo "ok:   .env not tracked"
fi

authors=$(git log --format='%an <%ae>' | sort -u)
if [ "$authors" != "crypto-mma <crypto-mma@users.noreply.github.com>" ]; then
  echo "FAIL: unexpected commit authors:"; echo "$authors"; status=1
else
  echo "ok:   every commit authored by crypto-mma"
fi

exit $status
