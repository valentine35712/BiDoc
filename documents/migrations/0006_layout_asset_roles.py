from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0005_authwindow")]
    operations = [migrations.AlterField(
        model_name="asset", name="role",
        field=models.CharField(max_length=8, choices=[
            ("SOURCE", "Original source"), ("RASTER", "Page preview"),
            ("OCR_TEXT", "Recognised text"), ("OCR_TSV", "Raw word geometry"),
            ("OCR_JSON", "Recognition evidence"), ("LAY_JSON", "Derived layout evidence"),
            ("LAY_GFX", "Source artwork layer"),
            ("LAY_TEXT", "Native layout text"),
        ]),
    )]
