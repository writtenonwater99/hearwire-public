"""Result returned by a machine's message delivery adapter."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class DeliveryResult:
    status: Literal["delivered", "queued", "failed"]
    detail: str = ""
    code: str | None = None
