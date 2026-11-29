import django.core.validators
from decimal import Decimal
from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0017_order_commission_rate_platformconfig_min_margin_rate'),
    ]

    operations = [
        migrations.AlterField(
            model_name='platformconfig',
            name='coins_cashback_rate',
            field=models.DecimalField(decimal_places=2, default=Decimal('1.00'), help_text='Percentual do valor pago devolvido em MegaCoins (100 moedas = R$ 1,00), antes do multiplicador de nível do comprador; limitado ao orçamento do pedido que sobrar após cupons MegaGame e MegaCoins', max_digits=5, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(20)], verbose_name='Cashback em MegaCoins (%)'),
        ),
        migrations.AlterField(
            model_name='platformconfig',
            name='coins_max_redeem_rate',
            field=models.DecimalField(decimal_places=2, default=Decimal('10.00'), help_text='Desconto máximo por pedido; nunca ultrapassa a comissão menos a margem mínima, já que o desconto é custeado pela plataforma e o vendedor recebe o valor integral', max_digits=5, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)], verbose_name='Limite de uso de MegaCoins por pedido (%)'),
        ),
    ]