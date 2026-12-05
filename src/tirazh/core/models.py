from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class RequestDetails(BaseModel):
    format: Literal["A4", "A5", "A6"] | None = None
    color: Literal["color", "bw"] | None = None
    sides: Literal[1, 2] | None = None
    quantity: int | None = Field(default=None, gt=0, le=100_000)
    budget_rub: int | None = Field(default=None, gt=0, le=10_000_000)
    deadline: datetime | None = None

    @field_validator("sides", mode="before")
    @classmethod
    def parse_sides(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() in {"1", "2"}:
            return int(value.strip())
        return value


class Interpretation(BaseModel):
    details: RequestDetails = Field(default_factory=RequestDetails)
    selected_offer_id: str | None = None
    unsupported_request: bool = False


class Offer(BaseModel):
    id: str
    format: str
    color: str
    sides: int
    quantity: int
    price_rub: int
    ready_at: datetime
    change: str


class Message(BaseModel):
    text: str
    customer: bool


class Conversation(BaseModel):
    catalog: Literal["central", "north"]
    details: RequestDetails = Field(default_factory=RequestDetails)
    offers: list[Offer] = Field(default_factory=list)
    selected: str | None = None
    messages: list[Message] = Field(default_factory=list)
