import aiohttp
from unittest import IsolatedAsyncioTestCase

from tests import support  # Make the standalone bridge modules importable.
from abfall_ooe.api import (
    BASE_URL,
    AbfallOoeConnectionError,
    AbfallOoeClient,
    AbfallOoeParseError,
    Location,
    resolve_site_url,
)


class _Response:
    def __init__(self, text, url, history=()):
        self._text = text
        self.url = url
        self.history = history

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def raise_for_status(self):
        return None

    async def text(self):
        return self._text


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


class _FailingResponse:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def raise_for_status(self):
        raise aiohttp.ClientResponseError(
            request_info=None,
            history=(),
            status=503,
        )


class _FailingSession:
    def request(self, *_args, **_kwargs):
        return _FailingResponse()


class AbfallOoeClientTests(IsolatedAsyncioTestCase):
    async def test_upstream_http_error_keeps_safe_stage_and_status(self):
        client = AbfallOoeClient(_FailingSession())
        with self.assertRaises(AbfallOoeConnectionError) as caught:
            await client._request(
                "GET",
                "https://example.invalid/private-query-value",
                stage="fetch_selected_calendar",
            )

        self.assertEqual(caught.exception.stage, "fetch_selected_calendar")
        self.assertEqual(caught.exception.status, 503)
        self.assertNotIn("private-query-value", str(caught.exception))

    async def test_get_calendar_keeps_form_and_redirect_on_final_site_origin(self):
        origin = BASE_URL
        page_url = f"{origin}/linz-land/module/wann-wird-mein-abfall-abgeholt.html"
        form_page = (
            '<form id="choose-location-form" '
            'action="/linz-land/module/wann-wird-mein-abfall-abgeholt.html?tx=1">'
            '<input type="hidden" name="token" value="abc"></form>'
        )
        post_url = f"{origin}/linz-land/module/post/submit-result"
        selected_url = f"{origin}/linz-land/module/post/calendar-selected.html?cHash=xyz"
        calendar_html = (
            '<div data-value="Bioabfall" id="row1-1" '
            'class="waste-type-t432 interval-type-o1"></div>'
            '<div data-value="14.10.2026" id="row2-1"></div>'
            '<div data-value="zum angegebenem Datum" id="row3-1"></div>'
        )
        session = _Session(
            [
                _Response(form_page, page_url),
                _Response("redirect: calendar-selected.html?cHash=xyz", post_url),
                _Response(calendar_html, selected_url),
            ]
        )
        client = AbfallOoeClient(session)

        calendar = await client.get_calendar(Location("d1", "c2", "s3", "h4"))

        self.assertEqual(session.calls[0][1], page_url)
        self.assertEqual(session.calls[1][1], f"{origin}/linz-land/module/wann-wird-mein-abfall-abgeholt.html?tx=1")
        self.assertEqual(session.calls[2][1], selected_url)
        self.assertEqual(session.calls[1][2]["data"]["token"], "abc")
        self.assertEqual(
            session.calls[1][2]["data"]["tx_ecxumweltprofis_pi2[location][houseNumber]"],
            "h4",
        )
        self.assertTrue(calendar.pickups)

    async def test_get_calendar_without_redirect_fetches_final_form_page_url(self):
        page_url = f"{BASE_URL}/linz-land/module/wann-wird-mein-abfall-abgeholt.html"
        form_page = '<form id="choose-location-form" action="/select"></form>'
        calendar_html = (
            '<div data-value="Bioabfall" id="row1-1" '
            'class="waste-type-t432 interval-type-o1"></div>'
            '<div data-value="14.10.2026" id="row2-1"></div>'
            '<div data-value="zum angegebenem Datum" id="row3-1"></div>'
        )
        session = _Session(
            [
                _Response(form_page, page_url),
                _Response("address selected", f"{BASE_URL}/select/result"),
                _Response(calendar_html, page_url),
            ]
        )
        client = AbfallOoeClient(session)

        await client.get_calendar(Location("d1", "c2", "s3", "h4"))

        self.assertEqual(session.calls[2][1], page_url)

    async def test_get_calendar_uses_calendar_returned_after_http_redirect(self):
        selected_url = f"{BASE_URL}/selected"
        calendar_html = (
            '<div data-value="Bioabfall" id="row1-1" class="waste-type-t432 interval-type-o1"></div>'
            '<div data-value="14.10.2026" id="row2-1"></div>'
            '<select id="type-selector-t432"><option value="o1">Weekly</option></select>'
        )
        for extra_row in ("", '<div data-value="bad date" id="row2-2"></div>'):
            with self.subTest(malformed=bool(extra_row)):
                session = _Session([
                    _Response('<form id="choose-location-form" action="/select"></form>', BASE_URL),
                    # aiohttp returns the final response and records the 303 in its history.
                    _Response(calendar_html + extra_row, selected_url, history=(303,)),
                ])
                client = AbfallOoeClient(session)
                location = Location("d1", "c2", "s3", "h4")
                if extra_row:
                    with self.assertRaises(AbfallOoeParseError):
                        await client.get_calendar(location)
                else:
                    calendar = await client.get_calendar(location)
                    self.assertEqual([row.waste_type for row in calendar.pickups], ["Bioabfall"])
                    self.assertEqual(calendar.type_intervals, {"t432": {"o1": "Weekly"}})
                self.assertEqual([method for method, *_ in session.calls], ["GET", "POST"])

    async def test_lookup_rebases_legacy_absolute_endpoint_and_preserves_query(self):
        page_url = f"{BASE_URL}/linz-land/module/calendar.html"
        endpoint = (
            "https://www.umweltprofis.at/linz-land/module/cities.html"
            "?district%5D=%23%23%23REPLACE%23%23%23&cHash=keep-me"
        )
        session = _Session(
            [
                _Response(f"var ajaxCityUrl = '{endpoint}';", page_url),
                _Response('[{"uid":"2","title":"Pfarrkirchen"}]', endpoint),
            ]
        )
        client = AbfallOoeClient(session)

        result = await client.get_cities("district-7")

        self.assertEqual(result, {"2": "Pfarrkirchen"})
        self.assertEqual(
            session.calls[1][1],
            f"{BASE_URL}/linz-land/module/cities.html?district%5D=district-7&cHash=keep-me",
        )

    async def test_signed_lookup_urls_send_selection_as_query_parameter(self):
        for method, name, field in (
            ("get_cities", "ajaxCityUrl", "district"),
            ("get_streets", "ajaxStreetUrl", "city"),
            ("get_house_numbers", "ajaxHouseNumberUrl", "street"),
        ):
            with self.subTest(field=field):
                endpoint = f"{BASE_URL}/lookup?cHash=keep-me"
                session = _Session([
                    _Response(f"var {name} = '{endpoint}';", BASE_URL),
                    _Response('[{"uid":2,"title":"Result"}]', endpoint),
                ])
                client = AbfallOoeClient(session)

                self.assertEqual(await getattr(client, method)("10"), {"2": "Result"})
                self.assertEqual(session.calls[1][1], endpoint)
                self.assertEqual(
                    session.calls[1][2]["params"], {f"tx_ecxumweltprofis_pi2[{field}]": "10"}
                )

    def test_resolve_site_url_rebases_only_legacy_same_site_hosts(self):
        self.assertEqual(
            resolve_site_url("/calendar?x=1", f"{BASE_URL}/page"),
            f"{BASE_URL}/calendar?x=1",
        )
        self.assertEqual(
            resolve_site_url("https://www.umweltprofis.at/a?x=1", BASE_URL),
            f"{BASE_URL}/a?x=1",
        )
        self.assertEqual(
            resolve_site_url("https://other.example/a?x=1", BASE_URL),
            "https://other.example/a?x=1",
        )
