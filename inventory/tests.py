from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from inventory.exceptions import DocumentAlreadyPostedError, EmptyDocumentError, InsufficientStockError
from inventory.models import (
    Category,
    Customer,
    Product,
    Receipt,
    ReceiptItem,
    Sale,
    SaleItem,
    StockAllocation,
    StockLot,
    Supplier,
    Transaction,
    Warehouse,
)
from inventory.services import (
    import_products_from_excel,
    process_receipt_post,
    process_receipt_unpost,
    process_sale_post,
    process_sale_unpost,
)
from inventory.views.analytics import _sales_periods


class StockBalanceTestCase(TestCase):
    def setUp(self):
        # Подготавливаем чистые данные для теста
        self.warehouse = Warehouse.objects.create(name="Основной склад")

        self.supplier = Supplier.objects.create(company_name="Поставщик ООО")
        self.customer = Customer.objects.create(first_name="Иван", last_name="Иванов")

        self.product = Product.objects.create(name="Ceramide repair cream 50 мл")

    def test_stock_balances_after_receipt_and_sale(self):
        # 1. СОЗДАЕМ ПРИХОД НА 10 ШТУК
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(receipt=receipt, product=self.product, quantity=10, cost_price=1000, sale_price=1500)

        # 2. ПРОВЕРЯЕМ ДО ПРОВЕДЕНИЯ (должен быть 0)
        balance_before = self.product.get_balance(self.warehouse)
        self.assertEqual(balance_before, 0, "Остаток до проведения прихода должен быть 0")

        # 3. ПРОВОДИМ ПРИХОД
        process_receipt_post(receipt)

        # Выводим транзакции для отладки
        transactions = list(Transaction.objects.values("type", "quantity", "warehouse__name"))
        print(f"\n--- ТРАНЗАКЦИИ ПОСЛЕ ПРИХОДА ---\n{transactions}")

        # 4. ПРОВЕРЯЕМ ОСТАТОК ПОСЛЕ ПРОВЕДЕНИЯ (должен стать 10)
        balance_after = self.product.get_balance(self.warehouse)
        self.assertEqual(
            balance_after,
            10,
            f"Ошибка! Остаток не 10. Метод расчета вернул: {balance_after}. Посмотрите транзакции выше.",
        )

        # 5. СОЗДАЕМ И ПРОВОДИМ ПРОДАЖУ НА 1 ШТУКУ
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=1500)
        process_sale_post(sale)

        # 6. ПРОВЕРЯЕМ ФИНАЛЬНЫЙ ОСТАТОК (должен стать 9)
        balance_final = self.product.get_balance(self.warehouse)
        self.assertEqual(balance_final, 9, "Остаток после продажи 1 шт должен стать 9")


class InventoryServicesTests(TestCase):
    def setUp(self):
        """Создаем базовые данные для всех тестов (склад, клиенты, товары)"""
        self.warehouse = Warehouse.objects.create(name="Основной склад")

        self.supplier = Supplier.objects.create(company_name="ООО Ромашка", inn="1234567890")
        self.customer = Customer.objects.create(first_name="Иван", last_name="Иванов")

        self.category = Category.objects.create(name="Напитки")

        self.product = Product.objects.create(
            name="Сок Яблочный",
            category=self.category,
            supplier=self.supplier,
            cost_price=Decimal("50.00"),
            sale_price=Decimal("100.00"),
        )

    # ==========================
    # ТЕСТЫ ПРИХОДА (RECEIPT)
    # ==========================

    def test_receipt_post_success(self):
        """Успешное проведение прихода: создаются транзакции, обновляются цены, растет остаток."""
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(
            receipt=receipt,
            product=self.product,
            quantity=10,
            cost_price=Decimal("60.00"),
            sale_price=Decimal("120.00"),
        )

        process_receipt_post(receipt)

        # Проверяем статус документа
        receipt.refresh_from_db()
        self.assertTrue(receipt.posted)

        # Проверяем, что появилась 1 транзакция IN
        tx_count = Transaction.objects.filter(receipt=receipt, type="IN").count()
        self.assertEqual(tx_count, 1)

        # Проверяем, что остаток стал 10
        self.assertEqual(self.product.get_balance(self.warehouse), 10)

        # Проверяем, что цены товара обновились из прихода
        self.product.refresh_from_db()
        self.assertEqual(self.product.cost_price, Decimal("60.00"))
        self.assertEqual(self.product.sale_price, Decimal("120.00"))

    def test_receipt_double_post_error(self):
        """Защита от двойного проведения прихода."""
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(
            receipt=receipt,
            product=self.product,
            quantity=10,
            cost_price=Decimal("50.00"),
            sale_price=Decimal("100.00"),
        )

        # Первое проведение
        process_receipt_post(receipt)

        # Второе проведение должно выбросить ошибку
        with self.assertRaises(DocumentAlreadyPostedError):
            process_receipt_post(receipt)

    def test_receipt_unpost(self):
        """Отмена проведения прихода: транзакции удаляются, остаток падает."""
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(
            receipt=receipt,
            product=self.product,
            quantity=10,
            cost_price=Decimal("50.00"),
            sale_price=Decimal("100.00"),
        )
        process_receipt_post(receipt)

        # Отменяем
        process_receipt_unpost(receipt)

        receipt.refresh_from_db()
        self.assertFalse(receipt.posted)
        self.assertEqual(Transaction.objects.filter(receipt=receipt).count(), 0)
        self.assertEqual(self.product.get_balance(self.warehouse), 0)

    # ==========================
    # ТЕСТЫ ПРОДАЖИ (SALE)
    # ==========================

    def test_sale_insufficient_stock(self):
        """Попытка продать товар, которого нет на складе, должна вызывать ошибку."""
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=5, sale_price=Decimal("100.00"))

        # На складе 0 штук, пытаемся продать 5
        with self.assertRaises(InsufficientStockError):
            process_sale_post(sale)

    def test_sale_post_success(self):
        """Успешное проведение продажи (при наличии остатков)."""
        # Сначала делаем приход на 10 штук
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(
            receipt=receipt,
            product=self.product,
            quantity=10,
            cost_price=Decimal("50.00"),
            sale_price=Decimal("100.00"),
        )
        process_receipt_post(receipt)

        # Теперь продаем 3 штуки
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=3, sale_price=Decimal("120.00"))
        process_sale_post(sale)

        sale.refresh_from_db()
        self.assertTrue(sale.posted)

        # Остаток должен стать 10 - 3 = 7
        self.assertEqual(self.product.get_balance(self.warehouse), 7)

    def test_sale_multiple_same_products(self):
        """Проверка агрегации: если один и тот же товар добавлен в продажу двумя строками."""
        # Приходуем 10 штук
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(
            receipt=receipt,
            product=self.product,
            quantity=10,
            cost_price=Decimal("50.00"),
            sale_price=Decimal("100.00"),
        )
        process_receipt_post(receipt)

        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        # Строка 1: продаем 4 штуки
        SaleItem.objects.create(sale=sale, product=self.product, quantity=4, sale_price=Decimal("100.00"))
        # Строка 2: продаем еще 7 штук (итого 11)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=7, sale_price=Decimal("100.00"))

        # Должна вылететь ошибка нехватки (нужно 11, а на складе 10),
        # это доказывает, что наша группировка работает!
        with self.assertRaises(InsufficientStockError):
            process_sale_post(sale)


class FIFOStockTests(TestCase):
    def setUp(self):
        self.warehouse = Warehouse.objects.create(name="FIFO")
        self.product = Product.objects.create(name="FIFO product")

    def receive(self, quantity, price, delivery="0", warehouse=None):
        receipt = Receipt.objects.create(warehouse=warehouse or self.warehouse, delivery_cost=Decimal(delivery))
        ReceiptItem.objects.create(
            receipt=receipt, product=self.product, quantity=quantity, cost_price=Decimal(price), sale_price=30
        )
        process_receipt_post(receipt)
        return receipt

    def test_sale_consumes_oldest_lots_and_restores_them_on_unpost(self):
        self.receive(10, "1", warehouse=Warehouse.objects.create(name="Other"))
        first = self.receive(3, "10", delivery="0.02")
        second = self.receive(2, "20")
        sale = Sale.objects.create(warehouse=self.warehouse, delivery_expense=2)
        lines = [SaleItem.objects.create(sale=sale, product=self.product, quantity=2, sale_price=30) for _ in range(2)]

        process_sale_post(sale)

        costs = list(sale.items.order_by("pk").values_list("fifo_cost", flat=True))
        self.assertEqual(costs, [Decimal("20.01"), Decimal("30.01")])
        self.assertEqual(sale.net_profit, Decimal("67.98"))
        self.assertEqual(StockAllocation.objects.filter(sale_item__in=lines).count(), 3)
        self.assertEqual(self.product.get_balance(self.warehouse), 1)
        stock = Product.objects.with_balances(self.warehouse.pk).get(pk=self.product.pk)
        self.assertEqual(stock.stock_cost, Decimal("20.00"))
        with self.assertRaises(ValueError):
            process_receipt_unpost(first)

        process_sale_unpost(sale)

        self.assertFalse(StockAllocation.objects.filter(sale_item__in=lines).exists())
        self.assertEqual(self.product.get_balance(self.warehouse), 5)
        self.assertEqual(
            list(
                StockLot.objects.filter(balance__warehouse=self.warehouse)
                .order_by("pk")
                .values_list("remaining_cost", flat=True)
            ),
            [Decimal("30.02"), Decimal("40.00")],
        )
        process_receipt_unpost(second)
        self.assertEqual(self.product.get_balance(self.warehouse), 3)

    def test_legacy_sale_keeps_saved_cost_and_returns_stock_at_that_cost(self):
        sale = Sale.objects.create(warehouse=self.warehouse, delivery_expense=1, posted=True)
        item = SaleItem.objects.create(sale=sale, product=self.product, quantity=2, sale_price=30, cost_price=8)
        self.assertEqual(item.total_cost, Decimal("16"))
        self.assertEqual(sale.net_profit, Decimal("43"))

        process_sale_unpost(sale)

        restored = StockLot.objects.get(balance__warehouse=self.warehouse)
        self.assertEqual(restored.remaining_quantity, 2)
        self.assertEqual(restored.remaining_cost, Decimal("16"))
        self.assertEqual(self.product.get_balance(self.warehouse), 2)


class InventoryWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.operator = User.objects.create_user(username="operator")
        cls.operator.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="inventory",
                codename__in=[
                    "add_sale",
                    "change_sale",
                    "delete_sale",
                    "add_receipt",
                    "change_receipt",
                    "delete_receipt",
                ],
            )
        )
        cls.reader = User.objects.create_user(username="reader")
        cls.warehouse = Warehouse.objects.create(name="First warehouse")
        cls.other_warehouse = Warehouse.objects.create(name="Second warehouse")
        cls.supplier = Supplier.objects.create(company_name="Supplier")
        cls.customer = Customer.objects.create(first_name="Customer")
        cls.product = Product.objects.create(name="Product")

    def setUp(self):
        self.client.force_login(self.operator)

    def _receipt(self, warehouse=None):
        receipt = Receipt.objects.create(warehouse=warehouse or self.warehouse, supplier=self.supplier)
        ReceiptItem.objects.create(receipt=receipt, product=self.product, quantity=5, cost_price=10, sale_price=20)
        return receipt

    def test_document_changes_require_post_csrf_and_permission(self):
        receipt = self._receipt()
        sale = Sale.objects.create(warehouse=self.warehouse)
        for route, pk in (
            ("receipt_post", receipt.pk),
            ("receipt_unpost", receipt.pk),
            ("receipt_delete", receipt.pk),
            ("sale_post", sale.pk),
            ("sale_unpost", sale.pk),
            ("sale_delete", sale.pk),
        ):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(reverse(route, args=[pk])).status_code, 405)
        self.assertFalse(Receipt.objects.get(pk=receipt.pk).posted)
        self.assertTrue(Sale.objects.filter(pk=sale.pk).exists())

        guarded = Client(enforce_csrf_checks=True)
        guarded.force_login(self.operator)
        post_url = reverse("receipt_post", args=[receipt.pk])
        self.assertEqual(guarded.post(post_url).status_code, 403)
        guarded.get(reverse("receipt_detail", args=[receipt.pk]))
        token = guarded.cookies["csrftoken"].value
        self.assertEqual(guarded.post(post_url, HTTP_X_CSRFTOKEN=token).status_code, 302)
        self.assertTrue(Receipt.objects.get(pk=receipt.pk).posted)

        self.client.force_login(self.reader)
        self.assertEqual(self.client.post(reverse("sale_delete", args=[sale.pk])).status_code, 403)
        self.assertEqual(self.client.post(f"/api/sales/{sale.pk}/post/").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/sales/{sale.pk}/").status_code, 403)

    def test_draft_delete_redirects_to_allowed_report(self):
        draft = Sale.objects.create(warehouse=self.warehouse)
        report = reverse("movement_report") + "?status=draft"
        url = reverse("sale_delete", args=[draft.pk]) + "?return_to=" + report
        response = self.client.post(url, HTTP_REFERER="https://example.invalid/")
        self.assertEqual(response.url, report)
        self.assertFalse(Sale.objects.filter(pk=draft.pk).exists())

    def test_posted_api_documents_return_current_state_and_cannot_be_changed(self):
        receipt = self._receipt()
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=20)
        for collection, document in (("receipts", receipt), ("sales", sale)):
            with self.subTest(collection=collection):
                url = f"/api/{collection}/{document.pk}/"
                posted = self.client.post(url + "post/")
                self.assertEqual(posted.status_code, 200)
                self.assertIs(posted.json()["posted"], True)
                change = self.client.patch(url, {"warehouse": self.other_warehouse.pk}, content_type="application/json")
                self.assertEqual(change.status_code, 409)
                self.assertEqual(self.client.delete(url).status_code, 409)
                document.refresh_from_db()
                self.assertEqual(document.warehouse_id, self.warehouse.pk)
        self.assertEqual(self.product.get_balance(self.warehouse), 4)

    def test_api_can_replace_draft_items_and_rejects_empty_items(self):
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=20)
        url = f"/api/sales/{sale.pk}/"
        for invalid_rows in ([], [{"quantity": 3}]):
            response = self.client.patch(url, {"items": invalid_rows}, content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(sale.items.get().quantity, 1)
        response = self.client.patch(
            url,
            {"items": [{"product": self.product.pk, "quantity": 3, "sale_price": "20.00"}]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"][0]["quantity"], 3)
        self.assertEqual(sale.items.get().quantity, 3)

    def test_invalid_receipt_keeps_form_errors_without_saving_empty_draft(self):
        data = {
            "date": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "supplier": self.supplier.pk,
            "warehouse": self.warehouse.pk,
            "delivery_cost": "0",
            "items-TOTAL_FORMS": 1,
            "items-INITIAL_FORMS": 0,
            "items-0-product": self.product.pk,
            "items-0-quantity": 1,
            "items-0-cost_price": "10.00",
            "items-0-sale_price": "20.00",
        }
        url = reverse("receipt_create")
        invalid_header = self.client.post(url, {**data, "warehouse": ""})
        self.assertEqual(invalid_header.status_code, 200)
        self.assertIn("warehouse", invalid_header.context["form"].errors)
        invalid_items = self.client.post(url, {**data, "items-0-cost_price": ""})
        self.assertEqual(invalid_items.status_code, 200)
        self.assertIn("cost_price", invalid_items.context["formset"].forms[0].errors)
        self.assertFalse(Receipt.objects.exists())

        valid = self.client.post(url, data)
        self.assertEqual(valid.status_code, 302)
        saved = Receipt.objects.get()
        self.assertTrue(saved.posted)
        self.assertEqual(saved.items.count(), 1)

        creator = get_user_model().objects.create_user(username="creator")
        creator.user_permissions.add(
            Permission.objects.get(content_type__app_label="inventory", codename="add_receipt")
        )
        self.client.force_login(creator)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertFalse(Receipt.objects.latest("pk").posted)
        self.assertEqual(self.product.get_balance(self.warehouse), 1)

    def test_empty_documents_are_rejected_before_posting(self):
        receipt = Receipt.objects.create(warehouse=self.warehouse, supplier=self.supplier)
        sale = Sale.objects.create(warehouse=self.warehouse)
        for document, post in ((receipt, process_receipt_post), (sale, process_sale_post)):
            with self.assertRaises(EmptyDocumentError):
                post(document)
        self.assertFalse(Receipt.objects.get(pk=receipt.pk).posted)
        self.assertFalse(Sale.objects.get(pk=sale.pk).posted)
        self.assertFalse(Transaction.objects.exists())

    def test_sale_and_picker_use_the_selected_warehouse_balance(self):
        process_receipt_post(self._receipt(self.other_warehouse))
        picker_url = reverse("product_picker") + f"?target=sale&warehouse={self.other_warehouse.pk}"
        picker = self.client.get(picker_url)
        self.assertEqual(picker.context["products"].get(pk=self.product.pk).balance, 5)
        picked = self.client.post(picker_url, {"selection_complete": "1", "products": [self.product.pk]})
        self.assertEqual(picked.status_code, 302)
        self.assertIn(f"warehouse={self.other_warehouse.pk}", picked.url)
        draft = self.client.get(picked.url)
        self.assertEqual(draft.context["form"]["warehouse"].value(), self.other_warehouse.pk)
        self.assertEqual(draft.context["formset"].forms[0].initial["balance"], 5)

        response = self.client.post(
            reverse("sale_create"),
            {
                "date": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
                "warehouse": self.other_warehouse.pk,
                "customer": self.customer.pk,
                "delivery_expense": "0",
                "items-TOTAL_FORMS": 1,
                "items-INITIAL_FORMS": 0,
                "items-0-product": self.product.pk,
                "items-0-quantity": 2,
                "items-0-sale_price": "20.00",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Sale.objects.get().posted)
        self.assertEqual(self.product.get_balance(self.other_warehouse), 3)
        self.assertEqual(self.product.get_balance(self.warehouse), 0)

    def test_stock_display_uses_fifo_balance_even_if_legacy_journal_differs(self):
        receipt = self._receipt()
        process_receipt_post(receipt)
        Transaction.objects.filter(receipt=receipt).update(quantity=7)
        result = Product.objects.with_balances(self.warehouse.pk).get(pk=self.product.pk)
        self.assertEqual(result.balance, 5)
        self.assertEqual(result.stock_cost, Decimal("50"))

    def test_dashboard_revenue_matches_check_and_profit_subtracts_delivery_once(self):
        receipt = self._receipt()
        process_receipt_post(receipt)
        now = timezone.now()
        sale = Sale.objects.create(warehouse=self.warehouse, date=now - timedelta(minutes=1), delivery_expense=8)
        for price in (20, 30):
            SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=price)
        process_sale_post(sale)
        month = _sales_periods(now)[0]["points"]
        self.assertEqual(sum(point["revenue"] for point in month), sale.calculated_total)
        self.assertEqual(sum(point["profit"] for point in month), sale.net_profit)


class ExcelImportTests(TestCase):
    def test_import_assigns_distinct_codes_and_keeps_sequence_in_sync(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(("Наименование", "Закупочная цена", "Цена продажи"))
        sheet.append(("First product", 10, 25))
        sheet.append(("Second product", 20, 40))
        source = BytesIO()
        workbook.save(source)
        source.seek(0)

        self.assertEqual(import_products_from_excel(source), (2, 0))
        self.assertEqual(list(Product.objects.order_by("pk").values_list("internal_code", flat=True)), ["0001", "0002"])
        self.assertEqual(Product.objects.create(name="Third product").internal_code, "0003")
