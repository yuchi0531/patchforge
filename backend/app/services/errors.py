"""Domain exceptions shared by the service layer.

Each exception carries a user-facing message that ends up in ``build.error``
and the build log, so the UI can tell the operator what to do next.
"""

from __future__ import annotations


class ServiceError(RuntimeError):
    """Base class for recoverable service failures."""


class SourceError(ServiceError):
    pass


class SourceTrustError(SourceError):
    """TOFU pin mismatch or signature/SHA verification failure."""


class CliError(ServiceError):
    """The patch CLI (java jar) is missing or failed in an unexpected way."""


class AcquisitionError(ServiceError):
    pass


class VersionNotSupportedError(AcquisitionError):
    """The acquired upstream version is outside the patch's supported list."""


class VerificationError(ServiceError):
    pass


class PatchError(ServiceError):
    pass


class PublishError(ServiceError):
    pass


class BuildCanceled(ServiceError):
    pass
