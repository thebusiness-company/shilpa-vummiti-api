# urls.py

from django.urls import path
from .views import (
    CategoryListView,
    CategoryDetailView,
    ProductListCreateView,
    ProductByCategoryView,
    ProductDetailBySlugView,
    CartItemAPIView,
    product_in_cart,
    CartItemDetailAPIView,
    WishlistView,
    CartProductStatus,
)

urlpatterns = [
    path('categories/', CategoryListView.as_view(), name='categories'),
    path('categories/<int:pk>/', CategoryDetailView.as_view(), name='category-detail'),
    path('products/', ProductListCreateView.as_view(), name='product-list-create'),
    path('product/', ProductListCreateView.as_view(), name='product-create'),
    path('products/<int:category_id>/', ProductByCategoryView.as_view(), name='products-by-category'),
    path('product/<slug:slug>/', ProductDetailBySlugView.as_view(), name='product-detail-by-slug'),
    path('cart-items/', CartItemAPIView.as_view(), name='cart-items'),
    path('product_in_cart/', product_in_cart, name='product_in_cart'),
    path('cart-items/<int:pk>/', CartItemDetailAPIView.as_view(), name='cart-item-detail'),
    path('wishlist/', WishlistView.as_view(), name='wishlist'),
    path('get_cart_status/', CartProductStatus.as_view(), name='cart-status'),
]
