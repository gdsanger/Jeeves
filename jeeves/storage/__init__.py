"""Storage.

Uploads and files: checksum, de-duplication, object storage, 'upload received' event.

Invariant: Every upload goes through the storage service. Binary data never goes into
PostgreSQL.
"""
