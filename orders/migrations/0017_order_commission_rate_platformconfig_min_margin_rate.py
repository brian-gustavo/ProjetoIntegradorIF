import django.core.validators
from decimal import Decimal
from django.db import migrations, models
from django.db.models import OuterRef, Subquery

def preencher_taxa(apps, schema_editor):
    Order = apps.get_model('orders', 'Order')
    Commission = apps.get_model('orders', 'Commission')
    PlatformConfig = apps.get_model('orders', 'PlatformConfig')

    config = PlatformConfig.objects.first()
    atual = config.commission_rate if config else Decimal('10.00')
    Order.objects.update(commission_rate=Subquery(Commission.objects.filter(order=OuterRef('pk')).values('rate')[:1]))
    Order.objects.filter(commission_rate__isnull=True).update(commission_rate=atual)

class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0016_expense'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='commission_rate',
            field=models.DecimalField(decimal_places=2, max_digits=5, null=True, verbose_name='Taxa de comissão aplicada (%)'),
        ),
        migrations.RunPython(preencher_taxa, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='order',
            name='commission_rate',
            field=models.DecimalField(decimal_places=2, max_digits=5, verbose_name='Taxa de comissão aplicada (%)'),
        ),
        migrations.AddField(
            model_name='platformconfig',
            name='min_margin_rate',
            field=models.DecimalField(decimal_places=2, default=Decimal('2.00'), help_text='Parte da comissão de cada venda que a plataforma sempre retém; o restante é o orçamento para cupons MegaGame, MegaCoins e cashback, nessa ordem', max_digits=5, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)], verbose_name='Margem mínima por venda (%)'),
        ),
    ]