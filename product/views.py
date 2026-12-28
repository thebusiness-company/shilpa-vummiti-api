# views.py

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from rest_framework import generics, status
from rest_framework.decorators import api_view
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Cart, CartItem, Category, Product, ProductImage, ProductSize, Wishlist
from .serializers import (
    CartItemSerializer,
    CategorySerializer,
    ProductSerializer,
    SimpleCartSerializer,
    WishlistSerializer,
)

ALLOWED_IMAGE_CONTENT_TYPES = {
    'image/jpeg',
    'image/png',
    'image/webp',
    'image/gif',
    'image/jfif',
}
MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


def _validate_image_file(file_obj):
    if not file_obj:
        return None
    content_type = getattr(file_obj, 'content_type', '')
    if content_type and content_type.lower() not in ALLOWED_IMAGE_CONTENT_TYPES:
        return f"Unsupported image content type: {content_type}"
    if getattr(file_obj, 'size', 0) > MAX_IMAGE_UPLOAD_BYTES:
        return "Image file exceeds maximum allowed size of 10 MB."
    return None


def _generate_unique_product_slug(name, exclude_pk=None):
    base_slug = slugify(name) or 'product'
    slug = base_slug
    counter = 2
    queryset = Product.objects.all()
    if exclude_pk is not None:
        queryset = queryset.exclude(pk=exclude_pk)
    while queryset.filter(slug=slug).exists():
        slug = f"{base_slug}-{counter}"
        counter += 1
    return slug


def _extract_sizes(data):
    if hasattr(data, 'getlist'):
        raw_sizes = data.getlist('sizes')
    else:
        value = data.get('sizes')
        if value is None:
            raw_sizes = []
        elif isinstance(value, list):
            raw_sizes = value
        else:
            raw_sizes = [value]

    cleaned = []
    seen = set()
    for item in raw_sizes:
        if isinstance(item, dict):
            text = str(item.get('size', '')).strip()
        else:
            text = str(item).strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            cleaned.append(text)
    return cleaned


class CategoryListView(APIView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsAdminUser()]
        return [AllowAny()]

    def get(self, request):
        categories = Category.objects.all().order_by('name')
        serializer = CategorySerializer(categories, many=True)
        return Response(serializer.data)

    def post(self, request):
        image_file = request.FILES.get('image')
        error = _validate_image_file(image_file)
        if error:
            return Response({'image': [error]}, status=status.HTTP_400_BAD_REQUEST)

        serializer = CategorySerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CategoryDetailView(APIView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_permissions(self):
        if self.request.method in ('PATCH', 'PUT', 'DELETE'):
            return [IsAdminUser()]
        return [AllowAny()]

    def get(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        serializer = CategorySerializer(category)
        return Response(serializer.data)

    def patch(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        image_file = request.FILES.get('image')
        error = _validate_image_file(image_file)
        if error:
            return Response({'image': [error]}, status=status.HTTP_400_BAD_REQUEST)

        serializer = CategorySerializer(category, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        category.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProductListCreateView(APIView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsAdminUser()]
        return [AllowAny()]

    def get(self, request):
        products = (
            Product.objects.select_related('category')
            .prefetch_related('images', 'sizes')
            .order_by('-created_at')
        )
        serializer = ProductSerializer(products, many=True)
        return Response(serializer.data)

    def post(self, request):
        main_image = request.FILES.get('image')
        error = _validate_image_file(main_image)
        if error:
            return Response({'image': [error]}, status=status.HTTP_400_BAD_REQUEST)

        additional_images = request.FILES.getlist('images')
        for img in additional_images:
            img_error = _validate_image_file(img)
            if img_error:
                return Response({'images': [img_error]}, status=status.HTTP_400_BAD_REQUEST)

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        if 'product_code' in data and str(data.get('product_code', '')).strip() == '':
            data['product_code'] = None

        # Strip raw sizes before DRF validation; handled explicitly below for multipart FormData.
        if hasattr(data, 'pop'):
            data.pop('sizes', None)

        serializer = ProductSerializer(data=data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        sizes = _extract_sizes(request.data)
        requested_slug = serializer.validated_data.get('slug')
        name = serializer.validated_data.get('name', '')
        slug = requested_slug or _generate_unique_product_slug(name)
        if Product.objects.filter(slug=slug).exists():
            slug = _generate_unique_product_slug(name)

        with transaction.atomic():
            product = serializer.save(slug=slug)
            for size in sizes:
                ProductSize.objects.create(product=product, size=size)
            for img in additional_images:
                ProductImage.objects.create(product=product, images=img)

        return Response(ProductSerializer(product).data, status=status.HTTP_201_CREATED)


class ProductByCategoryView(APIView):
    def get(self, request, category_id):
        limit = request.GET.get('limit')
        products = (
            Product.objects.filter(category_id=category_id)
            .select_related('category')
            .prefetch_related('images', 'sizes')
            .order_by('-created_at')
        )
        if limit:
            try:
                limit_val = int(limit)
                if limit_val > 0:
                    products = products[:limit_val]
            except ValueError:
                return Response({'error': 'Invalid limit parameter'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = ProductSerializer(products, many=True)
        return Response(serializer.data)


class ProductDetailBySlugView(APIView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_permissions(self):
        if self.request.method in ('PATCH', 'PUT', 'DELETE'):
            return [IsAdminUser()]
        return [AllowAny()]

    def get(self, request, slug):
        product = get_object_or_404(
            Product.objects.select_related('category').prefetch_related('images', 'sizes'),
            slug=slug,
        )
        serializer = ProductSerializer(product)
        return Response(serializer.data)

    def patch(self, request, slug):
        product = get_object_or_404(Product, slug=slug)

        main_image = request.FILES.get('image')
        error = _validate_image_file(main_image)
        if error:
            return Response({'image': [error]}, status=status.HTTP_400_BAD_REQUEST)

        additional_images = request.FILES.getlist('images')
        for img in additional_images:
            img_error = _validate_image_file(img)
            if img_error:
                return Response({'images': [img_error]}, status=status.HTTP_400_BAD_REQUEST)

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        if 'product_code' in data and str(data.get('product_code', '')).strip() == '':
            data['product_code'] = None

        has_sizes = 'sizes' in request.data
        if hasattr(data, 'pop'):
            data.pop('sizes', None)
            data.pop('deleted_images', None)
            data.pop('images', None)

        serializer = ProductSerializer(product, data=data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        raw_deleted_ids = (
            request.data.getlist('deleted_images')
            if hasattr(request.data, 'getlist')
            else request.data.get('deleted_images', [])
        )
        deleted_ids = []
        if isinstance(raw_deleted_ids, list):
            for raw_id in raw_deleted_ids:
                try:
                    deleted_ids.append(int(raw_id))
                except (ValueError, TypeError):
                    continue
        elif raw_deleted_ids:
            try:
                deleted_ids.append(int(raw_deleted_ids))
            except (ValueError, TypeError):
                pass

        with transaction.atomic():
            product = serializer.save()

            if has_sizes:
                sizes = _extract_sizes(request.data)
                ProductSize.objects.filter(product=product).delete()
                for size in sizes:
                    ProductSize.objects.create(product=product, size=size)

            if deleted_ids:
                ProductImage.objects.filter(product=product, id__in=deleted_ids).delete()

            for img in additional_images:
                ProductImage.objects.create(product=product, images=img)

        refreshed = (
            Product.objects.select_related('category')
            .prefetch_related('images', 'sizes')
            .get(pk=product.pk)
        )
        return Response(ProductSerializer(refreshed).data)

    def delete(self, request, slug):
        product = get_object_or_404(Product, slug=slug)
        product.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

class CartItemAPIView(APIView):
    def post(self, request):
        try:
            cart_code = (request.data.get("cart_code") or "").strip()
            product_id = request.data.get("product_id")
            product_size = request.data.get("selectedSize")

            if not cart_code:
                return Response({"error": "cart_code is required"}, status=status.HTTP_400_BAD_REQUEST)
            if not product_id:
                return Response({"error": "product_id is required"}, status=status.HTTP_400_BAD_REQUEST)

            cart, _ = Cart.objects.get_or_create(cart_code=cart_code)
            if cart.paid:
                return Response(
                    {
                        "error": "This cart has already been paid. Please start a new cart.",
                        "code": "CART_ALREADY_PAID",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            product = Product.objects.get(id=product_id)

            cartitem, created = CartItem.objects.get_or_create(cart=cart, product=product)

            if not created:
                return Response(
                    {"detail": "Already in cart"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            cartitem.quantity = 1
            cartitem.product_size = product_size
            cartitem.save()

            serializer = CartItemSerializer(cartitem)
            return Response(
                {"data": serializer.data, "message": "CartItem created successfully"},
                status=status.HTTP_201_CREATED
            )

        except Product.DoesNotExist:
            return Response({"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        cart_code = (request.query_params.get("cart_code") or "").strip()
        if not cart_code:
            return Response({"error": "cart_code is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            cart = Cart.objects.get(cart_code=cart_code)
            if cart.paid:
                # Never expose purchased cart items as an active shopping cart,
                # while keeping Cart/CartItem rows intact for historical Orders.
                return Response({"data": [], "cart_paid": True}, status=status.HTTP_200_OK)

            cart_items = CartItem.objects.filter(cart=cart).select_related("product")
            serializer = CartItemSerializer(cart_items, many=True)
            return Response({"data": serializer.data, "cart_paid": False}, status=status.HTTP_200_OK)
        except Cart.DoesNotExist:
            return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)
    
  
class CartItemDetailAPIView(generics.RetrieveUpdateDestroyAPIView):
    queryset = CartItem.objects.all()
    serializer_class = CartItemSerializer
    lookup_field = 'pk'

@api_view(['GET'])
def product_in_cart(request):
    cart_code = (request.query_params.get('cart_code') or '').strip()
    product_id = (request.query_params.get('product_id') or '').strip()

    if not cart_code or not product_id:
        return Response({'error': 'cart_code and product_id are required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        product_id_int = int(product_id)
    except (TypeError, ValueError):
        return Response({'error': 'product_id must be a valid integer'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        product = Product.objects.get(id=product_id_int)
    except Product.DoesNotExist:
        return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

    cart = Cart.objects.filter(cart_code=cart_code).first()
    if cart is None or cart.paid:
        # New client-side cart codes have no DB row yet, and paid carts are no longer active.
        return Response({'product_in_cart': False}, status=status.HTTP_200_OK)

    product_exists_in_cart = CartItem.objects.filter(cart=cart, product=product).exists()
    return Response({'product_in_cart': product_exists_in_cart}, status=status.HTTP_200_OK)
    
class WishlistView(APIView):
    def get(self, request):
        cart_code = request.query_params.get('cart_code')
        if not cart_code:
            return Response({'error': 'cart_code is required'}, status=status.HTTP_400_BAD_REQUEST)

        wishlist = Wishlist.objects.filter(cart_code=cart_code).order_by('-added_at')
        serializer = WishlistSerializer(wishlist, many=True)
        return Response(serializer.data)

    def post(self, request):
        cart_code = request.data.get('cart_code')
        product_id = request.data.get('product_id')

        if not cart_code or not product_id:
            return Response({'error': 'cart_code and product_id are required'}, status=status.HTTP_400_BAD_REQUEST)

        if Wishlist.objects.filter(cart_code=cart_code, product_id=product_id).exists():
            return Response({'message': 'Already in wishlist'}, status=status.HTTP_200_OK)

        try:
            Wishlist.objects.create(cart_code=cart_code, product_id=product_id)
            return Response({'message': 'Added to wishlist'}, status=status.HTTP_201_CREATED)
        except Product.DoesNotExist:
            return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

    def delete(self, request):
        cart_code = request.data.get('cart_code')
        product_id = request.data.get('product_id')

        if not cart_code or not product_id:
            return Response({'error': 'cart_code and product_id are required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            item = Wishlist.objects.get(cart_code=cart_code, product_id=product_id)
            item.delete()
            return Response({'message': 'Removed from wishlist'}, status=status.HTTP_204_NO_CONTENT)
        except Wishlist.DoesNotExist:
            return Response({'error': 'Item not in wishlist'}, status=status.HTTP_404_NOT_FOUND)



class CartProductStatus(APIView):
    def get(self, request):
        cart_code = (request.query_params.get("cart_code") or "").strip()
        if not cart_code:
            return Response({"error": "cart_code is required"}, status=status.HTTP_400_BAD_REQUEST)

        cart = Cart.objects.filter(cart_code=cart_code).first()
        if cart is None:
            # A newly generated client-side cart_code has no DB row until an item is added.
            # Return an empty cart status instead of 404 without creating empty DB rows on GET.
            return Response(
                {
                    "data": {
                        "id": None,
                        "cart_code": cart_code,
                        "num_of_items": 0,
                    },
                    "cart_paid": False,
                },
                status=status.HTTP_200_OK,
            )

        if cart.paid:
            return Response(
                {
                    "data": {
                        "id": None,
                        "cart_code": cart_code,
                        "num_of_items": 0,
                    },
                    "cart_paid": True,
                },
                status=status.HTTP_200_OK,
            )

        serializer = SimpleCartSerializer(cart)
        return Response({"data": serializer.data, "cart_paid": False}, status=status.HTTP_200_OK)  