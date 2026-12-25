import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('hub', '0076_raster_file_fields'),
    ]

    operations = [
        migrations.CreateModel(
            name='RequestServiceSource',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('request', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='service_sources', to='hub.request')),
                ('sqr', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='service_references', to='hub.sqrsubmission')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('request', 'sqr'), name='unique_req_service_source')],
            },
        ),
    ]
