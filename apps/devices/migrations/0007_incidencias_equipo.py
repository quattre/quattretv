import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('devices', '0006_cortes_conexion'),
    ]

    operations = [
        migrations.CreateModel(
            name='IncidenciaEquipo',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('tipo', models.CharField(choices=[('hdmi', 'Tele desconectada (HDMI)'), ('hdmi_parpadeo', 'Parpadeo del HDMI'), ('arranque', 'Encendido o reinicio'), ('imagen', 'Corte de imagen'), ('sd', 'Salida en SD (576i/480i)'), ('firmware', 'Firmware')], db_index=True, max_length=20)),
                ('inicio', models.DateTimeField(db_index=True)),
                ('fin', models.DateTimeField()),
                ('veces', models.PositiveIntegerField(default=1)),
                ('detalle', models.CharField(blank=True, max_length=200)),
                ('device', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='incidencias', to='devices.device')),
            ],
            options={
                'verbose_name': 'incidencia del equipo',
                'verbose_name_plural': 'incidencias del equipo',
                'ordering': ['-fin'],
                'indexes': [models.Index(fields=['device', 'tipo', '-fin'], name='devices_incid_dev_tipo_fin')],
            },
        ),
    ]
