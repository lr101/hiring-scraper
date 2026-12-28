from __future__ import annotations

import sys
from typing import Any


def http_exception(status_code: int, detail: Any = None):
    from fastapi import HTTPException
    return HTTPException(status_code=status_code, detail=detail)


def http_exception_types() -> tuple[type[BaseException], ...]:
    fastapi = sys.modules.get("fastapi")
    return (fastapi.HTTPException,) if fastapi is not None else ()


def is_http_exception(error: BaseException) -> bool:
    fastapi = sys.modules.get("fastapi")
    return fastapi is not None and isinstance(error, fastapi.HTTPException)
