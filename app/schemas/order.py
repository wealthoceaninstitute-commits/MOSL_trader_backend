from datetime import date, datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

OrderType = Literal["LIMIT", "MARKET", "STOPLOSS"]
Side = Literal["BUY", "SELL"]
Product = Literal["NORMAL", "DELIVERY", "VALUEPLUS", "SELLFROMDP", "BTST", "MTF"]
Duration = Literal["DAY", "IOC", "GTC", "GTD"]


def to_mofsl_date(v: Optional[str]) -> str:
    """Accepts 2026-12-31 or 31-Dec-2026, returns MOFSL's DD-MMM-YYYY ('' if empty)."""
    v = (v or "").strip()
    if not v:
        return ""
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            d = datetime.strptime(v, fmt).date()
            break
        except ValueError:
            continue
    else:
        raise ValueError("Use a date like 31-Dec-2026")
    if d < date.today():
        raise ValueError("Good-till date can't be in the past")
    return d.strftime("%d-%b-%Y")


class OrderLeg(BaseModel):
    client_id: int
    quantityinlot: int = Field(..., gt=0, description="Lots (shares for cash segment)")


class PlaceOrderRequest(BaseModel):
    exchange: str
    symboltoken: int
    symbol: str = ""
    buyorsell: Side
    ordertype: OrderType
    producttype: Product
    orderduration: Duration = "DAY"
    price: float = 0.0
    triggerprice: float = 0.0
    disclosedquantity: int = 0
    amoorder: Literal["Y", "N"] = "N"
    goodtilldate: str = ""
    tag: str = ""
    legs: List[OrderLeg] = Field(..., min_length=1)

    @field_validator("goodtilldate")
    @classmethod
    def _gtd(cls, v):
        return to_mofsl_date(v)

    @model_validator(mode="after")
    def _gtd_needs_date(self):
        if self.orderduration == "GTD" and not self.goodtilldate:
            raise ValueError("Pick a good-till date for a GTD order")
        if self.orderduration != "GTD":
            self.goodtilldate = ""
        return self


class ModifyItem(BaseModel):
    client_id: int
    order_id: str
    ordertype: Optional[OrderType] = None
    price: Optional[float] = None
    triggerprice: Optional[float] = None
    quantityinlot: Optional[int] = Field(None, gt=0)
    orderduration: Optional[Duration] = None
    goodtilldate: Optional[str] = None

    @field_validator("goodtilldate")
    @classmethod
    def _gtd(cls, v):
        return to_mofsl_date(v) if v else v


class ModifyRequest(BaseModel):
    items: List[ModifyItem] = Field(..., min_length=1)


class CancelItem(BaseModel):
    order_id: str
    client_id: int


class BatchCancelRequest(BaseModel):
    orders: List[CancelItem] = Field(..., min_length=1)


class ClosePositionsRequest(BaseModel):
    keys: List[str] = Field(..., min_length=1)
