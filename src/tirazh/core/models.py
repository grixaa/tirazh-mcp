from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class RequestDetails(BaseModel):
    product_id: str | None = Field(default=None, max_length=48)
    attributes: dict[str, str | None] = Field(default_factory=dict)
    format: Literal["A4", "A5", "A6"] | None = None
    color: Literal["color", "bw"] | None = None
    sides: Literal[1, 2] | None = None
    quantity: int | None = Field(default=None, gt=0, le=100_000)
    budget_rub: int | None = Field(default=None, gt=0, le=10_000_000)
    deadline: datetime | None = None
    deadline_date: date | None = None

    @field_validator("attributes", mode="before")
    @classmethod
    def parse_attribute_values(cls, value: object) -> object:
        if isinstance(value, dict):
            return {key: str(item) if type(item) is int else item for key, item in value.items()}
        return value

    @field_validator("sides", mode="before")
    @classmethod
    def parse_sides(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() in {"1", "2"}:
            return int(value.strip())
        return value


class Interpretation(BaseModel):
    intent: Literal["update", "select", "greeting", "small_talk", "stop", "price", "unit_price", "discount", "unsupported"] = "update"
    details: RequestDetails = Field(default_factory=RequestDetails)
    selected_offer_id: str | None = Field(default=None, max_length=80)
    confirmation_text: str | None = Field(default=None, max_length=2000)
    asks_discount: bool = False
    invalid_budget: bool = False

    @model_validator(mode="before")
    @classmethod
    def validate_budget(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(value.get("details"), dict):
            details = value["details"]
            raw = details.get("budget_rub")
            try:
                invalid = raw is not None and int(raw) <= 0
            except (ValueError, TypeError, OverflowError):
                invalid = False
            if invalid:
                return {**value, "invalid_budget": True, "details": {**details, "budget_rub": None}}
        return value


class Offer(BaseModel):
    id: str
    product_id: str = "flyers"
    product_title: str = "Листовки"
    specifications: dict[str, str] = Field(default_factory=dict)
    format: str | None = None
    color: str | None = None
    sides: int | None = None
    quantity: int
    price_rub: int
    ready_at: datetime
    change: str


class Message(BaseModel):
    text: str
    customer: bool


class Conversation(BaseModel):
    catalog: str
    details: RequestDetails = Field(default_factory=RequestDetails)
    offers: list[Offer] = Field(default_factory=list)
    selected: str | None = None
    messages: list[Message] = Field(default_factory=list)
