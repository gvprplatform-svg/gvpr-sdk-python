from __future__ import annotations

class GvprApiError(RuntimeError):
    def __init__(self, service: str, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.service = service
        self.status = status
        self.code = code
        self.retryable = status == 429 or status >= 500

    def __repr__(self) -> str:
        return (f"GvprApiError(service={self.service!r}, status={self.status}, "
                f"code={self.code!r}, message={str(self)!r})")
