from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("accounts", "0042_user_changes")]

    operations = [
        migrations.RunSQL("SET lock_timeout = '5s'", migrations.RunSQL.noop),
        AddIndexConcurrently(model_name="order", index=models.Index(fields=["created_at"], name="order_created_idx")),
        migrations.AddField(model_name="user", name="nickname", field=models.CharField(max_length=40, null=True)),
    ]
