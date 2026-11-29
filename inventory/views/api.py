from django.db import transaction
from django.db.models import Q
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from inventory.exceptions import InventoryError
from inventory.models import Category, Customer, Product, Receipt, Sale, Warehouse
from inventory.serializers import (
    CategorySerializer,
    CustomerSerializer,
    ProductSerializer,
    ReceiptSerializer,
    SaleSerializer,
    WarehouseSerializer,
    WarehouseStockSerializer,
)
from inventory.services import process_receipt_post, process_sale_post


class PostedDocumentConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Проведённый документ нельзя изменить или удалить."


class DocumentPostingPermission(permissions.DjangoModelPermissions):
    perms_map = {
        **permissions.DjangoModelPermissions.perms_map,
        "POST": ["%(app_label)s.change_%(model_name)s"],
    }


class DraftDocumentViewSet(ModelViewSet):
    permission_classes = [permissions.DjangoModelPermissions]

    def get_object(self):
        if self.action in {"update", "partial_update", "destroy"}:
            document = super().get_object()
            if document.posted:
                raise PostedDocumentConflict()
            return document
        return super().get_object()

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in {"update", "partial_update", "destroy"}:
            return queryset.select_for_update(of=("self",))
        return queryset

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)


class ProductViewSet(ReadOnlyModelViewSet):
    queryset = Product.objects.select_related(
        "category",
        "supplier",
    ).all()
    serializer_class = ProductSerializer


class CategoryViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer


class WarehouseViewSet(ReadOnlyModelViewSet):
    queryset = Warehouse.objects.all()
    serializer_class = WarehouseSerializer

    @action(detail=True, methods=["get"], url_path="stock")
    def stock(self, request, pk=None):
        warehouse = self.get_object()

        products = Product.objects.with_balances(warehouse.id).select_related("category", "supplier").all()

        search = request.query_params.get("q")

        if search:
            products = products.filter(
                Q(name__icontains=search) | Q(sku__icontains=search) | Q(internal_code__icontains=search)
            )

        category_id = request.query_params.get("category")

        if category_id:
            products = products.filter(category_id=category_id)

        supplier_id = request.query_params.get("supplier")

        if supplier_id:
            products = products.filter(supplier_id=supplier_id)

        serializer = WarehouseStockSerializer(
            products,
            many=True,
            context={
                "request": request,
                "warehouse": warehouse,
            },
        )

        return Response(serializer.data)


class ReceiptViewSet(DraftDocumentViewSet):
    queryset = (
        Receipt.objects.select_related(
            "warehouse",
            "supplier",
        )
        .prefetch_related("items__product")
        .all()
    )

    serializer_class = ReceiptSerializer

    @action(detail=True, methods=["post"], url_path="post", permission_classes=[DocumentPostingPermission])
    def post_receipt(self, request, pk=None):
        receipt = self.get_object()

        try:
            receipt = process_receipt_post(receipt)

        except InventoryError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            ReceiptSerializer(receipt, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class SaleViewSet(DraftDocumentViewSet):
    queryset = Sale.objects.select_related("warehouse", "customer").prefetch_related("items__product")
    serializer_class = SaleSerializer

    def get_queryset(self):
        queryset = super().get_queryset()

        external_id = self.request.query_params.get("external_id")
        if external_id:
            queryset = queryset.filter(external_id=external_id)

        return queryset

    @action(detail=True, methods=["post"], url_path="post", permission_classes=[DocumentPostingPermission])
    def post_sale(self, request, pk=None):
        sale = self.get_object()

        try:
            sale = process_sale_post(sale)

        except InventoryError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            SaleSerializer(sale, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class CustomerPermissions(permissions.DjangoModelPermissions):
    perms_map = {
        **permissions.DjangoModelPermissions.perms_map,
        "GET": ["%(app_label)s.view_%(model_name)s"],
        "HEAD": ["%(app_label)s.view_%(model_name)s"],
    }


class CustomerViewSet(ModelViewSet):
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    permission_classes = [CustomerPermissions]

    def get_queryset(self):
        queryset = super().get_queryset()
        # Позволяем воркеру искать клиента по номеру телефона
        phone = self.request.query_params.get("phone")
        if phone:
            phone = phone.replace(" ", "+").strip()
            # На случай, если плюса вообще нет, но он должен быть
            if not phone.startswith("+"):
                phone = f"+{phone}"
            queryset = queryset.filter(phone=phone)
        return queryset
