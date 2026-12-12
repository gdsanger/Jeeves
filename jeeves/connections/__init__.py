"""Connections.

Access to external services (Microsoft 365, MCP servers, Home Assistant, GitHub) and the tool
catalogue with classification.

Invariant: No access to an external service outside a Connection. New or changed tools are
blocked until classified.
"""
