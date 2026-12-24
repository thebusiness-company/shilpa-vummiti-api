from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

User = get_user_model()


class CoreAuthAndAdminSecurityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='customer1',
            email='customer1@example.com',
            password='StrongPassword!123',
            first_name='Jane',
            last_name='Doe',
            phone_number='9999999999',
        )
        self.admin = User.objects.create_superuser(
            username='admin1',
            email='admin1@example.com',
            password='AdminPassword!123',
            first_name='Admin',
            last_name='User',
            phone_number='8888888888',
            address='HQ',
            city='Chennai',
            state='TN',
            zip_code='600001',
            country='india',
            profile_picture='',
            gender='other',
            date_of_birth='1990-01-01',
        )

    def test_profile_patch_cannot_escalate_privileges(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.patch(
            '/api/profile/',
            {
                'is_superuser': True,
                'is_staff': True,
                'is_active': False,
                'first_name': 'Janet',
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)
        self.assertFalse(self.user.is_staff)
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.first_name, 'Janet')

    def test_profile_returns_flat_user_object(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get('/api/profile/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['email'], 'admin1@example.com')
        self.assertTrue(response.data['is_superuser'])
        self.assertTrue(response.data['is_staff'])
        self.assertIn('id', response.data)

    def test_users_endpoint_requires_admin(self):
        self.assertEqual(self.client.get('/api/users/').status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.get('/api/users/').status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.admin)
        response = self.client.get('/api/users/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
