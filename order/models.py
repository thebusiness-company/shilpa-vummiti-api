import random
from django.db import models
from django.conf import settings
from datetime import datetime
from django.utils import timezone

class Order(models.Model):
    order_id = models.CharField(max_length=50, unique=True, editable=False)
    cart = models.ForeignKey('product.Cart', on_delete=models.PROTECT, related_name='orders')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    address = models.ForeignKey('OrderAddress', on_delete=models.SET_NULL, null=True, blank=True)
    razorpay_order_id = models.CharField(max_length=255, db_index=True)
    razorpay_payment_id = models.CharField(max_length=255, null=True, blank=True)
    razorpay_signature = models.CharField(max_length=255, null=True, blank=True)
    payment_status = models.CharField(max_length=20, default='pending')
    currency = models.CharField(max_length=10, default='INR')
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_verified_at = models.DateTimeField(null=True, blank=True)
    confirmation_email_sent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('shipped', 'Shipped'),
        ('delivered', 'Delivered'),
        ('cancelled', 'Cancelled'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    delivered_at = models.DateTimeField(null=True, blank=True)
    def generate_unique_order_id(self):
        while True:
            random_code = f"ORD-{random.randint(100000, 999999)}"
            if not Order.objects.filter(order_id=random_code).exists():
                return random_code

    def save(self, *args, **kwargs):
        if not self.order_id:
            self.order_id = self.generate_unique_order_id()

        if self.pk:
            previous = Order.objects.get(pk=self.pk)
            if previous.status != 'delivered' and self.status == 'delivered':
                self.delivered_at = timezone.now()

        super().save(*args, **kwargs)


class Payment(models.Model):
    STATUS_CREATED = 'CREATED'
    STATUS_AUTHORIZED = 'AUTHORIZED'
    STATUS_CAPTURED = 'CAPTURED'
    STATUS_FAILED = 'FAILED'
    STATUS_REFUND_PENDING = 'REFUND_PENDING'
    STATUS_REFUNDED = 'REFUNDED'

    PAYMENT_STATUS_CHOICES = [
        (STATUS_CREATED, 'Created'),
        (STATUS_AUTHORIZED, 'Authorized'),
        (STATUS_CAPTURED, 'Captured'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_REFUND_PENDING, 'Refund Pending'),
        (STATUS_REFUNDED, 'Refunded'),
    ]

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='payments')
    razorpay_order_id = models.CharField(max_length=255, db_index=True)
    razorpay_payment_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    amount = models.PositiveBigIntegerField(help_text='Amount in smallest currency unit (paise)')
    currency = models.CharField(max_length=10, default='INR')
    status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default=STATUS_CREATED, db_index=True)
    method = models.CharField(max_length=50, blank=True, default='')
    failure_code = models.CharField(max_length=100, blank=True, default='')
    failure_description = models.TextField(blank=True, default='')
    refund_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    refunded_amount = models.PositiveBigIntegerField(default=0, help_text='Total refunded amount in paise')
    authorized_at = models.DateTimeField(null=True, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['razorpay_order_id', 'status'], name='order_pay_rzp_ord_status_idx'),
            models.Index(fields=['order', 'status'], name='order_pay_order_status_idx'),
        ]

    def __str__(self):
        return f"{self.razorpay_order_id} / {self.razorpay_payment_id or 'pending'} ({self.status})"


class RazorpayWebhookEvent(models.Model):
    STATUS_RECEIVED = 'RECEIVED'
    STATUS_PROCESSED = 'PROCESSED'
    STATUS_IGNORED = 'IGNORED'
    STATUS_DEFERRED = 'DEFERRED'
    STATUS_FAILED = 'FAILED'

    PROCESSING_STATUS_CHOICES = [
        (STATUS_RECEIVED, 'Received'),
        (STATUS_PROCESSED, 'Processed'),
        (STATUS_IGNORED, 'Ignored'),
        (STATUS_DEFERRED, 'Deferred'),
        (STATUS_FAILED, 'Failed'),
    ]

    event_id = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100, db_index=True)
    razorpay_order_id = models.CharField(max_length=255, blank=True, default='', db_index=True)
    razorpay_payment_id = models.CharField(max_length=255, blank=True, default='', db_index=True)
    razorpay_refund_id = models.CharField(max_length=255, blank=True, default='', db_index=True)
    processing_status = models.CharField(
        max_length=20,
        choices=PROCESSING_STATUS_CHOICES,
        default=STATUS_RECEIVED,
        db_index=True,
    )
    outcome_note = models.TextField(blank=True, default='')
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.event_type} ({self.event_id}) [{self.processing_status}]"

        
class OrderAddress(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True)
    orderedname = models.CharField(max_length=25)
    email = models.EmailField()
    phone = models.CharField(max_length=15)
    address_line1 = models.CharField(max_length=255)
    address_line2 = models.CharField(max_length=255, blank=True, null=True)
    city = models.CharField(max_length=100) 
    state = models.CharField(max_length=100)
    postal_code = models.CharField(max_length=20)
    country = models.CharField(max_length=100, default='India')
    is_default = models.BooleanField(default=False)
    
    def __str__(self):
        return f"{self.orderedname} , {self.city}"
    

