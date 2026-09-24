import base64
import binascii
import re
from pydantic import BaseModel, Field, field_validator
from decimal import Decimal


class Credentials(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("Enter a valid email address")
        return value


class StoreCreate(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    slug: str = Field(min_length=2, max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    description: str = Field(default="", max_length=500)


class ProductCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="Other", max_length=80)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    inventory: int = Field(default=0, ge=0, le=1000000)
    image_data: str | None = Field(default=None, max_length=1800000)
    published: bool = True

    @field_validator("image_data")
    @classmethod
    def validate_image(cls, value: str | None) -> str | None:
        if value is None:
            return value
        prefix, separator, encoded = value.partition(",")
        if prefix not in {"data:image/jpeg;base64", "data:image/png;base64", "data:image/webp;base64"} or not separator:
            raise ValueError("Use a JPEG, PNG, or WebP product image")
        try:
            base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("The product image is not valid base64 data") from exc
        return value


class OrderLine(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(gt=0, le=50)


class OrderCreate(BaseModel):
    buyer_name: str = Field(min_length=2, max_length=120)
    buyer_email: str = Field(min_length=5, max_length=254)
    buyer_phone: str = Field(default="", max_length=40)
    delivery_address: str = Field(min_length=5, max_length=500)
    items: list[OrderLine] = Field(min_length=1, max_length=30)


class ProductUpdate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="Other", max_length=80)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    inventory: int = Field(default=0, ge=0, le=1000000)
    image_data: str | None = Field(default=None, max_length=1800000)
    published: bool = True

    @field_validator("image_data")
    @classmethod
    def validate_image(cls, value: str | None) -> str | None:
        if value is None:
            return value
        prefix, separator, encoded = value.partition(",")
        if prefix not in {"data:image/jpeg;base64", "data:image/png;base64", "data:image/webp;base64"} or not separator:
            raise ValueError("Use a JPEG, PNG, or WebP product image")
        try:
            base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("The product image is not valid base64 data") from exc
        return value
