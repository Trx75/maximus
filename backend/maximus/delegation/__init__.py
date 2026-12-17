"""A specialist worker the model may hand a task to — and the eight properties it must have.

ADR-028 designed this package before any of it existed, and the reason it did is the reason
this package is small: the tempting version was one tool that runs an agent with a shell in
it, and that single call would carry every capability the previous six milestones refused,
into a process the model is talking to rather than the person. So there is no worker tool
here. There is a *plan* — the resolved command line, directory and limits — and the worker
joins the tool surface as an MCP entry like any other, where the existing gates decide what
happens next.

What this package owns:

* resolving the config into a :class:`~maximus.mcp.discovery.ServerSpec`, and refusing when
  the answer is not safe to start (the directory, the pin, the inference rule);
* the three per-turn bounds that are this section's own and not ``[mcp]``'s;
* the sentence the approval card adds, naming the directory the worker really starts in;
* the surface a window paints so the capability can be seen rather than trusted.

What it deliberately does **not** own: the spawn (``mcp/client.py``), the classification of
the worker's tools (``mcp/registry.py``), the permission decision and the card
(``permissions/``, ``agent/tools.py``), or the kernel guard (``process_guard.py``). Every one
of those is a gate that already exists for every other server, and a second copy of a gate
here would be a gate someone can walk around.
"""

from .service import DelegationPlan, DelegationService

__all__ = ["DelegationPlan", "DelegationService"]
