"""Test order submission and leverage acknowledgements without an exchange connection."""

from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from ..core.exceptions import ExternalServiceError
from ..core.okx_client import okx_client
from .server import call_tool
from .tools.trade import PlaceOrderInput, place_order_tool


class OrderSubmissionTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.requests = []
        self.leverage_response = {"instId": "BTC-USDT-SWAP", "lever": "10.0", "mgnMode": "cross"}
        self.order_response = {"ordId": "simulated-order", "sCode": "0"}
        self.order_timeout = False
        settings = SimpleNamespace(
            okx_passphrase=SecretStr("test"),
            okx_api_key=SecretStr("test"),
            okx_secret_key=SecretStr("test"),
            okx_use_simulated=True,
            okx_base_url="https://example.test",
            okx_http_max_retries=3,
            okx_http_retry_backoff=0,
        )
        settings_patch = patch.object(okx_client, "_settings", settings)
        transport_patch = patch("agent.core.okx_client.async_http_client", self.mock_client)
        for patcher in (settings_patch, transport_patch):
            patcher.start()
            self.addCleanup(patcher.stop)

    @asynccontextmanager
    async def mock_client(self, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.respond), **kwargs) as client:
            yield client

    def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((path, json.loads(request.content)))
        if path == "/api/v5/account/set-leverage":
            return httpx.Response(200, json={"code": "0", "data": [self.leverage_response]})
        self.assertEqual(path, "/api/v5/trade/order")
        if self.order_timeout:
            raise httpx.ReadTimeout("test", request=request)
        return httpx.Response(200, json={"code": "0", "data": [self.order_response]})

    async def submit(self, **details):
        payload = {"instId": "BTC-USDT-SWAP", "tdMode": "cross", "side": "sell",
                   "posSide": "long", "ordType": "market", "sz": "0.01", "lever": "10", **details}
        return await place_order_tool.fn(PlaceOrderInput.model_validate(payload))

    async def test_cross_leverage_confirmed_before_sending_position_side(self):
        result = await call_tool("place_order", {"order": {
            "instId": "BTC-USDT-SWAP", "tdMode": "cross", "side": "sell",
            "posSide": "long", "ordType": "market", "sz": "0.01", "lever": "10",
        }})
        self.assertEqual(result["data"][0]["ordId"], "simulated-order")
        self.assertEqual(self.requests, [
            ("/api/v5/account/set-leverage", {"instId": "BTC-USDT-SWAP", "lever": "10", "mgnMode": "cross"}),
            ("/api/v5/trade/order", {"instId": "BTC-USDT-SWAP", "tdMode": "cross", "side": "sell",
                                   "posSide": "long", "ordType": "market", "sz": "0.01"}),
        ])

    async def test_isolated_omits_net_side_from_leverage_request(self):
        self.leverage_response.update(mgnMode="isolated", posSide="")
        await self.submit(tdMode="isolated", posSide="net", reduceOnly=True)
        self.assertNotIn("posSide", self.requests[0][1])
        self.assertEqual(self.requests[1][1]["posSide"], "net")
        self.assertIs(self.requests[1][1]["reduceOnly"], True)

    async def test_wrong_leverage_confirmation_prevents_order(self):
        self.leverage_response["lever"] = "5"
        with self.assertRaisesRegex(ExternalServiceError, "did not confirm"):
            await self.submit()
        self.assertEqual([path for path, _ in self.requests], ["/api/v5/account/set-leverage"])

    async def test_rejected_order_with_success_envelope_raises(self):
        self.order_response.update(sCode="51000", sMsg="Invalid order")
        with self.assertRaisesRegex(ExternalServiceError, "51000 Invalid order"):
            await self.submit(lever=None)

    async def test_ambiguous_order_is_sent_once(self):
        self.order_timeout = True
        with self.assertRaisesRegex(ExternalServiceError, "outcome is unknown"):
            await self.submit(lever=None)
        self.assertEqual([path for path, _ in self.requests], ["/api/v5/trade/order"])

    async def test_invalid_leverage_is_rejected_before_any_request(self):
        for lever in ("", "0", "-10", "NaN"):
            with self.subTest(lever=lever), self.assertRaisesRegex(ValueError, "finite positive"):
                await self.submit(lever=lever)
        with self.assertRaisesRegex(ValueError, "cross or isolated"):
            await self.submit(tdMode="cash")
        self.assertEqual(self.requests, [])
