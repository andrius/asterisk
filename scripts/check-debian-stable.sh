#!/bin/sh
# Debian rule: every Asterisk version builds on the newest stable Debian it
# works on. config/default-build-matrix.yml names that release; this check
# compares it with deb.debian.org's stable Codename and opens one issue on
# drift (deduplicated by issue title).
set -u

repo=$(cd "$(dirname "$0")/.." && pwd)
url=${DEBIAN_RELEASE_URL:-https://deb.debian.org/debian/dists/stable/Release}

codename=$(curl -fsSL "$url" | awk '/^Codename:/ {print $2; exit}')
[ -n "$codename" ] || { echo "ERROR: no Codename in $url" >&2; exit 1; }

distribution=$(grep -A10 '^default_matrix:' "$repo/config/default-build-matrix.yml" \
  | grep '^  distribution:' | sed 's/.*: *"\([^"]*\)".*/\1/')
[ -n "$distribution" ] || { echo "ERROR: no default_matrix.distribution in config/default-build-matrix.yml" >&2; exit 1; }

if [ "$codename" = "$distribution" ]; then
  echo "Debian stable is $codename; config/default-build-matrix.yml agrees."
  exit 0
fi

title="Debian $codename is the new stable release"
# shellcheck disable=SC2016  # printf format string; %s takes the codename
body=$(printf '🤖 Debian %s is the new stable release.

Rule: every supported Asterisk version is built on the newest stable Debian it works on, so %s becomes the default Debian for every version.

Steps:
- add templates/distributions/debian-%s.yml
- change default_matrix.distribution in config/default-build-matrix.yml
- build every version on it
- move the versions that work and write a `reason` next to the Debian of each version that stays behind.' "$codename" "$codename" "$codename")

existing=$(gh issue list --state open --search "$title in:title") || exit 1
if [ -n "$existing" ]; then
  echo "Open issue already tracks this: $title"
  exit 0
fi

gh issue create --title "$title" --body "$body"
