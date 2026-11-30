#!/bin/bash
# Grades a C++ (CMake/CTest) repo after the agent or oracle ran.
set -u
mkdir -p /logs/verifier
cd /app
base_commit="$(git rev-list --max-parents=0 HEAD | tail -n 1)"
for dir in test tests; do
  if git ls-tree -d --name-only "$base_commit" "$dir" | grep -q .; then
    git checkout --quiet "$base_commit" -- "$dir"
    git clean --quiet -fdx -- "$dir"
  fi
done
mkdir -p tests/feature
cp -r /tests/feature/. tests/feature/
cmake --build build -j2 > /logs/verifier/cmake_build.txt 2>&1
ctest --test-dir build --output-on-failure --output-junit /logs/verifier/junit.xml > /logs/verifier/ctest.txt 2>&1
python3 /tests/reward.py /logs/verifier/junit.xml /tests/fail_to_pass.json /tests/pass_to_pass.json /logs/verifier

