from collections import Counter

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from .models import (
    Category,
    Customer,
    Product,
    Receipt,
    ReceiptItem,
    Sale,
    SaleItem,
    Warehouse,
)


class ProductSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True, allow_null=True)
    supplier_name = serializers.CharField(source="supplier.company_name", read_only=True, allow_null=True)

    class Meta:
        model = Product
        fields = [
            "id",
            "internal_code",
            "sku",
            "brand",
            "name",
            "category",
            "category_name",
            "unit",
            "cost_price",
            "sale_price",
            "quantity_value",
            "measure_unit",
            "supplier",
            "supplier_name",
            "average_cost",
            "consumption_time",
        ]
        read_only_fields = ["internal_code"]  # Внутренний код генерируется автоматически


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "slug"]


class WarehouseSerializer(serializers.ModelSerializer):
    class Meta:
        model = Warehouse
        fields = [
            "id",
            "name",
            "address",
        ]


class WarehouseStockSerializer(serializers.ModelSerializer):
    balance = serializers.IntegerField(read_only=True)
    profit_per_unit = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    stock_profit = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    product_id = serializers.IntegerField(source="id", read_only=True)
    product_name = serializers.CharField(source="name", read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True, allow_null=True)
    supplier_name = serializers.CharField(source="supplier.company_name", read_only=True, allow_null=True)

    class Meta:
        model = Product
        fields = [
            "product_id",
            "product_name",
            "brand",
            "category_name",
            "internal_code",
            "sku",
            "supplier_name",
            "unit",
            "cost_price",
            "sale_price",
            "balance",
            "profit_per_unit",
            "stock_profit",
        ]


class ReceiptItemSerializer(serializers.ModelSerializer):
    quantity = serializers.IntegerField(min_value=1, max_value=2147483647)
    product_name = serializers.CharField(source="product.name", read_only=True)
    total_cost = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    total_sale = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = ReceiptItem
        fields = [
            "id",
            "product",
            "product_name",
            "quantity",
            "cost_price",
            "sale_price",
            "total_cost",
            "total_sale",
        ]


class ReceiptSerializer(serializers.ModelSerializer):
    items = ReceiptItemSerializer(many=True, allow_empty=False)
    supplier_name = serializers.CharField(source="supplier.company_name", read_only=True, allow_null=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)

    class Meta:
        model = Receipt
        fields = [
            "id",
            "number",
            "date",
            "warehouse",
            "warehouse_name",
            "supplier",
            "supplier_name",
            "delivery_cost",
            "comment",
            "posted",
            "items",
        ]
        read_only_fields = [
            "id",
            "number",
            "date",
            "posted",
        ]

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop("items")
        receipt = Receipt.objects.create(**validated_data)
        ReceiptItem.objects.bulk_create([ReceiptItem(receipt=receipt, **item_data) for item_data in items_data])
        return receipt

    def validate_items(self, rows):
        if any(not {"product", "quantity", "cost_price"} <= row.keys() for row in rows):
            raise serializers.ValidationError("Для каждой позиции укажите товар, количество и себестоимость.")
        for row in rows:
            row.setdefault("sale_price", None)
        return rows

    def update(self, instance, validated_data):
        rows = validated_data.pop("items", None)
        receipt = super().update(instance, validated_data)
        if rows is not None:
            receipt.items.all().delete()
            ReceiptItem.objects.bulk_create([ReceiptItem(receipt=receipt, **row) for row in rows])
        return receipt


class SaleItemSerializer(serializers.ModelSerializer):
    quantity = serializers.IntegerField(min_value=1, max_value=2147483647)
    product_name = serializers.CharField(source="product.name", read_only=True)
    total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = SaleItem
        fields = [
            "id",
            "product",
            "product_name",
            "quantity",
            "sale_price",
            "total",
        ]


class SaleSerializer(serializers.ModelSerializer):
    items = SaleItemSerializer(many=True, allow_empty=False)
    customer_name = serializers.SerializerMethodField()
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)

    class Meta:
        model = Sale
        fields = [
            "id",
            "number",
            "date",
            "warehouse",
            "warehouse_name",
            "customer",
            "customer_name",
            "delivery_expense",
            "comment",
            "is_online",
            "external_id",
            "posted",
            "items",
        ]
        read_only_fields = [
            "id",
            "number",
            "date",
            "posted",
        ]

    def get_customer_name(self, obj):
        if not obj.customer:
            return None
        return f"{obj.customer.last_name} {obj.customer.first_name}".strip()

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop("items")
        sale = Sale.objects.create(**validated_data)

        SaleItem.objects.bulk_create([SaleItem(sale=sale, **item_data) for item_data in items_data])
        return sale

    def validate_items(self, rows):
        if any(not {"product", "quantity", "sale_price"} <= row.keys() for row in rows):
            raise serializers.ValidationError("Для каждой позиции укажите товар, количество и цену продажи.")
        return rows

    def update(self, instance, validated_data):
        rows = validated_data.pop("items", None)
        sale = super().update(instance, validated_data)
        if rows is not None:
            existing = Counter(sale.items.values_list("product_id", "quantity", "sale_price"))
            incoming = Counter((row["product"].pk, row["quantity"], row["sale_price"]) for row in rows)
            if existing != incoming:
                sale.items.all().delete()
                SaleItem.objects.bulk_create([SaleItem(sale=sale, **row) for row in rows])
        return sale


class CustomerPhoneField(serializers.CharField):
    def to_internal_value(self, data):
        try:
            return Customer.normalized_phone(super().to_internal_value(data)) or ""
        except DjangoValidationError as error:
            raise serializers.ValidationError(error.message_dict["phone"]) from error


class CustomerSerializer(serializers.ModelSerializer):
    phone = CustomerPhoneField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=20,
        validators=[UniqueValidator(queryset=Customer.all_objects.all(), message="Этот телефон уже используется.")],
    )

    class Meta:
        model = Customer
        fields = ["id", "first_name", "last_name", "phone"]
        read_only_fields = ["id"]

    @transaction.atomic
    def save(self, **kwargs):
        try:
            return super().save(**kwargs)
        except DjangoValidationError as error:
            raise serializers.ValidationError(error.message_dict) from error
        except IntegrityError as error:
            raise serializers.ValidationError({"phone": "Этот телефон уже используется."}) from error
