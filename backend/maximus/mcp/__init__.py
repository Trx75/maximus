"""MCP: the only way this build reaches a tool that is not its own code.

Three pieces, and the split is deliberate:

``discovery`` finds servers the user already configured, read-only, and refuses to start one
whose version floats (ADR-022). ``client`` owns one stdio session per enabled server.
``registry`` turns what those servers advertise into named, schema-carrying, *classified*
tools — and an unclassified tool is unavailable, not allowed.

Nothing in here decides whether a call may happen. That is ``permissions/``, which every path
to a side effect goes through.
"""
