"""Audit log.

Append-only audit log (Protokoll).

Invariant: Every service records through jeeves.audit.service.record(); entries are never
updated or deleted.
"""
