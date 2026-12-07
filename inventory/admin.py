from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.core import signing
from django.db import OperationalError, transaction
from django.db.models import Sum
from django.template.response import TemplateResponse

from .exceptions import InventoryError
from .models import Category, Customer, Product, Sale, SaleItem, StockBalance, Supplier, Transaction, Warehouse
from .services import process_sale_post, process_sale_unpost, recalculate_fifo_cost


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ("name", "address")
    search_fields = ("name",)


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("company_name", "inn", "is_deleted")
    list_filter = ("is_deleted",)
    search_fields = ("company_name", "inn")


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("first_name", "last_name", "phone", "is_deleted")
    list_filter = ("is_deleted",)
    search_fields = ("first_name", "last_name", "phone")

    class Media:
        js = (
            "https://unpkg.com/imask",
            "inventory/js/admin_phone.js",
        )


@admin.action(permissions=["change"], description="Пересчитать остатки")
@transaction.atomic
def recalculate_stock(modeladmin, request, queryset):
    mismatches = 0
    for product in queryset.select_for_update().order_by("pk"):
        for warehouse in Warehouse.objects.all():
            in_qty = (
                Transaction.objects.filter(product=product, warehouse=warehouse, type="IN").aggregate(Sum("quantity"))[
                    "quantity__sum"
                ]
                or 0
            )

            out_qty = (
                Transaction.objects.filter(product=product, warehouse=warehouse, type="OUT").aggregate(Sum("quantity"))[
                    "quantity__sum"
                ]
                or 0
            )

            quantity = in_qty - out_qty
            balance = StockBalance.objects.select_for_update().filter(product=product, warehouse=warehouse).first()
            lot_quantity = (balance.lots.aggregate(total=Sum("remaining_quantity"))["total"] or 0) if balance else 0
            if max(0, quantity) != lot_quantity:
                mismatches += 1
                continue
            if balance:
                balance.quantity = quantity
                balance.save(update_fields=["quantity"])
            else:
                StockBalance.objects.create(product=product, warehouse=warehouse, quantity=quantity)
    if mismatches:
        modeladmin.message_user(
            request,
            f"Пропущено остатков с расхождением между движениями и партиями FIFO: {mismatches}.",
            level=messages.WARNING,
        )


FIFO_CONFIRMATION_SALT = "inventory.admin.recalculate_fifo"


@admin.action(permissions=["change"], description="Пересчитать себестоимость FIFO")
def recalculate_fifo(modeladmin, request, queryset):
    token = request.POST.get("fifo_confirmation")
    try:
        confirmation = None
        if token is not None:
            signed = signing.loads(token, salt=FIFO_CONFIRMATION_SALT)
            if signed["user"] != request.user.pk:
                raise signing.BadSignature
            confirmation = signed["plan"]
        preview = recalculate_fifo_cost(queryset.order_by().values("pk"), confirmation=confirmation)
    except signing.BadSignature:
        modeladmin.message_user(
            request, "Подтверждение недействительно. Повторите предварительную проверку.", messages.ERROR
        )
        return None
    except InventoryError as exc:
        modeladmin.message_user(request, str(exc), messages.ERROR)
        return None
    except OperationalError:
        modeladmin.message_user(request, "Не удалось получить доступ к остаткам. Повторите проверку.", messages.ERROR)
        return None

    if confirmation is not None:
        modeladmin.message_user(request, f"Пересчёт FIFO выполнен. Изменено партий: {preview.lots}.", messages.SUCCESS)
        return None

    context = {
        **modeladmin.admin_site.each_context(request),
        "title": "Пересчитать себестоимость FIFO",
        "preview": preview,
        "selection": request.POST.getlist(helpers.ACTION_CHECKBOX_NAME),
        "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
        "select_across": request.POST.get("select_across", "0"),
        "return_url": request.get_full_path(),
        "confirmation": signing.dumps(
            {"user": request.user.pk, "plan": preview.fingerprint}, salt=FIFO_CONFIRMATION_SALT
        ),
    }
    return TemplateResponse(request, "admin/inventory/product/recalculate_fifo_confirmation.html", context)


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    actions = [recalculate_stock, recalculate_fifo]
    list_display = (
        "internal_code",
        "sku",
        "name",
        "brand",
        "category",
        "supplier",
        "cost_price",
        "sale_price",
        "quantity_value",
        "measure_unit",
        "is_deleted",
    )
    list_filter = ("category", "brand", "unit", "is_deleted")
    search_fields = ("sku", "name", "brand")
    ordering = ("name",)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        field = form.base_fields.get("internal_code")
        if field is not None:
            field.required = False
        return form


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "parent", "slug")
    list_filter = ("parent",)
    search_fields = ("name",)


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_select_related = ("product", "warehouse", "receipt__supplier", "sale__customer")
    list_display = ("product", "warehouse", "type", "quantity", "date", "get_counterparty")
    list_filter = ("type", "warehouse")
    search_fields = (
        "product__name",
        "receipt__supplier__company_name",
        "sale__customer__first_name",
        "sale__customer__last_name",
    )
    date_hierarchy = "date"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Контрагент")
    def get_counterparty(self, obj):
        if obj.type == "IN" and obj.receipt and obj.receipt.supplier:
            return obj.receipt.supplier.company_name
        elif obj.type == "OUT" and obj.sale and obj.sale.customer:
            return f"{obj.sale.customer.first_name} {obj.sale.customer.last_name}"
        return "-"


class SaleItemInline(admin.TabularInline):
    model = SaleItem
    extra = 0
    autocomplete_fields = ["product"]


@admin.action(permissions=["change"], description="Провести выбранные заказы (списать товар)")
def admin_post_sales(modeladmin, request, queryset):
    success_count = 0
    error_count = 0

    for sale in queryset:
        if sale.posted:
            continue

        try:
            process_sale_post(sale)
            success_count += 1
        except Exception as e:
            modeladmin.message_user(request, f"Ошибка проведения заказа #{sale.number}: {e}", level=messages.ERROR)
            error_count += 1

    if success_count > 0:
        modeladmin.message_user(request, f"Успешно проведено заказов: {success_count}", level=messages.SUCCESS)


@admin.action(permissions=["change"], description="Отменить проведение (вернуть товары)")
def admin_unpost_sales(modeladmin, request, queryset):
    success_count = 0
    for sale in queryset:
        if not sale.posted:
            continue

        try:
            process_sale_unpost(sale)
            success_count += 1
        except Exception as e:
            modeladmin.message_user(request, f"Ошибка отмены заказа #{sale.number}: {e}", level=messages.ERROR)

    if success_count > 0:
        modeladmin.message_user(
            request, f"Успешно отменено проведение для {success_count} заказов.", level=messages.SUCCESS
        )


@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    actions = [admin_post_sales, admin_unpost_sales]
    inlines = [SaleItemInline]

    # Выводим is_online (Заказ с сайта), чтобы сразу видеть источник
    list_display = ("number", "customer", "warehouse", "is_online", "get_total", "get_profit", "posted", "date")
    list_filter = ("posted", "is_online", "warehouse", "date")
    search_fields = ("customer__phone", "customer__last_name", "comment")
    autocomplete_fields = ["customer"]
    readonly_fields = ("posted",)

    def has_change_permission(self, request, obj=None):
        return (obj is None or not obj.posted) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return (obj is None or not obj.posted) and super().has_delete_permission(request, obj)

    @admin.display(description="Сумма")
    def get_total(self, obj):
        return f"{obj.calculated_total} руб."

    @admin.display(description="Прибыль")
    def get_profit(self, obj):
        prefix = "" if obj.posted else "~ "
        return f"{prefix}{obj.net_profit} руб."
