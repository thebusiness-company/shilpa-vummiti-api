from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from product.models import Cart, CartItem, Category, Product
from .models import Order, OrderAddress

User = get_user_model()


class OrderSecurityAndAdminApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user1 = User.objects.create_user(
            username='u1',
            email='u1@example.com',
            password='Password!123',
            first_name='User',
            last_name='One',
            phone_number='9111111111',
        )
        self.user2 = User.objects.create_user(
            username='u2',
            email='u2@example.com',
            password='Password!123',
            first_name='User',
            last_name='Two',
            phone_number='9222222222',
        )
        self.admin = User.objects.create_user(
            username='adm',
            email='adm@example.com',
            password='Password!123',
            first_name='Admin',
            last_name='One',
            phone_number='9333333333',
            is_staff=True,
        )
        self.category = Category.objects.create(name='Sarees', image='')
        self.product = Product.objects.create(
            name='Zari Dress',
            price='2000',
            category=self.category,
        )
        self.cart = Cart.objects.create(cart_code='CART-123', user=self.user1)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=2)

    @patch('order.views.get_razorpay_client')
    def test_create_order_ignores_client_amount_and_computes_server_total(self, mock_rzp_factory):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {'id': 'order_rzp_test_1'}
        mock_rzp_factory.return_value = mock_client

        # Unauthenticated must be rejected
        self.assertEqual(
            self.client.post('/api/create-order/', {'cart_code': 'CART-123', 'amount': 100}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Authenticated user tries tampering amount to 100 paise (Rs 1)
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            '/api/create-order/',
            {'cart_code': 'CART-123', 'amount': 100},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        # Subtotal: 2 * 2000 = 4000; 5% tax = 200; shipping (<=10000) = 300; total = 4500.00 -> 450000 paise
        self.assertEqual(res.data['amount'], 450000)
        order = Order.objects.get(razorpay_order_id='order_rzp_test_1')
        self.assertEqual(order.total_amount, Decimal('4500.00'))

    def test_order_detail_and_admin_order_rbac(self):
        address = OrderAddress.objects.create(
            user=self.user1,
            orderedname='User One',
            email='u1@example.com',
            phone='9111111111',
            address_line1='123 Main St',
            city='Chennai',
            state='TN',
            postal_code='600001',
        )
        order = Order.objects.create(
            cart=self.cart,
            user=self.user1,
            address=address,
            razorpay_order_id='order_rzp_2',
            total_amount=Decimal('4500.00'),
        )

        # Unauthenticated blocked on both customer & admin endpoints
        self.assertEqual(self.client.get(f'/api/order/{order.id}/').status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get('/api/admin/orders/').status_code, status.HTTP_401_UNAUTHORIZED)

        # Other user blocked
        self.client.force_authenticate(user=self.user2)
        self.assertEqual(self.client.get(f'/api/order/{order.id}/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get('/api/admin/orders/').status_code, status.HTTP_403_FORBIDDEN)

        # Owner allowed on customer endpoint, blocked on admin endpoint
        self.client.force_authenticate(user=self.user1)
        self.assertEqual(self.client.get(f'/api/order/{order.id}/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get('/api/admin/orders/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.patch(f'/api/admin/orders/{order.id}/update/', {'status': 'shipped'}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Admin allowed on list, detail, update (ignores tampered fields), delete
        self.client.force_authenticate(user=self.admin)
        self.assertEqual(len(self.client.get('/api/admin/orders/').data), 1)
        self.assertEqual(self.client.get(f'/api/admin/orders/{order.id}/').status_code, status.HTTP_200_OK)

        bad_status = self.client.patch(
            f'/api/admin/orders/{order.id}/update/',
            {'status': 'bogus_status'},
            format='json',
        )
        self.assertEqual(bad_status.status_code, status.HTTP_400_BAD_REQUEST)

        update_res = self.client.patch(
            f'/api/admin/orders/{order.id}/update/',
            {'status': 'delivered', 'total_amount': '0.01', 'payment_status': 'completed'},
            format='json',
        )
        self.assertEqual(update_res.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.status, 'delivered')
        self.assertIsNotNone(order.delivered_at)
        self.assertEqual(order.total_amount, Decimal('4500.00'))
        self.assertEqual(order.payment_status, 'pending')

        del_res = self.client.delete(f'/api/admin/orders/{order.id}/delete/')
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Order.objects.filter(id=order.id).exists())

    @patch('order.views.send_mail', side_effect=RuntimeError('SMTP down'))
    @patch('order.views.get_razorpay_client')
    def test_verify_payment_succeeds_even_if_email_fails(self, mock_rzp_factory, mock_send_mail):
        mock_client = MagicMock()
        mock_client.utility.verify_payment_signature.return_value = True
        mock_rzp_factory.return_value = mock_client

        order = Order.objects.create(
            cart=self.cart,
            user=self.user1,
            razorpay_order_id='order_rzp_email_fail',
            total_amount=Decimal('4500.00'),
        )
        self.client.force_authenticate(user=self.user1)
        res = self.client.post(
            '/api/verify-payment/',
            {
                'cart_code': 'CART-123',
                'razorpay_order_id': 'order_rzp_email_fail',
                'razorpay_payment_id': 'pay_123',
                'razorpay_signature': 'sig_123',
                'address': {
                    'orderedname': 'User One',
                    'email': 'u1@example.com',
                    'phone': '9111111111',
                    'address_line1': '123 Main St',
                    'city': 'Chennai',
                    'state': 'TN',
                    'postal_code': '600001',
                    'country': 'India',
                },
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, 'completed')
        self.cart.refresh_from_db()
        self.assertTrue(self.cart.paid)
