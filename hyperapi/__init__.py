"""HyperAPI Python SDK.

Document intelligence APIs for parsing, extracting, classifying, and splitting
documents. Calls finish via async submit + poll under the hood (transparent to
the caller) so customer requests are never bound by edge timeouts.
"""

import logging

from .async_client import AsyncHyperAPIClient
from .client import HyperAPIClient, Job
from .exceptions import (
    AuthenticationError,
    ClassifyError,
    DocumentUploadError,
    ExtractError,
    HyperAPIError,
    JobCancelledError,
    JobTimeoutError,
    ParseError,
    RateLimitError,
    RedactError,
    SplitError,
    InvalidOptionsError,
    DocumentTooLargeError,
    ServiceBusyError,
    SplitInvalidOptionsError,
    SplitDocumentTooLargeError,
    SplitServiceBusyError,
)

__version__ = "0.8.0"

# Library-style logger: silent unless the application configures handlers.
# Customers opt in with: `logging.getLogger("hyperapi").setLevel(logging.INFO)`.
logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "HyperAPIClient",
    "AsyncHyperAPIClient",
    "Job",
    "HyperAPIError",
    "AuthenticationError",
    "RateLimitError",
    "JobTimeoutError",
    "JobCancelledError",
    "ParseError",
    "ExtractError",
    "ClassifyError",
    "SplitError",
    "InvalidOptionsError",
    "DocumentTooLargeError",
    "ServiceBusyError",
    "SplitInvalidOptionsError",
    "SplitDocumentTooLargeError",
    "SplitServiceBusyError",
    "RedactError",
    "DocumentUploadError",
    "__version__",
]
