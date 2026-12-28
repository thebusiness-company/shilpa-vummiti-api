from django.urls import path
from .views import (
    CreateOrderView,
    VerifyPaymentView,
    GetUserAddressesView,
    DeleteUserAddressView,
    CancelPaymentView,
    OrderDetailView,
    UserOrdersView,
    AdminOrderListView,
    AdminOrderDetailView,
    AdminOrderUpdateView,
    AdminOrderDeleteView,
    ReconcileOrderPaymentView,
)

urlpatterns = [
    path('create-order/', CreateOrderView.as_view(), name='create-order'),
    path('verify-payment/', VerifyPaymentView.as_view(), name='verify-payment'),
    path('addresses/', GetUserAddressesView.as_view(), name='get-addresses'),
    path('delete-address/', DeleteUserAddressView.as_view(), name='delete-address'),
    path('cancel-order/', CancelPaymentView.as_view(), name='cancel-order'),
    path('order/<int:order_id>/', OrderDetailView.as_view(), name='order-detail'),
    path('order/<int:order_id>/reconcile/', ReconcileOrderPaymentView.as_view(), name='order-reconcile'),
    path('my-orders/', UserOrdersView.as_view(), name='user-orders'),
    path('admin/orders/', AdminOrderListView.as_view(), name='admin-orders-list'),
    path('admin/orders/<int:order_id>/', AdminOrderDetailView.as_view(), name='admin-order-detail'),
    path('admin/orders/<int:order_id>/update/', AdminOrderUpdateView.as_view(), name='admin-order-update'),
    path('admin/orders/<int:order_id>/delete/', AdminOrderDeleteView.as_view(), name='admin-order-delete'),
]
