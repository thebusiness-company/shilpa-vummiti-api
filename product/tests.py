import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from .models import Cart, CartItem, Category, Product, ProductImage, ProductSize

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


class CartLifecycleApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.category = Category.objects.create(name='Sarees')
        self.product = Product.objects.create(
            name='Kanjeevaram Saree',
            price='12000',
            category=self.category,
        )

    def test_empty_and_whitespace_cart_code_rejected(self):
        self.assertEqual(self.client.get('/api/cart-items/').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get('/api/cart-items/?cart_code=').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get('/api/cart-items/?cart_code=%20%20').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.post('/api/cart-items/', {'cart_code': '   ', 'product_id': self.product.id}, format='json').status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(self.client.get('/api/get_cart_status/?cart_code=%20').status_code, status.HTTP_400_BAD_REQUEST)

    def test_active_and_paid_cart_behavior_preserves_order_history(self):
        # Unknown/fresh client-side cart_code returns 200 with zero items and creates no DB row
        new_status = self.client.get('/api/get_cart_status/?cart_code=4lqHvEsDgS')
        self.assertEqual(new_status.status_code, status.HTTP_200_OK)
        self.assertEqual(new_status.data['data']['cart_code'], '4lqHvEsDgS')
        self.assertEqual(new_status.data['data']['num_of_items'], 0)
        self.assertFalse(new_status.data['cart_paid'])
        self.assertFalse(Cart.objects.filter(cart_code='4lqHvEsDgS').exists())

        post_res = self.client.post(
            '/api/cart-items/',
            {'cart_code': 'CART-LIVE-1', 'product_id': self.product.id, 'selectedSize': 'Free'},
            format='json',
        )
        self.assertEqual(post_res.status_code, status.HTTP_201_CREATED)

        active_status = self.client.get('/api/get_cart_status/?cart_code=CART-LIVE-1')
        self.assertEqual(active_status.status_code, status.HTTP_200_OK)
        self.assertEqual(active_status.data['data']['num_of_items'], 1)
        self.assertFalse(active_status.data['cart_paid'])

        get_res = self.client.get('/api/cart-items/?cart_code=CART-LIVE-1')
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertFalse(get_res.data['cart_paid'])
        self.assertEqual(len(get_res.data['data']), 1)

        # Simulate webhook marking the cart paid after order capture
        cart = Cart.objects.get(cart_code='CART-LIVE-1')
        cart.paid = True
        cart.save(update_fields=['paid'])

        # Paid cart returns empty list + cart_paid flag while preserving CartItem row
        paid_get = self.client.get('/api/cart-items/?cart_code=CART-LIVE-1')
        self.assertEqual(paid_get.status_code, status.HTTP_200_OK)
        self.assertTrue(paid_get.data['cart_paid'])
        self.assertEqual(paid_get.data['data'], [])
        self.assertEqual(CartItem.objects.filter(cart=cart).count(), 1)

        # Cannot add new items to an already-paid cart
        paid_post = self.client.post(
            '/api/cart-items/',
            {'cart_code': 'CART-LIVE-1', 'product_id': self.product.id},
            format='json',
        )
        self.assertEqual(paid_post.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(paid_post.data.get('code'), 'CART_ALREADY_PAID')

        # Status endpoint treats paid cart as empty active cart and flags cart_paid
        status_res = self.client.get('/api/get_cart_status/?cart_code=CART-LIVE-1')
        self.assertEqual(status_res.status_code, status.HTTP_200_OK)
        self.assertEqual(status_res.data['data']['num_of_items'], 0)
        self.assertTrue(status_res.data['cart_paid'])

    def test_product_in_cart_handles_new_active_paid_and_invalid_inputs(self):
        # Missing / invalid inputs -> 400
        self.assertEqual(self.client.get('/api/product_in_cart/').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(f'/api/product_in_cart/?cart_code=NEWCODE&product_id=abc').status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Nonexistent product -> 404
        self.assertEqual(
            self.client.get('/api/product_in_cart/?cart_code=NEWCODE&product_id=999999').status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Fresh client-side cart_code (no Cart row) -> 200 False without creating DB row
        fresh_res = self.client.get(f'/api/product_in_cart/?cart_code=NEWCODE&product_id={self.product.id}')
        self.assertEqual(fresh_res.status_code, status.HTTP_200_OK)
        self.assertFalse(fresh_res.data['product_in_cart'])
        self.assertFalse(Cart.objects.filter(cart_code='NEWCODE').exists())

        # Active cart containing product (with or without optional product_size) -> 200 True
        self.client.post(
            '/api/cart-items/',
            {'cart_code': 'CART-PIC-1', 'product_id': self.product.id, 'selectedSize': 'M'},
            format='json',
        )
        in_cart = self.client.get(f'/api/product_in_cart/?cart_code=CART-PIC-1&product_id={self.product.id}')
        self.assertEqual(in_cart.status_code, status.HTTP_200_OK)
        self.assertTrue(in_cart.data['product_in_cart'])

        in_cart_with_size = self.client.get(
            f'/api/product_in_cart/?cart_code=CART-PIC-1&product_id={self.product.id}&product_size=M'
        )
        self.assertEqual(in_cart_with_size.status_code, status.HTTP_200_OK)
        self.assertTrue(in_cart_with_size.data['product_in_cart'])

        # Paid cart -> 200 False
        Cart.objects.filter(cart_code='CART-PIC-1').update(paid=True)
        paid_pic = self.client.get(f'/api/product_in_cart/?cart_code=CART-PIC-1&product_id={self.product.id}')
        self.assertEqual(paid_pic.status_code, status.HTTP_200_OK)
        self.assertFalse(paid_pic.data['product_in_cart'])
