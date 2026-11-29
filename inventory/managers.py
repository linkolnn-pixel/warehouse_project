from django.db import models
from django.db.models import (
    DecimalField,
    F,
    IntegerField,
    OuterRef,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce


class ActiveManager(models.Manager):
    """Возвращает только не удаленные записи."""

    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class ProductManager(ActiveManager):
    def with_balances(self, warehouse_id=None, *, all_warehouses=False):
        """
        Возвращает QuerySet товаров, к каждому из которых добавлены поля:
        - balance (остаток на указанном складе)
        - profit_per_unit (прибыль с одной единицы)
        - stock_profit (общая прибыль остатков на складе)
        """
        from .models import StockBalance, StockLot

        qs = self.get_queryset()

        if not warehouse_id and not all_warehouses:
            # Если склад не передан, возвращаем товары с нулевыми остатками
            return qs.annotate(
                balance=Value(0, output_field=IntegerField()),
                profit=F("sale_price") - F("cost_price"),
                profit_per_unit=F("sale_price") - F("cost_price"),
                stock_cost=Value(0, output_field=DecimalField()),
                stock_profit=Value(0.00, output_field=DecimalField()),
            )

        balances = StockBalance.objects.filter(product_id=OuterRef("pk"))
        stock_lots = StockLot.objects.filter(balance__product_id=OuterRef("pk"))
        if not all_warehouses:
            balances = balances.filter(warehouse_id=warehouse_id)
            stock_lots = stock_lots.filter(balance__warehouse_id=warehouse_id)
        quantities = balances.order_by().values("product_id").annotate(total=Sum("quantity")).values("total")
        lots = stock_lots.order_by().values("balance__product_id").annotate(cost=Sum("remaining_cost")).values("cost")

        return qs.annotate(
            balance=Coalesce(Subquery(quantities), Value(0), output_field=DecimalField()),
            # Прибыль = Цена продажи - Закупочная цена
            profit_per_unit=F("sale_price") - F("cost_price"),
            stock_cost=Coalesce(Subquery(lots), Value(0), output_field=DecimalField()),
        ).annotate(
            stock_profit=F("balance") * F("sale_price") - F("stock_cost"),
        )
