from collections import Counter, deque
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256
from itertools import pairwise

import pandas as pd
from django.db import transaction
from django.db.models import OuterRef, Prefetch, Subquery

from .exceptions import (
    DocumentAlreadyPostedError,
    EmptyDocumentError,
    ExcelImportError,
    InsufficientStockError,
    InvalidQuantityError,
    InventoryError,
)
from .models import (
    Product,
    ProductCodeSequence,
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


def select_warehouse(warehouse_id=""):
    if warehouse_id.isascii() and warehouse_id.isdecimal() and len(warehouse_id) <= 19:
        warehouse = Warehouse.objects.filter(pk=warehouse_id).first()
        if warehouse:
            return warehouse
    return Warehouse.objects.first()


@transaction.atomic
def import_products_from_excel(file_obj, *, allow_new_suppliers=True) -> tuple[int, int]:
    """
    Импорт товаров из Excel.
    Возвращает: (количество_созданных, количество_пропущенных)
    Если во время импорта произойдет исключение, вся транзакция
    будет откатана.
    """
    try:
        df = pd.read_excel(file_obj)
    except Exception as e:
        raise ExcelImportError(f"Не удалось прочитать файл Excel: {e}") from e

    # Нормализация заголовков
    df.columns = df.columns.str.strip().str.lower()

    required_cols = [
        "наименование",
        "закупочная цена",
        "цена продажи",
    ]

    missing = [col for col in required_cols if col not in df.columns]

    if missing:
        raise ExcelImportError(f"В файле не найдены колонки: {', '.join(missing)}")

    # Кэши существующих сущностей
    suppliers_cache = {supplier.company_name: supplier for supplier in Supplier.objects.all()}

    existing_skus = set(Product.objects.exclude(sku="").values_list("sku", flat=True))

    existing_names = set(Product.objects.values_list("name", flat=True))

    products_to_create = []
    skip_count = 0
    brand_max_length = Product._meta.get_field("brand").max_length

    for row_number, (_, row) in enumerate(df.iterrows(), start=2):
        # 1. Наименование
        name_raw = row.get("наименование")

        if pd.isna(name_raw):
            continue

        name = str(name_raw).strip()

        if not name or name.lower() == "nan":
            continue

        # 2. SKU
        sku_raw = row.get("артикул", "")

        sku = str(sku_raw).strip() if pd.notna(sku_raw) else ""

        # Проверяем дубли как в БД, так и внутри текущего Excel.
        if sku:
            if sku in existing_skus:
                skip_count += 1
                continue
        elif name in existing_names:
            skip_count += 1
            continue

        # 3. Цены
        try:
            cost_raw = row["закупочная цена"]
            sale_raw = row["цена продажи"]

            cost_str = str(cost_raw).replace(",", ".").strip()
            sale_str = str(sale_raw).replace(",", ".").strip()

            cost_price = Decimal(cost_str)
            sale_price = Decimal(sale_str)

            if cost_price < 0 or sale_price < 0:
                skip_count += 1
                continue

        except (
            InvalidOperation,
            ValueError,
            TypeError,
        ):
            skip_count += 1
            continue

        # 4. Вес / объем / единица измерения
        vol_raw = row.get("объем", 0)
        weight_raw = row.get("вес", 0)

        final_quantity = Decimal("0")
        final_measure = "мл"

        final_unit_raw = row.get("ед. изм.", "шт")

        if pd.notna(final_unit_raw):
            final_unit = str(final_unit_raw).strip().lower()
        else:
            final_unit = "шт"

        if pd.notna(vol_raw) and str(vol_raw).lower() != "nan":
            try:
                value = Decimal(str(vol_raw).replace(",", ".").strip())

                if value > 0:
                    final_quantity = value
                    final_measure = "мл"

            except (
                InvalidOperation,
                ValueError,
                TypeError,
            ):
                pass

        elif pd.notna(weight_raw) and str(weight_raw).lower() != "nan":
            try:
                value = Decimal(str(weight_raw).replace(",", ".").strip())

                if value > 0:
                    final_quantity = value
                    final_measure = "г"

            except (
                InvalidOperation,
                ValueError,
                TypeError,
            ):
                pass

        # 5. Бренд
        brand_raw = row.get("бренд")
        brand_name = (str(brand_raw).strip() or None) if pd.notna(brand_raw) else None
        if brand_name and brand_max_length is not None and len(brand_name) > brand_max_length:
            raise ExcelImportError(f"В строке {row_number} бренд длиннее {brand_max_length} символов.")
        # 6. Поставщик
        supplier_raw = row.get(
            "поставщик",
            row.get("supplier", ""),
        )

        supplier_name = (
            str(supplier_raw).strip() if pd.notna(supplier_raw) and str(supplier_raw).lower() != "nan" else ""
        )
        # 7. Создаем / получаем поставщика
        supplier_obj = None

        if supplier_name:
            supplier_obj = suppliers_cache.get(supplier_name)

            if supplier_obj is None:
                if not allow_new_suppliers:
                    raise ExcelImportError(
                        "Для создания поставщиков при импорте нужно право на добавление поставщиков."
                    )
                supplier_obj = Supplier.objects.create(company_name=supplier_name)

                suppliers_cache[supplier_name] = supplier_obj

        # 8. Формируем товар
        product = Product(
            name=name,
            brand=brand_name,
            supplier=supplier_obj,
            sku=sku,
            unit=final_unit,
            cost_price=cost_price,
            sale_price=sale_price,
            quantity_value=final_quantity,
            measure_unit=final_measure,
        )

        products_to_create.append(product)

        # сразу добавляем новые значения в кэш,
        # чтобы дубли внутри одного Excel тоже отбрасывались.
        if sku:
            existing_skus.add(sku)

        existing_names.add(name)

    # 9. Массовое создание
    if products_to_create:
        codes = ProductCodeSequence.reserve_codes(len(products_to_create))
        for product, code in zip(products_to_create, codes, strict=True):
            product.internal_code = f"{code:04d}"
        Product.objects.bulk_create(products_to_create)

    return len(products_to_create), skip_count


def _money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _receipt_line_costs(receipt, items):
    if receipt.delivery_cost < 0 or any(item.quantity <= 0 or item.cost_price < 0 for item in items):
        raise InventoryError(f"Приход №{receipt.number}: неверное количество, цена закупки или стоимость доставки.")
    total_goods = sum(item.total_cost for item in items)
    weights = [item.total_cost if total_goods else item.quantity for item in items]
    total_weight = sum(weights)
    cumulative_weight = 0
    allocated_delivery = Decimal("0")
    for item, weight in zip(items, weights, strict=True):
        cumulative_weight += weight
        delivery_to_date = _money(receipt.delivery_cost * cumulative_weight / total_weight)
        yield item, item.total_cost + delivery_to_date - allocated_delivery
        allocated_delivery = delivery_to_date


def _lock_products(items):
    ids = {item.product_id for item in items}
    products = Product.all_objects.select_for_update().filter(pk__in=ids).order_by("pk")
    return {product.pk: product for product in products}


def _get_balance(product_id, warehouse_id):
    balance, _ = StockBalance.objects.select_for_update().get_or_create(
        product_id=product_id, warehouse_id=warehouse_id
    )
    return balance


@transaction.atomic
def process_receipt_post(receipt: Receipt) -> Receipt:
    receipt = Receipt.objects.select_for_update().get(pk=receipt.pk)
    if receipt.posted:
        raise DocumentAlreadyPostedError("Приход", receipt.number)

    items = list(receipt.items.select_for_update().select_related("product").order_by("pk"))
    if not items:
        raise EmptyDocumentError()
    if receipt.delivery_cost < 0:
        raise InventoryError("Стоимость доставки прихода не может быть отрицательной.")
    for item in items:
        if item.quantity <= 0:
            raise InvalidQuantityError(item.product.name)
        if item.cost_price < 0 or (item.sale_price is not None and item.sale_price < 0):
            raise InventoryError(f"Цены товара «{item.product.name}» не могут быть отрицательными.")

    products = _lock_products(items)
    balances = {}
    lots = []
    movements = []

    for item, lot_cost in _receipt_line_costs(receipt, items):
        product = products[item.product_id]
        if product.pk not in balances:
            balances[product.pk] = _get_balance(product.pk, receipt.warehouse_id)
        balance = balances[product.pk]

        # A legacy negative balance absorbs part of the new receipt.
        sellable = max(Decimal("0"), min(Decimal(item.quantity), balance.quantity + item.quantity))
        lots.append(
            StockLot(
                balance=balance,
                receipt_item=item,
                remaining_quantity=sellable,
                remaining_cost=_money(lot_cost * sellable / item.quantity),
                previous_cost_price=product.cost_price,
                previous_sale_price=product.sale_price,
            )
        )
        balance.quantity += item.quantity
        product.cost_price = item.cost_price
        if item.sale_price is not None:
            product.sale_price = item.sale_price
        movements.append(
            Transaction(
                date=receipt.date,
                type="IN",
                product=product,
                warehouse_id=receipt.warehouse_id,
                quantity=item.quantity,
                receipt=receipt,
                comment=f"Приход №{receipt.number}",
            )
        )

    StockBalance.objects.bulk_update(balances.values(), ["quantity"])
    StockLot.objects.bulk_create(lots)
    Transaction.objects.bulk_create(movements)
    Product.all_objects.bulk_update(products.values(), ["cost_price", "sale_price"])
    receipt.posted = True
    receipt.save(update_fields=["posted"])
    return receipt


def _restore_receipt_prices(receipt, products, lots):
    by_product = {}
    for lot in sorted(lots.values(), key=lambda lot: lot.receipt_item_id):
        by_product.setdefault(lot.balance.product_id, []).append(lot)

    for product_id, canceled in by_product.items():
        ordered_lots = _receipt_lots_in_order(
            StockLot.objects.select_for_update().filter(
                balance__product_id=product_id, receipt_item__receipt__posted=True
            )
        )
        previous_items = ReceiptItem.objects.filter(
            product_id=product_id, receipt__posted=True, receipt__date__lte=receipt.date, stocklot__isnull=True
        ).exclude(receipt=receipt)
        product = products[product_id]
        _restore_receipt_price(product, "cost_price", canceled, ordered_lots, previous_items)
        _restore_receipt_price(
            product,
            "sale_price",
            [lot for lot in canceled if lot.receipt_item.sale_price is not None],
            [lot for lot in ordered_lots if lot.receipt_item.sale_price is not None],
            previous_items.filter(sale_price__isnull=False),
        )


def _restore_receipt_price(product, field, canceled, ordered_lots, previous_items):
    if not canceled:
        return
    first, last = canceled[0], canceled[-1]
    previous_field = f"previous_{field}"
    first_index = ordered_lots.index(first)
    last_index = ordered_lots.index(last)
    newer = ordered_lots[last_index + 1] if last_index + 1 < len(ordered_lots) else None
    target = newer if newer is not None else product
    target_field = previous_field if newer is not None else field
    if getattr(target, target_field) != getattr(last.receipt_item, field):
        return

    previous = getattr(first, previous_field)
    if previous is None:
        # Lots created before price snapshots can use an earlier posted receipt.
        older = ordered_lots[first_index - 1] if first_index else None
        previous_item = (
            older.receipt_item if older else previous_items.order_by("-receipt__date", "-receipt_id", "-pk").first()
        )
        if previous_item is not None:
            previous = getattr(previous_item, field)
    if previous is not None or newer is not None:
        setattr(target, target_field, previous)
        target.save(update_fields=[target_field])


@transaction.atomic
def process_receipt_unpost(receipt: Receipt):
    receipt = Receipt.objects.select_for_update().get(pk=receipt.pk)
    if not receipt.posted:
        raise ValueError(f"Приход №{receipt.number} не проведён.")

    items = list(receipt.items.order_by("pk"))
    products = _lock_products(items)
    lots = {
        lot.receipt_item_id: lot
        for lot in StockLot.objects.select_for_update()
        .select_related("receipt_item", "balance")
        .filter(receipt_item__receipt=receipt)
    }
    balances = {}
    for item in items:
        lot = lots.get(item.pk)
        if lot is None:
            raise ValueError("Этот приход включён в начальный остаток FIFO. Отменить его проведение нельзя.")
        if (
            lot.remaining_quantity != item.quantity
            or StockAllocation.objects.select_for_update().filter(lot=lot).exists()
        ):
            raise ValueError("Часть партии уже списана. Сначала отмените зависимые продажи.")
        if item.product_id not in balances:
            balances[item.product_id] = _get_balance(item.product_id, receipt.warehouse_id)
        balances[item.product_id].quantity -= item.quantity

    _restore_receipt_prices(receipt, products, lots)
    StockBalance.objects.bulk_update(balances.values(), ["quantity"])
    StockLot.objects.filter(pk__in=[lot.pk for lot in lots.values()]).delete()
    Transaction.objects.filter(receipt=receipt).delete()
    receipt.posted = False
    receipt.save(update_fields=["posted"])


def _consume_fifo(item, lots, *, quantity=None):
    needed = Decimal(item.quantity if quantity is None else quantity)
    for lot in lots:
        if not lot.remaining_quantity:
            continue
        quantity = min(needed, lot.remaining_quantity)
        cost = _money(lot.remaining_cost * quantity / lot.remaining_quantity)
        lot.remaining_quantity -= quantity
        lot.remaining_cost -= cost
        needed -= quantity
        yield lot, quantity, cost
        if not needed:
            return
    raise InventoryError(f"Остаток товара «{item.product.name}» не совпадает с остатком партий FIFO.")


def _allocate_fifo(item, lots):
    return [
        StockAllocation(sale_item=item, lot=lot, quantity=quantity, cost=cost)
        for lot, quantity, cost in _consume_fifo(item, lots)
    ]


def _fifo_order(dates, first_movement):
    if len(first_movement) == len(dates):
        return sorted(dates, key=first_movement.__getitem__)

    dated = sorted(dates, key=dates.__getitem__)
    if any(
        dates[left] == dates[right] and (left not in first_movement or right not in first_movement)
        for left, right in pairwise(dated)
    ):
        raise InventoryError("Неполный журнал не позволяет однозначно определить порядок документов.")

    # Missing movements use document dates as boundaries. Between boundaries,
    # the journal preserves the actual order, including backdated postings.
    segment = 0
    positions = {}
    for key in dated:
        if key in first_movement:
            positions[key] = (segment, first_movement[key])
        else:
            positions[key] = (segment + 1, 0)
            segment += 2
    ordered = sorted(dated, key=positions.__getitem__)
    recorded = [first_movement[key] for key in ordered if key in first_movement]
    if recorded != sorted(recorded):
        raise InventoryError("Даты документов без движений противоречат порядку проведения в журнале.")
    return ordered


def _receipt_lots_in_order(queryset):
    lots = list(
        queryset.select_related("receipt_item__receipt").annotate(
            first_movement=Subquery(
                Transaction.objects.filter(
                    receipt_id=OuterRef("receipt_item__receipt_id"),
                    product_id=OuterRef("balance__product_id"),
                    warehouse_id=OuterRef("balance__warehouse_id"),
                )
                .order_by("pk")
                .values("pk")[:1]
            )
        )
    )
    dates = {lot.receipt_item.receipt_id: lot.receipt_item.receipt.date for lot in lots}
    first_movement = {lot.receipt_item.receipt_id: lot.first_movement for lot in lots if lot.first_movement is not None}
    position = {receipt_id: index for index, receipt_id in enumerate(_fifo_order(dates, first_movement))}
    return sorted(lots, key=lambda lot: (position[lot.receipt_item.receipt_id], lot.receipt_item_id))


def _fifo_documents(balance):
    product_id = balance.product_id
    receipts = (
        Receipt.objects.select_for_update()
        .filter(
            posted=True,
            warehouse_id=balance.warehouse_id,
            pk__in=ReceiptItem.objects.filter(product_id=product_id).values("receipt_id"),
        )
        .prefetch_related(Prefetch("items", queryset=ReceiptItem.objects.select_for_update().order_by("pk")))
    )
    sales = (
        Sale.objects.select_for_update()
        .filter(
            posted=True,
            warehouse_id=balance.warehouse_id,
            pk__in=SaleItem.objects.filter(product_id=product_id).values("sale_id"),
        )
        .prefetch_related(
            Prefetch(
                "items",
                queryset=SaleItem.objects.select_for_update().filter(product_id=product_id).order_by("pk"),
            )
        )
    )
    documents = {("IN", receipt.pk): receipt for receipt in receipts}
    documents.update({("OUT", sale.pk): sale for sale in sales})
    first_movement = {}
    quantities = Counter()
    movements = (
        Transaction.objects.select_for_update()
        .filter(product_id=product_id, warehouse_id=balance.warehouse_id)
        .order_by("pk")
    )
    for movement in movements:
        if (
            movement.receipt_id is None
            and movement.sale_id is None
            and movement.type in {"IN", "OUT"}
            and movement.quantity > 0
        ):
            key = (f"{movement.type}_UNLINKED", movement.pk)
            documents[key] = movement
            first_movement[key] = movement.pk
            continue
        key = (movement.type, movement.receipt_id or movement.sale_id)
        if (
            key not in documents
            or bool(movement.receipt_id) != (movement.type == "IN")
            or bool(movement.sale_id) != (movement.type == "OUT")
            or movement.quantity <= 0
        ):
            raise InventoryError(f"Движение №{movement.pk} не связано с подходящим проведённым документом.")
        first_movement.setdefault(key, movement.pk)
        quantities[key] += movement.quantity

    keys = _fifo_order({key: document.date for key, document in documents.items()}, first_movement)
    for key in keys:
        document = documents[key]
        if isinstance(document, Transaction):
            yield document, [document], document.quantity
            continue
        items = [item for item in document.items.all() if item.product_id == product_id]
        quantity = sum(item.quantity for item in items)
        if any(item.quantity <= 0 for item in items) or (key in quantities and quantities[key] != quantity):
            raise InventoryError(f"Количество в документе №{document.number} и журнале расходится или недопустимо.")
        yield document, items, quantity


def _fifo_lot_changes(balance, *, canceled_sale_id=None):
    try:
        return _replay_fifo(balance, canceled_sale_id)
    except InventoryError as exc:
        raise InventoryError(f"Товар ID {balance.product_id}, склад ID {balance.warehouse_id}. {exc}") from exc


def _replay_fifo(balance, canceled_sale_id):
    queue = deque()
    projected = {}
    unpriced = []
    quantity = 0
    returned_quantity = 0
    for document, items, document_quantity in _fifo_documents(balance):
        if isinstance(document, Receipt):
            for item, cost in _receipt_line_costs(document, list(document.items.all())):
                if item.product_id == balance.product_id:
                    # Match receipt posting: units that cover a shortage are already consumed.
                    sellable = max(0, min(item.quantity, quantity + item.quantity))
                    quantity += item.quantity
                    lot = StockLot(
                        balance=balance,
                        receipt_item=item,
                        remaining_quantity=Decimal(sellable),
                        remaining_cost=_money(cost * sellable / item.quantity),
                    )
                    projected[item.pk] = lot
                    if sellable:
                        queue.append(lot)
        elif isinstance(document, Transaction) and document.type == "IN":
            sellable = max(0, min(document_quantity, quantity + document_quantity))
            quantity += document_quantity
            if sellable:
                # Track these units in FIFO order without assigning a purchase price.
                # The plan is rejected if any of them remain.
                lot = StockLot(remaining_quantity=Decimal(sellable), remaining_cost=Decimal("0"))
                unpriced.append((document.pk, lot))
                queue.append(lot)
        else:
            if isinstance(document, Sale) and document.pk == canceled_sale_id:
                returned_quantity = document_quantity
                continue
            for item in items:
                available = max(0, min(item.quantity, quantity))
                if available:
                    for _ in _consume_fifo(item, queue, quantity=available):
                        pass
                    while queue and not queue[0].remaining_quantity:
                        queue.popleft()
                quantity -= item.quantity

    # Reconcile the stored balance with the original history before adding the return.
    original_quantity = quantity - returned_quantity
    if original_quantity != balance.quantity:
        raise InventoryError(f"Остаток по истории ({original_quantity}) расходится с учётным ({balance.quantity}).")
    if quantity < 0:
        raise InventoryError(f"В конце истории не хватает {abs(quantity)} шт. для покрытия списаний.")
    for movement_id, lot in unpriced:
        if lot.remaining_quantity:
            raise InventoryError(
                f"Движение №{movement_id}: в остатке {lot.remaining_quantity} шт. без подтверждённой закупочной цены."
            )

    changes = []
    for lot in balance.lots.select_for_update().order_by("pk"):
        if lot.receipt_item_id is not None and lot.receipt_item_id not in projected:
            raise InventoryError(f"Партия №{lot.pk} не связана с подходящим проведённым приходом.")
        actual = projected.pop(lot.receipt_item_id, None)
        old = (lot.remaining_quantity, lot.remaining_cost)
        # Historic allocations can still reference an average-cost lot. Keep it as an empty record.
        target = (actual.remaining_quantity, actual.remaining_cost) if actual else (Decimal("0"), Decimal("0"))
        if old != target:
            lot.remaining_quantity, lot.remaining_cost = target
            changes.append((lot, *old))
    new_lots = [lot for lot in projected.values() if lot.remaining_quantity]
    if (
        StockLot.objects.select_for_update()
        .filter(receipt_item_id__in=[lot.receipt_item_id for lot in new_lots])
        .exists()
    ):
        raise InventoryError("Партия одного из приходов привязана к другому остатку.")
    changes.extend((lot, Decimal("0"), Decimal("0")) for lot in new_lots)
    return changes, returned_quantity


def _save_fifo_lots(changes):
    existing = [lot for lot, _, _ in changes if lot.pk is not None]
    StockLot.objects.bulk_create([lot for lot, _, _ in changes if lot.pk is None], batch_size=500)
    StockLot.objects.bulk_update(existing, ["remaining_quantity", "remaining_cost"], batch_size=500)


@dataclass(frozen=True)
class FIFOPreview:
    balances: int
    lots: int
    old_cost: Decimal
    new_cost: Decimal
    fingerprint: str


@transaction.atomic
def recalculate_fifo_cost(product_ids, *, confirmation: str | None = None) -> FIFOPreview:
    # The product lock is shared with posting services. SQLite reserves the writer
    # with BEGIN IMMEDIATE, including during the read-only preview.
    locked_ids = list(
        Product.all_objects.select_for_update().filter(pk__in=product_ids).order_by("pk").values_list("pk", flat=True)
    )
    balances = list(StockBalance.objects.select_for_update().filter(product_id__in=locked_ids).order_by("pk"))
    changes = []
    for balance in balances:
        balance_changes, _ = _fifo_lot_changes(balance)
        changes.extend(balance_changes)
    plan = [
        (
            lot.pk,
            lot.balance_id,
            lot.receipt_item_id,
            old_quantity,
            old_cost,
            lot.remaining_quantity,
            lot.remaining_cost,
        )
        for lot, old_quantity, old_cost in changes
    ]
    fingerprint = sha256(
        repr((locked_ids, [(balance.pk, balance.quantity) for balance in balances], plan)).encode()
    ).hexdigest()
    if confirmation is not None:
        if confirmation != fingerprint:
            raise InventoryError("Остатки или план изменились. Запустите предварительную проверку ещё раз.")
        _save_fifo_lots(changes)
    return FIFOPreview(
        balances=len(balances),
        lots=len(changes),
        old_cost=sum((old_cost for _, _, old_cost in changes), Decimal("0")),
        new_cost=sum((lot.remaining_cost for lot, _, _ in changes), Decimal("0")),
        fingerprint=fingerprint,
    )


@transaction.atomic
def process_sale_post(sale: Sale) -> Sale:
    sale = Sale.objects.select_for_update().get(pk=sale.pk)
    if sale.posted:
        raise DocumentAlreadyPostedError("Продажа", sale.number)

    items = list(sale.items.select_for_update().select_related("product").order_by("pk"))
    if not items:
        raise EmptyDocumentError()
    quantities: dict[int, int] = {}
    for item in items:
        if item.quantity <= 0:
            raise InvalidQuantityError(item.product.name)
        quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity

    products = _lock_products(items)
    balances = {}
    lots_by_product = {}
    for product_id, quantity in quantities.items():
        balance = _get_balance(product_id, sale.warehouse_id)
        if quantity > balance.quantity:
            raise InsufficientStockError(products[product_id].name, balance.quantity, quantity)
        balances[product_id] = balance
        available = balance.lots.select_for_update().filter(remaining_quantity__gt=0)
        if available.filter(receipt_item__isnull=True).exists():
            changes, _ = _fifo_lot_changes(balance)
            _save_fifo_lots(changes)
        lots_by_product[product_id] = _receipt_lots_in_order(available.filter(receipt_item__isnull=False))
        balance.quantity -= quantity

    allocations = []
    movements = []
    for item in items:
        consumed = _allocate_fifo(item, lots_by_product[item.product_id])
        item.fifo_cost = sum(allocation.cost for allocation in consumed)
        item.cost_price = _money(item.fifo_cost / item.quantity)
        allocations.extend(consumed)
        movements.append(
            Transaction(
                date=sale.date,
                type="OUT",
                product_id=item.product_id,
                warehouse_id=sale.warehouse_id,
                quantity=item.quantity,
                sale=sale,
                comment=f"Продажа №{sale.number}",
            )
        )

    StockBalance.objects.bulk_update(balances.values(), ["quantity"])
    StockLot.objects.bulk_update(
        {allocation.lot_id: allocation.lot for allocation in allocations}.values(),
        ["remaining_quantity", "remaining_cost"],
    )
    StockAllocation.objects.bulk_create(allocations)
    SaleItem.objects.bulk_update(items, ["cost_price", "fifo_cost"])
    Transaction.objects.bulk_create(movements)
    sale.posted = True
    sale.save(update_fields=["posted"])
    return sale


@transaction.atomic
def process_sale_unpost(sale: Sale):
    sale = Sale.objects.select_for_update().get(pk=sale.pk)
    if not sale.posted:
        raise ValueError(f"Продажа №{sale.number} не проведена.")

    items = list(sale.items.select_for_update().order_by("pk"))
    if not items:
        raise EmptyDocumentError()
    _lock_products(items)
    quantities: Counter[int] = Counter()
    for item in items:
        quantities[item.product_id] += item.quantity
    balances = []
    for product_id, quantity in quantities.items():
        balance = _get_balance(product_id, sale.warehouse_id)
        changes, returned_quantity = _fifo_lot_changes(balance, canceled_sale_id=sale.pk)
        if returned_quantity != quantity or quantity <= 0:
            raise InventoryError(f"Не удалось подтвердить количество для отмены продажи №{sale.number}.")
        _save_fifo_lots(changes)
        balance.quantity += returned_quantity
        balances.append(balance)

    StockBalance.objects.bulk_update(balances, ["quantity"])
    StockAllocation.objects.filter(sale_item__sale=sale).delete()
    sale.items.update(fifo_cost=None)
    Transaction.objects.filter(sale=sale).delete()
    sale.posted = False
    sale.save(update_fields=["posted"])
