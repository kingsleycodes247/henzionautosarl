from django.urls import path

from . import views

urlpatterns = [
    path("", views.ProductListView.as_view(), name="product_list"),
    path("new/", views.ProductCreateView.as_view(), name="product_create"),
    path("<int:pk>/edit/", views.ProductUpdateView.as_view(), name="product_update"),
    path("<int:pk>/delete/", views.ProductDeleteView.as_view(), name="product_delete"),
    path("categories/", views.CategoryListView.as_view(), name="category_list"),
    path("movements/", views.MovementListView.as_view(), name="movement_list"),
    path("valuation/", views.stock_value, name="stock_value"),
    path("receive/", views.receive_stock, name="receive_stock"),
    path("countries/", views.origin_list, name="origin_list"),
    path("damaged/", views.damaged_list, name="damaged_list"),
    path("open-carton/", views.open_carton_view, name="open_carton"),
    path("adjust/", views.adjust_stock, name="adjust_stock"),
]
