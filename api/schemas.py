import re
import unicodedata
from datetime import datetime
from typing import Annotated
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator
from decimal import Decimal


def normalize_phone(value: str) -> str:
    return re.sub(r"[\s().-]", "", value.strip())


# One address only: these values become To headers, where "," or ";" would add recipients.
EMAIL_RE = r"[^\s@,;<>\"()]+@[^\s@,;<>\"()]+\.[^\s@,;<>\"()]+"


def strip_controls(value: str, keep: str = "") -> str:
    """Drop Unicode control (Cc) and format (Cf: bidi overrides, zero-width) characters, except those in keep."""
    return "".join(c for c in value if c in keep or unicodedata.category(c) not in {"Cc", "Cf"})


def one_line(value: str) -> str:
    """Drop control/format characters and collapse all whitespace runs, newlines included, to single spaces."""
    return " ".join(strip_controls(value, keep="\t\n\r").split())


# Store names reach email Subject headers, where a newline makes EmailMessage raise; product names are
# kept single-line to match. Runs before the length checks so they measure the cleaned value.
OneLine = Annotated[str, BeforeValidator(lambda v: one_line(v) if isinstance(v, str) else v)]


class Credentials(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(EMAIL_RE, value):
            raise ValueError("Enter a valid email address")
        return value


class StoreCreate(BaseModel):
    name: OneLine = Field(min_length=2, max_length=80)
    slug: str = Field(min_length=2, max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    description: str = Field(default="", max_length=500)


class StoreDesignUpdate(BaseModel):
    template: str = Field(pattern=r"^(botanical|modern|editorial)$")
    palette: str = Field(pattern=r"^(sage|ocean|terracotta|lavender|midnight|sunshine)$")


class StoreUpdate(BaseModel):
    name: OneLine = Field(min_length=2, max_length=80)
    description: str = Field(default="", max_length=500)


class CommerceSettingsUpdate(BaseModel):
    name: OneLine | None = Field(default=None, min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    slug: str | None = Field(default=None, min_length=2, max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    currency: str = Field(pattern=r"^(USD|PKR)$")
    shipping_fee: Decimal = Field(default=Decimal("0.00"), ge=0, max_digits=10, decimal_places=2)
    tax_rate: Decimal = Field(default=Decimal("0.00"), ge=0, le=100, max_digits=5, decimal_places=2)
    seo_title: str = Field(default="", max_length=70)
    seo_description: str = Field(default="", max_length=160)
    low_stock_threshold: int | None = Field(default=None, ge=0, le=1000000)
    retention_days: int | None = Field(default=None, ge=0, le=3650)
    analytics_enabled: bool | None = Field(default=None)
    cart_reminders_enabled: bool | None = Field(default=None)
    cart_reminder_message: str | None = Field(default=None, max_length=500)
    unconfirmed_cancel_hours: int | None = Field(default=None, ge=0, le=720)
    return_window_days: int | None = Field(default=None, ge=0, le=365)
    return_policy: str | None = Field(default=None, max_length=1000)
    advance_payment_instructions: str | None = Field(default=None, max_length=1000)
    advance_mode: str | None = Field(default=None, pattern=r"^(off|fixed|percent)$")
    advance_value: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    advance_min_order_total: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    cod_risk_threshold: int | None = Field(default=None, ge=0, le=100)


class DomainClaim(BaseModel):
    domain: str = Field(max_length=300)


class ProductVariantInput(BaseModel):
    name: OneLine = Field(min_length=1, max_length=80)
    sku: OneLine | None = Field(default=None, max_length=64)
    price: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    inventory: int = Field(default=0, ge=0, le=1000000)

    @field_validator("sku")
    @classmethod
    def blank_sku_is_none(cls, value):
        return value or None  # SKUs are unique per product, so two blank ones would clash


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: OneLine = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="Other", max_length=80)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    inventory: int = Field(default=0, ge=0, le=1000000)
    low_stock_threshold: int | None = Field(default=None, ge=0, le=1000000)
    image_key: str | None = Field(default=None, max_length=180)
    pending_image_url: str | None = Field(default=None, max_length=500)
    published: bool = True
    variants: list[ProductVariantInput] = Field(default_factory=list, max_length=30)


class OrderLine(BaseModel):
    product_id: int = Field(gt=0)
    variant_id: int | None = Field(default=None, gt=0)
    quantity: int = Field(gt=0, le=50)


class AddressParts(BaseModel):
    """Optional structured address parts shared by checkout and saved addresses; free-text address stays authoritative."""

    country: str | None = Field(None, max_length=2, pattern=r"^[A-Z]{2}$")  # ISO 3166-1 alpha-2, format-checked only
    region: str | None = Field(None, max_length=100)
    city: str | None = Field(None, max_length=100)
    postal_code: str | None = Field(None, max_length=20, pattern=r"^[A-Z0-9][A-Z0-9 -]*$")

    @field_validator("country", "region", "city", "postal_code", mode="before")
    @classmethod
    def clean_part(cls, value, info):
        if not isinstance(value, str):
            return value
        value = " ".join(strip_controls(value, keep="\t\n\r\v\f").split())  # whitespace controls become spaces
        if info.field_name in {"country", "postal_code"} and value.isascii():  # "ß".upper() is "SS"; non-ASCII fails the pattern
            value = value.upper()
        return value or None


ADDRESS_FIELDS = tuple(AddressParts.model_fields)


class OrderCreate(AddressParts):
    buyer_name: str = Field(min_length=2, max_length=120)
    buyer_email: str = Field(min_length=5, max_length=254)
    buyer_phone: str = Field(min_length=7, max_length=40)
    delivery_address: str = Field(default="", max_length=500)  # required (5+ chars) unless the method is pickup; checked in place_order
    items: list[OrderLine] = Field(min_length=1, max_length=30)
    discount_code: str | None = Field(default=None, max_length=32)
    shipping_method_id: int | None = Field(default=None, gt=0)
    idempotency_key: str | None = Field(default=None, min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    cart_token: str | None = Field(default=None, min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

    @field_validator("buyer_email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        # It becomes the To header: a comma list would mail third parties, a newline fails every send.
        value = value.strip().lower()
        if not re.fullmatch(EMAIL_RE, value):
            raise ValueError("Enter a valid email address")
        return value

    @field_validator("buyer_phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = normalize_phone(value)
        if not re.fullmatch(r"\+?\d{7,15}", value):
            raise ValueError("Enter a valid phone number with 7-15 digits")
        return value


class CartSave(BaseModel):
    # email/items are optional so consent=false can always withdraw (empty bag, cleared field); save_cart requires them otherwise.
    email: str | None = Field(default=None, min_length=5, max_length=254)
    consent: bool
    cart_token: str = Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    items: list[OrderLine] = Field(default_factory=list, max_length=30)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not re.fullmatch(EMAIL_RE, value):
            raise ValueError("Enter a valid email address")
        return value


class CartUnsubscribe(BaseModel):
    token: str = Field(min_length=32, max_length=128)


class CartRestore(CartUnsubscribe):
    pass


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: OneLine = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="Other", max_length=80)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    inventory: int = Field(default=0, ge=0, le=1000000)
    low_stock_threshold: int | None = Field(default=None, ge=0, le=1000000)
    image_key: str | None = Field(default=None, max_length=180)
    pending_image_url: str | None = Field(default=None, max_length=500)
    published: bool = True
    variants: list[ProductVariantInput] | None = Field(default=None, max_length=30)


class MediaUploadRequest(BaseModel):
    content_type: str
    size: int = Field(gt=0, le=2 * 1024 * 1024)

    @field_validator("content_type")
    @classmethod
    def validate_content_type(cls, value: str) -> str:
        if value not in {"image/jpeg", "image/png", "image/webp"}:
            raise ValueError("Use a JPEG, PNG, or WebP product image")
        return value


class PasswordResetRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(EMAIL_RE, value):
            raise ValueError("Enter a valid email address")
        return value


class OrderHistoryRequest(PasswordResetRequest):
    pass


class OrderHistoryExchange(BaseModel):
    token: str = Field(min_length=32, max_length=128)


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=32, max_length=128)
    new_password: str = Field(min_length=10, max_length=128)


class ConversationStart(BaseModel):
    order_number: str = Field(min_length=4, max_length=24)
    email: str = Field(min_length=5, max_length=254)
    phone: str = Field(min_length=3, max_length=40)
    message: str = Field(min_length=1, max_length=2000)


class OrderCancelRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    phone: str = Field(min_length=3, max_length=40)
    reason: str = Field(default="", max_length=500)


class ReturnRequestCreate(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    phone: str = Field(min_length=3, max_length=40)
    reason: str = Field(pattern=r"^(damaged|wrong_item|not_as_described|no_longer_needed|other)$")
    notes: str = Field(default="", max_length=1000)

    @field_validator("notes")
    @classmethod
    def clean_notes(cls, value: str) -> str:
        return strip_controls(value, keep="\n").strip()


class ReturnResolution(BaseModel):
    """A merchant's decision on a return. `refund_status` moves the money side on its own, so a refund can be
    marked pending on approval and settled later without touching the order or the fulfillment status."""

    status: str | None = Field(default=None, pattern=r"^(approved|rejected)$")
    resolution: str = Field(default="", max_length=500)
    restock: bool = False
    refund_status: str | None = Field(default=None, pattern=r"^(pending|refunded)$")

    @field_validator("resolution")
    @classmethod
    def clean_resolution(cls, value: str) -> str:
        return strip_controls(value, keep="\n").strip()


class ReviewCreate(BaseModel):
    order_number: str = Field(min_length=4, max_length=24)
    email: str = Field(min_length=5, max_length=254)
    phone: str = Field(min_length=3, max_length=40)
    product_id: int = Field(gt=0)
    rating: int = Field(ge=1, le=5)
    title: str = Field(default="", max_length=80)
    text: str = Field(min_length=1, max_length=1000)
    display_name: str | None = Field(default=None, max_length=40)

    @field_validator("text")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return strip_controls(value, keep="\n‍")  # keep ZWJ so combined emoji stay whole

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        return strip_controls(value).strip()  # one line, so no newline is kept

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str | None) -> str | None:
        return (strip_controls(value).strip() or None) if value else None


class ReviewReply(BaseModel):
    """The merchant's public answer to a review. Empty text removes an existing reply."""

    text: str = Field(default="", max_length=1000)

    @field_validator("text")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return strip_controls(value, keep="\n‍").strip()


class MessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=2000)
    attachment_key: str | None = Field(default=None, max_length=180)
    attachment_name: str | None = Field(default=None, max_length=160)
    attachment_type: str | None = Field(default=None, max_length=60)


class EmailVerificationConfirm(BaseModel):
    token: str = Field(min_length=32, max_length=128)


class CustomerRegister(Credentials):
    name: str = Field(default="", max_length=120)


class FavoritesInput(BaseModel):
    """The browser owns the list; it sends the whole set. `merge` unions it with the account's at sign-in."""

    product_ids: list[int] = Field(default_factory=list, max_length=200)
    merge: bool = False


class CustomerAddressInput(AddressParts):
    label: str = Field(default="", max_length=40)
    recipient_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=7, max_length=40)
    address: str = Field(min_length=5, max_length=500)
    is_default: bool = False

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = normalize_phone(value)
        if not re.fullmatch(r"\+?\d{7,15}", value):
            raise ValueError("Enter a valid phone number with 7-15 digits")
        return value

    @field_validator("label", "recipient_name", "address")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return strip_controls(value, keep="\n").strip()


class StoreMemberCreate(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    role: str = Field(pattern=r"^(manager|fulfillment|support)$")

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(EMAIL_RE, value):
            raise ValueError("Enter a valid email address")
        return value


class StorefrontEventCreate(BaseModel):
    session_id: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$")
    event_type: str = Field(pattern=r"^(store_view|product_view|search|cart_add|checkout_start|checkout_complete)$")
    product_id: int | None = Field(default=None, gt=0)


class AbuseReportCreate(BaseModel):
    reason: str = Field(pattern=r"^(counterfeit|prohibited|scam|offensive|spam|other)$")
    details: str = Field(default="", max_length=1000)
    reporter_email: str = Field(default="", max_length=254)
    product_id: int | None = Field(default=None, gt=0)

    @field_validator("details")
    @classmethod
    def clean_details(cls, value: str) -> str:
        return strip_controls(value, keep="\n").strip()

    @field_validator("reporter_email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if value and not re.fullmatch(EMAIL_RE, value):
            raise ValueError("Enter a valid email address")
        return value


class SuspensionUpdate(BaseModel):
    """Suspending or reactivating is high risk, so the admin re-enters their own password every time."""

    suspended: bool
    reason: str = Field(default="", max_length=200)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str) -> str:
        return strip_controls(value).strip()


Money = Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)]


class ShippingMethodInput(BaseModel):
    name: OneLine = Field(min_length=1, max_length=80)
    fee: Money = Decimal("0.00")
    free_over: Money | None = None  # the fee is waived when the bag's subtotal reaches this
    estimate: OneLine = Field(default="", max_length=120)
    instructions: str = Field(default="", max_length=500)  # pickup address and hours; shown at checkout
    cod_allowed: bool = True

    @field_validator("instructions")
    @classmethod
    def clean_instructions(cls, value: str) -> str:
        return strip_controls(value, keep="\n").strip()


class ShippingRuleInput(AddressParts):
    country: str = Field(max_length=2, pattern=r"^[A-Z]{2}$")


class ShippingZoneInput(BaseModel):
    name: OneLine = Field(min_length=1, max_length=80)
    rules: list[ShippingRuleInput] = Field(min_length=1, max_length=100)
    methods: list[ShippingMethodInput] = Field(min_length=1, max_length=10)


class ShippingQuoteRequest(AddressParts):
    subtotal: Money | None = None


class DiscountCodeInput(BaseModel):
    code: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    kind: str = Field(pattern=r"^(percent|fixed|free_shipping)$")
    value: Money = Decimal("0.00")
    min_subtotal: Money = Decimal("0.00")
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    max_uses: int | None = Field(default=None, ge=1, le=1000000)
    per_buyer_limit: int | None = Field(default=None, ge=1, le=1000)
    active: bool = True
    product_ids: list[int] = Field(default_factory=list, max_length=200)
    categories: list[OneLine] = Field(default_factory=list, max_length=50)

    @field_validator("code")
    @classmethod
    def upper_code(cls, value: str) -> str:
        return value.upper()


class AbuseReportResolution(BaseModel):
    status: str = Field(pattern=r"^(reviewing|resolved|dismissed)$")
    resolution: str = Field(default="", max_length=500)

    @field_validator("resolution")
    @classmethod
    def clean_resolution(cls, value: str) -> str:
        return strip_controls(value, keep="\n").strip()
