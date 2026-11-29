class InventoryError(Exception):
    """Базовый класс для всех ошибок приложения.
    Позволяет отлавливать любую ошибку разом."""

    pass


class InsufficientStockError(InventoryError):
    """Ошибка: Недостаточно товара на складе."""

    def __init__(self, product_name, balance, requested):
        self.product_name = product_name
        self.balance = balance
        self.requested = requested
        self.message = f"Недостаточно товара: {product_name}. Доступно: {balance} шт., запрошено: {requested} шт."
        super().__init__(self.message)


class DocumentAlreadyPostedError(InventoryError):
    """Ошибка: Попытка провести уже проведенный документ (приход/продажу)."""

    def __init__(self, document_name, document_number):
        self.message = f"{document_name} №{document_number} уже проведен(а)."
        super().__init__(self.message)


class ExcelImportError(InventoryError):
    """Ошибка при парсинге Excel-файла."""

    pass


class EmptyDocumentError(InventoryError):
    def __init__(self):
        super().__init__("Добавьте хотя бы один товар в документ.")


class InvalidQuantityError(InventoryError):
    """Ошибка: Попытка списать/добавить 0 или отрицательное количество."""

    def __init__(self, product_name):
        self.message = f"Количество товара «{product_name}» должно быть больше 0."
        super().__init__(self.message)
