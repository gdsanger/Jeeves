"""Approvals.

Holds proposals (category B/C) with a fingerprint of their state, accepts corrections, expires
them.

Invariant: Approving happens only in the app, never via MCP or chat.
"""
