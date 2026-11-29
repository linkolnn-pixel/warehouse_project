from collections import OrderedDict

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from inventory.models import Product, Receipt, Sale, Transaction, Warehouse
from inventory.navigation import return_destination
from inventory.services import select_warehouse

STOCK_COLUMNS = {
    "name": "Наименование",
    "brand": "Бренд",
    "balance": "Остаток",
    "cost_price": "Закупка",
    "sale_price": "Продажа",
    "profit_per_unit": "Прибыль",
    "internal_code": "Код",
    "sku": "Артикул",
}


@login_required
def stock_management_view(request):
    warehouse_selection = request.GET.get("warehouse", "")
    all_warehouses = warehouse_selection == "all"
    warehouse = None if all_warehouses else select_warehouse(warehouse_selection)
    warehouses = Warehouse.objects.all()

    brands = (
        Product.objects.exclude(brand__isnull=True)
        .exclude(brand__exact="")
        .values_list("brand", flat=True)
        .order_by("brand")
        .distinct()
    )

    warehouse_id = warehouse.id if warehouse else None
    products = Product.objects.with_balances(warehouse_id, all_warehouses=all_warehouses)

    total_quantity = 0
    total_cost = 0
    total_retail = 0

    for p in products.iterator():
        balance = p.balance or 0
        if balance > 0:
            if p.name.strip().casefold() != "пакет":
                total_quantity += balance
            total_cost += p.stock_cost
            total_retail += balance * p.sale_price

    total_profit = total_retail - total_cost

    query = request.GET.get("q", "").strip()
    brand = request.GET.get("brand", "")
    in_stock = request.GET.get("in_stock") == "1"
    if query:
        products = products.filter(
            Q(name__icontains=query) | Q(sku__icontains=query) | Q(internal_code__icontains=query)
        )
    if brand:
        products = products.filter(brand=brand)
    if in_stock:
        products = products.filter(balance__gt=0)
    sort = request.GET.get("sort", "name")
    if sort.removeprefix("-") not in STOCK_COLUMNS:
        sort = "name"
    page_obj = Paginator(products.order_by(sort, "pk"), 50).get_page(request.GET.get("page"))

    return render(
        request,
        "inventory/stock_page.html",
        {
            "page_title": "Управление остатками",
            "products": page_obj,
            "page_obj": page_obj,
            "warehouse": warehouse,
            "all_warehouses": all_warehouses,
            "warehouses": warehouses,
            "brands": brands,
            "query": query,
            "brand": brand,
            "in_stock": in_stock,
            "columns": STOCK_COLUMNS,
            "sort": sort,
            "total_quantity": total_quantity,
            "total_cost": total_cost,
            "total_retail": total_retail,
            "total_profit": total_profit,
        },
    )


@login_required
def movement_report(request):
    allowed_types = {
        op
        for op, permission in (("IN", "inventory.view_receipt"), ("OUT", "inventory.view_sale"))
        if request.user.has_perm(permission)
    }
    if not allowed_types:
        raise PermissionDenied

    op_type = request.GET.get("type")
    if op_type in {"IN", "OUT"}:
        allowed_types.intersection_update({op_type})

    if request.GET.get("status") == "draft":
        docs = []
        if "IN" in allowed_types:
            docs.extend(
                Receipt.objects.filter(posted=False)
                .select_related("warehouse", "supplier")
                .prefetch_related("items__product")
            )
        if "OUT" in allowed_types:
            docs.extend(
                Sale.objects.filter(posted=False)
                .select_related("warehouse", "customer")
                .prefetch_related("items__product")
            )

        documents = [
            {
                "key": f"draft_{d._meta.model_name}_{d.pk}",
                "date": d.date,
                "type": "IN" if isinstance(d, Receipt) else "OUT",
                "warehouse": d.warehouse,
                "counterparty": getattr(d, "supplier", getattr(d, "customer", None)),
                "document": d,
                "doc_number": d.number,
                "reference": d.comment,
                "items": [{"product": i.product, "quantity": i.quantity} for i in d.items.all()],
            }
            for d in sorted(docs, key=lambda x: x.date, reverse=True)
        ]

        return render(request, "inventory/movement_report.html", {"documents": documents})

    transactions = Transaction.objects.select_related(
        "product",
        "warehouse",
        "receipt__supplier",
        "sale__customer",
    ).order_by("-date", "-id")

    if allowed_types == {"IN"}:
        transactions = transactions.filter(Q(receipt__isnull=False) | Q(sale__isnull=True, type="IN"))
    elif allowed_types == {"OUT"}:
        transactions = transactions.filter(Q(sale__isnull=False) | Q(type="OUT"), receipt__isnull=True)
    elif not allowed_types:
        transactions = transactions.none()

    grouped_docs = OrderedDict()

    for tx in transactions:
        # 1. Определяем, к какому документу относится транзакция
        if tx.receipt_id:
            doc_key = f"receipt_{tx.receipt_id}"
            doc_type = "IN"
            doc_obj = tx.receipt
            counterparty = tx.receipt.supplier
            url_name = "receipt_detail"
            doc_number = tx.receipt.number
            reference = tx.receipt.comment  # Берем комментарий из прихода
        elif tx.sale_id:
            doc_key = f"sale_{tx.sale_id}"
            doc_type = "OUT"
            doc_obj = tx.sale
            counterparty = tx.sale.customer
            url_name = "sale_detail"
            doc_number = tx.sale.number
            reference = tx.sale.comment  # Берем комментарий из продажи
        else:
            # Если это какая-то ручная транзакция без документа
            doc_key = f"manual_{tx.id}"
            doc_type = tx.type
            doc_obj = None
            counterparty = None
            url_name = None
            doc_number = None
            reference = ""  # Ручная транзакция без комментария

        # 2. Если такого документа еще нет в нашем словаре — добавляем
        if doc_key not in grouped_docs:
            grouped_docs[doc_key] = {
                "key": doc_key,
                "date": tx.date,
                "type": doc_type,
                "warehouse": tx.warehouse,
                "counterparty": counterparty,
                "document": doc_obj,
                "url_name": url_name,
                "doc_number": doc_number,
                "items_dict": {},
                "reference": reference,  # Передаем найденный комментарий
            }

        # 3. Добавляем товар в документ и суммируем количество, если он повторяется
        doc_data = grouped_docs[doc_key]
        if tx.product:
            prod_id = tx.product.id
            if prod_id not in doc_data["items_dict"]:
                doc_data["items_dict"][prod_id] = {"product": tx.product, "quantity": 0}
            doc_data["items_dict"][prod_id]["quantity"] += tx.quantity

        # 4. Преобразуем словарь товаров обратно в список для удобства в шаблоне
    documents = []
    for doc in grouped_docs.values():
        doc["items"] = list(doc["items_dict"].values())
        documents.append(doc)

    return render(request, "inventory/movement_report.html", {"documents": documents})


@login_required
@require_POST
@permission_required("inventory.delete_receipt", raise_exception=True)
@transaction.atomic
def receipt_delete(request, pk):
    receipt = get_object_or_404(Receipt.objects.select_for_update(), pk=pk)
    if not receipt.posted:
        receipt.delete()
        messages.success(request, f"Черновик прихода №{receipt.number} удален.")
    else:
        messages.error(request, "Нельзя удалить проведенный приход!")
    return redirect(return_destination(request, reverse("movement_report"), "movement_report", "stock_management"))


@login_required
@require_POST
@permission_required("inventory.delete_sale", raise_exception=True)
@transaction.atomic
def sale_delete(request, pk):
    sale = get_object_or_404(Sale.objects.select_for_update(), pk=pk)
    if not sale.posted:
        sale.delete()
        messages.success(request, f"Черновик продажи №{sale.number} удален.")
    else:
        messages.error(request, "Нельзя удалить проведенную продажу!")
    return redirect(return_destination(request, reverse("movement_report"), "movement_report", "stock_management"))
