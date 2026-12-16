"""Documents: Office files in the brand of a context (ADR 0089).

Invariant: Office files are built only here, from the document model (``jeeves.documents.model``).
A model may at most deliver that structure; colours, fonts, logo, header and footer come from a
``Brand`` by code. Which brand applies is decided by code from the context labels or by the
person, never by a model. Model text is always written as text: never as a field code, a
formula, HTML or a link target other than ``https://``.
"""
