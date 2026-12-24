from decimal import Decimal, InvalidOperation
from django.utils.text import slugify
from rest_framework import serializers
from .models import Category, Product, ProductImage, ProductSize, Cart, CartItem, Wishlist


# --- Category ---
class CategorySerializer(serializers.ModelSerializer):
    slug = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Category
        fields = ['id', 'name', 'slug', 'image']

    def get_slug(self, obj):
        return slugify(obj.name)


# --- Product Sizes ---
class ProductSizeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductSize
        fields = ['id', 'size']


# --- Product Images ---
class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ['id', 'images']


# --- Product ---
class ProductSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)
    sizes = ProductSizeSerializer(many=True, required=False)

    class Meta:
        model = Product
        fields = '__all__'
        read_only_fields = ['id', 'created_at']

    def validate_price(self, value):
        try:
            price_decimal = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, TypeError):
            raise serializers.ValidationError("Price must be a valid number.")
        if not price_decimal.is_finite() or price_decimal < 0:
            raise serializers.ValidationError("Price must be a non-negative finite number.")
        return str(value).strip()

    def create(self, validated_data):
        sizes_data = validated_data.pop('sizes', [])
        product = Product.objects.create(**validated_data)
        for size in sizes_data:
            ProductSize.objects.create(product=product, **size)
        return product

# --- Cart Item ---
class CartItemSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)
    cart = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = CartItem
        fields = ["id", "quantity", "product", "product_size", "cart"]

    def update(self, instance, validated_data):
        instance.quantity = validated_data.get('quantity', instance.quantity)
        instance.product_size = validated_data.get('product_size', instance.product_size)
        instance.save()
        return instance


# --- Cart ---
class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)

    class Meta:
        model = Cart
        fields = ["id", "cart_code", "created_at", "modified_at", "items"]


# --- Wishlist ---
class WishlistSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)

    class Meta:
        model = Wishlist
        fields = "__all__"


# --- Simple Cart ---
class SimpleCartSerializer(serializers.ModelSerializer):
    num_of_items = serializers.SerializerMethodField()

    class Meta:
        model = Cart
        fields = ["id", "cart_code", "num_of_items"]

    def get_num_of_items(self, cart):
        return sum(item.quantity for item in cart.items.all())
