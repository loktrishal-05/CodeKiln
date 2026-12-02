"""Optional model pass that rewrites a drafted instruction.md into clear prose (PR-to-benchmark loop).

The model only proposes text. Code decides: the polished spec must pass the same static gates as any spec
(every REQ id kept, every symbol the tests import still named) or the draft is returned unchanged with
the reason. It sees the instruction only, never the reference diff or the test bodies.
"""
import re
from collections.abc import Callable
from dataclasses import replace

from codekiln.synthesis.models import FeatureSpec, SynthesisError, validate
from codekiln.synthesis.rtm import require_ok

Complete = Callable[[list[dict[str, str]]], str]

_PROMPT = """Rewrite this task instruction so an engineer who has not seen the change can implement it.
Keep it short and concrete. Keep the requirement lines exactly as `- REQ-n: ...` with the same ids, and
keep every function, class and parameter name that appears. Do not add requirements, tests or code.
Reply with the instruction markdown only.

{instruction}"""
_FENCE = re.compile(r"\A```(?:markdown|md)?\n(.*?)\n```\Z", re.DOTALL)


def polish_instruction(spec: FeatureSpec, complete: Complete) -> tuple[FeatureSpec, str | None]:
    """(spec, None) with the polished instruction, or (the original spec, why it was kept)."""
    text = complete([{"role": "user", "content": _PROMPT.format(instruction=spec.instruction)}]).strip()
    if m := _FENCE.match(text):
        text = m.group(1).strip()
    candidate = replace(spec, instruction=text + "\n")
    try:
        validate(candidate)
        require_ok(candidate)
    except SynthesisError as e:
        return spec, f"polished instruction rejected, kept the draft: {e}"
    return candidate, None
