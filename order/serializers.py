from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from rest_framework import serializers
from .models import Order, OrderAddress
from product.models import CartItem
from product.serializers import CartSerializer

ADMIN_ORDER_TAX_RATE = Decimal("0.05")
PAYMENT_STATUS_MAP = {
    'completed': 'CAPTURED',
    'failed': 'FAILED',
    'cancelled': 'FAILED',
    'refund_pending': 'REFUND_PENDING',
    'refunded': 'REFUNDED',
}
CONFIRMED_PAYMENT_STATUSES = ('completed', 'refund_pending', 'refunded')
CONFIRMED_PAYMENT_STATES = ('CAPTURED', 'REFUND_PENDING', 'REFUNDED')


def _get_latest_payment(order):
    if hasattr(order, '_prefetched_objects_cache') and 'payments' in order._prefetched_objects_cache:
        payment_list = list(order._prefetched_objects_cache['payments'])
        return max(payment_list, key=lambda p: p.id) if payment_list else None
    return order.payments.order_by('-id').first()


def _get_payment_state(order, latest_payment=None):
    if latest_payment is None:
        latest_payment = _get_latest_payment(order)
    if latest_payment:
        return latest_payment.status
    return PAYMENT_STATUS_MAP.get(order.payment_status, 'CREATED')


def _is_payment_confirmed(order, latest_payment=None):
    if order.payment_verified_at is not None:
        return True
    if order.payment_status in CONFIRMED_PAYMENT_STATUSES:
        return True
    if latest_payment is None:
        latest_payment = _get_latest_payment(order)
    return bool(latest_payment and latest_payment.status in CONFIRMED_PAYMENT_STATES)


def _safe_decimal(value):
    try:
        dec = Decimal(str(value).strip())
        return dec if dec.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _build_customer_info(order):
    addr = order.address
    user = order.user

    full_name = ''
    if addr and addr.orderedname:
        full_name = addr.orderedname.strip()
    elif user:
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or (user.username or '')

    email = ''
    if addr and addr.email:
        email = addr.email.strip()
    elif user and user.email:
        email = user.email.strip()

    phone = ''
    if addr and addr.phone:
        phone = addr.phone.strip()
    elif user and getattr(user, 'phone_number', None):
        phone = str(user.phone_number).strip()

    return {
        'id': user.id if user else None,
        'full_name': full_name or None,
        'email': email or None,
        'phone': phone or None,
    }


def _get_order_status_label(status_value):
    return dict(Order.STATUS_CHOICES).get(status_value, status_value.title() if status_value else '')


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderAddress
        fields = '__all__'


class OrderSerializer(serializers.ModelSerializer):
    cart = CartSerializer(read_only=True)
    address = AddressSerializer(read_only=True)
    payment_state = serializers.SerializerMethodField()
    is_payment_confirmed = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id',
            'cart',
            'order_id',
            'razorpay_order_id',
            'razorpay_payment_id',
            'payment_status',
            'payment_state',
            'is_payment_confirmed',
            'payment_verified_at',
            'currency',
            'total_amount',
            'created_at',
            'status',
            'address',
            'delivered_at',
        ]
        read_only_fields = [
            'id',
            'cart',
            'order_id',
            'razorpay_order_id',
            'razorpay_payment_id',
            'payment_status',
            'payment_state',
            'is_payment_confirmed',
            'payment_verified_at',
            'currency',
            'total_amount',
            'created_at',
            'address',
            'delivered_at',
        ]

    def get_payment_state(self, obj):
        return _get_payment_state(obj)

    def get_is_payment_confirmed(self, obj):
        return _is_payment_confirmed(obj)


class AdminOrderListSerializer(serializers.ModelSerializer):
    status_label = serializers.SerializerMethodField()
    payment_state = serializers.SerializerMethodField()
    is_payment_confirmed = serializers.SerializerMethodField()
    payment_method = serializers.SerializerMethodField()
    items_count = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()
    customer_email = serializers.SerializerMethodField()
    customer_phone = serializers.SerializerMethodField()
    city = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id',
            'order_id',
            'created_at',
            'delivered_at',
            'status',
            'status_label',
            'payment_status',
            'payment_state',
            'is_payment_confirmed',
            'payment_method',
            'payment_verified_at',
            'currency',
            'total_amount',
            'items_count',
            'customer_name',
            'customer_email',
            'customer_phone',
            'city',
            'state',
            'razorpay_order_id',
            'razorpay_payment_id',
        ]

    def _latest_payment(self, obj):
        cache_attr = '_cached_latest_payment'
        if not hasattr(obj, cache_attr):
            setattr(obj, cache_attr, _get_latest_payment(obj))
        return getattr(obj, cache_attr)

    def _customer(self, obj):
        cache_attr = '_cached_customer_info'
        if not hasattr(obj, cache_attr):
            setattr(obj, cache_attr, _build_customer_info(obj))
        return getattr(obj, cache_attr)

    def get_status_label(self, obj):
        return _get_order_status_label(obj.status)

    def get_payment_state(self, obj):
        return _get_payment_state(obj, self._latest_payment(obj))

    def get_is_payment_confirmed(self, obj):
        return _is_payment_confirmed(obj, self._latest_payment(obj))

    def get_payment_method(self, obj):
        latest = self._latest_payment(obj)
        method = (latest.method or '').strip() if latest else ''
        return method or None

    def get_items_count(self, obj):
        annotated = getattr(obj, 'annotated_items_count', None)
        if annotated is not None:
            return int(annotated)
        return sum(item.quantity for item in obj.cart.items.all()) if obj.cart_id else 0

    def get_customer_name(self, obj):
        return self._customer(obj)['full_name']

    def get_customer_email(self, obj):
        return self._customer(obj)['email']

    def get_customer_phone(self, obj):
        return self._customer(obj)['phone']

    def get_city(self, obj):
        return obj.address.city if obj.address and obj.address.city else None

    def get_state(self, obj):
        return obj.address.state if obj.address and obj.address.state else None


class AdminOrderItemSerializer(serializers.ModelSerializer):
    product = serializers.SerializerMethodField()
    unit_price = serializers.SerializerMethodField()
    item_total = serializers.SerializerMethodField()
    discount = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = [
            'id',
            'quantity',
            'product_size',
            'product',
            'unit_price',
            'discount',
            'item_total',
        ]

    def get_product(self, obj):
        product = obj.product
        if not product:
            return None
        image_url = product.image.url if product.image else None
        raw_code = product.product_code.strip() if isinstance(product.product_code, str) else ''
        return {
            'id': product.id,
            'name': product.name,
            'slug': product.slug,
            'product_code': raw_code or None,
            'price': str(product.price),
            'image': image_url,
            'category_name': product.category.name if product.category_id and product.category else None,
        }

    def get_unit_price(self, obj):
        if not obj.product:
            return "0.00"
        price = _safe_decimal(obj.product.price)
        if price is None:
            return "0.00"
        return str(price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    def get_item_total(self, obj):
        if not obj.product:
            return "0.00"
        price = _safe_decimal(obj.product.price)
        if price is None:
            return "0.00"
        total = (price * obj.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return str(total)

    def get_discount(self, obj):
        return None


class AdminOrderDetailSerializer(serializers.ModelSerializer):
    status_label = serializers.SerializerMethodField()
    allowed_statuses = serializers.SerializerMethodField()
    payment_state = serializers.SerializerMethodField()
    is_payment_confirmed = serializers.SerializerMethodField()
    customer = serializers.SerializerMethodField()
    address = AddressSerializer(read_only=True)
    billing_address = serializers.SerializerMethodField()
    cart_code = serializers.SerializerMethodField()
    items = serializers.SerializerMethodField()
    items_count = serializers.SerializerMethodField()
    items_subtotal = serializers.SerializerMethodField()
    pricing = serializers.SerializerMethodField()
    payment = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id',
            'order_id',
            'cart_code',
            'created_at',
            'delivered_at',
            'status',
            'status_label',
            'allowed_statuses',
            'payment_status',
            'payment_state',
            'is_payment_confirmed',
            'payment_verified_at',
            'currency',
            'total_amount',
            'customer',
            'address',
            'billing_address',
            'items',
            'items_count',
            'items_subtotal',
            'pricing',
            'payment',
            'razorpay_order_id',
            'razorpay_payment_id',
        ]

    def _latest_payment(self, obj):
        cache_attr = '_cached_latest_payment'
        if not hasattr(obj, cache_attr):
            setattr(obj, cache_attr, _get_latest_payment(obj))
        return getattr(obj, cache_attr)

    def _cart_items(self, obj):
        cache_attr = '_cached_cart_items'
        if not hasattr(obj, cache_attr):
            items = list(obj.cart.items.all()) if obj.cart_id else []
            setattr(obj, cache_attr, items)
        return getattr(obj, cache_attr)

    def _compute_subtotal(self, obj):
        subtotal = Decimal("0.00")
        for item in self._cart_items(obj):
            if item.product:
                price = _safe_decimal(item.product.price)
                if price is not None:
                    subtotal += price * item.quantity
        return subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def get_status_label(self, obj):
        return _get_order_status_label(obj.status)

    def get_allowed_statuses(self, obj):
        return [{'value': value, 'label': label} for value, label in Order.STATUS_CHOICES]

    def get_payment_state(self, obj):
        return _get_payment_state(obj, self._latest_payment(obj))

    def get_is_payment_confirmed(self, obj):
        return _is_payment_confirmed(obj, self._latest_payment(obj))

    def get_customer(self, obj):
        return _build_customer_info(obj)

    def get_billing_address(self, obj):
        # The current schema stores a single OrderAddress per Order (no separate billing address column).
        return None

    def get_cart_code(self, obj):
        return obj.cart.cart_code if obj.cart_id and obj.cart else None

    def get_items(self, obj):
        return AdminOrderItemSerializer(self._cart_items(obj), many=True).data

    def get_items_count(self, obj):
        return sum(item.quantity for item in self._cart_items(obj))

    def get_items_subtotal(self, obj):
        return str(self._compute_subtotal(obj))

    def get_pricing(self, obj):
        subtotal = self._compute_subtotal(obj)
        total_amount = _safe_decimal(obj.total_amount) or Decimal("0.00")
        total_amount = total_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        expected_tax = (subtotal * ADMIN_ORDER_TAX_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        tax_amount = None
        shipping_amount = None

        if subtotal > Decimal("0.00"):
            if total_amount >= (subtotal + expected_tax):
                tax_amount = str(expected_tax)
                shipping_amount = str((total_amount - subtotal - expected_tax).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            elif total_amount >= subtotal:
                # Historical orders created without the 5% tax rate.
                tax_amount = "0.00"
                shipping_amount = str((total_amount - subtotal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        return {
            'currency': obj.currency or 'INR',
            'subtotal': str(subtotal),
            'discount': None,
            'shipping_amount': shipping_amount,
            'tax_amount': tax_amount,
            'total_amount': str(total_amount),
            'is_computed': True,
        }

    def get_payment(self, obj):
        latest = self._latest_payment(obj)
        payment_state = _get_payment_state(obj, latest)
        is_confirmed = _is_payment_confirmed(obj, latest)

        paid_amount = None
        if latest and latest.amount is not None and is_confirmed:
            paid_amount = str((Decimal(latest.amount) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        elif is_confirmed and obj.total_amount is not None:
            paid_amount = str(Decimal(obj.total_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        refunded_amount = None
        if latest and latest.refunded_amount:
            refunded_amount = str((Decimal(latest.refunded_amount) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        paid_at = None
        if latest and latest.captured_at:
            paid_at = latest.captured_at
        elif obj.payment_verified_at:
            paid_at = obj.payment_verified_at

        method = (latest.method or '').strip() if latest else ''

        return {
            'id': latest.id if latest else None,
            'method': method or None,
            'payment_status': obj.payment_status,
            'status': payment_state,
            'is_confirmed': is_confirmed,
            'razorpay_order_id': (latest.razorpay_order_id if latest else None) or obj.razorpay_order_id or None,
            'razorpay_payment_id': (latest.razorpay_payment_id if latest else None) or obj.razorpay_payment_id or None,
            'currency': (latest.currency if latest else None) or obj.currency or 'INR',
            'paid_amount': paid_amount,
            'paid_at': paid_at,
            'authorized_at': latest.authorized_at if latest else None,
            'captured_at': latest.captured_at if latest else None,
            'failed_at': latest.failed_at if latest else None,
            'failure_code': (latest.failure_code or None) if latest else None,
            'failure_description': (latest.failure_description or None) if latest else None,
            'refund_id': (latest.refund_id or None) if latest else None,
            'refunded_amount': refunded_amount,
            'refunded_at': latest.refunded_at if latest else None,
            'created_at': latest.created_at if latest else obj.created_at,
        }


class OrderStatusUpdateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[choice[0] for choice in Order.STATUS_CHOICES])


