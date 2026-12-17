"""Async client for the umweltprofis.at pickup calendar.

The site is a TYPO3/Extbase app without a public API. The flow is:

1. GET the calendar page -> session cookie, hidden form tokens and the
   ``ajax*Url`` lookup endpoints signed with a cHash. Send the selected ID
   as a query parameter or substitute it into a legacy placeholder.
2. Lookups return JSON lists of ``{"uid": ..., "title": ...}``.
3. POST the chosen location to the form action; the location is stored in
   the session (``fe_typo_user`` cookie).
4. GET the calendar page again -> the pickup table is rendered server side.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp

from .parser import (
    PLACEHOLDER,
    PLACEHOLDER2,
    Pickup,
    filter_pickups,
    parse_ajax_urls,
    parse_districts,
    parse_location_form,
    parse_pickups,
    parse_redirect,
    parse_type_intervals,
)

BASE_URL = "https://www.ooe-umweltverbaende.at"
CALENDAR_PAGE = f"{BASE_URL}/linz-land/module/wann-wird-mein-abfall-abgeholt.html"
LEGACY_HOSTS = frozenset({"umweltprofis.at", "www.umweltprofis.at"})
FORM_PREFIX = "tx_ecxumweltprofis_pi2"
TIMEOUT = aiohttp.ClientTimeout(total=30)
HEADERS = {"User-Agent": "AbfallOoe-Loxone-Bridge"}


class AbfallOoeError(Exception):
    """Base error."""


class AbfallOoeConnectionError(AbfallOoeError):
    """The site could not be reached or answered with an error."""

    def __init__(self, message: str, *, stage: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.status = status


class AbfallOoeParseError(AbfallOoeError):
    """The site's markup changed and could not be parsed."""

    def __init__(self, message: str, *, stage: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage


@dataclass(frozen=True)
class Location:
    """IDs of a fully selected address."""

    district: str
    city: str
    street: str
    house_number: str


@dataclass(frozen=True)
class CalendarData:
    """Result of a calendar fetch."""

    pickups: list[Pickup]
    type_intervals: dict[str, dict[str, str]]


@dataclass(frozen=True)
class FetchedResponse:
    """Response text plus the final URL after any HTTP redirects."""

    text: str
    url: str
    redirected: bool


def resolve_site_url(url: str, base_url: str) -> str:
    """Resolve a page URL and rebase legacy same-site links onto its origin."""
    resolved = urljoin(base_url, url)
    target = urlsplit(resolved)
    origin = urlsplit(base_url)
    if target.hostname and target.hostname.casefold() in LEGACY_HOSTS:
        target = target._replace(scheme=origin.scheme, netloc=origin.netloc)
    return urlunsplit(target)


class AbfallOoeClient:
    """Talks to umweltprofis.at.

    The session must have its own cookie jar: the selected location lives in
    the server-side session, so it must not be shared with other users of the
    session.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._page: FetchedResponse | None = None

    async def _request(self, method: str, url: str, *, stage: str, **kwargs) -> FetchedResponse:
        try:
            async with self._session.request(
                method, url, headers=HEADERS, timeout=TIMEOUT, **kwargs
            ) as resp:
                resp.raise_for_status()
                return FetchedResponse(await resp.text(), str(resp.url), bool(resp.history))
        except aiohttp.ClientResponseError as err:
            raise AbfallOoeConnectionError(
                f"{method} request failed with HTTP {err.status}",
                stage=stage,
                status=err.status,
            ) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise AbfallOoeConnectionError(
                f"{method} request failed ({type(err).__name__})", stage=stage
            ) from err

    async def _load_page(self, force: bool = False) -> FetchedResponse:
        if self._page is None or force:
            self._page = await self._request("GET", CALENDAR_PAGE, stage="load_calendar_page")
        return self._page

    async def _lookup(
        self, name: str, value: str, value2: str | None = None, *, field: str | None = None
    ) -> dict[str, str]:
        page = await self._load_page()
        urls = parse_ajax_urls(page.text)
        if name not in urls:
            raise AbfallOoeParseError(f"Lookup endpoint {name} not found on page", stage=name)
        url = resolve_site_url(urls[name], page.url)
        if field is not None and PLACEHOLDER not in url:
            response = await self._request(
                "GET", url, stage=name, params={f"{FORM_PREFIX}[{field}]": str(value)}
            )
        else:
            url = url.replace(PLACEHOLDER, str(value))
            if value2 is not None:
                url = url.replace(PLACEHOLDER2, str(value2))
            response = await self._request("GET", url, stage=name)
        try:
            items = json.loads(response.text)
        except ValueError as err:
            raise AbfallOoeParseError(f"{name} did not return JSON", stage=name) from err
        if not isinstance(items, list):
            raise AbfallOoeParseError(f"{name} returned an unexpected JSON structure", stage=name)
        result = {}
        for item in items:
            if not isinstance(item, dict) or item.get("uid") is None:
                raise AbfallOoeParseError(f"{name} returned an invalid lookup item", stage=name)
            title = str(item.get("title", "")).strip()
            if title:
                result[str(item["uid"])] = title
        return result

    async def get_districts(self) -> dict[str, str]:
        page = await self._load_page()
        districts = parse_districts(page.text)
        if not districts:
            raise AbfallOoeParseError("District list not found on page", stage="parse_districts")
        return districts

    async def get_cities(self, district: str) -> dict[str, str]:
        return await self._lookup("ajaxCityUrl", district, field="district")

    async def get_streets(self, city: str) -> dict[str, str]:
        return await self._lookup("ajaxStreetUrl", city, field="city")

    async def get_house_numbers(self, street: str) -> dict[str, str]:
        return await self._lookup("ajaxHouseNumberUrl", street, field="street")

    async def get_intervals(self, street: str, house_number: str) -> dict[str, str]:
        return await self._lookup("ajaxIntervalUrl", house_number, street)

    async def get_calendar(self, location: Location) -> CalendarData:
        """Select the location in the session and return its pickups."""
        page = await self._load_page(force=True)
        form = parse_location_form(page.text)
        if form is None:
            raise AbfallOoeParseError("Location form not found on page", stage="parse_location_form")

        data = dict(form.hidden_fields)
        data.update(
            {
                f"{FORM_PREFIX}[location][district]": location.district,
                f"{FORM_PREFIX}[location][city]": location.city,
                f"{FORM_PREFIX}[location][street]": location.street,
                f"{FORM_PREFIX}[location][houseNumber]": location.house_number,
            }
        )
        form_url = resolve_site_url(form.action, page.url)
        post_response = await self._request(
            "POST", form_url, data=data, stage="submit_address"
        )

        redirect_url = parse_redirect(post_response.text)
        if not redirect_url and post_response.redirected:
            calendar = self._parse_calendar(post_response.text)
            if calendar.pickups:
                return calendar
        calendar_url = (
            resolve_site_url(redirect_url, post_response.url)
            if redirect_url
            else page.url
        )
        calendar_page = await self._request(
            "GET", calendar_url, stage="fetch_selected_calendar"
        )
        return self._parse_calendar(calendar_page.text)

    @staticmethod
    def _parse_calendar(page: str) -> CalendarData:
        try:
            pickups = parse_pickups(page)
        except ValueError as err:
            raise AbfallOoeParseError(
                "Selected calendar contained a malformed pickup row",
                stage="parse_selected_calendar",
            ) from err
        return CalendarData(pickups, parse_type_intervals(page))

    async def get_pickups(
        self, location: Location, interval: str | None, interval_title: str | None = None
    ) -> list[Pickup]:
        """Pickups for the location, reduced to the chosen interval."""
        calendar = await self.get_calendar(location)
        return filter_pickups(
            calendar.pickups, calendar.type_intervals, interval, interval_title
        )
