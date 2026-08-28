import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import app
import core


class PaypalGlobalBillingControlsTests(unittest.TestCase):
    def test_oaics_flow_runs_custom_checkout_through_intent_confirm(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+491234567890",
            "country": "DE",
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        }
        checkout = {
            "cs_id": "oaics_test_flow",
            "checkout_id": "oaics_test_flow",
            "processor_entity": "openai_ie",
            "stripe_publishable_key": "pk_test",
            "billing_country": "DE",
            "currency": "EUR",
            "checkout_ui_mode": "custom",
            "raw_checkout": {
                "payment_method_types": ["card", "link", "paypal"],
            },
        }
        update_payload = {
            "checkout_session": {
                "checkout_state": {
                    "total": {"total": {"minorUnitsAmount": 0}},
                },
            },
        }
        intent_payload = {
            "next_action": {
                "redirect_to_url": {
                    "url": "https://pm-redirects.stripe.com/redirect/test-oaics",
                },
            },
        }
        ba_url = "https://www.paypal.com/agreements/approve?ba_token=BA_OAICS"

        with ExitStack() as stack:
            create = stack.enter_context(patch.object(core, "opll_create_checkout", return_value=checkout))
            update = stack.enter_context(patch.object(
                core,
                "opll_chatgpt_checkout_update_promotion",
                return_value=update_payload,
            ))
            taxes = stack.enter_context(patch.object(core, "opll_chatgpt_update_paypal_oaics_taxes", return_value={}))
            sentinel = stack.enter_context(patch.object(core, "opll_paypal_oaics_sentinel_token", return_value="sentinel-test"))
            payment_method = stack.enter_context(patch.object(
                core,
                "opll_stripe_create_paypal_oaics_method",
                return_value="pm_test_oaics",
            ))
            confirmation_token = stack.enter_context(patch.object(
                core,
                "opll_stripe_create_confirmation_token",
                return_value="ctoken_test_oaics",
            ))
            checkout_confirm = stack.enter_context(patch.object(
                core,
                "opll_paypal_oaics_checkout_confirm",
                return_value={
                    "status": "success",
                    "client_secret": "seti_test_secret_oaics",
                },
            ))
            intent_confirm = stack.enter_context(patch.object(
                core,
                "opll_stripe_confirm_paypal_oaics_intent",
                return_value=intent_payload,
            ))
            follow = stack.enter_context(patch.object(
                core,
                "opll_follow_paypal_oaics_redirect",
                return_value=ba_url,
            ))

            result = core.opll_generate_paypal_oaics_link(
                "TOKEN",
                "socks5h://user:pass@main.example:1080",
                billing=billing,
                chatgpt_cookie="session=test",
            )

        self.assertEqual(ba_url, result["long_url"])
        self.assertEqual("ba", result["paypal_result_kind"])
        self.assertEqual("oaics_test_flow", result["openai_checkout_id"])
        self.assertEqual("pm_test_oaics", result["payment_method_id"])
        self.assertEqual("ctoken_test_oaics", result["confirmation_token_id"])
        create.assert_called_once()
        self.assertEqual("custom", create.call_args.kwargs["checkout_ui_mode"])
        self.assertFalse(create.call_args.kwargs["require_stripe_session"])
        self.assertEqual("plus-1-month-free", create.call_args.kwargs["promo_campaign_id"])
        self.assertIs(billing, update.call_args.kwargs["billing_profile"])
        self.assertIs(billing, taxes.call_args.args[4])
        sentinel.assert_called_once()
        self.assertIs(billing, payment_method.call_args.args[3])
        confirmation_token.assert_called_once_with(
            unittest.mock.ANY,
            "pm_test_oaics",
            "pk_test",
        )
        self.assertEqual("ctoken_test_oaics", checkout_confirm.call_args.args[3])
        self.assertEqual("sentinel-test", checkout_confirm.call_args.args[4])
        self.assertEqual("seti_test_secret_oaics", intent_confirm.call_args.args[1])
        self.assertIs(billing, intent_confirm.call_args.args[4])
        follow.assert_called_once()

    def test_oaics_flow_requires_an_explicit_zero_total(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "country": "DE",
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        }
        checkout = {
            "cs_id": "oaics_zero_check",
            "checkout_id": "oaics_zero_check",
            "processor_entity": "openai_ie",
            "stripe_publishable_key": "pk_test",
            "raw_checkout": {"payment_method_types": ["paypal"]},
        }
        invalid_updates = (
            ({"checkout_session": {"checkout_state": {}}}, "missing explicit zero total"),
            ({
                "checkout_session": {
                    "checkout_state": {
                        "total": {"total": {"minorUnitsAmount": 2000}},
                    },
                },
            }, "amount is not 0"),
        )

        for update_payload, expected_error in invalid_updates:
            with self.subTest(update_payload=update_payload), patch.object(
                core,
                "opll_create_checkout",
                return_value=checkout,
            ), patch.object(
                core,
                "opll_chatgpt_checkout_update_promotion",
                return_value=update_payload,
            ):
                with self.assertRaisesRegex(RuntimeError, expected_error):
                    core.opll_generate_paypal_oaics_link(
                        "TOKEN",
                        "socks5h://main.example:1080",
                        billing=billing,
                    )

    def test_oaics_checkout_confirm_uses_confirm_token_and_sentinel(self):
        ping_response = MagicMock(status_code=200, text="")
        ping_response.json.return_value = {}
        confirm_response = MagicMock(status_code=200, text="")
        confirm_response.json.return_value = {
            "status": "success",
            "client_secret": "seti_test_secret_value",
        }
        chatgpt = MagicMock()
        chatgpt.post.side_effect = [ping_response, confirm_response]
        checkout = {
            "checkout_id": "oaics_confirm",
            "processor_entity": "openai_ie",
        }

        with patch.object(core, "opll_build_chatgpt_session", return_value=chatgpt):
            result = core.opll_paypal_oaics_checkout_confirm(
                "TOKEN",
                checkout,
                "socks5h://main.example:1080",
                "ctoken_test",
                "sentinel-test",
                "session=test",
            )

        self.assertEqual("seti_test_secret_value", result["client_secret"])
        self.assertEqual(2, chatgpt.post.call_count)
        confirm_call = chatgpt.post.call_args_list[1]
        self.assertEqual(
            "https://chatgpt.com/backend-api/payments/checkout/confirm",
            confirm_call.args[0],
        )
        self.assertEqual("ctoken_test", confirm_call.kwargs["json"]["confirm_token"])
        self.assertNotIn("confirmation_token_id", confirm_call.kwargs["json"])
        self.assertEqual(
            "sentinel-test",
            confirm_call.kwargs["headers"]["OpenAI-Sentinel-Token"],
        )

    def test_oaics_taxes_uses_the_supplied_de_billing_profile(self):
        response = MagicMock(status_code=200, text="")
        response.json.return_value = {"success": True}
        chatgpt = MagicMock()
        chatgpt.post.return_value = response
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "country": "DE",
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        }
        checkout = {
            "checkout_id": "oaics_taxes",
            "processor_entity": "openai_ie",
        }

        with patch.object(core, "opll_build_chatgpt_session", return_value=chatgpt):
            core.opll_chatgpt_update_paypal_oaics_taxes(
                "TOKEN",
                checkout,
                "socks5h://main.example:1080",
                "session=test",
                billing,
            )

        payload = chatgpt.post.call_args.kwargs["json"]
        self.assertEqual("DE", payload["billing_country"])
        self.assertEqual("EUR", payload["currency"])
        self.assertEqual(billing["email"], payload["checkout_email"])
        self.assertEqual(billing["line1"], payload["billing_address"]["line1"])
        self.assertEqual(billing["state"], payload["billing_address"]["state"])

    def test_oaics_stripe_method_is_wrapped_in_a_confirmation_token(self):
        pm_response = MagicMock(status_code=200, text="")
        pm_response.json.return_value = {"id": "pm_test_oaics"}
        token_response = MagicMock(status_code=200, text="")
        token_response.json.return_value = {"id": "ctoken_test_oaics"}
        stripe = MagicMock()
        stripe.post.side_effect = [pm_response, token_response]
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "country": "DE",
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        }

        pm_id = core.opll_stripe_create_paypal_oaics_method(
            stripe,
            "oaics_method",
            "pk_test",
            billing,
        )
        confirmation_token_id = core.opll_stripe_create_confirmation_token(
            stripe,
            pm_id,
            "pk_test",
        )

        self.assertEqual("pm_test_oaics", pm_id)
        self.assertEqual("ctoken_test_oaics", confirmation_token_id)
        method_call, token_call = stripe.post.call_args_list
        self.assertTrue(method_call.args[0].endswith("/v1/payment_methods"))
        self.assertEqual("paypal", method_call.kwargs["data"]["type"])
        self.assertEqual(billing["email"], method_call.kwargs["data"]["billing_details[email]"])
        self.assertTrue(token_call.args[0].endswith("/v1/confirmation_tokens"))
        self.assertEqual("pm_test_oaics", token_call.kwargs["data"]["payment_method"])
        self.assertEqual("Bearer pk_test", token_call.kwargs["headers"]["Authorization"])

    def test_oaics_sentinel_is_generated_fresh_for_each_attempt(self):
        chatgpt = MagicMock()
        with patch.object(
            core,
            "opll_build_chatgpt_session",
            return_value=chatgpt,
        ), patch.object(
            core,
            "opll_gcash_checkout_approval_headers",
            side_effect=(
                {"OpenAI-Sentinel-Token": "sentinel-one"},
                {"OpenAI-Sentinel-Token": "sentinel-two"},
            ),
        ) as headers:
            first = core.opll_paypal_oaics_sentinel_token(
                "TOKEN",
                "socks5h://main.example:1080",
                "session=test",
            )
            second = core.opll_paypal_oaics_sentinel_token(
                "TOKEN",
                "socks5h://main.example:1080",
                "session=test",
            )

        self.assertEqual("sentinel-one", first)
        self.assertEqual("sentinel-two", second)
        self.assertEqual(2, headers.call_count)

    def test_oaics_intent_confirm_supports_setup_and_payment_intents(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "country": "DE",
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        }
        checkout = {"checkout_id": "oaics_intent", "processor_entity": "openai_ie"}

        for client_secret, endpoint in (
            ("seti_test_secret_value", "setup_intents/seti_test/confirm"),
            ("pi_test_secret_value", "payment_intents/pi_test/confirm"),
        ):
            with self.subTest(client_secret=client_secret):
                ip_response = MagicMock(status_code=200, text="203.0.113.10")
                confirm_response = MagicMock(status_code=200, text="")
                confirm_response.json.return_value = {
                    "next_action": {
                        "redirect_to_url": {
                            "url": "https://pm-redirects.stripe.com/redirect/test",
                        },
                    },
                }
                stripe = MagicMock()
                stripe.get.return_value = ip_response
                stripe.post.return_value = confirm_response

                core.opll_stripe_confirm_paypal_oaics_intent(
                    stripe,
                    client_secret,
                    checkout,
                    "pk_test",
                    billing,
                )

                confirm_call = stripe.post.call_args
                self.assertTrue(confirm_call.args[0].endswith(endpoint))
                self.assertEqual(
                    "203.0.113.10",
                    confirm_call.kwargs["data"][
                        "mandate_data[customer_acceptance][online][ip_address]"
                    ],
                )
                self.assertEqual(
                    "paypal",
                    confirm_call.kwargs["data"]["payment_method_data[type]"],
                )

    def test_oaics_redirect_follow_requires_a_strict_paypal_ba_url(self):
        ba_url = "https://www.paypal.com/agreements/approve?ba_token=BA_TEST"
        redirect_response = MagicMock(
            status_code=302,
            text="",
            headers={"Location": ba_url},
        )
        stripe = MagicMock()
        stripe.get.return_value = redirect_response

        result = core.opll_follow_paypal_oaics_redirect(
            stripe,
            "https://pm-redirects.stripe.com/redirect/test",
        )

        self.assertEqual(ba_url, result)
        with self.assertRaisesRegex(RuntimeError, "strict PayPal BA approval URL"):
            core.opll_follow_paypal_oaics_redirect(
                stripe,
                "https://example.test/agreements/approve?ba_token=BA_FAKE",
            )

    def test_checkout_html_403_is_not_mislabeled_as_expired_token(self):
        classified = app._classify_attempt_error(
            "checkout create failed: HTTP 403 <html><head></head></html>"
        )
        self.assertEqual(
            classified["error_category_key"],
            "checkout_edge_forbidden",
        )

    def test_web_ui_exposes_locale_email_and_21_country_controls(self):
        html = (Path(__file__).parents[1] / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="paypalGlobalLocale"', html)
        self.assertIn('id="paypalGlobalEmail"', html)
        self.assertIn('id="paypalGlobalCountry"', html)
        country_select = html.split('id="paypalGlobalCountry"', 1)[1].split("</select>", 1)[0]
        self.assertEqual(21, country_select.count("<option "))
        self.assertIn('<option value="VN">越南</option>', country_select)
        self.assertIn('<option value="PH">菲律宾</option>', country_select)
        self.assertIn('<option value="BA">', country_select)
        self.assertIn('<option value="BH">', country_select)
        self.assertIn("paypal_billing_country", html)
        self.assertIn("paypal_payment_locale", html)
        self.assertIn("paypal_billing_email", html)

    def test_all_21_profile_countries_generate_complete_billing(self):
        self.assertEqual(21, len(core.PAYPAL_GLOBAL_BILLING_COUNTRIES))
        for country in core.PAYPAL_GLOBAL_BILLING_COUNTRIES:
            with self.subTest(country=country):
                profile = core.opll_generate_paypal_global_profile(country)
                self.assertEqual(country, profile["country"])
                for key in ("name", "email", "phone", "line1", "city", "state", "postal_code"):
                    self.assertTrue(profile.get(key), f"{country} missing {key}")

    def test_vn_and_ph_use_the_new_profile_generator_pools(self):
        vn = core.opll_generate_paypal_global_profile("VN")
        ph = core.opll_generate_paypal_global_profile("PH")
        self.assertIn(vn["first_name"], core.VN_PROFILE_FIRST_NAMES)
        self.assertIn(vn["last_name"], core.VN_PROFILE_LAST_NAMES)
        self.assertTrue(vn["phone"].startswith("+84"))
        self.assertEqual("VND", core.currency_for_country("VN"))
        self.assertEqual("Asia/Ho_Chi_Minh", core.opll_browser_timezone_for_country("VN"))
        self.assertIn(ph["first_name"], core.PH_PROFILE_FIRST_NAMES)
        self.assertIn(ph["last_name"], core.PH_PROFILE_LAST_NAMES)
        self.assertTrue(ph["phone"].startswith("+63"))
        self.assertEqual("PHP", core.currency_for_country("PH"))
        self.assertEqual("Asia/Manila", core.opll_browser_timezone_for_country("PH"))

    def test_ba_and_bh_use_the_new_profile_generator_pools(self):
        ba = core.opll_generate_paypal_global_profile("BA")
        bh = core.opll_generate_paypal_global_profile("BH")
        self.assertIn(ba["first_name"], core.BA_PROFILE_FIRST_NAMES)
        self.assertIn(ba["last_name"], core.BA_PROFILE_LAST_NAMES)
        self.assertTrue(ba["phone"].startswith("+387"))
        self.assertEqual(("USD", "BAM", True), core.checkout_currency_for_country("BA"))
        self.assertEqual("Europe/Sarajevo", core.opll_browser_timezone_for_country("BA"))
        self.assertIn(bh["first_name"], core.BH_PROFILE_FIRST_NAMES)
        self.assertIn(bh["last_name"], core.BH_PROFILE_LAST_NAMES)
        self.assertTrue(bh["phone"].startswith("+973"))
        self.assertEqual(("USD", "BHD", True), core.checkout_currency_for_country("BH"))
        self.assertEqual("Asia/Bahrain", core.opll_browser_timezone_for_country("BH"))

    def test_custom_email_is_kept(self):
        profile = core.opll_generate_paypal_global_profile("GB", "buyer@example.net")
        self.assertEqual("GB", profile["country"])
        self.assertEqual("buyer@example.net", profile["email"])

    def test_all_countries_use_current_custom_cs_stage1_contract(self):
        self.assertEqual(21, len(core.PAYPAL_GLOBAL_BILLING_COUNTRIES))
        for country in core.PAYPAL_GLOBAL_BILLING_COUNTRIES:
            with self.subTest(country=country):
                contract = core.opll_paypal_global_checkout_contract(country)
                if country == "DE":
                    self.assertEqual("custom", contract["checkout_ui_mode"])
                    self.assertTrue(contract["require_stripe_session"])
                    self.assertEqual("plus-1-month-free", contract["promo_campaign_id"])
                    self.assertFalse(contract["hosted_payload_contract"])
                    self.assertEqual("paypal_promo_checkout", contract["entry_point"])
                    self.assertTrue(contract["promotion_applied_at_checkout"])
                elif country == "GB":
                    self.assertEqual("custom", contract["checkout_ui_mode"])
                    self.assertTrue(contract["require_stripe_session"])
                    self.assertEqual("plus-1-month-free", contract["promo_campaign_id"])
                    self.assertFalse(contract["hosted_payload_contract"])
                else:
                    self.assertEqual("custom", contract["checkout_ui_mode"])
                    self.assertTrue(contract["require_stripe_session"])
                    self.assertIsNone(contract["promo_campaign_id"])
                    self.assertFalse(contract["hosted_payload_contract"])

    def test_de_global_rotation_creates_paypal_promo_checkout_from_stage_one(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+491234567890",
            "country": "DE",
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        }
        create_result = {
            "cs_id": "cs_test",
            "checkout_id": "cs_test",
            "processor_entity": "openai_ie",
            "stripe_publishable_key": "pk_test",
            "billing_country": "DE",
            "currency": "EUR",
        }

        with (
            patch.object(core, "opll_generate_paypal_global_profile", return_value=billing),
            patch.object(core, "opll_create_checkout", return_value=create_result) as create_mock,
            patch.object(core, "opll_chatgpt_checkout_update_promotion") as update_mock,
            patch.object(core, "opll_build_stripe_session", return_value=object()),
            patch.object(core, "opll_stripe_init", side_effect=RuntimeError("stop after checkout")),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop after checkout"):
                core.generate_opll_paypal_global_rotation_link(
                    "TOKEN",
                    "socks5h://same.example:1080",
                    "socks5h://same.example:1080",
                    billing_country="DE",
                )

        kwargs = create_mock.call_args.kwargs
        self.assertEqual("custom", kwargs["checkout_ui_mode"])
        self.assertTrue(kwargs["require_stripe_session"])
        self.assertEqual("plus-1-month-free", kwargs["promo_campaign_id"])
        self.assertFalse(kwargs["hosted_payload_contract"])
        self.assertEqual("DE", kwargs["extra_payload"]["request_country"])
        self.assertEqual("paypal_promo_checkout", kwargs["extra_payload"]["entry_point"])
        self.assertNotIn("selected_payment_method_type", kwargs["extra_payload"])
        update_mock.assert_not_called()

    def test_hosted_checkout_contract_uses_cancel_url_without_entry_point_or_promo(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "checkout_session_id": "cs_test_hosted",
            "processor_entity": "openai_ie",
            "publishable_key": "pk_live_test",
        }
        response.text = ""
        session = MagicMock()
        session.post.return_value = response

        with patch.object(core, "opll_build_chatgpt_session", return_value=session):
            result = core.opll_create_checkout(
                "TOKEN",
                "PH",
                "PHP",
                "socks5h://main.example:1080",
                checkout_ui_mode="hosted",
                require_stripe_session=True,
                preferred_processor_entity="openai_ie",
                promo_campaign_id=None,
                hosted_payload_contract=True,
            )

        payload = session.post.call_args.kwargs["json"]
        self.assertEqual("hosted", payload["checkout_ui_mode"])
        self.assertEqual("https://chatgpt.com/#pricing", payload["cancel_url"])
        self.assertNotIn("entry_point", payload)
        self.assertNotIn("promo_campaign", payload)
        self.assertEqual("cs_test_hosted", result["cs_id"])

    def test_custom_checkout_sends_explicit_request_country(self):
        response = MagicMock(status_code=200, text="")
        response.json.return_value = {
            "checkout_session_id": "oaics_test_custom",
            "processor_entity": "openai_ie",
            "publishable_key": "pk_live_test",
        }
        session = MagicMock()
        session.post.return_value = response

        with patch.object(core, "opll_build_chatgpt_session", return_value=session):
            core.opll_create_checkout(
                "TOKEN",
                "DE",
                "EUR",
                "socks5h://main.example:1080",
                checkout_ui_mode="custom",
                require_stripe_session=False,
                promo_campaign_id="plus-1-month-free",
            )

        payload = session.post.call_args.kwargs["json"]
        self.assertEqual("DE", payload["request_country"])
        self.assertEqual(
            {"country": "DE", "currency": "EUR"},
            payload["billing_details"],
        )
        self.assertEqual(
            "plus-1-month-free",
            payload["promo_campaign"]["promo_campaign_id"],
        )

    @patch.object(core, "opll_redirect_url_after_confirm")
    @patch.object(core, "opll_find_submission_attempt", return_value={})
    @patch.object(core, "opll_stripe_confirm_paypal_inline", return_value={})
    @patch.object(core, "opll_stripe_update_tax_region", return_value={})
    @patch.object(core, "opll_stripe_context", return_value={"currency": "gbp", "checkout_amount": "0"})
    @patch.object(core, "opll_collect_payment_method_types", return_value=["paypal"])
    @patch.object(core, "opll_stripe_amount_info", return_value=("0", "test"))
    @patch.object(core, "opll_stripe_init", return_value={"stripe_hosted_url": "https://checkout.stripe.test/c/pay/cs_test"})
    @patch.object(core, "opll_build_stripe_session", return_value=object())
    @patch.object(core, "opll_chatgpt_checkout_update_promotion", return_value={"success": True})
    @patch.object(core, "opll_create_checkout")
    @patch.object(core, "opll_generate_paypal_global_profile")
    def test_selected_country_drives_checkout_without_proxy_country_parsing(
        self,
        profile_mock,
        create_mock,
        _promotion_mock,
        _session_mock,
        _init_mock,
        _amount_mock,
        _methods_mock,
        _ctx_mock,
        _tax_mock,
        _confirm_mock,
        _submission_mock,
        redirect_mock,
    ):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+441234567890",
            "country": "GB",
            "line1": "1 Test Street",
            "city": "London",
            "state": "England",
            "postal_code": "SW1A 1AA",
        }
        profile_mock.return_value = billing
        create_mock.return_value = {
            "cs_id": "cs_test",
            "checkout_id": "cs_test",
            "processor_entity": "openai_ie",
            "stripe_publishable_key": "pk_test",
            "billing_country": "GB",
            "currency": "GBP",
        }
        redirect_mock.return_value = "https://www.paypal.com/agreements/approve?ba_token=BA_TEST"

        result = core.generate_opll_paypal_global_rotation_link(
            "TOKEN",
            "socks5h://user:pass@main.example:1080",
            "socks5h://user:pass@promo.example:1080",
            billing_country="GB",
            payment_locale="fr",
            billing_email="buyer@example.net",
        )

        self.assertEqual("GB", result["billing_country"])
        self.assertEqual("GBP", result["currency"])
        self.assertEqual("fr", result["payment_locale"])
        self.assertEqual("user_selection", result["billing_country_source"])
        self.assertEqual("", result["country_proxy_hint"])
        self.assertEqual(billing, result["billing_profile"])
        profile_mock.assert_called_once_with("GB", "buyer@example.net")
        self.assertEqual("GB", create_mock.call_args.args[1])
        self.assertEqual("GBP", create_mock.call_args.args[2])
        self.assertNotIn("billing_profile", create_mock.call_args.kwargs)
        self.assertIs(billing, _tax_mock.call_args.args[4])
        self.assertIs(billing, _confirm_mock.call_args.args[-1])

    def test_non_gb_card_only_init_stops_before_invalid_paypal_confirm(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+811234567890",
            "country": "JP",
            "line1": "1 Test Street",
            "city": "Tokyo",
            "state": "Tokyo",
            "postal_code": "100-0001",
        }
        events = []
        init_payloads = iter([
            {
                "stripe_hosted_url": "https://checkout.stripe.test/c/pay/cs_test_first",
                "payment_method_types": ["card", "link"],
            },
            {
                "stripe_hosted_url": "https://checkout.stripe.test/c/pay/cs_test_after_tax",
                "payment_method_types": ["card", "link"],
            },
        ])

        def fake_init(*_args, **_kwargs):
            events.append("init")
            return next(init_payloads)

        def fake_tax(*_args, **_kwargs):
            events.append("tax")
            return {"payment_method_types": ["card", "link"]}

        with ExitStack() as stack:
            profile_mock = stack.enter_context(patch.object(core, "opll_generate_paypal_global_profile", return_value=billing))
            create_mock = stack.enter_context(patch.object(core, "opll_create_checkout", return_value={
                "cs_id": "cs_test_abc",
                "checkout_id": "cs_test_abc",
                "processor_entity": "openai_ie",
                "stripe_publishable_key": "pk_test",
                "billing_country": "JP",
                "currency": "JPY",
                "checkout_ui_mode": "hosted",
            }))
            promotion_mock = stack.enter_context(patch.object(
                core,
                "opll_chatgpt_checkout_update_promotion",
                return_value={"success": True},
            ))
            stack.enter_context(patch.object(core, "opll_build_stripe_session", return_value=object()))
            init_mock = stack.enter_context(patch.object(core, "opll_stripe_init", side_effect=fake_init))
            stack.enter_context(patch.object(core, "opll_stripe_amount_info", return_value=("0", "test")))
            stack.enter_context(patch.object(core, "opll_stripe_context", return_value={"currency": "jpy", "checkout_amount": "0"}))
            tax_mock = stack.enter_context(patch.object(core, "opll_stripe_update_tax_region", side_effect=fake_tax))
            pm_mock = stack.enter_context(patch.object(
                core, "opll_stripe_create_paypal_method", return_value="pm_test_paypal",
            ))
            confirm_mock = stack.enter_context(patch.object(core, "opll_stripe_confirm", return_value={}))
            stack.enter_context(patch.object(core, "opll_find_submission_attempt", return_value={}))
            stack.enter_context(patch.object(
                core,
                "opll_redirect_url_after_confirm",
                return_value="https://www.paypal.com/agreements/approve?ba_token=BA_TEST",
            ))

            with self.assertRaisesRegex(RuntimeError, "did not expose PayPal after billing sync"):
                core.generate_opll_paypal_global_rotation_link(
                    "TOKEN",
                    "socks5h://user:pass@main.example:1080",
                    "socks5h://user:pass@promo.example:1080",
                    billing_country="JP",
                    billing_email="buyer@example.net",
                )

        self.assertEqual(["init", "tax", "init"], events)
        self.assertEqual(1, create_mock.call_count)
        self.assertEqual("custom", create_mock.call_args_list[0].kwargs["checkout_ui_mode"])
        self.assertTrue(create_mock.call_args_list[0].kwargs["require_stripe_session"])
        self.assertIsNone(create_mock.call_args_list[0].kwargs["promo_campaign_id"])
        self.assertFalse(create_mock.call_args_list[0].kwargs["hosted_payload_contract"])
        self.assertEqual(
            {"request_country": "JP"},
            create_mock.call_args_list[0].kwargs["extra_payload"],
        )
        self.assertEqual("custom", promotion_mock.call_args.kwargs["checkout_ui_mode"])
        self.assertEqual(2, init_mock.call_count)
        self.assertEqual(1, tax_mock.call_count)
        pm_mock.assert_not_called()
        confirm_mock.assert_not_called()
        profile_mock.assert_called_once_with("JP", "buyer@example.net")

    def test_paypal_global_accepts_pm_redirect_when_ba_is_not_resolved(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+631234567890",
            "country": "PH",
            "line1": "1 Test Street",
            "city": "Manila",
            "state": "NCR",
            "postal_code": "1000",
        }
        pm_url = "https://pm-redirects.stripe.com/redirect/test_pm"
        with ExitStack() as stack:
            stack.enter_context(patch.object(core, "opll_generate_paypal_global_profile", return_value=billing))
            stack.enter_context(patch.object(core, "opll_create_checkout", return_value={
                "cs_id": "cs_test_pm",
                "checkout_id": "cs_test_pm",
                "processor_entity": "openai_ie",
                "stripe_publishable_key": "pk_test",
                "billing_country": "PH",
                "currency": "PHP",
                "checkout_ui_mode": "hosted",
            }))
            stack.enter_context(patch.object(core, "opll_chatgpt_checkout_update_promotion", return_value={"success": True}))
            stack.enter_context(patch.object(core, "opll_build_stripe_session", return_value=object()))
            stack.enter_context(patch.object(core, "opll_stripe_init", return_value={
                "stripe_hosted_url": "https://checkout.stripe.test/c/pay/cs_test_pm",
                "payment_method_types": ["card", "link", "paypal"],
            }))
            stack.enter_context(patch.object(core, "opll_stripe_amount_info", return_value=("0", "test")))
            stack.enter_context(patch.object(core, "opll_stripe_context", return_value={"currency": "php", "checkout_amount": "0"}))
            stack.enter_context(patch.object(core, "opll_stripe_update_tax_region", return_value={"payment_method_types": ["card", "link"]}))
            stack.enter_context(patch.object(core, "opll_stripe_create_paypal_method", return_value="pm_test_paypal"))
            stack.enter_context(patch.object(core, "opll_stripe_confirm", return_value={}))
            stack.enter_context(patch.object(core, "opll_find_submission_attempt", return_value={}))
            stack.enter_context(patch.object(core, "opll_redirect_url_after_confirm", return_value=pm_url))
            stack.enter_context(patch.object(core, "opll_resolve_external_redirect", return_value="https://www.paypal.com/signin"))

            result = core.generate_opll_paypal_global_rotation_link(
                "TOKEN",
                "socks5h://user:pass@main.example:1080",
                "socks5h://user:pass@promo.example:1080",
                billing_country="PH",
                billing_email="buyer@example.net",
            )

        self.assertEqual(pm_url, result["long_url"])
        self.assertEqual(pm_url, result["pm_redirect_url"])
        self.assertEqual("pm_redirect", result["paypal_result_kind"])
        self.assertEqual("ba_or_pm", result["paypal_result_mode"])
        self.assertEqual("", result["paypal_approval_url"])

    def test_gb_keeps_the_existing_early_paypal_gate(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+441234567890",
            "country": "GB",
            "line1": "1 Test Street",
            "city": "London",
            "state": "England",
            "postal_code": "SW1A 1AA",
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(core, "opll_generate_paypal_global_profile", return_value=billing))
            stack.enter_context(patch.object(core, "opll_create_checkout", return_value={
                "cs_id": "cs_test",
                "checkout_id": "cs_test",
                "processor_entity": "openai_ie",
                "stripe_publishable_key": "pk_test",
                "billing_country": "GB",
                "currency": "GBP",
            }))
            stack.enter_context(patch.object(core, "opll_chatgpt_checkout_update_promotion", return_value={"success": True}))
            stack.enter_context(patch.object(core, "opll_build_stripe_session", return_value=object()))
            init_mock = stack.enter_context(patch.object(core, "opll_stripe_init", return_value={
                "stripe_hosted_url": "https://checkout.stripe.test/c/pay/cs_test",
                "payment_method_types": ["card", "link"],
            }))
            stack.enter_context(patch.object(core, "opll_stripe_amount_info", return_value=("0", "test")))
            tax_mock = stack.enter_context(patch.object(core, "opll_stripe_update_tax_region"))

            with self.assertRaisesRegex(RuntimeError, "did not expose PayPal"):
                core.generate_opll_paypal_global_rotation_link(
                    "TOKEN",
                    "socks5h://user:pass@main.example:1080",
                    "socks5h://user:pass@promo.example:1080",
                    billing_country="GB",
                    billing_email="buyer@example.net",
                )

        self.assertEqual(1, init_mock.call_count)
        tax_mock.assert_not_called()

    def test_gb_does_not_switch_to_hosted_when_custom_returns_oaics(self):
        billing = {
            "name": "Test Buyer",
            "email": "buyer@example.net",
            "phone": "+441234567890",
            "country": "GB",
            "line1": "1 Test Street",
            "city": "London",
            "state": "England",
            "postal_code": "SW1A 1AA",
        }
        with patch.object(core, "opll_generate_paypal_global_profile", return_value=billing), patch.object(
            core,
            "opll_create_checkout",
            side_effect=RuntimeError("checkout response missing cs_id: {'checkout_session_id': 'oaics_test'}"),
        ) as create_mock:
            with self.assertRaisesRegex(RuntimeError, "checkout response missing cs_id"):
                core.generate_opll_paypal_global_rotation_link(
                    "TOKEN",
                    "socks5h://user:pass@main.example:1080",
                    "socks5h://user:pass@promo.example:1080",
                    billing_country="GB",
                    billing_email="buyer@example.net",
                )

        self.assertEqual(1, create_mock.call_count)
        self.assertEqual("custom", create_mock.call_args.kwargs["checkout_ui_mode"])

    @patch.object(core, "generate_opll_paypal_global_rotation_link")
    def test_unified_entry_forwards_new_options(self, global_mock):
        global_mock.return_value = {
            "long_url": "https://www.paypal.com/agreements/approve?ba_token=BA_TEST",
            "billing_country": "UA",
            "currency": "USD",
            "payment_locale": "uk",
            "billing_email": "buyer@example.net",
            "billing_profile": {"country": "UA"},
        }
        token = ("a" * 40) + "." + ("b" * 40) + "." + ("c" * 40)

        core.generate_payment_link(
            token,
            "PAYPAL全球轮转",
            "socks5h://main",
            provider_proxy_url="socks5h://promo",
            paypal_billing_country="UA",
            paypal_payment_locale="zh-CN",
            paypal_billing_email="buyer@example.net",
        )

        self.assertEqual("UA", global_mock.call_args.kwargs["billing_country"])
        self.assertEqual("zh-CN", global_mock.call_args.kwargs["payment_locale"])
        self.assertEqual("buyer@example.net", global_mock.call_args.kwargs["billing_email"])


if __name__ == "__main__":
    unittest.main()
