import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.core.mail import send_mail
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from product.models import Cart
from .models import Order, OrderAddress
from .serializers import AddressSerializer, OrderSerializer, OrderStatusUpdateSerializer

logger = logging.getLogger(__name__)

TAX_RATE = Decimal("0.05")
SHIPPING_CHARGE = Decimal("300.00")
FREE_SHIPPING_THRESHOLD = Decimal("10000.00")


def get_razorpay_client():
    import razorpay

    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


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


def _get_optimized_orders_queryset():
    return Order.objects.select_related('cart', 'address', 'user').prefetch_related(
        'cart__items__product__category',
        'cart__items__product__images',
        'cart__items__product__sizes',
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
            # Always compute order amount server-side; ignore any client-submitted amount.
            client = get_razorpay_client()
            razorpay_order = client.order.create({
                'amount': amount_paise,
                'currency': 'INR',
                'payment_capture': 1
            })

            if not razorpay_order or 'id' not in razorpay_order:
                return Response({'error': 'Failed to create Razorpay order'}, status=status.HTTP_400_BAD_REQUEST)

            Order.objects.create(
                cart=cart,
                user=request.user,
                razorpay_order_id=razorpay_order['id'],
                total_amount=total_amount,
            )

            return Response({
                'order_id': razorpay_order['id'],
                'razorpay_key': settings.RAZORPAY_KEY_ID,
                'amount': amount_paise,
                'currency': 'INR',
                'name': 'Shilpa vummiti',
                'description': 'Order Payment'
            })

        except Exception as e:
            logger.exception("Error creating Razorpay order")
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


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
            order.razorpay_payment_id = razorpay_payment_id
            order.razorpay_signature = razorpay_signature
            order.payment_status = 'completed'
            address = address_serializer.save(user=request.user)
            order.address = address
            if order.user is None:
                order.user = request.user
            order.save()

            cart = order.cart
            cart.paid = True
            cart.save()

            # Send order confirmation email without failing payment verification on SMTP issues.
            subject = "Order Confirmation - Thank you for your purchase!"
            message = f"""
Hi {address.orderedname},

Your order with ID #{order.id} has been successfully placed!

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
                    [address.email],
                    fail_silently=False,
                )
            except Exception:
                logger.exception("Failed to send order confirmation email for order %s", order.id)

            return Response({'message': 'Payment verified and order created successfully', 'order_id': order.id})

        except Exception as e:
            logger.exception("Error verifying payment")
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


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
            order = Order.objects.get(
                razorpay_order_id=razorpay_order_id,
                cart__cart_code=cart_code,
                payment_status='pending'
            )
            if order.user and order.user != request.user and not (request.user.is_staff or request.user.is_superuser):
                return Response({'error': 'You do not have permission to cancel this order'}, status=status.HTTP_403_FORBIDDEN)
            order.payment_status = 'cancelled'
            order.save()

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
        orders = _get_optimized_orders_queryset().order_by('-created_at')
        serializer = OrderSerializer(orders, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AdminOrderDetailView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def get(self, request, order_id):
        try:
            order = _get_optimized_orders_queryset().get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = OrderSerializer(order)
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
        return Response(OrderSerializer(order).data, status=status.HTTP_200_OK)


class AdminOrderDeleteView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def delete(self, request, order_id):
        try:
            order = Order.objects.get(id=order_id)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
        order.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


