import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0041_auto")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, unique=True),
        ),
        migrations.AddField(
            model_name="order",
            name="customer",
            field=models.ForeignKey(on_delete=models.CASCADE, to="accounts.user", null=True),
        ),
        migrations.RemoveField(model_name="user", name="legacy_phone"),
        migrations.AlterField(model_name="user", name="bio", field=models.TextField()),
        migrations.RunPython(backfill_names),
    ]
