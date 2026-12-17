"""Skills: standing instructions the person keeps, in files they can edit.

A skill is a name and a prompt. Activated ones are injected into every turn as their own system
message; deactivated ones sit in their file doing nothing. Nothing here decides what a skill may
*do* — a skill adds no tool, approves no call and widens no permission (ADR-047, SECURITY.md §3).

``store.py`` reads and writes the files, ``service.py`` owns the surface and the one model call
that reads a conversation and proposes a skill for the person to confirm, and ``downloads.py`` runs
the pinned third-party program that fetches a skill from somebody else's repository — a path that
arrives switched off, for the reason stated in that module's docstring (ADR-093).
"""

from .downloads import SkillFetcher
from .service import SkillsService
from .store import Skill, SkillError, SkillStore

__all__ = ["Skill", "SkillError", "SkillFetcher", "SkillStore", "SkillsService"]
