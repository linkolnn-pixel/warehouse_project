from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from inventory.exceptions import (
    DocumentAlreadyPostedError,
    EmptyDocumentError,
    ExcelImportError,
    InsufficientStockError,
    InventoryError,
)
from inventory.models import (
    Category,
    Customer,
    Product,
    Receipt,
    ReceiptItem,
    Sale,
    SaleItem,
    StockAllocation,
    StockBalance,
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
    recalculate_fifo_cost,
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

    def test_legacy_sale_without_confirmed_history_cannot_return_average_cost(self):
        balance = StockBalance.objects.create(product=self.product, warehouse=self.warehouse, quantity=1)
        other_lot = StockLot.objects.create(balance=balance, remaining_quantity=1, remaining_cost=20)
        sale = Sale.objects.create(warehouse=self.warehouse, delivery_expense=1, posted=True)
        item = SaleItem.objects.create(sale=sale, product=self.product, quantity=2, sale_price=30, cost_price=8)
        self.assertEqual(item.total_cost, Decimal("16"))
        self.assertEqual(sale.net_profit, Decimal("43"))

        with self.assertRaisesMessage(InventoryError, "расходится с учётным"):
            process_sale_unpost(sale)

        sale.refresh_from_db()
        self.assertTrue(sale.posted)
        self.assertEqual(sale.net_profit, Decimal("43"))
        self.assertFalse(StockLot.objects.filter(legacy_sale_item=item).exists())
        other_lot.refresh_from_db()
        self.assertEqual(other_lot.remaining_cost, 20)
        self.assertEqual(self.product.get_balance(self.warehouse), 1)

    def test_legacy_sale_before_first_receipt_can_be_canceled_and_reposted(self):
        sale = Sale.objects.create(warehouse=self.warehouse, posted=True)
        item = SaleItem.objects.create(sale=sale, product=self.product, quantity=2, sale_price=30, cost_price=8)
        Transaction.objects.create(
            type="OUT", product=self.product, warehouse=self.warehouse, sale=sale, quantity=2, date=sale.date
        )
        balance = StockBalance.objects.create(product=self.product, warehouse=self.warehouse, quantity=-2)
        receipt = self.receive(3, "10", delivery="0.02")
        self.assertEqual(self.product.get_balance(self.warehouse), 1)
        self.assertEqual(recalculate_fifo_cost([self.product.pk]).lots, 0)

        process_sale_unpost(sale)
        lot = StockLot.objects.get(balance=balance, receipt_item__receipt=receipt)
        self.assertEqual((lot.remaining_quantity, lot.remaining_cost), (3, Decimal("30.02")))
        self.assertEqual(self.product.get_balance(self.warehouse), 3)

        process_sale_post(sale)
        item.refresh_from_db()
        self.assertEqual(item.fifo_cost, Decimal("20.01"))
        self.assertEqual(self.product.get_balance(self.warehouse), 1)

    def test_fifo_can_replay_a_consumed_unpriced_receipt_but_cannot_return_it(self):
        balance = StockBalance.objects.create(product=self.product, warehouse=self.warehouse, quantity=0)
        movement = Transaction.objects.create(type="IN", product=self.product, warehouse=self.warehouse, quantity=1)
        sale = Sale.objects.create(warehouse=self.warehouse, posted=True)
        item = SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=30, cost_price=8)
        Transaction.objects.create(
            type="OUT", product=self.product, warehouse=self.warehouse, sale=sale, quantity=1, date=sale.date
        )
        self.receive(2, "10")
        self.assertEqual(recalculate_fifo_cost([self.product.pk]).lots, 0)

        with self.assertRaisesMessage(InventoryError, f"Движение №{movement.pk}"):
            process_sale_unpost(sale)
        sale.refresh_from_db()
        item.refresh_from_db()
        balance.refresh_from_db()
        self.assertTrue(sale.posted)
        self.assertEqual(item.cost_price, 8)
        self.assertEqual(balance.quantity, 2)

    def _legacy_stock(self):
        receipt = self.receive(3, "10", delivery="0.02")
        balance = StockBalance.objects.get(product=self.product, warehouse=self.warehouse)
        StockLot.objects.get(receipt_item__receipt=receipt).delete()

        old_sale = Sale.objects.create(warehouse=self.warehouse, posted=True)
        SaleItem.objects.create(sale=old_sale, product=self.product, quantity=1, sale_price=30, cost_price=8)
        Transaction.objects.create(
            type="OUT", product=self.product, warehouse=self.warehouse, sale=old_sale, quantity=1, date=old_sale.date
        )

        newer_receipt = self.receive(2, "20")
        newer_sale = Sale.objects.create(warehouse=self.warehouse, posted=True)
        newer_line = SaleItem.objects.create(
            sale=newer_sale, product=self.product, quantity=1, sale_price=30, cost_price=8, fifo_cost=8
        )
        Transaction.objects.create(
            type="OUT",
            product=self.product,
            warehouse=self.warehouse,
            sale=newer_sale,
            quantity=1,
            date=newer_sale.date,
        )
        opening = StockLot.objects.create(balance=balance, remaining_quantity=1, remaining_cost=8)
        StockAllocation.objects.create(lot=opening, sale_item=newer_line, quantity=1, cost=8)
        StockBalance.objects.filter(pk=balance.pk).update(quantity=3)
        return receipt, newer_receipt, old_sale, newer_sale, opening

    def test_recalculate_revalues_remaining_stock_without_changing_posted_sales(self):
        receipt, newer_receipt, old_sale, newer_sale, opening = self._legacy_stock()
        other_warehouse = Warehouse.objects.create(name="Other")
        self.receive(2, "5", warehouse=other_warehouse)
        self.product.refresh_from_db()
        prices = (self.product.cost_price, self.product.sale_price)
        sales_before = list(SaleItem.objects.order_by("pk").values())
        allocations_before = list(StockAllocation.objects.order_by("pk").values())
        movements_before = list(Transaction.objects.order_by("pk").values())

        preview = recalculate_fifo_cost([self.product.pk])
        opening.refresh_from_db()
        self.assertEqual((opening.remaining_quantity, opening.remaining_cost), (1, 8))
        self.assertEqual((preview.balances, preview.lots, preview.old_cost, preview.new_cost), (2, 2, 8, 10))
        recalculate_fifo_cost([self.product.pk], confirmation=preview.fingerprint)
        opening.refresh_from_db()
        self.assertEqual((opening.remaining_quantity, opening.remaining_cost), (0, 0))
        lot = StockLot.objects.get(receipt_item__receipt=receipt)
        self.assertEqual((lot.remaining_quantity, lot.remaining_cost), (1, 10))
        self.assertEqual(self.product.get_balance(self.warehouse), 3)
        self.assertEqual(StockLot.objects.get(balance__warehouse=other_warehouse).remaining_cost, 10)
        self.assertEqual(list(SaleItem.objects.order_by("pk").values()), sales_before)
        self.assertEqual(list(StockAllocation.objects.order_by("pk").values()), allocations_before)
        self.assertEqual(list(Transaction.objects.order_by("pk").values()), movements_before)
        self.assertEqual((old_sale.net_profit, newer_sale.net_profit), (22, 22))
        self.product.refresh_from_db()
        self.assertEqual((self.product.cost_price, self.product.sale_price), prices)

        current = list(StockLot.objects.order_by("pk").values())
        repeat = recalculate_fifo_cost([self.product.pk])
        self.assertEqual(repeat.lots, 0)
        recalculate_fifo_cost([self.product.pk], confirmation=repeat.fingerprint)
        self.assertEqual(list(StockLot.objects.order_by("pk").values()), current)
        self.assertGreater(lot.pk, StockLot.objects.get(receipt_item__receipt=newer_receipt).pk)

        sale = Sale.objects.create(warehouse=self.warehouse)
        line = SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=30)
        process_sale_post(sale)
        self.assertEqual(StockAllocation.objects.get(sale_item=line).lot_id, lot.pk)

    def test_cancel_and_repost_legacy_sale_reuses_receipt_layers(self):
        receipt, _, sale, later_sale, opening = self._legacy_stock()
        Transaction.objects.filter(receipt=receipt).delete()
        line = sale.items.get()
        for _ in range(3):
            process_sale_unpost(sale)
            self.assertEqual(self.product.get_balance(self.warehouse), 4)
            lot = StockLot.objects.get(receipt_item__receipt=receipt)
            self.assertEqual((lot.remaining_quantity, lot.remaining_cost), (2, Decimal("20.01")))
            self.assertFalse(StockAllocation.objects.filter(sale_item=line).exists())
            process_sale_post(sale)
            line.refresh_from_db()
            self.assertEqual(line.fifo_cost, Decimal("10.01"))
            self.assertEqual(StockAllocation.objects.get(sale_item=line).lot_id, lot.pk)
            self.assertEqual(self.product.get_balance(self.warehouse), 3)
            self.assertEqual(StockLot.objects.count(), 3)
            self.assertEqual(later_sale.net_profit, 22)
        opening.refresh_from_db()
        self.assertEqual((opening.remaining_quantity, opening.remaining_cost), (0, 0))

    def test_repost_replaces_saved_fifo_cost_from_an_average_cost_opening_lot(self):
        receipt, _, old_sale, sale, opening = self._legacy_stock()
        line = sale.items.get()
        self.assertEqual(line.fifo_cost, 8)
        self.assertEqual(sale.net_profit, 22)
        self.assertEqual(StockAllocation.objects.get(sale_item=line).lot_id, opening.pk)

        process_sale_unpost(sale)
        process_sale_post(sale)

        line.refresh_from_db()
        self.assertEqual(line.fifo_cost, Decimal("10.01"))
        self.assertEqual(sale.net_profit, Decimal("19.99"))
        self.assertEqual(StockAllocation.objects.get(sale_item=line).lot.receipt_item.receipt_id, receipt.pk)
        self.assertEqual(old_sale.net_profit, 22)

    def test_repost_repairs_preexisting_average_cost_return(self):
        receipt = self.receive(3, "10", delivery="0.02")
        balance = StockBalance.objects.get(product=self.product, warehouse=self.warehouse)
        StockLot.objects.get(receipt_item__receipt=receipt).delete()
        sale = Sale.objects.create(warehouse=self.warehouse)
        line = SaleItem.objects.create(sale=sale, product=self.product, quantity=2, sale_price=30, cost_price=8)
        old_return = StockLot.objects.create(
            balance=balance, remaining_quantity=2, remaining_cost=16, legacy_sale_item=line, legacy_sale_quantity=2
        )
        StockLot.objects.create(balance=balance, remaining_quantity=1, remaining_cost=8)
        process_sale_post(sale)
        line.refresh_from_db()
        old_return.refresh_from_db()
        self.assertEqual(line.fifo_cost, Decimal("20.01"))
        self.assertEqual(StockAllocation.objects.get(sale_item=line).lot.receipt_item.receipt, receipt)
        self.assertEqual(old_return.remaining_quantity, 0)

    def test_fifo_admin_requires_confirmation_and_rejects_a_stale_plan(self):
        _, _, _, _, opening = self._legacy_stock()
        self.client.force_login(get_user_model().objects.create_superuser(username="fifo-admin"))
        url = reverse("admin:inventory_product_changelist")
        action = {"action": "recalculate_fifo", ACTION_CHECKBOX_NAME: str(self.product.pk)}
        preview = self.client.post(url, {**action, "index": "0"})
        self.assertContains(preview, "Подтвердить пересчёт")
        opening.refresh_from_db()
        self.assertEqual(opening.remaining_cost, 8)

        StockLot.objects.filter(pk=opening.pk).update(remaining_cost=9)
        stale = self.client.post(url, {**action, "fifo_confirmation": preview.context["confirmation"]})
        self.assertEqual(stale.status_code, 302)
        self.assertTrue(any("план изменились" in str(message) for message in get_messages(stale.wsgi_request)))
        opening.refresh_from_db()
        self.assertEqual(opening.remaining_cost, 9)

        fresh = self.client.post(url, {**action, "index": "0"})
        applied = self.client.post(url, {**action, "fifo_confirmation": fresh.context["confirmation"]})
        self.assertEqual(applied.status_code, 302)
        opening.refresh_from_db()
        self.assertEqual(opening.remaining_cost, 0)

    def test_recalculate_preserves_all_lots_if_another_balance_has_insufficient_history(self):
        _, _, _, _, opening = self._legacy_stock()
        other_product = Product.objects.create(name="Second FIFO product")
        receipt = Receipt.objects.create(warehouse=self.warehouse)
        ReceiptItem.objects.create(receipt=receipt, product=other_product, quantity=1, cost_price=5)
        process_receipt_post(receipt)
        products = [self.product.pk, other_product.pk]
        preview = recalculate_fifo_cost(products)
        StockBalance.objects.filter(product=other_product).update(quantity=2)
        before = list(StockLot.objects.order_by("pk").values())

        with self.assertRaisesMessage(InventoryError, "расходится с учётным"):
            recalculate_fifo_cost(products, confirmation=preview.fingerprint)

        self.assertEqual(list(StockLot.objects.order_by("pk").values()), before)
        opening.refresh_from_db()
        self.assertEqual(opening.remaining_cost, 8)

    def test_recalculate_includes_stock_issue_without_sale_and_rejects_unknown_purchase_cost(self):
        receipt = self.receive(3, "10", delivery="0.02")
        issue = Transaction.objects.create(type="OUT", product=self.product, warehouse=self.warehouse, quantity=1)
        StockBalance.objects.filter(product=self.product).update(quantity=2)
        preview = recalculate_fifo_cost([self.product.pk])
        recalculate_fifo_cost([self.product.pk], confirmation=preview.fingerprint)
        lot = StockLot.objects.get(receipt_item__receipt=receipt)
        self.assertEqual((lot.remaining_quantity, lot.remaining_cost), (2, Decimal("20.01")))
        self.assertEqual(self.product.get_balance(self.warehouse), 2)
        self.assertTrue(Transaction.objects.filter(pk=issue.pk).exists())

        purchase = Transaction.objects.create(type="IN", product=self.product, warehouse=self.warehouse, quantity=1)
        StockBalance.objects.filter(product=self.product).update(quantity=3)
        with self.assertRaisesMessage(InventoryError, f"Движение №{purchase.pk}"):
            recalculate_fifo_cost([self.product.pk])

    def test_canceling_an_older_receipt_preserves_current_prices_and_relinks_history(self):
        Product.objects.filter(pk=self.product.pk).update(cost_price=5, sale_price=15)
        older = self.receive(3, "10")
        newer = self.receive(2, "20", warehouse=Warehouse.objects.create(name="Other"))

        process_receipt_unpost(older)
        self.product.refresh_from_db()
        self.assertEqual((self.product.cost_price, self.product.sale_price), (20, 30))

        process_receipt_unpost(newer)
        self.product.refresh_from_db()
        self.assertEqual((self.product.cost_price, self.product.sale_price), (5, 15))

    def test_canceling_receipt_preserves_manual_price_and_uses_known_legacy_price(self):
        self.receive(3, "10")
        newer = self.receive(2, "20")
        StockLot.objects.filter(receipt_item__receipt=newer).update(previous_cost_price=None, previous_sale_price=None)
        Product.objects.filter(pk=self.product.pk).update(sale_price=40)

        process_receipt_unpost(newer)
        self.product.refresh_from_db()
        self.assertEqual((self.product.cost_price, self.product.sale_price), (10, 40))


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
                    "view_sale",
                    "add_receipt",
                    "change_receipt",
                    "delete_receipt",
                    "view_receipt",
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

    def test_api_keeps_legacy_sale_item_when_the_same_items_are_sent_again(self):
        sale = Sale.objects.create(warehouse=self.warehouse)
        line = SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=20, cost_price=8)
        balance = StockBalance.objects.create(warehouse=self.warehouse, product=self.product, quantity=1)
        StockLot.objects.create(
            balance=balance, remaining_quantity=1, remaining_cost=8, legacy_sale_item=line, legacy_sale_quantity=1
        )
        url = f"/api/sales/{sale.pk}/"
        update = self.client.patch(
            url,
            {"items": [{"product": self.product.pk, "quantity": 1, "sale_price": "20.00"}]},
            content_type="application/json",
        )
        self.assertEqual(update.status_code, 200)
        self.assertEqual(sale.items.get().pk, line.pk)
        self.assertTrue(StockLot.objects.filter(legacy_sale_item=line).exists())

    def test_receipt_api_omitted_retail_price_keeps_current_product_price(self):
        Product.objects.filter(pk=self.product.pk).update(sale_price=25)
        row = {"product": self.product.pk, "quantity": 1, "cost_price": "10.00"}
        payload = {"warehouse": self.warehouse.pk, "items": [row]}
        draft = self.client.post("/api/receipts/", payload, content_type="application/json")
        self.assertEqual(draft.status_code, 201)
        self.assertIsNone(draft.json()["items"][0]["sale_price"])
        url = f"/api/receipts/{draft.json()['id']}/"
        for item in ({**row, "sale_price": "0.00"}, row):
            updated = self.client.patch(url, {"items": [item]}, content_type="application/json")
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()["items"][0]["sale_price"], item.get("sale_price"))

        later = self._receipt()
        later.items.update(sale_price=40)
        process_receipt_post(later)
        self.assertEqual(self.client.post(url + "post/").status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.sale_price, 40)
        process_receipt_unpost(later)
        self.product.refresh_from_db()
        self.assertEqual(self.product.sale_price, 25)

    def test_negative_receipt_amounts_are_rejected(self):
        row = {"product": self.product.pk, "quantity": 1, "cost_price": "10.00", "sale_price": "20.00"}
        for payload in (
            {"items": [row], "delivery_cost": "-0.01"},
            {"items": [{**row, "cost_price": "-0.01"}]},
            {"items": [{**row, "sale_price": "-0.01"}]},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(
                    "/api/receipts/", {"warehouse": self.warehouse.pk, **payload}, content_type="application/json"
                )
                self.assertEqual(response.status_code, 400)
        self.assertFalse(Receipt.objects.exists())
        receipt = self._receipt()
        receipt.items.update(cost_price=-1)
        with self.assertRaises(InventoryError):
            process_receipt_post(receipt)
        self.assertFalse(StockLot.objects.exists())

    def test_api_and_web_document_details_require_view_permissions(self):
        receipt = self._receipt()
        sale = Sale.objects.create(warehouse=self.warehouse)
        self.client.force_login(self.reader)
        for target, document in (("receipt", receipt), ("sale", sale)):
            with self.subTest(target=target):
                list_url = f"/api/{target}s/"
                detail_url = f"{list_url}{document.pk}/"
                web_url = reverse(f"{target}_detail", args=[document.pk])
                for url in (list_url, detail_url, web_url):
                    self.assertEqual(self.client.get(url).status_code, 403)
                    self.assertEqual(self.client.head(url).status_code, 403)
                self.reader.user_permissions.add(Permission.objects.get(codename=f"view_{target}"))
                self.assertEqual(self.client.get(web_url).status_code, 200)
                self.assertEqual(self.client.get(detail_url).status_code, 200)
                self.assertEqual(self.client.head(list_url).status_code, 200)

    def test_movement_report_filters_posted_and_draft_operations_by_view_permissions(self):
        receipt = self._receipt()
        process_receipt_post(receipt)
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=20)
        process_sale_post(sale)
        self._receipt()
        Sale.objects.create(warehouse=self.warehouse, customer=self.customer)

        self.client.force_login(self.reader)
        url = reverse("movement_report")
        for params in ({}, {"status": "draft"}):
            self.assertEqual(self.client.get(url, params).status_code, 403)

        for codenames, allowed in (
            (["view_receipt"], {"IN"}),
            (["view_sale"], {"OUT"}),
            (["view_receipt", "view_sale"], {"IN", "OUT"}),
        ):
            self.reader.user_permissions.set(Permission.objects.filter(codename__in=codenames))
            for params in ({}, {"status": "draft"}):
                for requested in ("", "IN", "OUT"):
                    with self.subTest(codenames=codenames, params=params, requested=requested):
                        response = self.client.get(url, {**params, "type": requested})
                        self.assertEqual(response.status_code, 200)
                        expected = allowed & {requested} if requested else allowed
                        self.assertCountEqual([doc["type"] for doc in response.context["documents"]], expected)

    def test_receipt_and_sale_drafts_with_the_same_id_have_unique_report_keys(self):
        receipt = self._receipt()
        sale = Sale.objects.create(pk=receipt.pk, warehouse=self.warehouse, customer=self.customer)

        response = self.client.get(reverse("movement_report"), {"status": "draft"})

        self.assertCountEqual(
            [doc["key"] for doc in response.context["documents"]],
            [f"draft_receipt_{receipt.pk}", f"draft_sale_{sale.pk}"],
        )
        self.assertContains(response, f'id="doc-draft_receipt_{receipt.pk}"', count=1)
        self.assertContains(response, f'id="doc-draft_sale_{sale.pk}"', count=1)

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
        self.assertRedirects(self.client.post(url, data), reverse("stock_management"))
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

    def test_stock_filter_displays_selected_warehouse_and_totals_for_all_warehouses(self):
        process_receipt_post(self._receipt())
        second_receipt = self._receipt(self.other_warehouse)
        second_receipt.items.update(quantity=3, cost_price=17)
        process_receipt_post(second_receipt)

        for selection, quantity, cost in (
            (self.warehouse.pk, 5, 50),
            (self.other_warehouse.pk, 3, 51),
            ("all", 8, 101),
        ):
            with self.subTest(warehouse=selection):
                response = self.client.get(reverse("stock_management"), {"warehouse": selection})
                row = list(response.context["products"])[0]
                self.assertEqual((row.balance, row.stock_cost), (quantity, cost))
                self.assertEqual((response.context["total_quantity"], response.context["total_cost"]), (quantity, cost))

    def test_stock_search_and_sort_apply_to_full_catalog_before_pagination(self):
        Product.objects.bulk_create([Product(name=f"Batch {i:03d}", internal_code=f"batch-{i}") for i in range(101)])
        last = Product.objects.create(name="Unique item", brand="Brand", sku="needle")
        receipt = self._receipt(self.other_warehouse)
        receipt.items.update(product=last)
        process_receipt_post(receipt)
        url = reverse("stock_management")
        first_page = self.client.get(url, {"warehouse": self.other_warehouse.pk})
        self.assertNotContains(first_page, last.name)
        self.assertContains(first_page, f"warehouse={self.other_warehouse.pk}&amp;page=2")

        filtered = self.client.get(
            url, {"warehouse": self.other_warehouse.pk, "q": "needle", "brand": "Brand", "in_stock": "1"}
        )
        self.assertEqual([row.pk for row in filtered.context["products"]], [last.pk])
        ordered = self.client.get(url, {"warehouse": self.other_warehouse.pk, "sort": "-balance"})
        self.assertEqual(ordered.context["products"][0].pk, last.pk)

    def test_picker_adds_items_to_existing_sale_and_receipt_drafts(self):
        receipt = self._receipt()
        sale = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=1, sale_price=20)
        second_product = Product.objects.create(name="Another product", cost_price=11, sale_price=21)
        for target, draft, partner_field, partner in (
            ("receipt", receipt, "supplier", self.supplier),
            ("sale", sale, "customer", self.customer),
        ):
            with self.subTest(target=target):
                existing_line = draft.items.get()
                report = reverse("movement_report") + "?status=draft"
                picker_url = reverse(
                    "product_picker",
                    query={
                        "target": target,
                        "document": draft.pk,
                        "warehouse": self.other_warehouse.pk,
                        partner_field: partner.pk,
                        "return_to": report,
                    },
                )
                picked = self.client.post(
                    picker_url,
                    {
                        "selection_complete": "1",
                        "products": [self.product.pk, second_product.pk],
                        f"quantity_{second_product.pk}": 2,
                    },
                )
                self.assertEqual(picked.status_code, 302)
                self.assertEqual(picked.url.split("?")[0], reverse(f"{target}_edit", args=[draft.pk]))
                self.assertIn(f"quantity_{second_product.pk}=2", picked.url)
                edit = self.client.get(picked.url)
                self.assertContains(edit, 'id="add-products-link"')
                self.assertEqual(edit.context["back_url"], report)
                self.assertEqual(edit.context["form"]["warehouse"].value(), self.other_warehouse.pk)
                forms = edit.context["formset"].forms
                self.assertEqual(len(forms), 2)
                self.assertEqual(forms[0].instance.pk, existing_line.pk)
                self.assertEqual(forms[1].initial["product"], second_product)

                data = {
                    "date": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
                    "warehouse": self.other_warehouse.pk,
                    partner_field: partner.pk,
                    "delivery_cost": "0",
                    "delivery_expense": "0",
                    "items-TOTAL_FORMS": 2,
                    "items-INITIAL_FORMS": 1,
                    "items-0-id": existing_line.pk,
                    "items-0-product": self.product.pk,
                    "items-0-quantity": existing_line.quantity,
                    "items-0-cost_price": "10.00",
                    "items-0-sale_price": "20.00",
                    "items-1-product": second_product.pk,
                    "items-1-quantity": 2,
                    "items-1-cost_price": "11.00",
                    "items-1-sale_price": "21.00",
                }
                saved = self.client.post(picked.url, data)
                self.assertEqual(saved.status_code, 302)
                self.assertEqual(type(draft).objects.count(), 1)
                draft.refresh_from_db()
                self.assertFalse(draft.posted)
                self.assertTrue(draft.items.filter(pk=existing_line.pk).exists())
                self.assertEqual(draft.items.get(product=second_product).quantity, 2)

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

    def test_catalog_category_filter_includes_nested_subcategories(self):
        root = Category.objects.create(name="Уход")
        child = Category.objects.create(name="Лицо", parent=root)
        grandchild = Category.objects.create(name="Кремы", parent=child)
        other_root = Category.objects.create(name="Волосы")
        root_product = Product.objects.create(name="Набор для ухода", category=root)
        child_product = Product.objects.create(name="Маска для лица", category=child)
        grandchild_product = Product.objects.create(name="Крем для лица", category=grandchild)
        Product.objects.create(name="Шампунь", category=other_root)

        url = reverse("products_catalog")
        for category, expected in (
            (root, [root_product, child_product, grandchild_product]),
            (child, [child_product, grandchild_product]),
            (grandchild, [grandchild_product]),
        ):
            with self.subTest(category=category.name):
                response = self.client.get(url, {"cat": category.pk})
                self.assertEqual(response.status_code, 200)
                self.assertCountEqual(response.context["products"], expected)

    def test_catalog_mutations_and_customer_data_require_permissions(self):
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(reverse("products_catalog")).status_code, 200)
        for url in (
            reverse("product_edit", args=[self.product.pk]),
            reverse("product_create"),
            reverse("category_create"),
            reverse("upload_products"),
            reverse("customers_list"),
            reverse("customer_detail", args=[self.customer.pk]),
            "/api/customers/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(reverse("update_product_category")).status_code, 403)
        self.reader.user_permissions.add(Permission.objects.get(codename="view_customer"))
        self.assertEqual(self.client.get("/api/customers/").status_code, 200)

    def test_customer_history_counts_only_posted_sales(self):
        self.operator.user_permissions.add(Permission.objects.get(codename="view_customer"))
        process_receipt_post(self._receipt())
        posted = Sale.objects.create(warehouse=self.warehouse, customer=self.customer, delivery_expense=2)
        SaleItem.objects.create(sale=posted, product=self.product, quantity=2, sale_price=20)
        process_sale_post(posted)
        draft = Sale.objects.create(warehouse=self.warehouse, customer=self.customer)
        SaleItem.objects.create(sale=draft, product=self.product, quantity=1, sale_price=30)

        card = self.client.get(reverse("customer_detail", args=[self.customer.pk]))
        self.assertEqual(list(card.context["sales"]), [posted])
        self.assertEqual(card.context["sales_count"], 1)
        self.assertEqual(card.context["total_sales"], 40)
        self.assertEqual(card.context["total_profit"], 18)

    def test_view_only_product_admin_can_open_product(self):
        staff = get_user_model().objects.create_user(username="staff-reader", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_product"))
        self.client.force_login(staff)
        url = reverse("admin:inventory_product_change", args=[self.product.pk])
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_phone_validation_reports_web_and_api_errors(self):
        self.operator.user_permissions.add(
            *Permission.objects.filter(codename__in=["view_customer", "change_customer", "add_customer"])
        )
        Customer.objects.create(first_name="Existing", phone="+79991234567")
        url = reverse("customer_detail", args=[self.customer.pk])
        for phone in ("123", "89991234567"):
            response = self.client.post(url, {"first_name": "Renamed", "phone": phone})
            self.assertEqual(response.status_code, 400)
            self.assertIn("phone", response.context["edit_form"].errors)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.first_name, "Customer")

        duplicate = self.client.post("/api/customers/", {"first_name": "Duplicate", "phone": "89991234567"})
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("phone", duplicate.json())
        valid = self.client.post("/api/customers/", {"first_name": "Valid", "phone": "(999) 123-45-68"})
        self.assertEqual(valid.status_code, 201)
        self.assertEqual(valid.json()["phone"], "+79991234568")


class ExcelImportTests(TestCase):
    def test_import_saves_brand_without_assigning_category(self):
        Category.objects.create(name="Existing brand")
        workbook = Workbook()
        workbook.active.append(("Наименование", "Закупочная цена", "Цена продажи", "Бренд"))
        workbook.active.append(("First product", 10, 25, "  Existing brand  "))
        workbook.active.append(("Second product", 20, 40, "New brand"))
        workbook.active.append(("Third product", 30, 50, None))
        source = BytesIO()
        workbook.save(source)
        source.seek(0)

        self.assertEqual(import_products_from_excel(source), (3, 0))
        self.assertEqual(
            list(Product.objects.order_by("pk").values_list("brand", "category_id")),
            [("Existing brand", None), ("New brand", None), (None, None)],
        )
        self.assertEqual(list(Category.objects.values_list("name", flat=True)), ["Existing brand"])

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

    def test_import_skips_manual_codes_including_deleted_products(self):
        Product.objects.create(name="Manual product", internal_code="0001")
        Product.objects.create(name="Deleted product", internal_code="0003").delete()
        workbook = Workbook()
        workbook.active.append(("Наименование", "Закупочная цена", "Цена продажи"))
        workbook.active.append(("Imported A", 10, 25))
        workbook.active.append(("Imported B", 20, 40))
        source = BytesIO()
        workbook.save(source)
        source.seek(0)

        self.assertEqual(import_products_from_excel(source), (2, 0))
        self.assertEqual(Product.objects.get(name="Imported A").internal_code, "0002")
        self.assertEqual(Product.objects.get(name="Imported B").internal_code, "0004")
        self.assertEqual(Product.objects.create(name="Next product").internal_code, "0005")

    def test_import_rolls_back_related_objects_when_a_permission_is_missing(self):
        workbook = Workbook()
        workbook.active.append(("Наименование", "Закупочная цена", "Цена продажи", "Бренд", "Поставщик"))
        workbook.active.append(("Imported", 10, 25, "New brand", "New supplier"))
        source = BytesIO()
        workbook.save(source)
        source.seek(0)

        with self.assertRaises(ExcelImportError):
            import_products_from_excel(source, allow_new_suppliers=False)

        self.assertFalse(Product.objects.exists())
        self.assertFalse(Category.objects.exists())
        self.assertFalse(Supplier.objects.exists())
