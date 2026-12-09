from typing import List, Literal, Optional

from pydantic import BaseModel, Field

OrderType = Literal["LIMIT", "MARKET", "STOPLOSS"]
Side = Literal["BUY", "SELL"]
Product = Literal["NORMAL", "DELIVERY", "VALUEPLUS", "SELLFROMDP", "BTST", "MTF"]
Duration = Literal["DAY", "IOC", "GTC", "GTD"]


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
    tag: str = ""
    legs: List[OrderLeg] = Field(..., min_length=1)


class ModifyItem(BaseModel):
    client_id: int
    order_id: str
    ordertype: Optional[OrderType] = None
    price: Optional[float] = None
    triggerprice: Optional[float] = None
    quantityinlot: Optional[int] = Field(None, gt=0)
    orderduration: Optional[Duration] = None


class ModifyRequest(BaseModel):
    items: List[ModifyItem] = Field(..., min_length=1)


class CancelItem(BaseModel):
    order_id: str
    client_id: int


class BatchCancelRequest(BaseModel):
    orders: List[CancelItem] = Field(..., min_length=1)


class ClosePositionsRequest(BaseModel):
    keys: List[str] = Field(..., min_length=1)
