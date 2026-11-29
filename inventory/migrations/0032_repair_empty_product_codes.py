from django.db import migrations


def repair_empty_product_codes(apps, schema_editor):
    Product = apps.get_model("inventory", "Product")
    ProductCodeSequence = apps.get_model("inventory", "ProductCodeSequence")
    db = schema_editor.connection.alias
    products = Product._base_manager.using(db)
    missing = list(products.filter(internal_code="").order_by("pk"))
    if not missing:
        return

    sequence, _ = ProductCodeSequence.objects.using(db).get_or_create(pk=1)
    for product in missing:
        while products.filter(internal_code=f"{sequence.next_code:04d}").exists():
            sequence.next_code += 1
        product.internal_code = f"{sequence.next_code:04d}"
        product.save(using=db, update_fields=["internal_code"])
        sequence.next_code += 1
    sequence.save(using=db, update_fields=["next_code"])


class Migration(migrations.Migration):
    dependencies = [("inventory", "0031_fifo_stock")]
    operations = [migrations.RunPython(repair_empty_product_codes, migrations.RunPython.noop)]
