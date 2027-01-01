#!/usr/bin/env bash
# Merge an upstream release into the current branch and give the fork a new version.
# Usage: merge-upstream.sh <upstream commit> <upstream tag vX.Y.Z>
# Exit 0: merged and committed. Exit 2: real conflicts, nothing committed.
# Only version numbers, CHANGELOG.md and the fork's .github folder are settled
# automatically. Anything else that conflicts is left for a person.
set -euo pipefail

upstream=$1
tag=$2
manifest=custom_components/ehs_sentinel/manifest.json
coordinator=custom_components/ehs_sentinel/coordinator.py
tmp=$(mktemp -d)
base_head=$(git rev-parse HEAD)

# Every upstream release rewrites the version numbers, and the fork has its own.
# This merge driver puts the fork's numbers into the other two sides first, so
# only real changes can conflict.
cat > "$tmp/merge-version.sh" <<'DRIVER'
#!/usr/bin/env bash
set -euo pipefail
manifest_version=$(sed -nE 's/.*"version": "([^"]*)".*/\1/p' "$2" | head -n1)
sw_version=$(sed -nE 's/.*sw_version = "([^"]*)".*/\1/p' "$2" | head -n1)
for side in "$1" "$3"; do
  if [ -n "$manifest_version" ]; then
    sed -b -i -E "s/(\"version\": \")[^\"]*\"/\1$manifest_version\"/" "$side"
  fi
  if [ -n "$sw_version" ]; then
    sed -b -i -E "s/(sw_version = \")[^\"]*\"/\1$sw_version\"/" "$side"
  fi
done
git merge-file "$2" "$1" "$3"
DRIVER

git config merge.forkversion.driver "bash '$tmp/merge-version.sh' %O %A %B"
attributes="$(git rev-parse --git-dir)/info/attributes"
mkdir -p "$(dirname "$attributes")"
printf '%s\n' "$manifest merge=forkversion" "$coordinator merge=forkversion" \
  "CHANGELOG.md merge=union" > "$attributes"

git merge --no-ff --no-commit "$upstream" >&2 || true
git rev-parse -q --verify MERGE_HEAD >/dev/null || { echo "Merge did not start" >&2; exit 1; }

# The fork keeps its own workflows (releases are manual).
git rm -r -q --cached --ignore-unmatch .github
rm -rf .github
git checkout -q "$base_head" -- .github
git rm -q -f --ignore-unmatch .releaserc.cjs

conflicts=$(git diff --name-only --diff-filter=U)
if [ -n "$conflicts" ]; then
  echo "$conflicts"
  git merge --abort
  exit 2
fi

current=$(sed -nE 's/.*"version": "([^"]*)".*/\1/p' "$manifest" | head -n1)
wanted=${tag#v}
if [ "$wanted" = "$current" ] ||
   [ "$(printf '%s\n' "$current" "$wanted" | sort -V | tail -n1)" = "$current" ]; then
  wanted="${current%.*}.$(( ${current##*.} + 1 ))"
fi
sed -b -i -E "s/(\"version\": \")[^\"]*\"/\1$wanted\"/" "$manifest"
sed -b -i -E "s/(sw_version = \")[^\"]*\"/\1$wanted\"/" "$coordinator"

{
  printf '## %s (fork release)\n\n* Merge upstream %s.\n\n' "$wanted" "$tag"
  cat CHANGELOG.md
} > "$tmp/CHANGELOG.md"
cp "$tmp/CHANGELOG.md" CHANGELOG.md

git add "$manifest" "$coordinator" CHANGELOG.md
git commit -q -m "Merge upstream $tag as fork $wanted"
