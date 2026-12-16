"""Preserve the exact bytes of non-ASCII cookies issued by the web sign-in flow."""

from __future__ import annotations

from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx


class WebCookies(httpx.Cookies):
    def __init__(self) -> None:
        super().__init__(CookieJar(policy=DefaultCookiePolicy(
            strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain,
        )))

    def attach(self, client: httpx.Client | httpx.AsyncClient) -> None:
        # HTTPX otherwise tries to serialize the same cookies as ASCII before hooks run.
        client.cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=()))
        if isinstance(client, httpx.AsyncClient):
            client.event_hooks["request"].append(self._async_send)
            client.event_hooks["response"].append(self._async_receive)
        else:
            client.event_hooks["request"].append(self._send)
            client.event_hooks["response"].append(self._receive)

    def _send(self, request: httpx.Request) -> None:
        # Leave this encoding on the request because HTTPX also reads its
        # headers when extracting cookies from the response.
        request.headers.encoding = "iso-8859-1"
        self.set_cookie_header(request)

    def _receive(self, response: httpx.Response) -> None:
        encoding = response.headers.encoding
        try:
            response.headers.encoding = "iso-8859-1"
            self.extract_cookies(response)
        finally:
            response.headers.encoding = encoding

    async def _async_send(self, request: httpx.Request) -> None:
        self._send(request)

    async def _async_receive(self, response: httpx.Response) -> None:
        self._receive(response)
