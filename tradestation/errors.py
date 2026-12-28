"""Typed failure semantics for the download pipeline (snapshot plan D3).

Every failure the pipeline can hit raises one of these; nothing is ever
written for a failed symbol. ``EmptyChunk`` is NOT an exception: a ``200``
response with zero bars is a legitimate outcome (D16) and is returned as a
distinct result value by the chunk fetcher.
"""


class DownloadError(Exception):
    """Base class for all download-pipeline failures."""


class ApiRequestError(DownloadError):
    """Exhausted retries, non-2xx response, or invalid JSON from the API."""


class ValidationError(DownloadError):
    """Pre-publish validation refusal (D13) or the empty-snapshot guard (D5).

    A refusal is protective, not a malfunction: the previous store is kept
    and the sidecar records ``last_refusal``.
    """


class SwapError(DownloadError):
    """A canonical-store publish step (rename/copy/journal) failed."""


class RollDuringDownload(DownloadError):
    """The vendor generation changed while a full download was in flight.

    Skip-class, not an error: staging is discarded and the symbol retries on
    the next run.
    """


class DetailsUnavailable(DownloadError):
    """The strict symbol-details fetch failed (network/non-200/missing entry).

    Fail-safe: the symbol is skipped this run; nothing is appended
    unprotected.
    """


class LockHeldError(DownloadError):
    """Another live process holds the data_dir single-writer lock (D10)."""


class EmptyChunk:
    """Result marker: the API legitimately returned zero bars for a chunk."""
