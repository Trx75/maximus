"""Permission: whether a call may happen, and who gets asked when it may not just happen.

``mcp/`` decides what a tool *is*; this package decides what it may *do*. The split matters
because the second question outlives the first — M7 hands the same machine a shell-shaped
tool, and the answer must not have to be re-derived from browser tool names.

``policy`` is the rule table: effect in, decision out, with a reason a user can read.
``approvals`` is the waiting room: a request, the UI's answer, and a timeout that denies.

Nothing here executes anything. A component that both decides and acts is a component whose
refusal can be bypassed by its own success path.
"""

from .approvals import ApprovalLedger, ApprovalRequest, ApprovalResult
from .policy import EFFECTS, Decision, Effect, Policy, decide_effect

__all__ = [
    "EFFECTS",
    "ApprovalLedger",
    "ApprovalRequest",
    "ApprovalResult",
    "Decision",
    "Effect",
    "Policy",
    "decide_effect",
]
