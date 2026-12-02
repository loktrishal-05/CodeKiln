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

feature_xml=""
if ls tests/feature/*.cpp >/dev/null 2>&1; then
  rm -rf /tmp/feature_ctest
  mkdir -p /tmp/feature_ctest
  lib_path="$(find /app/build -name 'libjsoncpp*.a' | head -n 1)"
  {
    echo 'cmake_minimum_required(VERSION 3.16)'
    echo 'project(codekiln_feature_tests CXX)'
    echo 'set(CMAKE_CXX_STANDARD 17)'
    echo 'enable_testing()'
    for src in /app/tests/feature/*.cpp; do
      tname="$(basename "$src" .cpp)"
      echo "add_executable($tname \"$src\")"
      echo "target_include_directories($tname PRIVATE \"/app/include\")"
      if [ -n "$lib_path" ]; then
        echo "target_link_libraries($tname PRIVATE \"$lib_path\")"
      fi
      echo "add_test(NAME $tname COMMAND $tname)"
    done
  } > /tmp/feature_ctest/CMakeLists.txt
  if cmake -B /tmp/feature_ctest/build -S /tmp/feature_ctest > /logs/verifier/feature_cmake.txt 2>&1 \
     && cmake --build /tmp/feature_ctest/build -j2 >> /logs/verifier/feature_cmake.txt 2>&1; then
    ctest --test-dir /tmp/feature_ctest/build --output-on-failure --output-junit /logs/verifier/feature_junit.xml > /logs/verifier/feature_ctest.txt 2>&1
    feature_xml="/logs/verifier/feature_junit.xml"
  fi
fi

if [ -n "$feature_xml" ]; then
  python3 /tests/reward.py /logs/verifier/junit.xml "$feature_xml" /tests/fail_to_pass.json /tests/pass_to_pass.json /logs/verifier
else
  python3 /tests/reward.py /logs/verifier/junit.xml /tests/fail_to_pass.json /tests/pass_to_pass.json /logs/verifier
fi
