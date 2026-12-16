# Generated manually for Drive-native sharing fields.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("materials", "0012_googledriveappconfig"),
    ]

    operations = [
        migrations.AddField(
            model_name="material",
            name="drive_permission_id",
            field=models.CharField(blank=True, default="", max_length=128),
        ),
        migrations.AddField(
            model_name="material",
            name="drive_web_view_link",
            field=models.CharField(blank=True, default="", max_length=500),
        ),
    ]
