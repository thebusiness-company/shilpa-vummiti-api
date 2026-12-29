import hashlib
import hmac
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.utils import timezone

from order.models import Order, Payment, RazorpayWebhookEvent

logger = logging.getLogger(__name__)

SUPPORTED_WEBHOOK_EVENTS = frozenset({
    "payment.authorized",
    "payment.captured",
    "payment.failed",
    "order.paid",
    "refund.created",
    "refund.processed",
    "refund.failed",
})

ALLOWED_PAYMENT_TRANSITIONS = {
    Payment.STATUS_CREATED: frozenset({
        Payment.STATUS_CREATED,
        Payment.STATUS_AUTHORIZED,
        Payment.STATUS_CAPTURED,
        Payment.STATUS_FAILED,
    }),
    Payment.STATUS_AUTHORIZED: frozenset({
        Payment.STATUS_AUTHORIZED,
        Payment.STATUS_CAPTURED,
        Payment.STATUS_FAILED,
    }),
    Payment.STATUS_CAPTURED: frozenset({
        Payment.STATUS_CAPTURED,
        Payment.STATUS_REFUND_PENDING,
        Payment.STATUS_REFUNDED,
    }),
    Payment.STATUS_FAILED: frozenset({
        Payment.STATUS_FAILED,
        Payment.STATUS_AUTHORIZED,
        Payment.STATUS_CAPTURED,
    }),
    Payment.STATUS_REFUND_PENDING: frozenset({
        Payment.STATUS_REFUND_PENDING,
        Payment.STATUS_REFUNDED,
        Payment.STATUS_CAPTURED,
    }),
    Payment.STATUS_REFUNDED: frozenset({
        Payment.STATUS_REFUNDED,
    }),
}

TERMINAL_OR_PAID_ORDER_STATUSES = frozenset({"completed", "refund_pending", "refunded"})
CONFIRMED_PAYMENT_STATES = frozenset({
    Payment.STATUS_CAPTURED,
    Payment.STATUS_REFUND_PENDING,
    Payment.STATUS_REFUNDED,
})


def expected_amount_paise(order: Order) -> int:
    return int((Decimal(order.total_amount) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def can_transition(current_status: str, target_status: str) -> bool:
    allowed = ALLOWED_PAYMENT_TRANSITIONS.get(current_status, frozenset())
    return target_status in allowed


def verify_webhook_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    if not raw_body or not signature or not secret:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def derive_event_id(raw_body: bytes, header_event_id: str | None) -> str:
    if header_event_id:
        cleaned = header_event_id.strip()
        if cleaned and len(cleaned) <= 255:
            return cleaned
    return f"sha256:{hashlib.sha256(raw_body).hexdigest()}"


def _extract_entities(payload: dict) -> tuple[dict, dict, dict]:
    inner = payload.get("payload")
    if not isinstance(inner, dict):
        return {}, {}, {}
    payment_entity = (inner.get("payment") or {}).get("entity")
    order_entity = (inner.get("order") or {}).get("entity")
    refund_entity = (inner.get("refund") or {}).get("entity")
    return (
        payment_entity if isinstance(payment_entity, dict) else {},
        order_entity if isinstance(order_entity, dict) else {},
        refund_entity if isinstance(refund_entity, dict) else {},
    )


def _send_confirmation_email_safely(order_id: int, recipient_email: str, customer_name: str) -> None:
    subject = "Order Confirmation - Thank you for your purchase!"
    message = f"""
Hi {customer_name},

Your order with ID #{order_id} has been successfully placed and your payment is confirmed!

Thank you for shopping with us.

We'll notify you once your order is shipped.

Best regards,
The Shilpa Vummiti Team
"""
    try:
        send_mail(
            subject,
            message,
            settings.DEFAULT_FROM_EMAIL,
            [recipient_email],
            fail_silently=False,
        )
    except Exception:
        logger.exception("Failed to send order confirmation email for order %s", order_id)


def schedule_order_confirmation_email_if_ready(order: Order) -> None:
    """Schedules confirmation email once after payment confirmation and address capture."""
    if order.payment_status not in TERMINAL_OR_PAID_ORDER_STATUSES:
        return
    if order.confirmation_email_sent:
        return
    if not order.address or not order.address.email:
        return

    order.confirmation_email_sent = True
    order.save(update_fields=["confirmation_email_sent"])

    order_pk = order.id
    recipient_email = order.address.email
    customer_name = order.address.orderedname

    transaction.on_commit(
        lambda: _send_confirmation_email_safely(order_pk, recipient_email, customer_name)
    )


def _get_or_create_payment_locked(
    order: Order,
    rzp_order_id: str,
    rzp_payment_id: str | None,
    expected_paise: int,
    currency: str,
) -> tuple[Payment | None, str | None]:
    """
    Returns (payment, error_code).
    Ensures a Razorpay payment_id is never linked to an unrelated order.
    """
    if rzp_payment_id:
        existing_by_pid = (
            Payment.objects.select_for_update()
            .filter(razorpay_payment_id=rzp_payment_id)
            .first()
        )
        if existing_by_pid:
            if existing_by_pid.order_id != order.id:
                return None, "payment_linked_to_different_order"
            return existing_by_pid, None

        # Reuse an unassigned CREATED payment row for this order if one exists.
        placeholder = (
            Payment.objects.select_for_update()
            .filter(order=order, razorpay_order_id=rzp_order_id, razorpay_payment_id__isnull=True)
            .order_by("id")
            .first()
        )
        if placeholder:
            placeholder.razorpay_payment_id = rzp_payment_id
            placeholder.save(update_fields=["razorpay_payment_id", "updated_at"])
            return placeholder, None

        try:
            with transaction.atomic():
                payment = Payment.objects.create(
                    order=order,
                    razorpay_order_id=rzp_order_id,
                    razorpay_payment_id=rzp_payment_id,
                    amount=expected_paise,
                    currency=currency,
                    status=Payment.STATUS_CREATED,
                )
            return payment, None
        except IntegrityError:
            concurrent = (
                Payment.objects.select_for_update()
                .filter(razorpay_payment_id=rzp_payment_id)
                .first()
            )
            if concurrent and concurrent.order_id == order.id:
                return concurrent, None
            return None, "payment_linked_to_different_order"

    payment = (
        Payment.objects.select_for_update()
        .filter(order=order, razorpay_order_id=rzp_order_id)
        .order_by("-id")
        .first()
    )
    if payment:
        return payment, None

    payment = Payment.objects.create(
        order=order,
        razorpay_order_id=rzp_order_id,
        razorpay_payment_id=None,
        amount=expected_paise,
        currency=currency,
        status=Payment.STATUS_CREATED,
    )
    return payment, None


def _validate_payment_attributes(
    order: Order,
    payment_entity: dict,
    expected_paise: int,
    expected_currency: str,
    require_amount_currency: bool = True,
) -> str | None:
    entity_order_id = payment_entity.get("order_id")
    if entity_order_id and entity_order_id != order.razorpay_order_id:
        return "order_id_mismatch"

    amount = payment_entity.get("amount")
    if amount is not None:
        if isinstance(amount, bool) or not isinstance(amount, int):
            return "invalid_amount"
        if amount != expected_paise:
            return "amount_mismatch"
    elif require_amount_currency:
        return "missing_amount"

    currency = payment_entity.get("currency")
    if currency is not None:
        if not isinstance(currency, str) or currency.upper() != expected_currency.upper():
            return "currency_mismatch"
    elif require_amount_currency:
        return "missing_currency"

    return None


def _mark_order_and_payment_captured(
    order: Order,
    payment: Payment,
    rzp_payment_id: str | None,
    payment_entity: dict,
) -> None:
    now = timezone.now()
    if can_transition(payment.status, Payment.STATUS_CAPTURED):
        payment.status = Payment.STATUS_CAPTURED
        if not payment.captured_at:
            payment.captured_at = now
        if payment_entity.get("method") and isinstance(payment_entity.get("method"), str):
            payment.method = payment_entity["method"][:50]
        if rzp_payment_id and not payment.razorpay_payment_id:
            payment.razorpay_payment_id = rzp_payment_id
        payment.failure_code = ""
        payment.failure_description = ""
        payment.save()

    order_update_fields = []
    if rzp_payment_id and order.razorpay_payment_id != rzp_payment_id and order.payment_status not in TERMINAL_OR_PAID_ORDER_STATUSES:
        order.razorpay_payment_id = rzp_payment_id
        order_update_fields.append("razorpay_payment_id")
    elif rzp_payment_id and not order.razorpay_payment_id:
        order.razorpay_payment_id = rzp_payment_id
        order_update_fields.append("razorpay_payment_id")

    if order.payment_status not in TERMINAL_OR_PAID_ORDER_STATUSES:
        order.payment_status = "completed"
        order_update_fields.append("payment_status")
    if not order.payment_verified_at:
        order.payment_verified_at = now
        order_update_fields.append("payment_verified_at")

    if order_update_fields:
        order.save(update_fields=order_update_fields)

    if order.cart and not order.cart.paid:
        order.cart.paid = True
        order.cart.save(update_fields=["paid"])

    schedule_order_confirmation_email_if_ready(order)


def _apply_payment_event(
    event_type: str,
    payment_entity: dict,
    order_entity: dict,
) -> tuple[str, str]:
    pay_order_id = payment_entity.get("order_id") or ""
    ord_entity_id = order_entity.get("id") or ""
    if pay_order_id and ord_entity_id and pay_order_id != ord_entity_id:
        logger.warning(
            "Razorpay webhook %s rejected: payment.order_id does not match order.id",
            event_type,
        )
        return RazorpayWebhookEvent.STATUS_IGNORED, "order_id_mismatch"

    rzp_order_id = pay_order_id or ord_entity_id
    rzp_payment_id = payment_entity.get("id") or None

    if not rzp_order_id:
        return RazorpayWebhookEvent.STATUS_IGNORED, "missing_order_id"

    # Lock only order_order: Order.address is nullable (LEFT OUTER JOIN),
    # which PostgreSQL rejects under bare FOR UPDATE.
    order = (
        Order.objects.select_for_update(of=("self",))
        .select_related("cart", "address")
        .filter(razorpay_order_id=rzp_order_id)
        .first()
    )
    if not order:
        return RazorpayWebhookEvent.STATUS_DEFERRED, "order_not_found"

    expected_paise = expected_amount_paise(order)
    expected_currency = (order.currency or "INR").upper()

    if event_type in ("payment.authorized", "payment.captured", "order.paid"):
        mismatch = _validate_payment_attributes(
            order,
            payment_entity,
            expected_paise,
            expected_currency,
            require_amount_currency=(event_type != "order.paid" or bool(payment_entity)),
        )
        # For order.paid with no payment entity, require and validate the order entity amount/currency.
        if not mismatch and event_type == "order.paid" and not payment_entity:
            order_amount = order_entity.get("amount")
            if order_amount is None:
                mismatch = "missing_amount"
            elif isinstance(order_amount, bool) or not isinstance(order_amount, int) or order_amount != expected_paise:
                mismatch = "amount_mismatch"
            order_currency = order_entity.get("currency")
            if not mismatch:
                if order_currency is None:
                    mismatch = "missing_currency"
                elif not isinstance(order_currency, str) or order_currency.upper() != expected_currency:
                    mismatch = "currency_mismatch"

        if mismatch:
            logger.warning(
                "Razorpay webhook %s validation rejected for order %s: %s",
                event_type,
                order.id,
                mismatch,
            )
            return RazorpayWebhookEvent.STATUS_IGNORED, mismatch

        # Verify authoritative payment status inside entity for order.paid / payment.captured.
        if event_type == "payment.captured" and payment_entity.get("status") not in (None, "captured"):
            return RazorpayWebhookEvent.STATUS_IGNORED, f"unexpected_payment_status:{payment_entity.get('status')}"

        if event_type == "order.paid" and order_entity.get("status") not in (None, "paid"):
            return RazorpayWebhookEvent.STATUS_IGNORED, f"unexpected_order_status:{order_entity.get('status')}"

    elif event_type == "payment.failed":
        mismatch = _validate_payment_attributes(
            order,
            payment_entity,
            expected_paise,
            expected_currency,
            require_amount_currency=False,
        )
        if mismatch:
            logger.warning(
                "Razorpay webhook payment.failed validation rejected for order %s: %s",
                order.id,
                mismatch,
            )
            return RazorpayWebhookEvent.STATUS_IGNORED, mismatch

    payment, err = _get_or_create_payment_locked(
        order=order,
        rzp_order_id=rzp_order_id,
        rzp_payment_id=rzp_payment_id,
        expected_paise=expected_paise,
        currency=expected_currency,
    )
    if err or not payment:
        logger.warning("Razorpay webhook %s rejected for order %s: %s", event_type, order.id, err)
        return RazorpayWebhookEvent.STATUS_IGNORED, err or "payment_lookup_failed"

    now = timezone.now()

    if event_type == "payment.authorized":
        # Record authorization ONLY; do NOT mark order paid or grant entitlements.
        if payment.status in CONFIRMED_PAYMENT_STATES:
            return RazorpayWebhookEvent.STATUS_IGNORED, "already_captured_or_refunded"
        if can_transition(payment.status, Payment.STATUS_AUTHORIZED):
            payment.status = Payment.STATUS_AUTHORIZED
            if not payment.authorized_at:
                payment.authorized_at = now
            if payment_entity.get("method") and isinstance(payment_entity.get("method"), str):
                payment.method = payment_entity["method"][:50]
            payment.save()
        if rzp_payment_id and not order.razorpay_payment_id:
            order.razorpay_payment_id = rzp_payment_id
            order.save(update_fields=["razorpay_payment_id"])
        return RazorpayWebhookEvent.STATUS_PROCESSED, "payment_authorized"

    if event_type in ("payment.captured", "order.paid"):
        if payment.status == Payment.STATUS_REFUNDED:
            return RazorpayWebhookEvent.STATUS_IGNORED, "already_refunded"
        if payment.status == Payment.STATUS_CAPTURED and order.payment_status in TERMINAL_OR_PAID_ORDER_STATUSES:
            schedule_order_confirmation_email_if_ready(order)
            return RazorpayWebhookEvent.STATUS_PROCESSED, "already_captured"
        _mark_order_and_payment_captured(order, payment, rzp_payment_id, payment_entity)
        return RazorpayWebhookEvent.STATUS_PROCESSED, "order_marked_paid"

    if event_type == "payment.failed":
        # Delayed failure event must NEVER downgrade an already-captured/paid order or payment.
        if payment.status in CONFIRMED_PAYMENT_STATES or order.payment_status in TERMINAL_OR_PAID_ORDER_STATUSES:
            return RazorpayWebhookEvent.STATUS_IGNORED, "ignored_failure_for_paid_order"

        if can_transition(payment.status, Payment.STATUS_FAILED):
            payment.status = Payment.STATUS_FAILED
            payment.failed_at = now
            payment.failure_code = str(payment_entity.get("error_code") or "")[:100]
            payment.failure_description = str(payment_entity.get("error_description") or "")[:500]
            if payment_entity.get("method") and isinstance(payment_entity.get("method"), str):
                payment.method = payment_entity["method"][:50]
            payment.save()

        if order.payment_status == "pending":
            # Only move order to failed if no other payment on the same order is already captured/authorized.
            has_other_paid = Payment.objects.filter(
                order=order,
                status__in=CONFIRMED_PAYMENT_STATES,
            ).exists()
            if not has_other_paid:
                order.payment_status = "failed"
                order.save(update_fields=["payment_status"])
        return RazorpayWebhookEvent.STATUS_PROCESSED, "payment_failed_recorded"

    return RazorpayWebhookEvent.STATUS_IGNORED, "unhandled_payment_event"


def _apply_refund_event(
    event_type: str,
    refund_entity: dict,
    payment_entity: dict,
) -> tuple[str, str]:
    refund_id = refund_entity.get("id") or ""
    rzp_payment_id = refund_entity.get("payment_id") or payment_entity.get("id") or ""

    if not rzp_payment_id:
        return RazorpayWebhookEvent.STATUS_IGNORED, "missing_payment_id"

    # Lock only order_payment here; order_order is locked explicitly on the next query.
    payment = (
        Payment.objects.select_for_update(of=("self",))
        .select_related("order")
        .filter(razorpay_payment_id=rzp_payment_id)
        .first()
    )
    if not payment:
        return RazorpayWebhookEvent.STATUS_DEFERRED, "payment_not_found"

    order = Order.objects.select_for_update().get(pk=payment.order_id)

    refund_currency = refund_entity.get("currency")
    if refund_currency and refund_currency.upper() != (payment.currency or "INR").upper():
        return RazorpayWebhookEvent.STATUS_IGNORED, "refund_currency_mismatch"

    refund_amount = refund_entity.get("amount")
    if refund_amount is not None and (isinstance(refund_amount, bool) or not isinstance(refund_amount, int) or refund_amount < 0):
        return RazorpayWebhookEvent.STATUS_IGNORED, "invalid_refund_amount"

    if event_type == "refund.created":
        if payment.status == Payment.STATUS_REFUNDED:
            return RazorpayWebhookEvent.STATUS_IGNORED, "already_refunded"
        if not can_transition(payment.status, Payment.STATUS_REFUND_PENDING):
            return RazorpayWebhookEvent.STATUS_IGNORED, f"invalid_transition_from_{payment.status}"

        payment.status = Payment.STATUS_REFUND_PENDING
        if refund_id:
            payment.refund_id = refund_id
        payment.save(update_fields=["status", "refund_id", "updated_at"])

        if order.payment_status == "completed":
            order.payment_status = "refund_pending"
            order.save(update_fields=["payment_status"])
        return RazorpayWebhookEvent.STATUS_PROCESSED, "refund_pending_recorded"

    if event_type == "refund.processed":
        if payment.status == Payment.STATUS_REFUNDED:
            return RazorpayWebhookEvent.STATUS_IGNORED, "already_refunded"
        if payment.status not in (Payment.STATUS_CAPTURED, Payment.STATUS_REFUND_PENDING):
            return RazorpayWebhookEvent.STATUS_IGNORED, f"invalid_transition_from_{payment.status}"

        # Prefer authoritative cumulative amount_refunded from payment entity if provided.
        cumulative = payment_entity.get("amount_refunded")
        if isinstance(cumulative, int) and not isinstance(cumulative, bool) and cumulative >= 0:
            new_refunded_amount = max(payment.refunded_amount, cumulative)
        elif isinstance(refund_amount, int):
            if refund_id and payment.refund_id == refund_id and payment.refunded_amount >= refund_amount:
                new_refunded_amount = payment.refunded_amount
            else:
                new_refunded_amount = min(payment.amount, payment.refunded_amount + refund_amount)
        else:
            new_refunded_amount = payment.refunded_amount

        payment.refunded_amount = new_refunded_amount
        if refund_id:
            payment.refund_id = refund_id

        if new_refunded_amount >= payment.amount and payment.amount > 0:
            payment.status = Payment.STATUS_REFUNDED
            payment.refunded_at = timezone.now()
            order.payment_status = "refunded"
            order.save(update_fields=["payment_status"])
            outcome = "full_refund_processed"
        else:
            payment.status = Payment.STATUS_CAPTURED
            if order.payment_status == "refund_pending":
                order.payment_status = "completed"
                order.save(update_fields=["payment_status"])
            outcome = "partial_refund_processed"

        payment.save(update_fields=["status", "refund_id", "refunded_amount", "refunded_at", "updated_at"])
        return RazorpayWebhookEvent.STATUS_PROCESSED, outcome

    if event_type == "refund.failed":
        if payment.status == Payment.STATUS_REFUNDED:
            return RazorpayWebhookEvent.STATUS_IGNORED, "already_refunded"
        payment.failure_code = str(refund_entity.get("error_code") or "refund_failed")[:100]
        payment.failure_description = str(refund_entity.get("error_description") or "")[:500]
        if payment.status == Payment.STATUS_REFUND_PENDING:
            payment.status = Payment.STATUS_CAPTURED
            if order.payment_status == "refund_pending":
                order.payment_status = "completed"
                order.save(update_fields=["payment_status"])
        payment.save(update_fields=["status", "failure_code", "failure_description", "updated_at"])
        return RazorpayWebhookEvent.STATUS_PROCESSED, "refund_failed_recorded"

    return RazorpayWebhookEvent.STATUS_IGNORED, "unhandled_refund_event"


def process_webhook_event(event_id: str, event_type: str, payload: dict) -> tuple[str, str]:
    """
    Idempotently processes a signature-verified Razorpay webhook event.
    Returns (processing_status, outcome_note).
    Raises on transient database failures so the caller returns HTTP 500 for retry.
    """
    payment_entity, order_entity, refund_entity = _extract_entities(payload)
    rzp_order_id = str(payment_entity.get("order_id") or order_entity.get("id") or "")[:255]
    rzp_payment_id = str(payment_entity.get("id") or refund_entity.get("payment_id") or "")[:255]
    rzp_refund_id = str(refund_entity.get("id") or "")[:255]

    with transaction.atomic():
        try:
            with transaction.atomic():
                event_record = RazorpayWebhookEvent.objects.create(
                    event_id=event_id,
                    event_type=event_type[:100],
                    razorpay_order_id=rzp_order_id,
                    razorpay_payment_id=rzp_payment_id,
                    razorpay_refund_id=rzp_refund_id,
                    processing_status=RazorpayWebhookEvent.STATUS_RECEIVED,
                )
        except IntegrityError:
            event_record = (
                RazorpayWebhookEvent.objects.select_for_update()
                .filter(event_id=event_id)
                .first()
            )
            if not event_record:
                raise
            if event_record.processing_status in (
                RazorpayWebhookEvent.STATUS_PROCESSED,
                RazorpayWebhookEvent.STATUS_IGNORED,
            ):
                logger.info(
                    "Duplicate Razorpay webhook ignored: event_id=%s event_type=%s prior_status=%s",
                    event_id,
                    event_type,
                    event_record.processing_status,
                )
                return event_record.processing_status, "duplicate_event"

        if event_type not in SUPPORTED_WEBHOOK_EVENTS:
            outcome_status = RazorpayWebhookEvent.STATUS_IGNORED
            outcome_note = "unsupported_event_type"
        elif event_type.startswith("refund."):
            outcome_status, outcome_note = _apply_refund_event(event_type, refund_entity, payment_entity)
        else:
            outcome_status, outcome_note = _apply_payment_event(event_type, payment_entity, order_entity)

        event_record.processing_status = outcome_status
        event_record.outcome_note = outcome_note
        event_record.processed_at = timezone.now()
        event_record.save(update_fields=["processing_status", "outcome_note", "processed_at"])

    logger.info(
        "Razorpay webhook handled: event_id=%s event_type=%s status=%s note=%s",
        event_id,
        event_type,
        outcome_status,
        outcome_note,
    )
    return outcome_status, outcome_note


def reconcile_order_payment(order_id: int, razorpay_client) -> tuple[Order, str]:
    """
    Server-side reconciliation against Razorpay's Order Payments API.
    Skips external API calls if the order is already authoritatively confirmed/refunded.
    """
    with transaction.atomic():
        # Lock only order_order: Order.address is nullable (LEFT OUTER JOIN).
        order = (
            Order.objects.select_for_update(of=("self",))
            .select_related("cart", "address")
            .get(pk=order_id)
        )
        if order.payment_status in TERMINAL_OR_PAID_ORDER_STATUSES:
            return order, "already_confirmed"
        rzp_order_id = order.razorpay_order_id
        expected_paise = expected_amount_paise(order)
        expected_currency = (order.currency or "INR").upper()

    # Make the external API call OUTSIDE the DB transaction to avoid holding locks.
    payments_response = razorpay_client.order.payments(rzp_order_id)
    items = payments_response.get("items", []) if isinstance(payments_response, dict) else []

    if not items:
        return Order.objects.select_related("cart", "address").get(pk=order_id), "no_payments_found"

    # Prefer captured over authorized over failed.
    captured_item = next((i for i in items if i.get("status") == "captured"), None)
    authorized_item = next((i for i in items if i.get("status") == "authorized"), None)
    failed_item = next((i for i in items if i.get("status") == "failed"), None)
    chosen = captured_item or authorized_item or failed_item

    if not chosen:
        return Order.objects.select_related("cart", "address").get(pk=order_id), "no_actionable_payment"

    event_type = f"payment.{chosen.get('status')}"
    with transaction.atomic():
        # Lock only order_order: Order.address is nullable (LEFT OUTER JOIN).
        order = (
            Order.objects.select_for_update(of=("self",))
            .select_related("cart", "address")
            .get(pk=order_id)
        )
        if order.payment_status in TERMINAL_OR_PAID_ORDER_STATUSES:
            return order, "already_confirmed"
        mismatch = _validate_payment_attributes(
            order,
            chosen,
            expected_paise,
            expected_currency,
            require_amount_currency=(event_type != "payment.failed"),
        )
        if mismatch:
            logger.warning("Reconciliation rejected for order %s: %s", order.id, mismatch)
            return order, mismatch

        _, note = _apply_payment_event(event_type, chosen, {"id": rzp_order_id, "status": "paid" if captured_item else "attempted"})
        order.refresh_from_db()
        return order, note
