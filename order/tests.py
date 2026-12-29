import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from product.models import Cart, CartItem, Category, Product
from .models import Order, OrderAddress, Payment, RazorpayWebhookEvent

User = get_user_model()

TEST_WEBHOOK_SECRET = "whsec_test_secret_0123456789abcdef"
WEBHOOK_URL = "/api/v1/payments/razorpay/webhook/"


def _sign_body(raw_body: bytes, secret: str = TEST_WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _post_webhook(
    client: APIClient,
    payload: dict,
    *,
    event_id: str = "evt_test_001",
    secret: str = TEST_WEBHOOK_SECRET,
    signature: str | None = None,
    raw_body: bytes | None = None,
    include_signature: bool = True,
):
    body = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
    headers = {"HTTP_X_RAZORPAY_EVENT_ID": event_id}
    if include_signature:
        headers["HTTP_X_RAZORPAY_SIGNATURE"] = signature if signature is not None else _sign_body(body, secret)
    return client.post(WEBHOOK_URL, data=body, content_type="application/json", **headers)


def _payment_payload(
    event_type: str,
    *,
    rzp_order_id: str,
    rzp_payment_id: str = "pay_test_1",
    amount: int = 450000,
    currency: str = "INR",
    payment_status: str = "captured",
    method: str = "upi",
    error_code: str = "",
    error_description: str = "",
    order_status: str = "paid",
):
    payment_entity = {
        "id": rzp_payment_id,
        "order_id": rzp_order_id,
        "amount": amount,
        "currency": currency,
        "status": payment_status,
        "method": method,
    }
    if error_code or error_description:
        payment_entity["error_code"] = error_code
        payment_entity["error_description"] = error_description
    return {
        "event": event_type,
        "payload": {
            "payment": {"entity": payment_entity},
            "order": {
                "entity": {
                    "id": rzp_order_id,
                    "amount": amount,
                    "currency": currency,
                    "status": order_status,
                }
            },
        },
    }


def _refund_payload(
    event_type: str,
    *,
    rzp_payment_id: str = "pay_test_1",
    refund_id: str = "rfnd_test_1",
    amount: int = 450000,
    currency: str = "INR",
    amount_refunded: int | None = None,
    error_code: str = "",
    error_description: str = "",
):
    refund_entity = {
        "id": refund_id,
        "payment_id": rzp_payment_id,
        "amount": amount,
        "currency": currency,
    }
    if error_code or error_description:
        refund_entity["error_code"] = error_code
        refund_entity["error_description"] = error_description
    payment_entity = {"id": rzp_payment_id}
    if amount_refunded is not None:
        payment_entity["amount_refunded"] = amount_refunded
    return {
        "event": event_type,
        "payload": {
            "refund": {"entity": refund_entity},
            "payment": {"entity": payment_entity},
        },
    }


class OrderSecurityAndAdminApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user1 = User.objects.create_user(
            username="u1",
            email="u1@example.com",
            password="Password!123",
            first_name="User",
            last_name="One",
            phone_number="9111111111",
        )
        self.user2 = User.objects.create_user(
            username="u2",
            email="u2@example.com",
            password="Password!123",
            first_name="User",
            last_name="Two",
            phone_number="9222222222",
        )
        self.admin = User.objects.create_user(
            username="adm",
            email="adm@example.com",
            password="Password!123",
            first_name="Admin",
            last_name="One",
            phone_number="9333333333",
            is_staff=True,
        )
        self.category = Category.objects.create(name="Sarees", image="")
        self.product = Product.objects.create(
            name="Zari Dress",
            price="2000",
            category=self.category,
        )
        self.cart = Cart.objects.create(cart_code="CART-123", user=self.user1)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=2)

    def _valid_address(self):
        return {
            "orderedname": "User One",
            "email": "u1@example.com",
            "phone": "9111111111",
            "address_line1": "123 Main St",
            "city": "Chennai",
            "state": "TN",
            "postal_code": "600001",
            "country": "India",
        }

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_CIORDERKEY1234",
        RAZORPAY_KEY_SECRET="ci_test_secret_5678",
        RAZORPAY_EXPECTED_MODE="test",
    )
    @patch("order.views.get_razorpay_client")
    def test_create_order_ignores_client_amount_and_creates_payment_record(self, mock_rzp_factory):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_test_1"}
        mock_rzp_factory.return_value = mock_client

        self.assertEqual(
            self.client.post("/api/create-order/", {"cart_code": "CART-123", "amount": 100}, format="json").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            "/api/create-order/",
            {"cart_code": "CART-123", "amount": 100},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        # Subtotal 4000.00 + 5% tax 200.00 + SHIPPING_CHARGE 300.00 = 4500.00 INR (450000 paise);
        # client-submitted amount (100) must be ignored.
        self.assertEqual(res.data["amount"], 450000)
        self.assertEqual(res.data["razorpay_key"], "rzp_test_CIORDERKEY1234")
        mock_client.order.create.assert_called_once_with(
            {"amount": 450000, "currency": "INR", "payment_capture": 1}
        )
        order = Order.objects.get(razorpay_order_id="order_rzp_test_1")
        self.assertEqual(order.total_amount, Decimal("4500.00"))
        self.assertEqual(order.currency, "INR")
        payment = Payment.objects.get(order=order)
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertEqual(payment.amount, 450000)

    def test_order_detail_and_admin_order_rbac(self):
        address = OrderAddress.objects.create(
            user=self.user1,
            orderedname="User One",
            email="u1@example.com",
            phone="9111111111",
            address_line1="123 Main St",
            city="Chennai",
            state="TN",
            postal_code="600001",
        )
        order = Order.objects.create(
            cart=self.cart,
            user=self.user1,
            address=address,
            razorpay_order_id="order_rzp_2",
            total_amount=Decimal("4500.00"),
        )

        self.assertEqual(self.client.get(f"/api/order/{order.id}/").status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get("/api/admin/orders/").status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.force_authenticate(user=self.user2)
        self.assertEqual(self.client.get(f"/api/order/{order.id}/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get("/api/admin/orders/").status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.user1)
        self.assertEqual(self.client.get(f"/api/order/{order.id}/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get("/api/admin/orders/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.patch(f"/api/admin/orders/{order.id}/update/", {"status": "shipped"}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.client.force_authenticate(user=self.admin)
        self.assertEqual(len(self.client.get("/api/admin/orders/").data), 1)
        self.assertEqual(self.client.get(f"/api/admin/orders/{order.id}/").status_code, status.HTTP_200_OK)

        bad_status = self.client.patch(
            f"/api/admin/orders/{order.id}/update/",
            {"status": "bogus_status"},
            format="json",
        )
        self.assertEqual(bad_status.status_code, status.HTTP_400_BAD_REQUEST)

        update_res = self.client.patch(
            f"/api/admin/orders/{order.id}/update/",
            {"status": "delivered", "total_amount": "0.01", "payment_status": "completed"},
            format="json",
        )
        self.assertEqual(update_res.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertIsNotNone(order.delivered_at)
        self.assertEqual(order.total_amount, Decimal("4500.00"))
        self.assertEqual(order.payment_status, "pending")

        del_res = self.client.delete(f"/api/admin/orders/{order.id}/delete/")
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Order.objects.filter(id=order.id).exists())

    @override_settings(RAZORPAY_WEBHOOK_SECRET=TEST_WEBHOOK_SECRET)
    @patch("order.services.payments.send_mail", side_effect=RuntimeError("SMTP down"))
    @patch("order.views.get_razorpay_client")
    def test_verify_callback_does_not_mark_paid_before_webhook_and_email_failure_is_nonfatal(
        self, mock_rzp_factory, mock_send_mail
    ):
        mock_client = MagicMock()
        mock_client.utility.verify_payment_signature.return_value = True
        mock_rzp_factory.return_value = mock_client

        order = Order.objects.create(
            cart=self.cart,
            user=self.user1,
            razorpay_order_id="order_rzp_callback_1",
            total_amount=Decimal("4500.00"),
        )
        self.client.force_authenticate(user=self.user1)

        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                "/api/verify-payment/",
                {
                    "cart_code": "CART-123",
                    "razorpay_order_id": "order_rzp_callback_1",
                    "razorpay_payment_id": "pay_cb_1",
                    "razorpay_signature": "sig_123",
                    "address": self._valid_address(),
                },
                format="json",
            )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["is_payment_confirmed"])
        order.refresh_from_db()
        self.cart.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(self.cart.paid)
        self.assertIsNotNone(order.address)
        mock_send_mail.assert_not_called()

        # Now authoritative Razorpay webhook arrives.
        with self.captureOnCommitCallbacks(execute=True):
            wh_res = _post_webhook(
                APIClient(),
                _payment_payload(
                    "payment.captured",
                    rzp_order_id="order_rzp_callback_1",
                    rzp_payment_id="pay_cb_1",
                ),
                event_id="evt_cb_captured",
            )
        self.assertEqual(wh_res.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.cart.refresh_from_db()
        self.assertEqual(order.payment_status, "completed")
        self.assertIsNotNone(order.payment_verified_at)
        self.assertTrue(self.cart.paid)
        self.assertTrue(order.confirmation_email_sent)
        mock_send_mail.assert_called_once()


@override_settings(RAZORPAY_WEBHOOK_SECRET=TEST_WEBHOOK_SECRET)
class RazorpayWebhookTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user1 = User.objects.create_user(
            username="whu1",
            email="whu1@example.com",
            password="Password!123",
            first_name="Web",
            last_name="Hook",
            phone_number="9000000011",
        )
        self.user2 = User.objects.create_user(
            username="whu2",
            email="whu2@example.com",
            password="Password!123",
            first_name="Other",
            last_name="User",
            phone_number="9000000022",
        )
        self.category = Category.objects.create(name="Kurta", image="")
        self.product = Product.objects.create(name="Silk Kurta", price="2000", category=self.category)
        self.cart = Cart.objects.create(cart_code="CART-WH-1", user=self.user1)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=2)
        self.address = OrderAddress.objects.create(
            user=self.user1,
            orderedname="Web Hook",
            email="whu1@example.com",
            phone="9000000011",
            address_line1="10 Road",
            city="Chennai",
            state="TN",
            postal_code="600001",
        )
        self.order = Order.objects.create(
            cart=self.cart,
            user=self.user1,
            address=self.address,
            razorpay_order_id="order_wh_001",
            currency="INR",
            total_amount=Decimal("4500.00"),
        )
        self.payment = Payment.objects.create(
            order=self.order,
            razorpay_order_id="order_wh_001",
            amount=450000,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )

    # --- Security ---

    def test_webhook_rejects_missing_signature(self):
        res = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001"),
            include_signature=False,
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, "pending")

    def test_webhook_rejects_invalid_signature(self):
        res = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001"),
            signature="deadbeef" * 8,
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_webhook_rejects_wrong_secret(self):
        res = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001"),
            secret="wrong_secret",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_webhook_rejects_modified_body(self):
        original = _payment_payload("payment.captured", rzp_order_id="order_wh_001", amount=450000)
        raw_original = json.dumps(original).encode("utf-8")
        sig = _sign_body(raw_original)
        tampered = json.dumps(
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", amount=100)
        ).encode("utf-8")
        res = _post_webhook(self.client, original, signature=sig, raw_body=tampered)
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(RAZORPAY_WEBHOOK_SECRET="")
    def test_webhook_fails_closed_when_secret_missing(self):
        res = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001"),
        )
        self.assertEqual(res.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

    def test_webhook_rejects_malformed_json(self):
        bad_body = b"{not valid json"
        res = _post_webhook(self.client, {}, raw_body=bad_body, signature=_sign_body(bad_body))
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    # --- Payment lifecycle & processing ---

    def test_payment_authorized_does_not_mark_order_paid(self):
        res = _post_webhook(
            self.client,
            _payment_payload(
                "payment.authorized",
                rzp_order_id="order_wh_001",
                rzp_payment_id="pay_auth_1",
                payment_status="authorized",
            ),
            event_id="evt_auth_1",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.cart.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_AUTHORIZED)
        self.assertIsNotNone(self.payment.authorized_at)
        self.assertEqual(self.order.payment_status, "pending")
        self.assertFalse(self.cart.paid)

    @patch("order.services.payments.send_mail")
    def test_payment_captured_and_duplicate_webhook_idempotency(self, mock_send_mail):
        payload = _payment_payload(
            "payment.captured",
            rzp_order_id="order_wh_001",
            rzp_payment_id="pay_cap_1",
        )
        with self.captureOnCommitCallbacks(execute=True):
            res1 = _post_webhook(self.client, payload, event_id="evt_dup_1")
        with self.captureOnCommitCallbacks(execute=True):
            res2 = _post_webhook(self.client, payload, event_id="evt_dup_1")

        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.data["note"], "duplicate_event")

        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.cart.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_CAPTURED)
        self.assertEqual(self.order.payment_status, "completed")
        self.assertTrue(self.cart.paid)
        self.assertEqual(RazorpayWebhookEvent.objects.filter(event_id="evt_dup_1").count(), 1)
        self.assertEqual(Payment.objects.filter(order=self.order).count(), 1)
        mock_send_mail.assert_called_once()

    def test_order_paid_reconciles_order(self):
        res = _post_webhook(
            self.client,
            _payment_payload("order.paid", rzp_order_id="order_wh_001", rzp_payment_id="pay_op_1"),
            event_id="evt_order_paid_1",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.order.payment_status, "completed")
        self.assertEqual(self.payment.status, Payment.STATUS_CAPTURED)

    def test_payment_failed_records_failure_without_corrupting_paid_order(self):
        res = _post_webhook(
            self.client,
            _payment_payload(
                "payment.failed",
                rzp_order_id="order_wh_001",
                rzp_payment_id="pay_fail_1",
                payment_status="failed",
                error_code="BAD_REQUEST_ERROR",
                error_description="Insufficient funds",
            ),
            event_id="evt_fail_1",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_FAILED)
        self.assertEqual(self.payment.failure_code, "BAD_REQUEST_ERROR")
        self.assertEqual(self.order.payment_status, "failed")

    def test_out_of_order_and_delayed_failure_never_downgrade_captured_payment(self):
        _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", rzp_payment_id="pay_ooo_1"),
            event_id="evt_ooo_cap",
        )
        res_fail = _post_webhook(
            self.client,
            _payment_payload(
                "payment.failed",
                rzp_order_id="order_wh_001",
                rzp_payment_id="pay_ooo_1",
                payment_status="failed",
            ),
            event_id="evt_ooo_fail",
        )
        res_auth = _post_webhook(
            self.client,
            _payment_payload(
                "payment.authorized",
                rzp_order_id="order_wh_001",
                rzp_payment_id="pay_ooo_1",
                payment_status="authorized",
            ),
            event_id="evt_ooo_auth",
        )
        self.assertEqual(res_fail.status_code, status.HTTP_200_OK)
        self.assertEqual(res_fail.data["note"], "ignored_failure_for_paid_order")
        self.assertEqual(res_auth.status_code, status.HTTP_200_OK)
        self.assertEqual(res_auth.data["note"], "already_captured_or_refunded")

        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_CAPTURED)
        self.assertEqual(self.order.payment_status, "completed")

        # Cancel endpoint must also refuse cancelling a paid order.
        self.client.force_authenticate(user=self.user1)
        cancel_res = self.client.post(
            "/api/cancel-order/",
            {"cart_code": "CART-WH-1", "razorpay_order_id": "order_wh_001"},
            format="json",
        )
        self.assertEqual(cancel_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_validation_rejects_amount_currency_and_order_mismatches(self):
        r_amt = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", amount=100),
            event_id="evt_bad_amt",
        )
        r_cur = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", currency="USD"),
            event_id="evt_bad_cur",
        )
        r_ord = _post_webhook(
            self.client,
            {
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": "pay_bad_ord",
                            "order_id": "order_wh_999",
                            "amount": 450000,
                            "currency": "INR",
                            "status": "captured",
                        }
                    },
                    "order": {"entity": {"id": "order_wh_001", "status": "paid"}},
                },
            },
            event_id="evt_bad_ord",
        )
        self.assertEqual(r_amt.data["note"], "amount_mismatch")
        self.assertEqual(r_cur.data["note"], "currency_mismatch")
        self.assertEqual(r_ord.data["note"], "order_id_mismatch")
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, "pending")

    def test_missing_order_defers_safely_and_unknown_event_ignored(self):
        r_missing = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_does_not_exist"),
            event_id="evt_missing_ord",
        )
        self.assertEqual(r_missing.status_code, status.HTTP_200_OK)
        self.assertEqual(r_missing.data["status"], "deferred")

        r_unknown = _post_webhook(
            self.client,
            {"event": "some.unknown.event", "payload": {}},
            event_id="evt_unknown_1",
        )
        self.assertEqual(r_unknown.status_code, status.HTTP_200_OK)
        self.assertEqual(r_unknown.data["status"], "ignored")
        self.assertEqual(r_unknown.data["note"], "unsupported_event_type")

    def test_payment_id_cannot_be_associated_with_unrelated_order(self):
        other_cart = Cart.objects.create(cart_code="CART-WH-2", user=self.user2)
        other_order = Order.objects.create(
            cart=other_cart,
            user=self.user2,
            razorpay_order_id="order_wh_002",
            total_amount=Decimal("4500.00"),
        )
        _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", rzp_payment_id="pay_unique_1"),
            event_id="evt_own_1",
        )
        res = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_002", rzp_payment_id="pay_unique_1"),
            event_id="evt_hijack_2",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["note"], "payment_linked_to_different_order")
        other_order.refresh_from_db()
        self.assertEqual(other_order.payment_status, "pending")

    # --- Refund lifecycle ---

    def test_refund_lifecycle_created_partial_failed_and_full(self):
        _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", rzp_payment_id="pay_ref_1"),
            event_id="evt_ref_cap",
        )

        # refund.created -> REFUND_PENDING
        r1 = _post_webhook(
            self.client,
            _refund_payload("refund.created", rzp_payment_id="pay_ref_1", refund_id="rfnd_1", amount=100000),
            event_id="evt_ref_created_1",
        )
        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_REFUND_PENDING)
        self.assertEqual(self.order.payment_status, "refund_pending")

        # refund.failed -> reverts back to CAPTURED / completed
        r2 = _post_webhook(
            self.client,
            _refund_payload(
                "refund.failed",
                rzp_payment_id="pay_ref_1",
                refund_id="rfnd_1",
                amount=100000,
                error_code="REFUND_FAILED",
            ),
            event_id="evt_ref_failed_1",
        )
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_CAPTURED)
        self.assertEqual(self.order.payment_status, "completed")

        # partial refund.processed -> stays CAPTURED / completed with refunded_amount tracked
        r3 = _post_webhook(
            self.client,
            _refund_payload(
                "refund.processed",
                rzp_payment_id="pay_ref_1",
                refund_id="rfnd_2",
                amount=100000,
                amount_refunded=100000,
            ),
            event_id="evt_ref_partial",
        )
        self.assertEqual(r3.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_CAPTURED)
        self.assertEqual(self.payment.refunded_amount, 100000)

        # full refund.processed -> REFUNDED
        r4 = _post_webhook(
            self.client,
            _refund_payload(
                "refund.processed",
                rzp_payment_id="pay_ref_1",
                refund_id="rfnd_3",
                amount=350000,
                amount_refunded=450000,
            ),
            event_id="evt_ref_full",
        )
        self.assertEqual(r4.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.STATUS_REFUNDED)
        self.assertEqual(self.payment.refunded_amount, 450000)
        self.assertEqual(self.order.payment_status, "refunded")

    # --- Reliability & Reconciliation ---

    @patch("order.services.payments._apply_payment_event", side_effect=OperationalError("DB blip"))
    def test_transient_db_error_returns_500_and_rolls_back_event_record(self, _mock_apply):
        res = _post_webhook(
            self.client,
            _payment_payload("payment.captured", rzp_order_id="order_wh_001", rzp_payment_id="pay_db_err"),
            event_id="evt_transient_1",
        )
        self.assertEqual(res.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertFalse(RazorpayWebhookEvent.objects.filter(event_id="evt_transient_1").exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, "pending")

    @patch("order.views.get_razorpay_client")
    def test_reconcile_endpoint_confirms_delayed_webhook_and_skips_api_when_paid(self, mock_rzp_factory):
        mock_client = MagicMock()
        mock_client.order.payments.return_value = {
            "items": [
                {
                    "id": "pay_rec_1",
                    "order_id": "order_wh_001",
                    "amount": 450000,
                    "currency": "INR",
                    "status": "captured",
                    "method": "card",
                }
            ]
        }
        mock_rzp_factory.return_value = mock_client

        # Non-owner blocked
        self.client.force_authenticate(user=self.user2)
        self.assertEqual(
            self.client.post(f"/api/order/{self.order.id}/reconcile/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Owner reconciles delayed webhook
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(f"/api/order/{self.order.id}/reconcile/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data["order"]["is_payment_confirmed"])
        self.assertEqual(res.data["order"]["payment_state"], "CAPTURED")
        mock_client.order.payments.assert_called_once_with("order_wh_001")

        # Subsequent call skips Razorpay API completely
        mock_rzp_factory.reset_mock()
        res2 = self.client.post(f"/api/order/{self.order.id}/reconcile/")
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.data["reconciliation_note"], "already_confirmed")
        mock_rzp_factory.assert_not_called()

    @patch("order.services.payments.send_mail")
    @patch("order.views.get_razorpay_client")
    def test_webhook_arriving_before_callback_sends_email_once_address_attaches(
        self, mock_rzp_factory, mock_send_mail
    ):
        # Order created with no address yet
        no_addr_cart = Cart.objects.create(cart_code="CART-RACE", user=self.user1)
        CartItem.objects.create(cart=no_addr_cart, product=self.product, quantity=2)
        race_order = Order.objects.create(
            cart=no_addr_cart,
            user=self.user1,
            address=None,
            razorpay_order_id="order_race_1",
            currency="INR",
            total_amount=Decimal("4500.00"),
        )
        with self.captureOnCommitCallbacks(execute=True):
            wh = _post_webhook(
                self.client,
                _payment_payload("payment.captured", rzp_order_id="order_race_1", rzp_payment_id="pay_race_1"),
                event_id="evt_race_1",
            )
        self.assertEqual(wh.status_code, status.HTTP_200_OK)
        race_order.refresh_from_db()
        self.assertEqual(race_order.payment_status, "completed")
        self.assertFalse(race_order.confirmation_email_sent)
        mock_send_mail.assert_not_called()

        mock_client = MagicMock()
        mock_client.utility.verify_payment_signature.return_value = True
        mock_rzp_factory.return_value = mock_client

        self.client.force_authenticate(user=self.user1)
        with self.captureOnCommitCallbacks(execute=True):
            cb = self.client.post(
                "/api/verify-payment/",
                {
                    "cart_code": "CART-RACE",
                    "razorpay_order_id": "order_race_1",
                    "razorpay_payment_id": "pay_race_1",
                    "razorpay_signature": "sig_race",
                    "address": {
                        "orderedname": "Race User",
                        "email": "race@example.com",
                        "phone": "9111111111",
                        "address_line1": "123 St",
                        "city": "Chennai",
                        "state": "TN",
                        "postal_code": "600001",
                        "country": "India",
                    },
                },
                format="json",
            )
        self.assertEqual(cb.status_code, status.HTTP_200_OK)
        self.assertTrue(cb.data["is_payment_confirmed"])
        race_order.refresh_from_db()
        self.assertTrue(race_order.confirmation_email_sent)
        mock_send_mail.assert_called_once()


class AdminOrderManagementTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            email="adm_orders@example.com",
            username="adm_orders",
            password="StrongPassword123!",
            first_name="Admin",
            last_name="One",
            phone_number="9000000000",
            address="1 Admin Rd",
            city="Hyderabad",
            state="TS",
            zip_code="500001",
            country="India",
            profile_picture="",
            gender="other",
            date_of_birth="1990-01-01",
        )
        self.customer = User.objects.create_user(
            email="ananya@example.com",
            username="ananya",
            password="StrongPassword123!",
            first_name="Ananya",
            last_name="Rao",
            phone_number="9888877777",
        )
        self.category = Category.objects.create(name="Dresses")
        self.prod_with_code = Product.objects.create(
            name="Silk Midi Dress",
            price="2000.00",
            product_code="  DRS-101  ",
            category=self.category,
        )
        self.prod_blank_code = Product.objects.create(
            name="Cotton Kurta",
            price="1000.00",
            product_code="   ",
            category=self.category,
        )

        # Order 1: paid, processing, has address + 2 items (qty 2 + 1 = 3) + payment record
        self.addr1 = OrderAddress.objects.create(
            user=self.customer,
            orderedname="Ananya Rao",
            email="ananya@example.com",
            phone="9888877777",
            address_line1="12 Banjara Hills",
            address_line2="Apt 4B",
            city="Hyderabad",
            state="Telangana",
            postal_code="500034",
            country="India",
        )
        self.cart1 = Cart.objects.create(cart_code="CART-ADM-1", user=self.customer, paid=True)
        CartItem.objects.create(cart=self.cart1, product=self.prod_with_code, quantity=2, product_size="M")
        CartItem.objects.create(cart=self.cart1, product=self.prod_blank_code, quantity=1, product_size="L")
        self.order1 = Order.objects.create(
            cart=self.cart1,
            user=self.customer,
            address=self.addr1,
            razorpay_order_id="order_adm_1",
            razorpay_payment_id="pay_adm_1",
            razorpay_signature="secret_sig_should_not_leak",
            payment_status="completed",
            status="processing",
            total_amount=Decimal("5250.00"),  # subtotal 5000 + 5% tax 250 + shipping 0
        )
        self.payment1 = Payment.objects.create(
            order=self.order1,
            razorpay_order_id="order_adm_1",
            razorpay_payment_id="pay_adm_1",
            amount=525000,
            currency="INR",
            status=Payment.STATUS_CAPTURED,
            method="upi",
        )

        # Order 2: pending payment, pending status, no address (fallback to user)
        self.cart2 = Cart.objects.create(cart_code="CART-ADM-2", user=self.customer, paid=False)
        CartItem.objects.create(cart=self.cart2, product=self.prod_blank_code, quantity=1)
        self.order2 = Order.objects.create(
            cart=self.cart2,
            user=self.customer,
            address=None,
            razorpay_order_id="order_adm_2",
            payment_status="pending",
            status="pending",
            total_amount=Decimal("1050.00"),
        )

    def test_paginated_list_search_filter_sort_and_legacy_mode(self):
        self.client.force_authenticate(user=self.admin)

        # Legacy flat list preserved for Dashboard/Customers
        legacy_res = self.client.get("/api/admin/orders/")
        self.assertEqual(legacy_res.status_code, status.HTTP_200_OK)
        self.assertIsInstance(legacy_res.data, list)
        self.assertEqual(len(legacy_res.data), 2)

        # Paginated mode returns lightweight list + summary counts
        res = self.client.get("/api/admin/orders/?paginated=true&page_size=1&ordering=-total_amount")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 2)
        self.assertEqual(res.data["total_pages"], 2)
        self.assertEqual(res.data["next"], 2)
        self.assertEqual(res.data["summary"]["total"], 2)
        self.assertEqual(res.data["summary"]["paid"], 1)
        self.assertEqual(res.data["summary"]["pending_payment"], 1)

        first = res.data["results"][0]
        self.assertEqual(first["id"], self.order1.id)
        self.assertEqual(first["items_count"], 3)
        self.assertEqual(first["payment_method"], "upi")
        self.assertEqual(first["customer_name"], "Ananya Rao")
        self.assertEqual(first["customer_email"], "ananya@example.com")
        self.assertNotIn("cart", first)
        self.assertNotIn("razorpay_signature", first)

        # Search by order_id
        search_res = self.client.get(f"/api/admin/orders/?paginated=true&search={self.order2.order_id}")
        self.assertEqual(search_res.data["count"], 1)
        self.assertEqual(search_res.data["results"][0]["id"], self.order2.id)

        # Search by email matches both
        email_res = self.client.get("/api/admin/orders/?paginated=true&search=ananya@example.com")
        self.assertEqual(email_res.data["count"], 2)

        # Filter by status and payment_status
        status_res = self.client.get("/api/admin/orders/?paginated=true&status=processing&payment_status=completed")
        self.assertEqual(status_res.data["count"], 1)
        self.assertEqual(status_res.data["results"][0]["id"], self.order1.id)

        unpaid_res = self.client.get("/api/admin/orders/?paginated=true&payment_status=unpaid")
        self.assertEqual(unpaid_res.data["count"], 1)
        self.assertEqual(unpaid_res.data["results"][0]["id"], self.order2.id)

        # Ordering ascending by total_amount
        asc_res = self.client.get("/api/admin/orders/?paginated=true&ordering=total_amount")
        self.assertEqual(asc_res.data["results"][0]["id"], self.order2.id)

        # Invalid filter values fail closed with 400
        self.assertEqual(
            self.client.get("/api/admin/orders/?paginated=true&status=invalid").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get("/api/admin/orders/?paginated=true&date_from=not-a-date").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_admin_order_detail_and_status_update_payload(self):
        self.client.force_authenticate(user=self.admin)

        detail_res = self.client.get(f"/api/admin/orders/{self.order1.id}/")
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        data = detail_res.data

        # Never leak signature
        self.assertNotIn("razorpay_signature", data)
        self.assertNotIn("razorpay_signature", data["payment"])

        # Customer, address, items, pricing, payment, allowed statuses
        self.assertEqual(data["customer"]["full_name"], "Ananya Rao")
        self.assertEqual(data["customer"]["email"], "ananya@example.com")
        self.assertEqual(data["address"]["address_line2"], "Apt 4B")
        self.assertIsNone(data["billing_address"])
        self.assertEqual(data["items_count"], 3)
        self.assertEqual(data["items_subtotal"], "5000.00")
        self.assertEqual(data["pricing"]["tax_amount"], "250.00")
        self.assertEqual(data["pricing"]["shipping_amount"], "0.00")
        self.assertEqual(data["payment"]["method"], "upi")
        self.assertEqual(data["payment"]["paid_amount"], "5250.00")
        self.assertEqual(len(data["allowed_statuses"]), len(Order.STATUS_CHOICES))

        # Product code trimmed or null when whitespace-only
        codes = {item["product"]["name"]: item["product"]["product_code"] for item in data["items"]}
        self.assertEqual(codes["Silk Midi Dress"], "DRS-101")
        self.assertIsNone(codes["Cotton Kurta"])

        # Missing address still exposes user fallback customer info
        detail2 = self.client.get(f"/api/admin/orders/{self.order2.id}/")
        self.assertEqual(detail2.status_code, status.HTTP_200_OK)
        self.assertIsNone(detail2.data["address"])
        self.assertEqual(detail2.data["customer"]["full_name"], "Ananya Rao")
        self.assertEqual(detail2.data["customer"]["phone"], "9888877777")

        # Update status returns rich detail schema & sets delivered_at
        upd = self.client.patch(
            f"/api/admin/orders/{self.order1.id}/update/",
            {"status": "delivered"},
            format="json",
        )
        self.assertEqual(upd.status_code, status.HTTP_200_OK)
        self.assertEqual(upd.data["status"], "delivered")
        self.assertIsNotNone(upd.data["delivered_at"])

    def test_non_admin_denied_on_paginated_and_detail(self):
        self.client.force_authenticate(user=self.customer)
        self.assertEqual(
            self.client.get("/api/admin/orders/?paginated=true").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get(f"/api/admin/orders/{self.order1.id}/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/admin/orders/{self.order1.id}/update/",
                {"status": "shipped"},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )


class RazorpayConfigAndErrorHandlingTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="rzp_cfg@example.com",
            username="rzp_cfg",
            password="StrongPassword123!",
            first_name="Cfg",
            last_name="User",
            phone_number="9123456789",
        )
        self.category = Category.objects.create(name="Config Cat")
        self.product = Product.objects.create(
            name="Config Item",
            price="1000.00",
            category=self.category,
        )
        self.cart = Cart.objects.create(cart_code="CART-CFG-1", user=self.user, paid=False)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=1)

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_NEWACCOUNT1234",
        RAZORPAY_KEY_SECRET="new_secret_value_5678",
        RAZORPAY_EXPECTED_MODE="test",
    )
    def test_credentials_and_masking_use_active_settings(self):
        from order.services.razorpay_config import (
            create_razorpay_client,
            get_razorpay_credentials,
            get_razorpay_diagnostics,
            mask_razorpay_key_id,
        )

        key_id, key_secret = get_razorpay_credentials()
        self.assertEqual(key_id, "rzp_test_NEWACCOUNT1234")
        self.assertEqual(key_secret, "new_secret_value_5678")
        self.assertEqual(mask_razorpay_key_id(key_id), "rzp_test_****1234")
        self.assertNotIn("NEWACCOUNT", mask_razorpay_key_id(key_id))

        diag = get_razorpay_diagnostics()
        self.assertEqual(diag["masked_key_id"], "rzp_test_****1234")
        self.assertEqual(diag["mode"], "test")
        self.assertTrue(diag["key_secret_configured"])

        fake_razorpay = MagicMock()
        with patch.dict("sys.modules", {"razorpay": fake_razorpay}):
            create_razorpay_client()
        fake_razorpay.Client.assert_called_once_with(
            auth=("rzp_test_NEWACCOUNT1234", "new_secret_value_5678")
        )

    @override_settings(RAZORPAY_KEY_ID="", RAZORPAY_KEY_SECRET="")
    def test_missing_credentials_fail_closed_in_create_order(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.post("/api/create-order/", {"cart_code": "CART-CFG-1"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(res.data["error"], "Payment gateway is not properly configured.")
        self.assertEqual(Order.objects.count(), 0)

    @override_settings(RAZORPAY_KEY_ID="bad_prefix_1234", RAZORPAY_KEY_SECRET="secret_value")
    def test_malformed_key_prefix_rejected(self):
        from order.services.razorpay_config import RazorpayConfigurationError, get_razorpay_credentials

        with self.assertRaises(RazorpayConfigurationError):
            get_razorpay_credentials()

    @override_settings(
        RAZORPAY_KEY_ID="rzp_live_LIVEKEY1234",
        RAZORPAY_KEY_SECRET="live_secret_value",
        RAZORPAY_EXPECTED_MODE="test",
    )
    def test_mixed_test_and_live_mode_rejected(self):
        from order.services.razorpay_config import RazorpayConfigurationError, get_razorpay_credentials

        with self.assertRaises(RazorpayConfigurationError):
            get_razorpay_credentials()

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_ACTIVEKEY9999",
        RAZORPAY_KEY_SECRET="active_secret_9999",
        RAZORPAY_EXPECTED_MODE="test",
    )
    @patch("order.views.get_razorpay_client")
    def test_create_order_success_returns_exact_active_key_id(self, mock_client_factory):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_cfg_1"}
        mock_client_factory.return_value = mock_client

        self.client.force_authenticate(user=self.user)
        res = self.client.post("/api/create-order/", {"cart_code": "CART-CFG-1"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["razorpay_key"], "rzp_test_ACTIVEKEY9999")
        self.assertEqual(res.data["order_id"], "order_cfg_1")
        self.assertEqual(Order.objects.filter(razorpay_order_id="order_cfg_1").count(), 1)

    @override_settings(
        RAZORPAY_KEY_ID="rzp_live_DENIED1234",
        RAZORPAY_KEY_SECRET="super_secret_must_not_leak",
    )
    @patch("order.views.get_razorpay_client")
    def test_access_denied_returns_502_and_creates_no_order_or_leak(self, mock_client_factory):
        class BadRequestError(Exception):
            pass

        mock_client = MagicMock()
        mock_client.order.create.side_effect = BadRequestError("Access Denied")
        mock_client_factory.return_value = mock_client

        self.client.force_authenticate(user=self.user)
        res = self.client.post("/api/create-order/", {"cart_code": "CART-CFG-1"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertIn("IP whitelist", res.data["error"])
        self.assertNotIn("super_secret_must_not_leak", json.dumps(res.data))
        self.assertNotIn("rzp_live_DENIED1234", json.dumps(res.data))
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Payment.objects.count(), 0)

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_BADREQ1234",
        RAZORPAY_KEY_SECRET="test_secret_1234",
    )
    @patch("order.views.get_razorpay_client")
    def test_non_auth_bad_request_returns_400_without_creating_order(self, mock_client_factory):
        class BadRequestError(Exception):
            pass

        mock_client = MagicMock()
        mock_client.order.create.side_effect = BadRequestError("The amount must be at least INR 1.00")
        mock_client_factory.return_value = mock_client

        self.client.force_authenticate(user=self.user)
        res = self.client.post("/api/create-order/", {"cart_code": "CART-CFG-1"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_NETERR1234",
        RAZORPAY_KEY_SECRET="test_secret_net",
    )
    @patch("order.views.get_razorpay_client")
    def test_network_failure_returns_502_and_creates_no_order(self, mock_client_factory):
        import requests as req_lib

        mock_client = MagicMock()
        mock_client.order.create.side_effect = req_lib.ConnectionError("upstream down")
        mock_client_factory.return_value = mock_client

        self.client.force_authenticate(user=self.user)
        res = self.client.post("/api/create-order/", {"cart_code": "CART-CFG-1"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(Order.objects.count(), 0)

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_VERIFYKEY4321",
        RAZORPAY_KEY_SECRET="verify_secret_4321",
        RAZORPAY_EXPECTED_MODE="test",
    )
    def test_verify_payment_uses_active_configured_client(self):
        order = Order.objects.create(
            cart=self.cart,
            user=self.user,
            razorpay_order_id="order_vrf_1",
            total_amount=Decimal("1050.00"),
        )
        fake_razorpay = MagicMock()
        fake_client = MagicMock()
        fake_client.utility.verify_payment_signature.return_value = True
        fake_razorpay.Client.return_value = fake_client

        self.client.force_authenticate(user=self.user)
        with patch.dict("sys.modules", {"razorpay": fake_razorpay}):
            res = self.client.post(
                "/api/verify-payment/",
                {
                    "cart_code": "CART-CFG-1",
                    "razorpay_order_id": "order_vrf_1",
                    "razorpay_payment_id": "pay_vrf_1",
                    "razorpay_signature": "sig_vrf_1",
                    "address": {
                        "orderedname": "Cfg User",
                        "email": "rzp_cfg@example.com",
                        "phone": "9123456789",
                        "address_line1": "1 Test Rd",
                        "city": "Hyderabad",
                        "state": "TS",
                        "postal_code": "500001",
                        "country": "India",
                    },
                },
                format="json",
            )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        fake_razorpay.Client.assert_called_once_with(
            auth=("rzp_test_VERIFYKEY4321", "verify_secret_4321")
        )
        fake_client.utility.verify_payment_signature.assert_called_once()
        self.assertEqual(order.payment_status, "pending")


class PostgresLockingCompatibilityTests(TestCase):
    """
    Regression tests for PostgreSQL NotSupportedError:
    'FOR UPDATE cannot be applied to the nullable side of an outer join'.

    Inspects compiled PostgreSQL SQL directly via Django's postgresql compiler so
    these checks also run reliably in SQLite CI without requiring a live PG server.
    """

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="pglock@example.com",
            username="pglock",
            password="StrongPassword123!",
            first_name="PG",
            last_name="Lock",
            phone_number="9888800001",
        )
        self.category = Category.objects.create(name="PG Cat")
        self.product = Product.objects.create(
            name="PG Item",
            price="1000.00",
            category=self.category,
        )
        self.cart = Cart.objects.create(cart_code="CART-PG-1", user=self.user, paid=False)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=1)
        self.address_payload = {
            "orderedname": "PG Lock User",
            "email": "pglock@example.com",
            "phone": "9888800001",
            "address_line1": "10 Lock St",
            "city": "Chennai",
            "state": "TN",
            "postal_code": "600001",
            "country": "India",
        }

    def test_no_unscoped_select_for_update_with_select_related_in_order_app(self):
        import ast
        from pathlib import Path

        app_dir = Path(__file__).resolve().parent
        for py_path in (app_dir / "views.py", app_dir / "services" / "payments.py"):
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and node.func.attr == "select_for_update":
                    # Check whether this queryset chain also calls select_related(...).
                    parent_src = ast.get_source_segment(source, node) or ""
                    # Walk upward via simple line window around the call for select_related.
                    lines = source.splitlines()
                    snippet = "\n".join(lines[max(0, node.lineno - 1) : node.lineno + 3])
                    if "select_related(" in snippet:
                        has_of_kw = any(kw.arg == "of" for kw in node.keywords)
                        self.assertTrue(
                            has_of_kw,
                            f"Unsafe select_for_update() with select_related() missing of=('self',) "
                            f"in {py_path.name}:{node.lineno}: {parent_src}",
                        )

    def test_compiled_postgresql_sql_scopes_for_update_of_self(self):
        from django.db.backends.postgresql.base import DatabaseWrapper
        from django.db.models.sql.compiler import SQLCompiler

        pg_conn = DatabaseWrapper({
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "dummy",
            "USER": "",
            "PASSWORD": "",
            "HOST": "",
            "PORT": "",
            "OPTIONS": {},
            "TIME_ZONE": None,
            "CONN_MAX_AGE": 0,
            "CONN_HEALTH_CHECKS": False,
            "AUTOCOMMIT": False,
            "ATOMIC_REQUESTS": False,
            "TEST": {},
        })
        pg_conn.get_autocommit = lambda: False
        pg_conn.in_atomic_block = True
        pg_conn.features.pg_version = 160000

        def compile_pg(qs):
            sql, _ = SQLCompiler(qs.query.clone(), pg_conn, "default").as_sql()
            return sql

        order_sql = compile_pg(
            Order.objects.select_for_update(of=("self",))
            .select_related("cart", "address")
            .filter(razorpay_order_id="order_pg_1")
        )
        self.assertIn("LEFT OUTER JOIN", order_sql)
        self.assertTrue(
            order_sql.endswith('FOR UPDATE OF "order_order"'),
            f"Unexpected Order lock SQL: {order_sql}",
        )

        cancel_sql = compile_pg(
            Order.objects.select_for_update(of=("self",)).filter(
                razorpay_order_id="order_pg_1", cart__cart_code="CART-PG-1"
            )
        )
        self.assertTrue(cancel_sql.endswith('FOR UPDATE OF "order_order"'))

        refund_sql = compile_pg(
            Payment.objects.select_for_update(of=("self",))
            .select_related("order")
            .filter(razorpay_payment_id="pay_pg_1")
        )
        self.assertTrue(refund_sql.endswith('FOR UPDATE OF "order_payment"'))

    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_PGLOCK1234",
        RAZORPAY_KEY_SECRET="pg_lock_secret_1234",
        RAZORPAY_WEBHOOK_SECRET=TEST_WEBHOOK_SECRET,
    )
    @patch("order.services.payments.send_mail")
    @patch("order.views.get_razorpay_client")
    def test_verify_payment_and_webhook_sequence_with_nullable_address_and_user(
        self, mock_rzp_factory, mock_send_mail
    ):
        # Order intentionally starts with nullable address=None and user=None.
        order = Order.objects.create(
            cart=self.cart,
            user=None,
            address=None,
            razorpay_order_id="order_pg_seq_1",
            currency="INR",
            total_amount=Decimal("1050.00"),
        )
        Payment.objects.create(
            order=order,
            razorpay_order_id="order_pg_seq_1",
            amount=105000,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )

        mock_client = MagicMock()
        mock_client.utility.verify_payment_signature.return_value = True
        mock_rzp_factory.return_value = mock_client

        # 1. Checkout verification succeeds even with address=None & user=None.
        self.client.force_authenticate(user=self.user)
        cb_res = self.client.post(
            "/api/verify-payment/",
            {
                "cart_code": "CART-PG-1",
                "razorpay_order_id": "order_pg_seq_1",
                "razorpay_payment_id": "pay_pg_seq_1",
                "razorpay_signature": "sig_pg_seq_1",
                "address": self.address_payload,
            },
            format="json",
        )
        self.assertEqual(cb_res.status_code, status.HTTP_200_OK)
        self.assertFalse(cb_res.data["is_payment_confirmed"])
        order.refresh_from_db()
        self.assertIsNotNone(order.address)
        self.assertEqual(order.user_id, self.user.id)

        # 2. payment.authorized -> records AUTHORIZED, does NOT mark order paid.
        auth_wh = _post_webhook(
            self.client,
            _payment_payload(
                "payment.authorized",
                rzp_order_id="order_pg_seq_1",
                rzp_payment_id="pay_pg_seq_1",
                amount=105000,
                payment_status="authorized",
                order_status="attempted",
            ),
            event_id="evt_pg_auth_1",
        )
        self.assertEqual(auth_wh.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

        # 3. payment.captured -> marks paid and sends email once.
        with self.captureOnCommitCallbacks(execute=True):
            cap_wh = _post_webhook(
                self.client,
                _payment_payload(
                    "payment.captured",
                    rzp_order_id="order_pg_seq_1",
                    rzp_payment_id="pay_pg_seq_1",
                    amount=105000,
                    payment_status="captured",
                    order_status="paid",
                ),
                event_id="evt_pg_cap_1",
            )
        self.assertEqual(cap_wh.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "completed")
        self.assertTrue(order.confirmation_email_sent)
        mock_send_mail.assert_called_once()

        # 4. order.paid + duplicate event replay -> idempotent, no second email.
        paid_wh = _post_webhook(
            self.client,
            _payment_payload(
                "order.paid",
                rzp_order_id="order_pg_seq_1",
                rzp_payment_id="pay_pg_seq_1",
                amount=105000,
                payment_status="captured",
                order_status="paid",
            ),
            event_id="evt_pg_paid_1",
        )
        self.assertEqual(paid_wh.status_code, status.HTTP_200_OK)
        dup_wh = _post_webhook(
            self.client,
            _payment_payload(
                "payment.captured",
                rzp_order_id="order_pg_seq_1",
                rzp_payment_id="pay_pg_seq_1",
                amount=105000,
            ),
            event_id="evt_pg_cap_1",
        )
        self.assertEqual(dup_wh.status_code, status.HTTP_200_OK)
        self.assertEqual(dup_wh.data["note"], "duplicate_event")
        mock_send_mail.assert_called_once()

    @override_settings(RAZORPAY_WEBHOOK_SECRET=TEST_WEBHOOK_SECRET)
    def test_concurrent_duplicate_webhook_event_id_is_handled_idempotently(self):
        from django.db import IntegrityError
        from order.services.payments import process_webhook_event

        order = Order.objects.create(
            cart=self.cart,
            user=None,
            address=None,
            razorpay_order_id="order_pg_conc_1",
            currency="INR",
            total_amount=Decimal("1050.00"),
        )
        RazorpayWebhookEvent.objects.create(
            event_id="evt_pg_conc_1",
            event_type="payment.captured",
            razorpay_order_id="order_pg_conc_1",
            razorpay_payment_id="pay_pg_conc_1",
            processing_status=RazorpayWebhookEvent.STATUS_PROCESSED,
        )
        original_create = RazorpayWebhookEvent.objects.create
        with patch.object(
            RazorpayWebhookEvent.objects,
            "create",
            side_effect=IntegrityError("duplicate key value violates unique constraint"),
        ):
            out_status, out_note = process_webhook_event(
                event_id="evt_pg_conc_1",
                event_type="payment.captured",
                payload=_payment_payload(
                    "payment.captured",
                    rzp_order_id="order_pg_conc_1",
                    rzp_payment_id="pay_pg_conc_1",
                    amount=105000,
                ),
            )
        self.assertEqual(out_status, RazorpayWebhookEvent.STATUS_PROCESSED)
        self.assertEqual(out_note, "duplicate_event")
        self.assertIsNotNone(original_create)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
