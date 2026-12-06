"""Load and fill the prompt templates in prompts/ ({{name}} placeholders)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


class PromptError(ValueError):
    pass


def load(name: str, root: Path = PROMPTS) -> str:
    return (root / f"{name}.txt").read_text(encoding="utf-8").rstrip("\n")


def render(template: str, **values: str) -> str:
    """Fill every {{name}}; a placeholder with no value, or a value with no
    placeholder, is an error: a silently empty prompt is a bad eval."""
    wanted = set(PLACEHOLDER.findall(template))
    missing, extra = wanted - values.keys(), values.keys() - wanted
    if missing or extra:
        raise PromptError(f"placeholders missing {sorted(missing)}, unused values {sorted(extra)}")
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], template)


def sha(names: list[str], root: Path = PROMPTS) -> dict[str, str]:
    """Content hashes, so a report says exactly which prompt versions it scored."""
    return {n: hashlib.sha256(load(n, root).encode()).hexdigest()[:12] for n in names}
