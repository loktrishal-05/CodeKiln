#!/bin/bash
# Grades a Node/TypeScript (vitest) repo after the agent or oracle ran.
set -u
mkdir -p /logs/verifier
cd /app
base_commit="$(git rev-list --max-parents=0 HEAD | tail -n 1)"
for dir in tests test; do
  if git ls-tree -d --name-only "$base_commit" "$dir" | grep -q .; then
    git checkout --quiet "$base_commit" -- "$dir"
    git clean --quiet -fdx -- "$dir"
  fi
done
mkdir -p tests/feature
cp -r /tests/feature/. tests/feature/
npx vitest run --reporter=junit --outputFile=/logs/verifier/junit.xml > /logs/verifier/vitest.txt 2>&1
python3 /tests/reward.py /logs/verifier/junit.xml /tests/fail_to_pass.json /tests/pass_to_pass.json /logs/verifier

