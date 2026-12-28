from django.contrib import admin
from .models import Order, OrderAddress, Payment, RazorpayWebhookEvent


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'order',
        'razorpay_order_id',
        'razorpay_payment_id',
        'amount',
        'currency',
        'status',
        'refunded_amount',
        'updated_at',
    )
    list_filter = ('status', 'currency')
    search_fields = ('razorpay_order_id', 'razorpay_payment_id', 'refund_id', 'order__order_id')
    readonly_fields = ('created_at', 'updated_at', 'authorized_at', 'captured_at', 'failed_at', 'refunded_at')


@admin.register(RazorpayWebhookEvent)
class RazorpayWebhookEventAdmin(admin.ModelAdmin):
    list_display = (
        'event_id',
        'event_type',
        'processing_status',
        'razorpay_order_id',
        'razorpay_payment_id',
        'received_at',
        'processed_at',
    )
    list_filter = ('processing_status', 'event_type')
    search_fields = ('event_id', 'razorpay_order_id', 'razorpay_payment_id', 'razorpay_refund_id')
    readonly_fields = (
        'event_id',
        'event_type',
        'razorpay_order_id',
        'razorpay_payment_id',
        'razorpay_refund_id',
        'processing_status',
        'outcome_note',
        'received_at',
        'processed_at',
    )


admin.site.register([Order, OrderAddress])