import json
import logging
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests
from django.conf import settings
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from product.models import Cart
from .models import Order, OrderAddress, Payment, RazorpayWebhookEvent
from .serializers import (
    AddressSerializer,
    AdminOrderDetailSerializer,
    AdminOrderListSerializer,
    OrderSerializer,
    OrderStatusUpdateSerializer,
)
from .services.payments import (
    TERMINAL_OR_PAID_ORDER_STATUSES,
    derive_event_id,
    process_webhook_event,
    reconcile_order_payment,
    schedule_order_confirmation_email_if_ready,
    verify_webhook_signature,
)
from .services.razorpay_config import (
    RazorpayConfigurationError,
    create_razorpay_client,
    get_razorpay_credentials,
    get_razorpay_mode,
    mask_razorpay_key_id,
)

logger = logging.getLogger(__name__)

TAX_RATE = Decimal("0.05")
SHIPPING_CHARGE = Decimal("300.00")
FREE_SHIPPING_THRESHOLD = Decimal("10000.00")


def get_razorpay_client(credentials=None):
    return create_razorpay_client(credentials=credentials)


def _classify_razorpay_error(exc):
    """
    Returns (error_category, safe_client_message, http_status, description).
    Never exposes secrets, headers, or internal stack traces.
    """
    cls_name = exc.__class__.__name__
    description = str(exc).strip()
    lowered = description.lower()

    if isinstance(exc, requests.RequestException):
        return (
            "network_error",
            "Payment gateway is temporarily unavailable. Please try again shortly.",
            status.HTTP_502_BAD_GATEWAY,
            cls_name,
        )

    if cls_name == "BadRequestError":
        if "access denied" in lowered or "authentication failed" in lowered or "unauthorized" in lowered:
            return (
                "access_denied_or_auth",
                "Payment gateway rejected API access. Please verify Razorpay key permissions and IP whitelist settings.",
                status.HTTP_502_BAD_GATEWAY,
                description,
            )
        return (
            "validation_error",
            "Unable to initialize payment order with the payment gateway.",
            status.HTTP_400_BAD_REQUEST,
            description,
        )

    if cls_name in ("GatewayError", "ServerError"):
        return (
            "gateway_or_server_error",
            "Payment gateway is temporarily unavailable. Please try again shortly.",
            status.HTTP_502_BAD_GATEWAY,
            description,
        )

    return (
        "unexpected_error",
        "Unable to initiate payment at this time. Please try again.",
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        cls_name,
    )


def calculate_cart_totals(cart):
    items = list(cart.items.select_related('product').all())
    if not items:
        raise ValueError("Cart is empty.")

    subtotal = Decimal("0.00")
    for item in items:
        if item.quantity <= 0:
            raise ValueError("Cart item quantity must be positive.")
        try:
            unit_price = Decimal(str(item.product.price).strip())
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError(f"Invalid price for product '{item.product.name}'.")
        if not unit_price.is_finite() or unit_price < 0:
            raise ValueError(f"Invalid price for product '{item.product.name}'.")
        subtotal += unit_price * item.quantity

    tax = (subtotal * TAX_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    shipping = Decimal("0.00") if subtotal > FREE_SHIPPING_THRESHOLD else SHIPPING_CHARGE
    total = (subtotal + tax + shipping).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    amount_paise = int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return total, amount_paise


ALLOWED_ADMIN_ORDER_ORDERINGS = {
    'created_at',
    '-created_at',
    'total_amount',
    '-total_amount',
}
VALID_ORDER_STATUSES = {choice[0] for choice in Order.STATUS_CHOICES}
VALID_PAYMENT_STATUS_FILTERS = {
    'pending',
    'completed',
    'failed',
    'cancelled',
    'refund_pending',
    'refunded',
    'unpaid',
}


def _get_optimized_orders_queryset():
    return Order.objects.select_related('cart', 'address', 'user').prefetch_related(
        'cart__items__product__category',
        'cart__items__product__images',
        'cart__items__product__sizes',
        'payments',
    )


def _get_admin_orders_list_queryset():
    return (
        Order.objects.select_related('cart', 'address', 'user')
        .prefetch_related('payments')
        .annotate(annotated_items_count=Coalesce(Sum('cart__items__quantity'), 0))
    )


class CreateOrderView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        cart_code = request.data.get('cart_code')
        if not cart_code:
            return Response({'error': 'cart_code is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            cart = Cart.objects.get(cart_code=cart_code)
        except Cart.DoesNotExist:
            logger.error("Cart not found for cart_code: %s", cart_code)
            return Response({'error': 'Cart not found'}, status=status.HTTP_404_NOT_FOUND)

        if cart.paid:
            return Response({'error': 'Cart has already been paid.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            total_amount, amount_paise = calculate_cart_totals(cart)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            key_id, key_secret = get_razorpay_credentials()
        except RazorpayConfigurationError as exc:
            logger.error("Razorpay order creation aborted: %s", exc)
            return Response(
                {'error': 'Payment gateway is not properly configured.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        key_mode = get_razorpay_mode(key_id)
        masked_key = mask_razorpay_key_id(key_id)

        try:
            # Always compute order amount server-side; ignore any client-submitted amount.
            # Return the exact validated Key ID used to construct the Razorpay client.
            client = get_razorpay_client() if (
                getattr(get_razorpay_client, '__module__', '') != __name__
            ) else create_razorpay_client(credentials=(key_id, key_secret))

            if settings.DEBUG:
                logger.info(
                    "Creating Razorpay order endpoint=/v1/orders key=%s mode=%s amount_paise=%s",
                    masked_key,
                    key_mode,
                    amount_paise,
                )

            razorpay_order = client.order.create({
                'amount': amount_paise,
                'currency': 'INR',
                'payment_capture': 1
            })

            if not razorpay_order or 'id' not in razorpay_order:
                logger.error(
                    "Razorpay order.create returned unexpected payload without id (key=%s mode=%s).",
                    masked_key,
                    key_mode,
                )
                return Response(
                    {'error': 'Payment gateway did not return a valid order ID.'},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

            with transaction.atomic():
                order = Order.objects.create(
                    cart=cart,
                    user=request.user,
                    razorpay_order_id=razorpay_order['id'],
                    currency='INR',
                    total_amount=total_amount,
                )
                Payment.objects.create(
                    order=order,
                    razorpay_order_id=razorpay_order['id'],
                    amount=amount_paise,
                    currency='INR',
                    status=Payment.STATUS_CREATED,
                )

            return Response({
                'order_id': razorpay_order['id'],
                'internal_order_id': order.id,
                'razorpay_key': key_id,
                'amount': amount_paise,
                'currency': 'INR',
                'name': 'Shilpa vummiti',
                'description': 'Order Payment'
            })

        except RazorpayConfigurationError as exc:
            logger.error("Razorpay configuration error creating order: %s", exc)
            return Response(
                {'error': 'Payment gateway is not properly configured.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        except Exception as exc:
            category, safe_message, http_status, description = _classify_razorpay_error(exc)
            logger.error(
                "Razorpay order creation failed: category=%s exception=%s endpoint=/v1/orders key=%s mode=%s description=%s",
                category,
                exc.__class__.__name__,
                masked_key,
                key_mode,
                description,
            )
            return Response({'error': safe_message}, status=http_status)


class VerifyPaymentView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        data = request.data
        cart_code = data.get('cart_code')
        razorpay_payment_id = data.get('razorpay_payment_id')
        razorpay_order_id = data.get('razorpay_order_id')
        razorpay_signature = data.get('razorpay_signature')
        address_data = data.get('address')

        if not all([cart_code, razorpay_payment_id, razorpay_order_id, razorpay_signature, address_data]):
            return Response({'error': 'Missing required data'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            order = Order.objects.get(razorpay_order_id=razorpay_order_id, cart__cart_code=cart_code)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        if order.user and order.user != request.user and not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'You do not have permission to verify this order'}, status=status.HTTP_403_FORBIDDEN)

        try:
            client = get_razorpay_client()
            client.utility.verify_payment_signature({
                'razorpay_order_id': razorpay_order_id,
                'razorpay_payment_id': razorpay_payment_id,
                'razorpay_signature': razorpay_signature
            })
        except Exception as e:
            logger.warning("Invalid Razorpay signature: %s", str(e))
            return Response({'error': 'Invalid payment signature'}, status=status.HTTP_400_BAD_REQUEST)

        address_serializer = AddressSerializer(data=address_data)
        if not address_serializer.is_valid():
            return Response({'error': address_serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Preliminary callback verification only: stores address & checkout signature.
            # NEVER marks the order paid or grants paid entitlements; authoritative
            # confirmation comes exclusively from verified Razorpay webhooks or
            # server-side Razorpay API reconciliation.
            with transaction.atomic():
                # Lock only order_order: Order.address is nullable (LEFT OUTER JOIN),
                # which PostgreSQL rejects under bare FOR UPDATE.
                order = (
                    Order.objects.select_for_update(of=('self',))
                    .select_related('cart', 'address')
                    .get(pk=order.pk)
                )

                if not order.razorpay_payment_id:
                    order.razorpay_payment_id = razorpay_payment_id
                if not order.razorpay_signature:
                    order.razorpay_signature = razorpay_signature
                if order.user is None:
                    order.user = request.user
                if order.address is None:
                    address = address_serializer.save(user=request.user)
                    order.address = address
                order.save()

                existing_payment = (
                    Payment.objects.select_for_update()
                    .filter(razorpay_payment_id=razorpay_payment_id)
                    .first()
                )
                if existing_payment and existing_payment.order_id != order.id:
                    return Response(
                        {'error': 'Payment ID is already associated with another order.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if not existing_payment:
                    placeholder = (
                        Payment.objects.select_for_update()
                        .filter(
                            order=order,
                            razorpay_order_id=order.razorpay_order_id,
                            razorpay_payment_id__isnull=True,
                        )
                        .order_by('id')
                        .first()
                    )
                    if placeholder:
                        placeholder.razorpay_payment_id = razorpay_payment_id
                        placeholder.save(update_fields=['razorpay_payment_id', 'updated_at'])
                    else:
                        amount_paise = int((Decimal(order.total_amount) * Decimal('100')).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
                        Payment.objects.create(
                            order=order,
                            razorpay_order_id=order.razorpay_order_id,
                            razorpay_payment_id=razorpay_payment_id,
                            amount=amount_paise,
                            currency=order.currency or 'INR',
                            status=Payment.STATUS_CREATED,
                        )

                # If the webhook already confirmed capture before this callback arrived,
                # send the confirmation email now that the address is attached.
                schedule_order_confirmation_email_if_ready(order)

            order = _get_optimized_orders_queryset().get(pk=order.pk)
            serialized = OrderSerializer(order).data
            is_confirmed = bool(serialized.get('is_payment_confirmed'))

            return Response({
                'message': (
                    'Payment confirmed and order completed.'
                    if is_confirmed
                    else 'Payment signature verified. Awaiting authoritative payment confirmation.'
                ),
                'order_id': order.id,
                'order_number': order.order_id,
                'payment_status': order.payment_status,
                'payment_state': serialized.get('payment_state'),
                'is_payment_confirmed': is_confirmed,
            })

        except Exception as e:
            logger.exception("Error verifying payment")
            return Response({'error': 'Unable to process payment verification.'}, status=status.HTTP_400_BAD_REQUEST)


class GetUserAddressesView(APIView):
    def get(self, request):
        if request.user.is_authenticated:
            addresses = OrderAddress.objects.filter(user=request.user)
            serializer = AddressSerializer(addresses, many=True)
            return Response(serializer.data)
        return Response([], status=status.HTTP_200_OK)


class DeleteUserAddressView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        address_id = request.data.get("id")
        try:
            address = OrderAddress.objects.get(id=address_id, user=request.user)
            address.delete()
            return Response({"message": "Address deleted successfully"}, status=status.HTTP_204_NO_CONTENT)
        except OrderAddress.DoesNotExist:
            return Response({"error": "Address not found"}, status=status.HTTP_404_NOT_FOUND)


class CancelPaymentView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        cart_code = request.data.get('cart_code')
        razorpay_order_id = request.data.get('razorpay_order_id')

        if not cart_code or not razorpay_order_id:
            return Response({'error': 'cart_code and razorpay_order_id are required'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                order = (
                    Order.objects.select_for_update(of=('self',))
                    .get(
                        razorpay_order_id=razorpay_order_id,
                        cart__cart_code=cart_code,
                    )
                )
                if order.user and order.user != request.user and not (request.user.is_staff or request.user.is_superuser):
                    return Response({'error': 'You do not have permission to cancel this order'}, status=status.HTTP_403_FORBIDDEN)
                if order.payment_status in TERMINAL_OR_PAID_ORDER_STATUSES:
                    return Response({'error': 'Cannot cancel a paid order.'}, status=status.HTTP_400_BAD_REQUEST)
                if order.payment_status != 'pending':
                    return Response({'error': 'Order is not in a cancellable state.'}, status=status.HTTP_400_BAD_REQUEST)
                order.payment_status = 'cancelled'
                order.save(update_fields=['payment_status'])

            return Response({'message': 'Order cancelled successfully'})
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class OrderDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, order_id):
        try:
            order = _get_optimized_orders_queryset().get(id=order_id)
            if order.user != request.user and not (request.user.is_staff or request.user.is_superuser):
                return Response({'error': 'You do not have permission to view this order'}, status=status.HTTP_403_FORBIDDEN)

            serializer = OrderSerializer(order)
            return Response(serializer.data)

        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error fetching order details: {str(e)}")
            return Response({'error': 'An error occurred while fetching order details'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class UserOrdersView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        try:
            orders = _get_optimized_orders_queryset().filter(user=request.user).order_by('-created_at')
            serializer = OrderSerializer(orders, many=True)
            return Response(serializer.data)

        except Exception as e:
            logger.error(f"Error fetching user orders: {str(e)}")
            return Response({'error': 'An error occurred while fetching your orders'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class AdminOrderListView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        paginated_flag = str(request.query_params.get('paginated', '')).lower()
        use_pagination = paginated_flag in ('1', 'true', 'yes') or 'page' in request.query_params

        if not use_pagination:
            # Preserve legacy flat array response for existing dashboard/customer consumers.
            orders = _get_optimized_orders_queryset().order_by('-created_at')
            serializer = OrderSerializer(orders, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        queryset = _get_admin_orders_list_queryset()

        search = (request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(order_id__icontains=search)
                | Q(address__orderedname__icontains=search)
                | Q(address__email__icontains=search)
                | Q(address__phone__icontains=search)
                | Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search)
                | Q(user__email__icontains=search)
                | Q(razorpay_order_id__icontains=search)
                | Q(razorpay_payment_id__icontains=search)
            )

        status_filter = (request.query_params.get('status') or '').strip().lower()
        if status_filter and status_filter != 'all':
            if status_filter not in VALID_ORDER_STATUSES:
                return Response(
                    {'error': f"Invalid status filter '{status_filter}'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(status=status_filter)

        payment_status_filter = (request.query_params.get('payment_status') or '').strip().lower()
        if payment_status_filter and payment_status_filter != 'all':
            if payment_status_filter not in VALID_PAYMENT_STATUS_FILTERS:
                return Response(
                    {'error': f"Invalid payment_status filter '{payment_status_filter}'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if payment_status_filter == 'unpaid':
                queryset = queryset.exclude(payment_status='completed')
            else:
                queryset = queryset.filter(payment_status=payment_status_filter)

        date_from_raw = (request.query_params.get('date_from') or '').strip()
        if date_from_raw:
            try:
                date_from = date.fromisoformat(date_from_raw)
            except ValueError:
                return Response(
                    {'error': 'date_from must be in YYYY-MM-DD format.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(created_at__date__gte=date_from)

        date_to_raw = (request.query_params.get('date_to') or '').strip()
        if date_to_raw:
            try:
                date_to = date.fromisoformat(date_to_raw)
            except ValueError:
                return Response(
                    {'error': 'date_to must be in YYYY-MM-DD format.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(created_at__date__lte=date_to)

        ordering = (request.query_params.get('ordering') or '-created_at').strip()
        if ordering not in ALLOWED_ADMIN_ORDER_ORDERINGS:
            ordering = '-created_at'
        queryset = queryset.order_by(ordering, '-id')

        summary = queryset.aggregate(
            total=Count('id'),
            paid=Count('id', filter=Q(payment_status='completed')),
            pending_payment=Count('id', filter=~Q(payment_status='completed')),
            pending=Count('id', filter=Q(status='pending')),
            processing=Count('id', filter=Q(status='processing')),
            shipped=Count('id', filter=Q(status='shipped')),
            delivered=Count('id', filter=Q(status='delivered')),
            cancelled=Count('id', filter=Q(status='cancelled')),
        )

        try:
            page_size = int(request.query_params.get('page_size', 15))
        except (TypeError, ValueError):
            page_size = 15
        page_size = max(1, min(page_size, 100))

        try:
            page_number = int(request.query_params.get('page', 1))
        except (TypeError, ValueError):
            page_number = 1
        page_number = max(1, page_number)

        paginator = Paginator(queryset, page_size)
        page_obj = paginator.get_page(page_number)

        serializer = AdminOrderListSerializer(page_obj.object_list, many=True)
        return Response(
            {
                'count': paginator.count,
                'page': page_obj.number,
                'page_size': page_size,
                'total_pages': paginator.num_pages,
                'next': page_obj.next_page_number() if page_obj.has_next() else None,
                'previous': page_obj.previous_page_number() if page_obj.has_previous() else None,
                'results': serializer.data,
                'summary': summary,
            },
            status=status.HTTP_200_OK,
        )


class AdminOrderDetailView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def get(self, request, order_id):
        try:
            order = _get_optimized_orders_queryset().get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = AdminOrderDetailSerializer(order)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AdminOrderUpdateView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def patch(self, request, order_id):
        try:
            order = _get_optimized_orders_queryset().get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = OrderStatusUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        order.status = serializer.validated_data['status']
        order.save()
        return Response(AdminOrderDetailSerializer(order).data, status=status.HTTP_200_OK)


class AdminOrderDeleteView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def delete(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        order.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@method_decorator(csrf_exempt, name='dispatch')
class RazorpayWebhookView(APIView):
    """
    Authoritative Razorpay webhook receiver.
    Verifies HMAC-SHA256 signature against the original raw request body and
    processes events idempotently using database-backed uniqueness and locking.
    """
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        webhook_secret = getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', None)
        if not webhook_secret:
            logger.error("RAZORPAY_WEBHOOK_SECRET is not configured.")
            return Response(
                {'error': 'Webhook secret is not configured.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        signature = request.META.get('HTTP_X_RAZORPAY_SIGNATURE') or request.headers.get('X-Razorpay-Signature', '')
        raw_body = request.body

        if not verify_webhook_signature(raw_body, signature, webhook_secret):
            logger.warning("Rejected Razorpay webhook due to missing or invalid signature.")
            return Response(
                {'error': 'Invalid webhook signature.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Rejected Razorpay webhook due to malformed JSON body.")
            return Response(
                {'error': 'Invalid JSON payload.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not isinstance(payload, dict):
            return Response(
                {'error': 'Invalid webhook payload structure.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event_type = payload.get('event')
        if not isinstance(event_type, str) or not event_type.strip():
            return Response(
                {'error': 'Missing event type.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if 'payload' in payload and not isinstance(payload.get('payload'), dict):
            return Response(
                {'error': 'Invalid payload field.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event_id = derive_event_id(
            raw_body,
            request.META.get('HTTP_X_RAZORPAY_EVENT_ID') or request.headers.get('X-Razorpay-Event-Id'),
        )

        try:
            processing_status, outcome_note = process_webhook_event(
                event_id=event_id,
                event_type=event_type.strip(),
                payload=payload,
            )
        except Exception:
            # Do NOT return 200 on transient failures so Razorpay retries delivery.
            logger.exception("Transient failure processing Razorpay webhook event_id=%s event_type=%s", event_id, event_type)
            return Response(
                {'error': 'Temporary webhook processing failure.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                'status': processing_status.lower(),
                'note': outcome_note,
            },
            status=status.HTTP_200_OK,
        )


class ReconcileOrderPaymentView(APIView):
    """
    Server-side reconciliation endpoint to refresh payment status from Razorpay API
    when webhooks are delayed or missed. Allowed for the order owner or admins.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, order_id):
        try:
            order = _get_optimized_orders_queryset().get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        if order.user != request.user and not (request.user.is_staff or request.user.is_superuser):
            return Response(
                {'error': 'You do not have permission to reconcile this order'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if order.payment_status in TERMINAL_OR_PAID_ORDER_STATUSES:
            data = OrderSerializer(order).data
            return Response(
                {
                    'order': data,
                    'reconciliation_note': 'already_confirmed',
                },
                status=status.HTTP_200_OK,
            )

        try:
            client = get_razorpay_client()
            _, note = reconcile_order_payment(order.id, client)
            refreshed = _get_optimized_orders_queryset().get(id=order.id)
            data = OrderSerializer(refreshed).data
            return Response(
                {
                    'order': data,
                    'reconciliation_note': note,
                },
                status=status.HTTP_200_OK,
            )
        except Exception:
            logger.exception("Payment reconciliation failed for order %s", order_id)
            return Response(
                {'error': 'Unable to reconcile payment status at this time.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )


