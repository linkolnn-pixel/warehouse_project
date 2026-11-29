from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import inlineformset_factory
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from rest_framework.generics import get_object_or_404

from inventory.exceptions import InventoryError
from inventory.forms import ReceiptForm, ReceiptItemForm, SaleForm, SaleItemForm
from inventory.models import Product, Receipt, ReceiptItem, Sale, SaleItem, StockBalance, Warehouse
from inventory.navigation import return_destination, url_with_return
from inventory.services import (
    process_receipt_post,
    process_receipt_unpost,
    process_sale_post,
    process_sale_unpost,
    select_warehouse,
)


def _atomic_post(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.method == "POST":
            with transaction.atomic():
                return view(request, *args, **kwargs)
        return view(request, *args, **kwargs)

    return wrapped


def _document_return_url(request):
    return return_destination(
        request, reverse("movement_report"), "movement_report", "home", "dashboard", "customer_detail", "product_detail"
    )


def _document_detail_url(request, route, pk):
    if not request.user.has_perm(f"inventory.view_{route.removesuffix('_detail')}"):
        return reverse("stock_management")
    return url_with_return(reverse(route, kwargs={"pk": pk}), _document_return_url(request))


def _sale_form_balances(formset, warehouse: Warehouse | None):
    products: dict[str, int] = {}
    for form in formset:
        product = getattr(form, "cleaned_data", {}).get("product") or form.initial.get("product")
        product_id = getattr(product, "pk", product) or form.instance.product_id
        if product_id:
            products[form.prefix] = product_id

    balances: dict[int, dict[int, Decimal]] = {}
    rows = StockBalance.objects.filter(product_id__in=products.values())
    for warehouse_id, product_id, quantity in rows.values_list("warehouse_id", "product_id", "quantity"):
        balances.setdefault(warehouse_id, {})[product_id] = quantity

    selected_balances = balances.get(warehouse.pk, {}) if warehouse else {}
    for form in formset:
        form.initial["balance"] = selected_balances.get(products.get(form.prefix, 0), 0)
    return balances


def _additional_products(request, document):
    ids = [
        value for value in request.GET.getlist("products") if value.isascii() and value.isdecimal() and len(value) <= 19
    ]
    return list(Product.objects.filter(pk__in=ids).exclude(pk__in=document.items.values("product_id")).order_by("pk"))


def _picker_header(request, counterparty):
    if request.GET.get("picker_return") != "1":
        return {}
    return {
        field: int(value)
        for field in ("warehouse", counterparty)
        if (value := request.GET.get(field, "")).isascii() and value.isdecimal() and len(value) <= 19
    }


@login_required
@permission_required("inventory.add_receipt", raise_exception=True)
@_atomic_post
def receipt_create(request):
    warehouse = select_warehouse(request.GET.get("warehouse", ""))
    if not warehouse:
        messages.error(request, "Нет склада. Создайте склад.")
        return redirect("stock_management")

    selected_products = request.POST.getlist("products") or request.GET.getlist("products")
    supplier_id = request.POST.get("supplier") or request.GET.get("supplier")

    product_ids = [int(x) for x in selected_products if x.isdigit()]
    products = Product.objects.filter(id__in=product_ids).select_related("category")

    ReceiptItemFormSetDynamic = inlineformset_factory(
        Receipt,
        ReceiptItem,
        form=ReceiptItemForm,
        extra=max(len(products) - 1, 0),
        min_num=1,
        validate_min=True,
        can_delete=True,
    )

    if request.method == "POST":
        post_data = request.POST.copy()
        if not post_data.get("supplier") and supplier_id:
            post_data["supplier"] = supplier_id

        receipt = Receipt()
        form = ReceiptForm(post_data, instance=receipt)
        formset = ReceiptItemFormSetDynamic(post_data, instance=receipt)
        valid_header = form.is_valid()
        valid_items = formset.is_valid()
        if valid_header and valid_items:
            receipt = form.save()
            formset.save()

            if request.user.has_perm("inventory.change_receipt"):
                try:
                    process_receipt_post(receipt)
                    messages.success(request, f"Приход №{receipt.number} успешно создан и проведен!")
                except InventoryError as e:
                    messages.warning(request, f"Приход сохранен как черновик, но провести не удалось: {e}")
            else:
                messages.success(request, f"Приход №{receipt.number} сохранён как черновик.")

            return redirect(_document_detail_url(request, "receipt_detail", receipt.pk))
    else:
        initial_data = {"warehouse": warehouse}
        if supplier_id:
            initial_data["supplier"] = supplier_id

        form = ReceiptForm(initial=initial_data)
        initial = [
            {"product": p, "quantity": 1, "cost_price": p.cost_price, "sale_price": p.sale_price} for p in products
        ]
        receipt = Receipt(warehouse=warehouse)
        formset = ReceiptItemFormSetDynamic(instance=receipt, initial=initial)

    return render(
        request, "inventory/receipt_create.html", {"form": form, "formset": formset, "supplier_id": supplier_id}
    )


@login_required
@permission_required("inventory.add_sale", raise_exception=True)
@_atomic_post
def sale_create(request):
    warehouse = select_warehouse(request.GET.get("warehouse", ""))
    if not warehouse:
        messages.error(request, "Нет склада.")
        return redirect("stock_management")

    selected_products = request.POST.getlist("products") or request.GET.getlist("products")
    customer_id = request.POST.get("customer") or request.GET.get("customer")

    product_ids = [int(x) for x in selected_products if x.isdigit()]
    products = Product.objects.filter(id__in=product_ids).select_related("category")

    SaleItemFormSetDynamic = inlineformset_factory(
        Sale,
        SaleItem,
        form=SaleItemForm,
        extra=max(len(products) - 1, 0),
        min_num=1,
        validate_min=True,
        can_delete=True,
    )

    if request.method == "POST":
        post_data = request.POST.copy()
        if not post_data.get("customer") and customer_id:
            post_data["customer"] = customer_id

        form = SaleForm(post_data)
        sale = Sale()
        formset = SaleItemFormSetDynamic(request.POST, instance=sale)

        valid_header = form.is_valid()
        valid_items = formset.is_valid()
        warehouse = form.cleaned_data.get("warehouse") or warehouse
        if valid_header and valid_items:
            submitted_product_ids = []
            for item_form in formset:
                if item_form.cleaned_data and not item_form.cleaned_data.get("DELETE"):
                    product = item_form.cleaned_data.get("product")
                    if product:
                        submitted_product_ids.append(product.id)

            products_with_balances = Product.objects.with_balances(warehouse.id).filter(id__in=submitted_product_ids)
            balances_dict = {p.id: getattr(p, "balance", 0) for p in products_with_balances}

            stock_error = False
            for item_form in formset:
                if not item_form.cleaned_data or item_form.cleaned_data.get("DELETE"):
                    continue

                product = item_form.cleaned_data.get("product")
                quantity = item_form.cleaned_data.get("quantity")
                if not product or not quantity:
                    continue

                current_stock = balances_dict.get(product.id, 0)

                if quantity > current_stock:
                    messages.error(
                        request,
                        f"Недостаточно товара: {product.name}. Доступно: {current_stock}, запрошено: {quantity}.",
                    )
                    stock_error = True

            if not stock_error:
                sale = form.save()
                formset.instance = sale
                items = formset.save(commit=False)
                for item in items:
                    item.sale = sale
                    item.cost_price = item.product.cost_price
                    item.save()
                for obj in formset.deleted_objects:
                    obj.delete()

                if request.user.has_perm("inventory.change_sale"):
                    try:
                        process_sale_post(sale)
                        messages.success(request, f"Продажа №{sale.number} успешно создана и проведена!")
                    except InventoryError as e:
                        messages.warning(request, f"Продажа создана, но не проведена: {e}")
                else:
                    messages.success(request, f"Продажа №{sale.number} сохранена как черновик.")

                return redirect(_document_detail_url(request, "sale_detail", sale.pk))
    else:
        initial_data = {"warehouse": warehouse}
        if customer_id:
            initial_data["customer"] = customer_id

        form = SaleForm(initial=initial_data)
        initial = [{"product": p, "quantity": 1, "sale_price": p.sale_price} for p in products]
        sale = Sale()
        formset = SaleItemFormSetDynamic(instance=sale, initial=initial)

    return render(
        request,
        "inventory/sale_create.html",
        {
            "form": form,
            "formset": formset,
            "customer_id": customer_id,
            "warehouse_balances": _sale_form_balances(formset, warehouse),
        },
    )


@login_required
@permission_required("inventory.change_sale", raise_exception=True)
@_atomic_post
def sale_edit(request, pk):
    sales = Sale.objects.select_for_update() if request.method == "POST" else Sale.objects.all()
    sale = get_object_or_404(sales, pk=pk)

    if sale.posted:
        messages.error(request, "Нельзя редактировать проведенный документ. Сначала отмените проведение.")
        return redirect(_document_detail_url(request, "sale_detail", pk))

    header = _picker_header(request, "customer")
    warehouse = select_warehouse(str(header["warehouse"])) if "warehouse" in header else sale.warehouse
    additional_products = _additional_products(request, sale)
    initial = [{"product": p, "quantity": 1, "sale_price": p.sale_price} for p in additional_products]
    SaleItemFormSetDynamic = inlineformset_factory(
        Sale,
        SaleItem,
        form=SaleItemForm,
        extra=max(len(initial) - (not sale.items.exists()), 0),
        can_delete=True,
        min_num=1,
        validate_min=True,
    )

    if request.method == "POST":
        form = SaleForm(request.POST, instance=sale)
        formset = SaleItemFormSetDynamic(request.POST, instance=sale)

        if form.is_valid() and formset.is_valid():
            sale = form.save()
            items = formset.save(commit=False)
            for item in items:
                if not item.cost_price or item.cost_price == 0:
                    item.cost_price = item.product.cost_price
                item.save()
            for obj in formset.deleted_objects:
                obj.delete()
            messages.success(request, f"Продажа №{sale.number} успешно обновлена.")
            return redirect(_document_detail_url(request, "sale_detail", pk))
        else:
            messages.error(request, "Ошибка сохранения! Проверьте данные.")
    else:
        form = SaleForm(instance=sale, initial=header)
        formset = SaleItemFormSetDynamic(instance=sale, initial=initial)

    return render(
        request,
        "inventory/sale_create.html",
        {
            "form": form,
            "formset": formset,
            "is_edit": True,
            "sale": sale,
            "back_url": _document_return_url(request),
            "warehouse_balances": _sale_form_balances(
                formset, getattr(form, "cleaned_data", {}).get("warehouse") or warehouse
            ),
            "detail_url": _document_detail_url(request, "sale_detail", pk),
        },
    )


@login_required
@permission_required("inventory.change_receipt", raise_exception=True)
@_atomic_post
def receipt_edit(request, pk):
    receipts = Receipt.objects.select_for_update() if request.method == "POST" else Receipt.objects.all()
    receipt = get_object_or_404(receipts, pk=pk)

    if receipt.posted:
        messages.error(request, "Нельзя редактировать проведенный документ. Сначала отмените проведение.")
        return redirect(_document_detail_url(request, "receipt_detail", pk))

    additional_products = _additional_products(request, receipt)
    initial = [
        {"product": p, "quantity": 1, "cost_price": p.cost_price, "sale_price": p.sale_price}
        for p in additional_products
    ]
    ReceiptItemFormSetDynamic = inlineformset_factory(
        Receipt,
        ReceiptItem,
        form=ReceiptItemForm,
        extra=max(len(initial) - (not receipt.items.exists()), 0),
        can_delete=True,
        min_num=1,
        validate_min=True,
    )

    if request.method == "POST":
        form = ReceiptForm(request.POST, instance=receipt)
        formset = ReceiptItemFormSetDynamic(request.POST, instance=receipt)

        if form.is_valid() and formset.is_valid():
            receipt = form.save()
            formset.save()
            messages.success(request, f"Приход №{receipt.number} успешно обновлен.")
            return redirect(_document_detail_url(request, "receipt_detail", pk))
        else:
            messages.error(request, "Ошибка сохранения! Проверьте данные.")
    else:
        form = ReceiptForm(instance=receipt, initial=_picker_header(request, "supplier"))
        formset = ReceiptItemFormSetDynamic(instance=receipt, initial=initial)

    return render(
        request,
        "inventory/receipt_create.html",
        {
            "form": form,
            "formset": formset,
            "is_edit": True,
            "receipt": receipt,
            "back_url": _document_return_url(request),
            "detail_url": _document_detail_url(request, "receipt_detail", pk),
        },
    )


@login_required
@require_POST
@permission_required("inventory.change_sale", raise_exception=True)
def sale_post(request, pk):
    sale = get_object_or_404(Sale, pk=pk)
    try:
        process_sale_post(sale)
        messages.success(request, "Продажа проведена")
    except (ValidationError, ValueError) as e:
        error_msg = ", ".join(e.messages) if hasattr(e, "messages") else str(e)
        messages.error(request, error_msg)
    except Exception as e:
        messages.error(request, f"Ошибка при проведении: {str(e)}")
    return redirect(_document_detail_url(request, "sale_detail", pk))


@login_required
@permission_required("inventory.view_sale", raise_exception=True)
def sale_detail(request, pk):
    sale = get_object_or_404(Sale, pk=pk)
    return render(request, "inventory/sale_detail.html", {"sale": sale, "back_url": _document_return_url(request)})


@login_required
@require_POST
@permission_required("inventory.change_sale", raise_exception=True)
def sale_unpost(request, pk):
    sale = get_object_or_404(Sale, pk=pk)
    try:
        process_sale_unpost(sale)
    except Exception as e:
        messages.error(request, f"Ошибка отмены: {str(e)}")
    return redirect(_document_detail_url(request, "sale_detail", pk))


@login_required
@require_POST
@permission_required("inventory.change_receipt", raise_exception=True)
def receipt_post(request, pk):
    receipt = get_object_or_404(Receipt, pk=pk)
    try:
        process_receipt_post(receipt)
        messages.success(request, "Приход проведен")
    except Exception as e:
        messages.error(request, str(e))
    return redirect(_document_detail_url(request, "receipt_detail", pk))


@login_required
@permission_required("inventory.view_receipt", raise_exception=True)
def receipt_detail(request, pk):
    receipt = get_object_or_404(Receipt, pk=pk)
    return render(
        request, "inventory/receipt_detail.html", {"receipt": receipt, "back_url": _document_return_url(request)}
    )


@login_required
@require_POST
@permission_required("inventory.change_receipt", raise_exception=True)
def receipt_unpost(request, pk):
    receipt = get_object_or_404(Receipt, pk=pk)
    try:
        process_receipt_unpost(receipt)
        messages.success(request, f"Проведение прихода №{receipt.number} отменено.")
    except Exception as e:
        messages.error(request, f"Ошибка отмены: {str(e)}")
    return redirect(_document_detail_url(request, "receipt_detail", pk))
