from django.db import migrations, models
from django.db.models import Q


def mark_first_source_primary(apps, schema_editor):
    RequestServiceSource = apps.get_model("hub", "RequestServiceSource")
    seen = set()
    for source in RequestServiceSource.objects.order_by("request_id", "pk").iterator():
        if source.request_id in seen:
            continue
        seen.add(source.request_id)
        RequestServiceSource.objects.filter(pk=source.pk).update(is_primary=True)


class Migration(migrations.Migration):

    dependencies = [
        ("hub", "0077_request_service_sources"),
    ]

    operations = [
        migrations.AddField(
            model_name="requestservicesource",
            name="is_primary",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(mark_first_source_primary, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="requestservicesource",
            constraint=models.UniqueConstraint(
                condition=Q(is_primary=True),
                fields=("request",),
                name="unique_primary_req_service_source",
            ),
        ),
    ]
