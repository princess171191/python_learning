"""Application-specific exceptions with safe client-facing messages."""

from __future__ import annotations


class AppError(Exception):
    """Known error that may be returned to the frontend without a stack trace."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


class BadRequestError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(400, error_code, message)


class PayloadTooLargeError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(413, error_code, message)


class UnsupportedMediaError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(415, error_code, message)


class InvalidSettingsError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(422, error_code, message)


class InternalProcessingError(AppError):
    def __init__(self, message: str = "Không thể xử lý file PDF. Vui lòng thử lại.") -> None:
        super().__init__(500, "INTERNAL_ERROR", message)
