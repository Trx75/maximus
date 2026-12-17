"""Retrieval over the person's own documents (ADR-160 opens it; the milestone closes in four).

The tier this package holds today is the **connection** and the **indexing** half: what ``[rag]``
means as bytes on a socket — a REST client small enough to read in one screen (identity, exists,
create, upsert, delete-by-filter, drop, search) — the per-format extractors, the chunker, the
embedder door, and the incremental indexing job that keeps a root's slice of the collection
matching the files. The Documents panel is ADR-162's; the model-facing ``documents`` tool row is
ADR-163's. The payload itself — the extra's packages and the 131 MB of embedder weights — ships
inside the bundle since ADR-164, and :func:`documents_self_test` is how a build proves it.

Two facts the whole package keeps straight. The index lives in **the person's own Qdrant** — a
database this build neither ships nor starts, whose address is a setting and whose failure is a
log line, never a dead backend. And the documents themselves are the person's files: this
subsystem reads them and reports on them, and nothing here moves, copies, or deletes one;
"remove from the index" is a delete of vectors, and that copy belongs to the panel's own words
(ADR-162), not to a guess made at this layer.
"""

from .chunking import CHUNK_CAP_CHARS, CHUNK_OVERLAP_CHARS, chunk_text
from .embedder import (
    EMBEDDER_MODELS,
    EmbedderSession,
    EmbedderUnavailable,
    cache_dir,
    cache_roots,
    package_present,
    resolve_cache_dir,
    shipped_cache_dir,
    weights_present,
)
from .extract import (
    SUPPORTED_EXTENSIONS,
    Extracted,
    ExtractionError,
    extract_text,
    extract_text_guarded,
    quiet_pypdf_font_warnings,
)
from .index import IndexReport, index_root, point_id
from .qdrant import (
    API_KEY_HEADER,
    EMBEDDER_DIMENSIONS,
    GRPC_PORT,
    REST_PORT,
    NotQdrantError,
    QdrantClient,
    QdrantError,
    QdrantRejectedError,
    RagAvailability,
    RagConfigError,
    availability,
    check_rag,
)
from .selftest import documents_self_test, synthetic_pdf_with_text

__all__ = [
    "API_KEY_HEADER",
    "CHUNK_CAP_CHARS",
    "CHUNK_OVERLAP_CHARS",
    "EMBEDDER_DIMENSIONS",
    "EMBEDDER_MODELS",
    "GRPC_PORT",
    "REST_PORT",
    "SUPPORTED_EXTENSIONS",
    "EmbedderSession",
    "EmbedderUnavailable",
    "Extracted",
    "ExtractionError",
    "IndexReport",
    "NotQdrantError",
    "QdrantClient",
    "QdrantError",
    "QdrantRejectedError",
    "RagAvailability",
    "RagConfigError",
    "availability",
    "cache_dir",
    "cache_roots",
    "check_rag",
    "chunk_text",
    "documents_self_test",
    "extract_text",
    "extract_text_guarded",
    "index_root",
    "package_present",
    "point_id",
    "quiet_pypdf_font_warnings",
    "resolve_cache_dir",
    "shipped_cache_dir",
    "synthetic_pdf_with_text",
    "weights_present",
]
