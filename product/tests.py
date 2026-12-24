import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from .models import Category, Product, ProductImage, ProductSize

User = get_user_model()


def _make_test_image(name='test.png', content_type='image/png'):
    buf = io.BytesIO()
    img = Image.new('RGB', (16, 16), color=(200, 100, 100))
    img.save(buf, format='PNG')
    buf.seek(0)
    return SimpleUploadedFile(name, buf.read(), content_type=content_type)


class ProductAndCategoryAdminApiTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.mkdtemp()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_dir)
        self.settings_override.enable()
        self.client = APIClient()
        self.customer = User.objects.create_user(
            username='buyer',
            email='buyer@example.com',
            password='Password!123',
            first_name='Buyer',
            last_name='One',
            phone_number='9000000001',
        )
        self.admin = User.objects.create_user(
            username='staff',
            email='staff@example.com',
            password='Password!123',
            first_name='Staff',
            last_name='One',
            phone_number='9000000002',
            is_staff=True,
        )
        self.category = Category.objects.create(
            name='Dresses',
            image=_make_test_image('cat.png'),
        )

    def tearDown(self):
        self.settings_override.disable()
        shutil.rmtree(self.media_dir, ignore_errors=True)

    def test_category_rbac_and_crud(self):
        # Public GET
        self.assertEqual(self.client.get('/api/categories/').status_code, status.HTTP_200_OK)

        # Unauth / customer blocked on write
        self.assertEqual(
            self.client.post('/api/categories/', {'name': 'Tops'}, format='multipart').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.client.force_authenticate(user=self.customer)
        self.assertEqual(
            self.client.post('/api/categories/', {'name': 'Tops'}, format='multipart').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Admin create, update, delete
        self.client.force_authenticate(user=self.admin)
        create_res = self.client.post(
            '/api/categories/',
            {'name': 'Tops', 'image': _make_test_image('tops.png')},
            format='multipart',
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        cat_id = create_res.data['id']
        self.assertEqual(create_res.data['slug'], 'tops')

        patch_res = self.client.patch(
            f'/api/categories/{cat_id}/',
            {'name': 'Silk Tops'},
            format='multipart',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['name'], 'Silk Tops')

        del_res = self.client.delete(f'/api/categories/{cat_id}/')
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)

    def test_product_crud_and_scoped_image_deletion(self):
        self.client.force_authenticate(user=self.admin)
        create_res = self.client.post(
            '/api/product/',
            {
                'name': 'Ivory Kurta',
                'price': '4500',
                'description': 'Handcrafted',
                'product_code': '',
                'category': self.category.id,
                'image': _make_test_image('main.png'),
                'images': [_make_test_image('extra1.png'), _make_test_image('extra2.png')],
                'sizes': ['S', 'M'],
            },
            format='multipart',
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        slug = create_res.data['slug']
        self.assertEqual(len(create_res.data['images']), 2)
        self.assertEqual(len(create_res.data['sizes']), 2)

        # Reject invalid price
        bad_price = self.client.post(
            '/api/product/',
            {
                'name': 'Bad Price',
                'price': '-100',
                'category': self.category.id,
            },
            format='multipart',
        )
        self.assertEqual(bad_price.status_code, status.HTTP_400_BAD_REQUEST)

        # Reject deleting another product's image
        other_product = Product.objects.create(
            name='Other Item',
            price='1000',
            category=self.category,
        )
        other_img = ProductImage.objects.create(
            product=other_product,
            images=_make_test_image('other.png'),
        )
        own_img_id = create_res.data['images'][0]['id']
        patch_res = self.client.patch(
            f'/api/product/{slug}/',
            {
                'name': 'Ivory Kurta Updated',
                'price': '4800',
                'sizes': ['L'],
                'deleted_images': [own_img_id, other_img.id],
            },
            format='multipart',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['price'], '4800')
        self.assertEqual([s['size'] for s in patch_res.data['sizes']], ['L'])
        self.assertEqual(len(patch_res.data['images']), 1)
        self.assertTrue(ProductImage.objects.filter(id=other_img.id).exists())

        # Customer cannot delete
        self.client.force_authenticate(user=self.customer)
        self.assertEqual(self.client.delete(f'/api/product/{slug}/').status_code, status.HTTP_403_FORBIDDEN)

        # Admin delete
        self.client.force_authenticate(user=self.admin)
        self.assertEqual(self.client.delete(f'/api/product/{slug}/').status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Product.objects.filter(slug=slug).exists())
        self.assertEqual(ProductSize.objects.count(), 0)
