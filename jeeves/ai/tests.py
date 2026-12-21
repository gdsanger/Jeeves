import datetime
from decimal import Decimal
from unittest import mock

from django.test import TestCase, override_settings

from jeeves.ai import gateway
from jeeves.ai.gateway import BudgetExceeded, GatewayError, Message, ModelChoice, NoPrice
from jeeves.ai.models import AiCall, ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.anthropic import FALLBACK_BETA, AnthropicProvider
from jeeves.ai.providers.base import CompletionRequest, ProviderError, ProviderRefusal, Usage
from jeeves.ai.providers.fake import FakeProvider

CHOICE = ModelChoice("fake", "fake-model", effort="low")
HELLO = [Message("user", "Hallo")]


def price(model="fake-model", currency="EUR", **kw):
    defaults = {"input_per_mtok": Decimal("2"), "output_per_mtok": Decimal("10")}
    defaults.update(kw)
    return ModelPrice.objects.create(
        provider="fake",
        model=model,
        valid_from=datetime.date(2026, 1, 1),
        currency=currency,
        **defaults,
    )


@override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="10", JEEVES_USD_EUR_RATE="0.5")
class GatewayTests(TestCase):
    def test_call_is_booked_with_cost_from_own_price_table(self):
        price()
        with override_provider("fake", FakeProvider(text="Antwort")) as fake:
            result = gateway.complete(CHOICE, system="s", messages=HELLO, skill="demo")
        self.assertEqual(result.text, "Antwort")
        self.assertEqual(fake.requests[0].effort, "low")
        call = AiCall.objects.get()
        self.assertEqual(call.status, AiCall.Status.OK)
        # 1000 in x 2/M + 500 out x 10/M = 0.002 + 0.005
        self.assertEqual(call.cost_eur, Decimal("0.007000"))
        self.assertEqual(call.skill, "demo")

    def test_usd_prices_are_converted(self):
        price(currency="USD")
        with override_provider("fake", FakeProvider()):
            gateway.complete(CHOICE, system="", messages=HELLO)
        self.assertEqual(AiCall.objects.get().cost_eur, Decimal("0.003500"))

    def test_call_without_price_is_refused_before_the_provider(self):
        with override_provider("fake", FakeProvider()) as fake, self.assertRaises(NoPrice):
            gateway.complete(CHOICE, system="", messages=HELLO)
        self.assertEqual(fake.requests, [])
        self.assertEqual(AiCall.objects.get().status, AiCall.Status.NO_PRICE)

    def test_budget_exhausted_refuses_the_call(self):
        price()
        AiCall.objects.create(
            provider="fake",
            model="fake-model",
            requested_model="fake-model",
            kind="complete",
            status="ok",
            cost_eur=Decimal("10"),
        )
        with override_provider("fake", FakeProvider()) as fake, self.assertRaises(BudgetExceeded):
            gateway.complete(CHOICE, system="", messages=HELLO)
        self.assertEqual(fake.requests, [])

    def test_fallback_model_is_booked_at_its_own_price(self):
        price()
        price(model="other", input_per_mtok=Decimal("1"), output_per_mtok=Decimal("1"))
        with override_provider("fake", FakeProvider(served_model="other")):
            gateway.complete(CHOICE, system="", messages=HELLO)
        call = AiCall.objects.get()
        self.assertEqual((call.model, call.requested_model), ("other", "fake-model"))
        self.assertEqual(call.cost_eur, Decimal("0.001500"))

    def test_refusal_and_errors_are_booked_and_raised(self):
        price()
        refusal = ProviderRefusal("no", error_type="refusal", usage=Usage(input_tokens=100))
        with (
            override_provider("fake", FakeProvider(error=refusal)),
            self.assertRaises(GatewayError),
        ):
            gateway.complete(CHOICE, system="", messages=HELLO)
        with override_provider(
            "fake", FakeProvider(error=ProviderError("x", error_type="http_500"))
        ):
            with self.assertRaises(GatewayError) as ctx:
                gateway.complete(CHOICE, system="", messages=HELLO)
        self.assertEqual(ctx.exception.error_type, "http_500")
        statuses = sorted(AiCall.objects.values_list("status", flat=True))
        self.assertEqual(statuses, ["error", "refused"])

    def test_refused_call_keeps_the_providers_explanation(self):
        """Regression: a bare ``http_400`` said nothing about why the API refused the call."""
        price()
        refused = ProviderError(
            "x", error_type="http_400", detail="invalid_request_error: schema " + "x" * 600
        )
        urn = "jeeves:skill-run:7"
        with override_provider("fake", FakeProvider(error=refused)):
            with self.assertRaises(GatewayError):
                gateway.complete(CHOICE, system="", messages=HELLO, run_urn=urn)
        call = AiCall.objects.get()
        self.assertTrue(call.error_detail.startswith("invalid_request_error: schema"))
        self.assertEqual(len(call.error_detail), 500)
        self.assertEqual(
            gateway.error_details([urn, "", "jeeves:skill-run:8"]), {urn: call.error_detail}
        )

    def test_structured_output_parses_json(self):
        price()
        with override_provider("fake", FakeProvider(text='{"status": "ok"}')) as fake:
            result = gateway.complete_structured(
                CHOICE, system="", messages=HELLO, schema={"type": "object"}
            )
        self.assertEqual(result.data, {"status": "ok"})
        self.assertEqual(fake.requests[0].json_schema, {"type": "object"})

    def test_structured_output_never_raises_on_garbage(self):
        price()
        for text in ("kein json", "[1, 2]"):
            with override_provider("fake", FakeProvider(text=text)):
                result = gateway.complete_structured(
                    CHOICE, system="", messages=HELLO, schema={"type": "object"}
                )
            self.assertIsNone(result.data)
            self.assertTrue(result.parse_error)

    def test_embeddings_are_booked(self):
        price(model="bge-m3", output_per_mtok=Decimal("0"))
        with override_provider("fake", FakeProvider(usage=Usage(input_tokens=10))):
            result = gateway.embed(ModelChoice("fake", "bge-m3"), ["a", "bb"])
        self.assertEqual(len(result.vectors), 2)
        self.assertEqual(AiCall.objects.get().kind, AiCall.Kind.EMBED)

    def test_invalid_run_urn_is_rejected(self):
        price()
        with override_provider("fake", FakeProvider()), self.assertRaises(ValueError):
            gateway.complete(CHOICE, system="", messages=HELLO, run_urn="kein urn")


class SeededPricesTests(TestCase):
    def test_claude_prices_are_seeded(self):
        models = set(
            ModelPrice.objects.filter(provider="anthropic").values_list("model", flat=True)
        )
        self.assertIn("claude-opus-5-5", models)

    def test_self_hosted_bge_m3_is_free(self):
        price = ModelPrice.objects.get(provider="embeddings", model="bge-m3")
        self.assertEqual(price.cost(input_tokens=1_000_000), 0)


class AnthropicAdapterTests(TestCase):
    def request(self, **kw):
        return CompletionRequest(
            model=kw.pop("model", "claude-opus-5-5"), system="sys", messages=HELLO, **kw
        )

    def test_params_use_output_config_and_fallbacks(self):
        params = AnthropicProvider(client=mock.Mock()).build_params(
            self.request(effort="high", json_schema={"type": "object"})
        )
        self.assertEqual(params["output_config"]["effort"], "high")
        self.assertEqual(params["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(params["betas"], [FALLBACK_BETA])
        self.assertEqual(params["fallbacks"], "default")
        self.assertNotIn("thinking", params)  # model default (adaptive)

    def test_schema_keywords_the_api_rejects_are_dropped(self):
        """Regression: ``minimum``/``maximum`` in a result schema made every call a HTTP 400."""
        schema = {
            "type": "object",
            "properties": {
                "priority": {"type": "integer", "minimum": 1, "maximum": 4},
                "maximum": {"type": "string", "minLength": 1, "maxLength": 60},
                "tags": {"type": "array", "items": {"type": "string"}, "minItems": 2},
                "when": {"type": "string", "pattern": "^[0-9]{4}$"},
            },
            "required": ["priority"],
            "additionalProperties": False,
        }
        sent = AnthropicProvider(client=mock.Mock()).build_params(self.request(json_schema=schema))[
            "output_config"
        ]["format"]["schema"]
        self.assertEqual(sent["properties"]["priority"], {"type": "integer"})
        self.assertEqual(sent["properties"]["maximum"], {"type": "string"})
        self.assertEqual(sent["properties"]["tags"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(sent["properties"]["when"]["pattern"], "^[0-9]{4}$")
        self.assertEqual(schema["properties"]["priority"]["minimum"], 1)  # caller's copy intact

    def test_constraint_only_any_of_is_dropped(self):
        """Regression: ``anyOf`` of ``required`` lists (sentry-to-agira) made every call a 400."""
        result = {
            "type": "object",
            "properties": {"title": {"type": "string"}, "reason_code": {"type": "string"}},
            "anyOf": [{"required": ["title"]}, {"required": ["reason_code"]}],
            "additionalProperties": False,
        }
        schema = {
            "type": "object",
            "properties": {"result": {"anyOf": [result, {"type": "null"}]}},
            "required": ["result"],
            "additionalProperties": False,
        }
        sent = AnthropicProvider(client=mock.Mock()).build_params(self.request(json_schema=schema))[
            "output_config"
        ]["format"]["schema"]
        branches = sent["properties"]["result"]["anyOf"]  # typed branches stay
        self.assertEqual(branches[1], {"type": "null"})
        self.assertNotIn("anyOf", branches[0])
        self.assertEqual(set(branches[0]["properties"]), {"title", "reason_code"})
        self.assertIn("anyOf", result)  # caller's copy intact, code still validates it

    def test_api_error_carries_the_apis_message(self):
        import anthropic
        import httpx

        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx.Response(400, request=request, headers={"request-id": "req_1"})
        body = {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "output_config.format:\n bad"},
        }
        client = mock.MagicMock()
        client.beta.messages.stream.side_effect = anthropic.BadRequestError(
            "bad", response=response, body=body
        )
        with self.assertRaises(ProviderError) as ctx:
            AnthropicProvider(client=client).complete(self.request())
        self.assertEqual(ctx.exception.error_type, "http_400")
        self.assertEqual(
            ctx.exception.detail,
            "invalid_request_error: output_config.format: bad (request req_1)",
        )

    def test_no_fallbacks_for_models_without_support(self):
        params = AnthropicProvider(client=mock.Mock()).build_params(
            self.request(model="claude-haiku-5-5")
        )
        self.assertNotIn("fallbacks", params)

    def _client_returning(self, message):
        client = mock.MagicMock()
        stream = client.beta.messages.stream.return_value.__enter__.return_value
        stream.get_final_message.return_value = message
        return client

    def _message(self, stop_reason="end_turn"):
        usage = mock.Mock(
            input_tokens=10,
            output_tokens=5,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=2,
        )
        text = mock.Mock(type="text", text="Hallo")
        thinking = mock.Mock(type="thinking")
        return mock.Mock(
            usage=usage, content=[thinking, text], stop_reason=stop_reason, model="claude-opus-5-5"
        )

    def test_completion_maps_text_and_usage(self):
        provider = AnthropicProvider(client=self._client_returning(self._message()))
        result = provider.complete(self.request())
        self.assertEqual(result.text, "Hallo")
        self.assertEqual(result.usage, Usage(10, 5, 0, 2))

    def test_refusal_raises(self):
        provider = AnthropicProvider(client=self._client_returning(self._message("refusal")))
        with self.assertRaises(ProviderRefusal):
            provider.complete(self.request())
