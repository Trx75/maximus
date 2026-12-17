"""The shell the model may ask for, and the two ways it can be run (ADR-034)."""

from .service import ShellResult, ShellService, find_shell, strip_ansi

__all__ = ["ShellResult", "ShellService", "find_shell", "strip_ansi"]
