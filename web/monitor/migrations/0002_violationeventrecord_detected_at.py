from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("monitor", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="violationeventrecord",
            name="detected_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
