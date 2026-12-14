"""Services for the Picnic integration."""

from enum import StrEnum
from typing import Any, cast

import probatio
from python_picnic_api2 import PicnicAPI, PicnicAPIError, PicnicParseError
from python_picnic_api2.models import Delivery, OrderArticle, OrderLine
import requests

from homeassistant.const import CommonServiceArgument
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, service

from .const import ATTR_PRODUCT_IDENTIFIERS, DOMAIN
from .coordinator import PicnicConfigEntry


class PicnicService(StrEnum):
    """Store keys for Picnic services."""

    ADD_PRODUCT = "add_product"
    GET_DELIVERY = "get_delivery"
    GET_ARTICLE = "get_article"


class PicnicServiceArgument(StrEnum):
    """Store keys for Picnic service arguments."""

    PRODUCT_ID = "product_id"
    GTIN = "gtin"
    PRODUCT_NAME = "product_name"
    AMOUNT = "amount"
    DELIVERY_ID = "delivery_id"
    STATUS = "status"


class DeliveryStatus(StrEnum):
    """Which delivery get_delivery returns when no ID is given."""

    COMPLETED = "completed"
    CURRENT = "current"


class PicnicServiceException(Exception):
    """Exception for Picnic services."""


def validate_gtin(value: str) -> str:
    """Validate the format and check digit of a GTIN."""
    if (
        len(value) not in (8, 12, 13, 14)
        or not value.isascii()
        or not value.isdecimal()
    ):
        raise probatio.Invalid("GTIN must contain 8, 12, 13 or 14 digits")

    checksum = sum(
        int(digit) * (1 if index % 2 == 0 else 3)
        for index, digit in enumerate(reversed(value))
    )
    if checksum % 10:
        raise probatio.Invalid("GTIN check digit is invalid")
    return value


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register services for the Picnic integration, if not registered yet."""

    async def async_add_product_service(call: ServiceCall):
        api_client = await get_api_client(
            hass, call.data[CommonServiceArgument.CONFIG_ENTRY_ID]
        )
        await handle_add_product(hass, api_client, call)

    hass.services.async_register(
        DOMAIN,
        PicnicService.ADD_PRODUCT,
        async_add_product_service,
        schema=probatio.Schema(
            {
                probatio.Required(CommonServiceArgument.CONFIG_ENTRY_ID): cv.string,
                probatio.Exclusive(
                    PicnicServiceArgument.PRODUCT_ID, ATTR_PRODUCT_IDENTIFIERS
                ): cv.string,
                probatio.Exclusive(
                    PicnicServiceArgument.PRODUCT_NAME, ATTR_PRODUCT_IDENTIFIERS
                ): cv.string,
                probatio.Exclusive(
                    PicnicServiceArgument.GTIN, ATTR_PRODUCT_IDENTIFIERS
                ): probatio.All(cv.string, validate_gtin),
                probatio.Optional(PicnicServiceArgument.AMOUNT): probatio.All(
                    probatio.Coerce(int), probatio.Range(min=1)
                ),
            }
        ),
    )

    async def async_get_delivery_service(call: ServiceCall) -> ServiceResponse:
        api_client = await get_api_client(
            hass, call.data[CommonServiceArgument.CONFIG_ENTRY_ID]
        )
        return await handle_get_delivery(hass, api_client, call)

    hass.services.async_register(
        DOMAIN,
        PicnicService.GET_DELIVERY,
        async_get_delivery_service,
        schema=probatio.Schema(
            {
                probatio.Required(CommonServiceArgument.CONFIG_ENTRY_ID): cv.string,
                probatio.Exclusive(
                    PicnicServiceArgument.DELIVERY_ID, "delivery"
                ): cv.string,
                probatio.Exclusive(
                    PicnicServiceArgument.STATUS, "delivery"
                ): probatio.In([status.value for status in DeliveryStatus]),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_get_article_service(call: ServiceCall) -> ServiceResponse:
        api_client = await get_api_client(
            hass, call.data[CommonServiceArgument.CONFIG_ENTRY_ID]
        )
        return await handle_get_article(hass, api_client, call)

    hass.services.async_register(
        DOMAIN,
        PicnicService.GET_ARTICLE,
        async_get_article_service,
        schema=probatio.Schema(
            {
                probatio.Required(CommonServiceArgument.CONFIG_ENTRY_ID): cv.string,
                probatio.Required(PicnicServiceArgument.GTIN): probatio.All(
                    cv.string, validate_gtin
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )


async def get_api_client(hass: HomeAssistant, config_entry_id: str) -> PicnicAPI:
    """Get the right Picnic API client based on the config entry id."""
    entry: PicnicConfigEntry = service.async_get_config_entry(
        hass, DOMAIN, config_entry_id
    )
    return entry.runtime_data.picnic_api_client


async def handle_add_product(
    hass: HomeAssistant, api_client: PicnicAPI, call: ServiceCall
) -> None:
    """Handle the call for the add_product service."""
    product_id = call.data.get(PicnicServiceArgument.PRODUCT_ID)
    if gtin := call.data.get(PicnicServiceArgument.GTIN):
        try:
            article = await hass.async_add_executor_job(
                api_client.get_article_by_gtin, gtin
            )
        except (requests.RequestException, PicnicParseError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="gtin_lookup_failed",
            ) from err

        if article is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="gtin_not_found",
                translation_placeholders={"gtin": gtin},
            )
        product_id = article.id
    elif not product_id:
        product_id = await hass.async_add_executor_job(
            product_search,
            api_client,
            cast(str, call.data[PicnicServiceArgument.PRODUCT_NAME]),
        )

    if not product_id:
        raise PicnicServiceException("No product found or no product ID given!")

    await hass.async_add_executor_job(
        api_client.add_product,
        product_id,
        call.data.get(PicnicServiceArgument.AMOUNT, 1),
    )


async def handle_get_article(
    hass: HomeAssistant, api_client: PicnicAPI, call: ServiceCall
) -> ServiceResponse:
    """Handle the call for the get_article service: look a barcode up at Picnic."""
    gtin = call.data[PicnicServiceArgument.GTIN]
    try:
        article = await hass.async_add_executor_job(
            api_client.get_article_by_gtin, gtin
        )
    except (requests.RequestException, PicnicAPIError, PicnicParseError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="gtin_lookup_failed",
        ) from err

    if article is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="gtin_not_found",
            translation_placeholders={"gtin": gtin},
        )
    return {
        "id": article.id,
        "name": article.name,
        "unit_quantity": article.unit_quantity,
    }


def product_search(api_client: PicnicAPI, product_name: str | None) -> str | None:
    """Query the api client for the product name."""
    if product_name is None:
        return None

    search_result = api_client.search(product_name)

    if not search_result or not search_result.items:
        return None

    # Return the first valid result
    for item in search_result.items:
        if item.name:
            return str(item.id)

    return None


async def handle_get_delivery(
    hass: HomeAssistant, api_client: PicnicAPI, call: ServiceCall
) -> ServiceResponse:
    """Handle the call for the get_delivery service."""
    status = DeliveryStatus(
        call.data.get(PicnicServiceArgument.STATUS, DeliveryStatus.COMPLETED)
    )
    try:
        delivery = await hass.async_add_executor_job(
            fetch_delivery,
            api_client,
            call.data.get(PicnicServiceArgument.DELIVERY_ID),
            status,
        )
    except (requests.RequestException, PicnicAPIError, PicnicParseError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="delivery_lookup_failed",
        ) from err

    if delivery is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=(
                "no_current_delivery"
                if status is DeliveryStatus.CURRENT
                else "no_completed_delivery"
            ),
        )
    return delivery_to_response(delivery)


def fetch_delivery(
    api_client: PicnicAPI,
    delivery_id: str | None,
    status: DeliveryStatus = DeliveryStatus.COMPLETED,
) -> Delivery | None:
    """Fetch a delivery: by ID, the last completed one, or the next current one."""
    if delivery_id is None:
        summaries = [
            summary
            for summary in api_client.get_deliveries()
            if summary.status == status.upper()
        ]
        if not summaries:
            return None
        # Deliveries come newest first, so the next current delivery is the
        # last CURRENT one and the last completed delivery the first COMPLETED.
        summary = summaries[-1] if status is DeliveryStatus.CURRENT else summaries[0]
        delivery_id = cast(str, summary.delivery_id)
    return api_client.get_delivery(delivery_id)


def _article_quantity(article: OrderArticle) -> int:
    """Return the ordered quantity of an article, 1 when not reported."""
    for decorator in article.decorators:
        if decorator.type == "QUANTITY" and decorator.quantity:
            return decorator.quantity
    return 1


def _line_price(line: OrderLine) -> float | None:
    """Return what was paid for an order line, in euros.

    The articles inside a delivery carry a placeholder price; only the
    order line holds the real one.
    """
    price = line.display_price if line.display_price is not None else line.price
    return price / 100 if price is not None else None


def delivery_to_response(delivery: Delivery) -> dict[str, Any]:
    """Convert a delivery to the get_delivery service response."""
    products = [
        {
            "id": article.id,
            "name": article.name,
            "unit_quantity": article.unit_quantity,
            "quantity": _article_quantity(article),
            "price": _line_price(line),
        }
        for order in delivery.orders
        for line in order.items
        for article in line.items
    ]
    return {
        "delivery_id": delivery.delivery_id,
        "status": delivery.status,
        "slot_start": delivery.slot.window_start if delivery.slot else None,
        "slot_end": delivery.slot.window_end if delivery.slot else None,
        "products": products,
    }
