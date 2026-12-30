"""Why an agent has no live reading, and the one thing to do about it."""

from __future__ import annotations

import re

NAMES = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
# What each program prints when it answered but in a form this version doesn't know.
NEW_WORDING = ("had no usage lines", "had no quota entries")
CODEX_LOGIN = re.compile(r"log ?in|sign ?in|auth|unauthorized", re.I)


def fix(agent: str, errors: list[str], installed: bool) -> str | None:
    """One or two plain sentences, or None when there is nothing useful to say."""
    name = NAMES.get(agent)
    if name is None:
        env = {"anthropic-api": "ANTHROPIC_ADMIN_KEY", "openai-api": "OPENAI_ADMIN_KEY"}.get(agent)
        return f"Set {env} to an Admin key, or enter what you've spent by hand." if env else None
    text = " | ".join(errors)
    if re.search(r"Antigravity says: .*(verif|eligible)", text, re.I):
        return (
            "Google wants you to verify your account before Antigravity works. "
            "Open Antigravity, follow its sign-in message, then read again."
        )
    if any(sign in text for sign in NEW_WORDING):
        return (
            f"{name} answered in a way this version of Agent Manager doesn't know, probably after "
            "an update. Update Agent Manager, or enter usage by hand until then."
        )
    if not installed:
        return f"Install {name} and sign in, or enter usage by hand."
    if agent == "codex" and CODEX_LOGIN.search(text):
        return "Sign in to Codex, then read again."
    if agent == "antigravity":
        return "Open Antigravity and sign in, then read again."
    return f"Open {name} once, check that you're signed in, then read again."
