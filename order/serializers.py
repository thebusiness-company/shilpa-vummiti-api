from rest_framework import serializers
from .models import Order, OrderAddress
from product.serializers import CartSerializer


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderAddress
        fields = '__all__'


class OrderSerializer(serializers.ModelSerializer):
    cart = CartSerializer(read_only=True)
    address = AddressSerializer(read_only=True)

    class Meta:
        model = Order
        fields = [
            'id',
            'cart',
            'order_id',
            'razorpay_order_id',
            'razorpay_payment_id',
            'payment_status',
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
            'total_amount',
            'created_at',
            'address',
            'delivered_at',
        ]


class OrderStatusUpdateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[choice[0] for choice in Order.STATUS_CHOICES])


