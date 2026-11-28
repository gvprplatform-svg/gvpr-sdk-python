from __future__ import annotations

class GvprApiError(RuntimeError):
    def __init__(self, service: str, status: int, code: str, message: str,
                 retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.service = service
        self.status = status
        self.code = code
        self.retryable = status in (409, 429) or status >= 500
        self.retry_after_seconds = retry_after_seconds

    def __repr__(self) -> str:
        return (f"GvprApiError(service={self.service!r}, status={self.status}, "
                f"code={self.code!r}, message={str(self)!r}, "
                f"retry_after_seconds={self.retry_after_seconds!r})")
