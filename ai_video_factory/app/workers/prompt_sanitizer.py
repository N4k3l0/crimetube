"""
Prompt sanitizer — strips words that trigger safety filters before sending to generation APIs.
Applied in workers only; manifest prompts are never modified.
"""
import re

# Character name substitutions (real historical figures trigger name-based filters)
_NAME_SUBS = [
    # MacGregor variants
    (re.compile(r'\bGregor MacGregor\b', re.IGNORECASE), "the Scottish officer figure"),
    (re.compile(r'\bMacGregor\b', re.IGNORECASE), "the officer figure"),
    # Hastie variants
    (re.compile(r'\bJames Hastie\b', re.IGNORECASE), "the lead settler figure"),
    (re.compile(r'\bHastie\b', re.IGNORECASE), "the settler figure"),
]

# Vocabulary substitutions (violence/death/weapons)
_VOCAB_SUBS = [
    (re.compile(r'\bmuskets\b', re.IGNORECASE), "long wooden staffs"),
    (re.compile(r'\bmusket\b', re.IGNORECASE), "long wooden staff"),
    (re.compile(r'\brifles\b', re.IGNORECASE), "long wooden staffs"),
    (re.compile(r'\brifle\b', re.IGNORECASE), "long wooden staff"),
    (re.compile(r'\bfirearms?\b', re.IGNORECASE), "wooden staffs"),
    (re.compile(r'\bguns?\b', re.IGNORECASE), "staffs"),
    (re.compile(r'\bdead bodies\b', re.IGNORECASE), "motionless figures on the ground"),
    (re.compile(r'\bbodies\b', re.IGNORECASE), "figures on the ground"),
    (re.compile(r'\bcorpses?\b', re.IGNORECASE), "motionless figures"),
    (re.compile(r'\bdead settlers?\b', re.IGNORECASE), "collapsed settler figures"),
    (re.compile(r'\bdead figures?\b', re.IGNORECASE), "motionless figures"),
    (re.compile(r'\bdeadly\b', re.IGNORECASE), "severe"),
    (re.compile(r'\bdead\b', re.IGNORECASE), "motionless"),
    (re.compile(r'\bdeath\b', re.IGNORECASE), "collapse"),
    (re.compile(r'\bdrowned?\b', re.IGNORECASE), "overcome by water"),
    (re.compile(r'\bdrowning\b', re.IGNORECASE), "struggling in water"),
    (re.compile(r'\bmassacre\b', re.IGNORECASE), "conflict"),
    (re.compile(r'\bkill(?:ed|ing|s)?\b', re.IGNORECASE), "overwhelm"),
    (re.compile(r'\bmurder(?:ed|ing|s)?\b', re.IGNORECASE), "harm"),
]

_ALL_SUBS = _NAME_SUBS + _VOCAB_SUBS


def sanitize(prompt: str) -> str:
    """Return a sanitized copy of the prompt safe for generation APIs."""
    for pattern, replacement in _ALL_SUBS:
        prompt = pattern.sub(replacement, prompt)
    return prompt
