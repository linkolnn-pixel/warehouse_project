from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.db.models import DecimalField, F, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from inventory.forms import CustomerForm, SupplierForm
from inventory.models import Customer, Sale, Supplier
from inventory.navigation import return_destination, url_with_return, with_query_parameter


@login_required
@permission_required("inventory.add_supplier", raise_exception=True)
def supplier_create(request):
    next_name = request.GET.get("next", "products_catalog")
    selected_products = request.GET.getlist("products")
    return_url = request.GET.get("return_url")

    if request.method == "POST":
        form = SupplierForm(request.POST)
        if form.is_valid():
            supplier = form.save(commit=False)
            try:
                supplier.save()
                messages.success(request, f"Поставщик «{supplier.company_name}» создан.")

                product_form_url = return_destination(request, "", "product_create")
                if next_name == "product_create" and product_form_url:
                    return redirect(with_query_parameter(product_form_url, "supplier", supplier.pk))
                url = reverse(next_name)

                params = [f"supplier={supplier.pk}"]

                for pid in selected_products:
                    params.append(f"products={pid}")

                if return_url:
                    params.append(f"return_url={return_url}")
                if params:
                    url += "?" + "&".join(params)

                return redirect(url)
            except IntegrityError:
                messages.error(request, "Такой поставщик уже существует.")
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"Ошибка [{field}]: {error}")
    else:
        form = SupplierForm()

    cancel_url = return_destination(
        request, reverse("products_catalog"), "products_catalog", "product_create", "receipt_create"
    )
    return render(request, "inventory/supplier_form.html", {"form": form, "cancel_url": cancel_url})


@login_required
@permission_required("inventory.add_customer", raise_exception=True)
def customer_create(request):
    next_name = request.GET.get("next", "sale_create")
    selected_products = request.GET.getlist("products")
    if request.method == "POST":
        form = CustomerForm(request.POST)
        if form.is_valid():
            customer = form.save(commit=False)
            try:
                customer.save()
                messages.success(
                    request,
                    f"Клиент «{customer.last_name} {customer.first_name}» создан.",
                )
                # Собираем все нужные параметры в словарь/список
                query_kwargs = [("customer", customer.pk)]
                for product_id in selected_products:
                    query_kwargs.append(("products", product_id))

                # Формируем URL
                url = reverse(next_name)
                if query_kwargs:
                    # urlencode сам правильно склеит всё через & и закодирует спецсимволы
                    url += "?" + urlencode(query_kwargs)
                return redirect(url)
            except IntegrityError:
                messages.error(request, "Такой клиент уже существует.")
    else:
        form = CustomerForm()
    cancel_url = return_destination(
        request,
        reverse("sale_create" if next_name == "sale_create" else "customers_list"),
        "customers_list",
        "sale_create",
    )
    return render(request, "inventory/customer_form.html", {"form": form, "cancel_url": cancel_url})


@login_required
def customers_list(request):
    customers = Customer.objects.order_by("last_name", "first_name")
    return render(request, "inventory/customers.html", {"customers": customers})


@login_required
def customer_detail(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    back_url = return_destination(request, reverse("customers_list"), "customers_list", "sale_detail")

    # Обработка сохранения данных из модального окна
    if request.method == "POST":
        if not request.user.has_perm("inventory.change_customer"):
            raise PermissionDenied
        customer.first_name = request.POST.get("first_name", customer.first_name)
        customer.last_name = request.POST.get("last_name", customer.last_name)
        customer.phone = request.POST.get("phone", customer.phone)
        customer.save()

        messages.success(request, "Данные клиента успешно обновлены.")
        return redirect(url_with_return(reverse("customer_detail", kwargs={"pk": pk}), back_url))

    # Подсчет статистики и истории продаж
    sales = (
        Sale.objects.filter(customer=customer)
        .annotate(
            annotated_total=Coalesce(
                Sum(
                    F("items__quantity") * F("items__sale_price"),
                    output_field=DecimalField(),
                ),
                Decimal("0.00"),
            )
        )
        .order_by("-date", "-id")
    )

    total_sales = sales.aggregate(total=Coalesce(Sum("annotated_total"), Decimal("0.00")))["total"]
    total_profit = sum(sale.net_profit for sale in sales) if sales else 0

    sales_count = sales.count()

    return render(
        request,
        "inventory/customer_detail.html",
        {
            "customer": customer,
            "sales": sales,
            "sales_count": sales_count,
            "total_sales": total_sales,
            "total_profit": total_profit,
            "back_url": back_url,
        },
    )


@login_required
@require_POST
@permission_required("inventory.add_supplier", raise_exception=True)
def api_supplier_create(request):
    company_name = request.POST.get("company_name")
    inn = request.POST.get("inn", "")

    if not company_name:
        return JsonResponse({"error": "Введите название компании"}, status=400)

    obj = Supplier.objects.create(company_name=company_name, inn=inn)
    return JsonResponse({"id": obj.id, "name": obj.company_name})


@login_required
@require_POST
@permission_required("inventory.add_customer", raise_exception=True)
def api_customer_create(request):
    first_name = request.POST.get("first_name", "").strip()
    last_name = request.POST.get("last_name", "").strip()
    phone = request.POST.get("phone", "").strip()

    if not first_name:
        return JsonResponse({"error": "Имя обязательно"}, status=400)

    try:
        # Если телефон пустой, передаем None, чтобы не нарушать уникальность
        obj = Customer.objects.create(first_name=first_name, last_name=last_name, phone=phone if phone else None)
        return JsonResponse({"id": obj.id, "name": f"{last_name} {first_name}".strip()})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=400)
