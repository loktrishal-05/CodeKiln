"""Harbor JUnit XML reward grader for multi-stack tasks (vitest, ctest, pytest). Runs in-container: stdlib only."""
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def parse_junit(xml_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not xml_text.strip():
        return out
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for case in root.iter("testcase"):
        cls = case.get("classname")
        name = case.get("name", "")
        node = f"{cls}::{name}" if cls else name
        if case.find("failure") is not None or case.find("error") is not None:
            out[node] = "failed"
        elif case.find("skipped") is not None:
            out[node] = "skipped"
        else:
            out[node] = "passed"
    return out


def reward(status: dict[str, str], f2p: list[str], p2p: list[str]) -> float:
    if not f2p or any(status.get(n) != "passed" for n in p2p):
        return 0.0
    return sum(status.get(n) == "passed" for n in f2p) / len(f2p)


def main(*args: str) -> None:
    if len(args) < 4:
        raise SystemExit("usage: reward.py <junit.xml>... <f2p.json> <p2p.json> <out_dir>")
    *junit_paths, f2p_path, p2p_path, out_dir = args
    status: dict[str, str] = {}
    for jp in junit_paths:
        p = Path(jp)
        xml_text = p.read_text(errors="replace", encoding="utf-8") if p.is_file() else ""
        status.update(parse_junit(xml_text))
    f2p = json.loads(Path(f2p_path).read_text(encoding="utf-8"))
    p2p = json.loads(Path(p2p_path).read_text(encoding="utf-8"))
    for n in (*f2p, *p2p):
        if n not in status and "::" not in n and f"{n}::{n}" in status:
            status[n] = status[f"{n}::{n}"]
    for n in f2p:
        status.setdefault(n, "failed")
    Path(out_dir, "results.json").write_text(
        json.dumps(status, indent=0), encoding="utf-8", newline="\n"
    )
    Path(out_dir, "reward.txt").write_text(
        str(reward(status, f2p, p2p)), encoding="utf-8", newline="\n"
    )


if __name__ == "__main__":
    main(*sys.argv[1:])
