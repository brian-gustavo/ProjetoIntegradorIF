import re
from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from types import SimpleNamespace
from unittest import mock

from .context_processors import cart_count
from .forms import DisputeMessageForm, ExpenseForm, PlatformConfigForm
from .models import (
    Cart, CartItem, Commission, Dispute, DisputeEvidence, DisputeMessage, Expense, Order, PlatformConfig,
    ReturnRequest, commission_for, generate_tracking_code,
)
from .tracking import _etapas, simulate_tracking
from .views import (
    _auction_outcome, _concentracao, _create_mp_preference, _expected_total_matches, _get_period_range, _pct,
    _total_gastos, _trade_charge_label, _validate_evidence, _variacao,
)
from accounts.models import MercadoPagoAccount
from auctions.models import Auction
from auctions.services import publish as publish_auction
from catalog.models import Category, Product, ProductVariant
from catalog.tests import big_file, make_image
from coupons.models import Coupon
from rewards.models import CoinTransaction
from rewards.services import balance, sync_wallet

def messages_of(resposta):
    return [str(m) for m in get_messages(resposta.wsgi_request)]

class OrdersTestCase(TestCase):
    def setUp(self):
        self.seller = User.objects.create_user('vendedor', password='senha12345')
        self.buyer = User.objects.create_user('comprador', password='senha12345')
        self.outsider = User.objects.create_user('intruso', password='senha12345')
        self.staff = User.objects.create_user('equipe', password='senha12345', is_staff=True)
        self.category = Category.objects.create(name='Jogos', slug='jogos')
        self.product = self.make_product('Zelda', '100.00')
        self.variant = self.product.variants.get()

    def make_product(self, title, price, quantity=5, seller=None, **kwargs):
        product = Product.objects.create(
            category=self.category, seller=seller or self.seller, title=title, description='-', published=True, **kwargs,
        )
        ProductVariant.objects.create(product=product, name='Padrão', price=Decimal(price), quantity=quantity)
        return product

    def make_order(self, status='PAID', total='100.00', product=None, **kwargs):
        product = product or self.product
        return Order.objects.create(
            buyer=kwargs.pop('buyer', self.buyer), product=product, variant=product.variants.get(),
            total_price=Decimal(total), status=status, **kwargs,
        )

    def ago(self, **delta):
        return timezone.now() - timedelta(**delta)

    def backdate(self, order, dias):
        Order.objects.filter(pk=order.pk).update(updated_at=self.ago(days=dias))
        order.refresh_from_db()

    def fill_cart(self, *itens, user=None):
        cart, _ = Cart.objects.get_or_create(user=user or self.buyer)
        for product, quantidade in itens:
            CartItem.objects.create(cart=cart, product=product, variant=product.variants.get(), quantity=quantidade)
        return cart

    def connect_mp(self, seller=None):
        return MercadoPagoAccount.objects.create(user=seller or self.seller, mp_user_id='1', access_token='token-teste')

class OrderModelTests(OrdersTestCase):
    def test_amount_properties(self):
        order = Order(
            total_price=Decimal('200.00'), seller_coupon_discount=Decimal('20.00'),
            coins_discount=Decimal('5.00'), platform_coupon_discount=Decimal('8.00'), trade_fee=Decimal('2.50'),
        )
        self.assertEqual(order.sale_amount, Decimal('180.00'))
        self.assertEqual(order.platform_discount, Decimal('13.00'))
        self.assertEqual(order.amount_paid, Decimal('167.00'))
        self.assertEqual(order.amount_charged, Decimal('169.50'))

    def test_commission_uses_sale_amount(self):
        order = Order(total_price=Decimal('199.99'), seller_coupon_discount=Decimal('0.04'))
        dados = commission_for(order, Decimal('10.00'))
        self.assertEqual(dados['gross_amount'], Decimal('199.95'))
        self.assertEqual(dados['commission_amount'], Decimal('20.00'))
        self.assertEqual(dados['net_amount'], Decimal('179.95'))

    def test_tracking_code_format(self):
        for _ in range(20):
            self.assertRegex(generate_tracking_code(), r'^[A-Z]{2}\d{9}BR$')

    def test_platform_config_singleton(self):
        self.assertEqual(PlatformConfig.get_commission_rate(), Decimal('10.00'))
        self.assertFalse(PlatformConfig.objects.exists())
        config = PlatformConfig.load()
        self.assertEqual(PlatformConfig.load().pk, config.pk)
        self.assertEqual(PlatformConfig.objects.count(), 1)

    def test_reason_lists_ignore_blank_lines(self):
        config = PlatformConfig(dispute_reasons='  Defeito \n\n Outro ', return_reasons='Arrependimento')
        self.assertEqual(config.dispute_reason_list(), ['Defeito', 'Outro'])
        self.assertEqual(config.return_reason_list(), ['Arrependimento'])

    def test_cart_item_subtotal(self):
        item = CartItem(variant=self.variant, quantity=3)
        self.assertEqual(item.subtotal, Decimal('300.00'))

class ExpenseModelTests(TestCase):
    def test_monthly_occurrences_clamp_short_months(self):
        gasto = Expense(amount=Decimal('10'), date=date(2026, 1, 31), recurring=True)
        self.assertEqual(
            gasto.occurrences(date(2026, 1, 1), date(2026, 4, 30)),
            [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)],
        )
        self.assertEqual(gasto.occurrences(date(2028, 2, 1), date(2028, 2, 29)), [date(2028, 2, 29)])

    def test_occurrences_stop_at_end_date(self):
        gasto = Expense(amount=Decimal('10'), date=date(2026, 1, 15), recurring=True, end_date=date(2026, 3, 1))
        self.assertEqual(gasto.occurrences(date(2025, 1, 1), date(2026, 12, 31)), [date(2026, 1, 15), date(2026, 2, 15)])

    def test_occurrences_cross_year(self):
        gasto = Expense(amount=Decimal('10'), date=date(2025, 11, 5), recurring=True)
        self.assertEqual(gasto.occurrences(date(2025, 12, 1), date(2026, 1, 31)), [date(2025, 12, 5), date(2026, 1, 5)])

    def test_one_off_occurrence(self):
        gasto = Expense(amount=Decimal('10'), date=date(2026, 5, 10))
        self.assertEqual(gasto.occurrences(date(2026, 5, 1), date(2026, 5, 31)), [date(2026, 5, 10)])
        self.assertEqual(gasto.occurrences(date(2026, 6, 1), date(2026, 6, 30)), [])

    def test_between(self):
        def criar(descricao, data, **kwargs):
            return Expense.objects.create(description=descricao, amount=Decimal('10'), date=data, **kwargs)
        criar('dentro', date(2026, 5, 10))
        criar('fora', date(2026, 4, 10))
        criar('mensal ativo', date(2026, 1, 1), recurring=True)
        criar('mensal encerrado', date(2026, 1, 1), recurring=True, end_date=date(2026, 3, 1))
        criar('mensal futuro', date(2026, 7, 1), recurring=True)
        nomes = set(Expense.between(date(2026, 5, 1), date(2026, 5, 31)).values_list('description', flat=True))
        self.assertEqual(nomes, {'dentro', 'mensal ativo'})

    def test_total_gastos(self):
        lancamentos = [
            Expense(amount=Decimal('100'), date=date(2026, 1, 10), recurring=True),
            Expense(amount=Decimal('30'), date=date(2026, 2, 5)),
        ]
        self.assertEqual(_total_gastos(lancamentos, date(2026, 1, 1), date(2026, 3, 31)), Decimal('330'))

class FormTests(TestCase):
    def config_form(self, **extra):
        form = PlatformConfigForm(instance=PlatformConfig.load())
        dados = {nome: form[nome].value() for nome in form.fields if nome != 'home_categories'}
        dados.update(extra)
        return PlatformConfigForm(dados, instance=PlatformConfig.load())

    def test_reasons_are_normalized(self):
        form = self.config_form(dispute_reasons=' A \n\n B ')
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['dispute_reasons'], 'A\nB')

    def test_reasons_required_and_limited(self):
        self.assertIn('dispute_reasons', self.config_form(dispute_reasons='\n  \n').errors)
        self.assertIn('return_reasons', self.config_form(return_reasons='x' * 101).errors)

    def test_config_ranges(self):
        self.assertIn('commission_rate', self.config_form(commission_rate='101').errors)
        self.assertIn('shelf_size', self.config_form(shelf_size='4').errors)

    def test_expense_end_date(self):
        base = {'description': 'Servidor', 'category': 'INFRA', 'amount': '50', 'date': '2026-05-10'}
        form = ExpenseForm({**base, 'recurring': 'on', 'end_date': '2026-04-01'})
        self.assertIn('end_date', form.errors)

        form = ExpenseForm({**base, 'end_date': '2026-04-01'})
        self.assertTrue(form.is_valid())
        self.assertIsNone(form.cleaned_data['end_date'])

        self.assertIn('amount', ExpenseForm({**base, 'amount': '0'}).errors)

    def test_dispute_message_needs_text_or_image(self):
        self.assertFalse(DisputeMessageForm({'message': '   '}).is_valid())
        self.assertTrue(DisputeMessageForm({'message': ''}, has_images=True).is_valid())
        self.assertTrue(DisputeMessageForm({'message': 'Olá'}).is_valid())

class CartTests(OrdersTestCase):
    def add(self, product=None, user=None, **dados):
        product = product or self.product
        self.client.force_login(user or self.buyer)
        dados.setdefault('variant_id', product.variants.get().pk)
        dados.setdefault('quantity', 1)
        return self.client.post(reverse('add_to_cart', args=[product.pk]), dados)

    def cart_quantity(self):
        item = CartItem.objects.filter(cart__user=self.buyer).first()
        return item.quantity if item else 0

    def test_add_and_accumulate(self):
        self.assertRedirects(self.add(quantity=2), reverse('cart_detail'))
        self.add(quantity=3)
        self.assertEqual(self.cart_quantity(), 5)

    def test_quantity_above_stock(self):
        resposta = self.add(quantity=6)
        self.assertEqual(resposta.context['error'], 'Quantidade indisponível em estoque')
        self.add(quantity=4)
        self.add(quantity=2)
        self.assertEqual(self.cart_quantity(), 4)

    def test_non_numeric_quantity(self):
        resposta = self.add(quantity='abc')
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.context['error'], 'Quantidade inválida')
        self.assertEqual(self.cart_quantity(), 0)

    def test_quantity_below_one(self):
        for quantidade in ('0', '-1'):
            resposta = self.add(quantity=quantidade)
            self.assertEqual(resposta.status_code, 200)
            self.assertEqual(resposta.context['error'], 'A quantidade mínima é 1')
        self.assertFalse(CartItem.objects.exists())

    def test_blocked_buyers_and_products(self):
        self.assertRedirects(self.add(user=self.seller), reverse('home'))
        self.assertRedirects(self.add(user=self.staff), reverse('home'))

        leilao = Product.objects.create(category=self.category, seller=self.seller, title='Raro', description='-')
        publish_auction(leilao, Auction(start_price=Decimal('10.00'), duration_days=7))
        self.assertRedirects(self.add(product=leilao), reverse('product_detail', args=[leilao.pk]))
        self.assertFalse(CartItem.objects.exists())

    def test_variant_must_belong_to_product(self):
        outro = self.make_product('Mario', '50.00')
        self.assertEqual(self.add(variant_id=outro.variants.get().pk).status_code, 404)

    def test_update_item(self):
        cart = self.fill_cart((self.product, 2))
        item = cart.items.get()
        self.client.force_login(self.buyer)
        url = reverse('update_cart_item', args=[item.pk])
        for valor in ('abc', '0', '6'):
            with self.subTest(valor=valor):
                self.client.post(url, {'quantity': valor})
                item.refresh_from_db()
                self.assertEqual(item.quantity, 2)
        self.client.post(url, {'quantity': '4'})
        item.refresh_from_db()
        self.assertEqual(item.quantity, 4)

    def test_other_users_items_are_protected(self):
        item = self.fill_cart((self.product, 1)).items.get()
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse('remove_from_cart', args=[item.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('update_cart_item', args=[item.pk]), {'quantity': 2}).status_code, 404)

        self.client.force_login(self.buyer)
        self.client.get(reverse('remove_from_cart', args=[item.pk]))
        self.assertFalse(CartItem.objects.exists())

    def test_cart_page_total(self):
        self.fill_cart((self.product, 2), (self.make_product('Mario', '50.00'), 1))
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse('cart_detail')).context['total'], Decimal('250.00'))

    def test_cart_count_context_processor(self):
        self.fill_cart((self.product, 2), (self.make_product('Mario', '50.00'), 3))
        request = RequestFactory().get('/')
        request.user = self.buyer
        self.assertEqual(cart_count(request), {'cart_count': 5})
        request.user = self.outsider
        self.assertEqual(cart_count(request), {'cart_count': 0})
        request.user = self.staff
        self.assertEqual(cart_count(request), {})
        request.user = AnonymousUser()
        self.assertEqual(cart_count(request), {})

class CheckoutTests(OrdersTestCase):
    def checkout(self, dados=None):
        self.client.force_login(self.buyer)
        return self.client.post(reverse('checkout'), dados or {})

    def test_without_cart_or_items(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse('checkout')).status_code, 404)
        Cart.objects.create(user=self.buyer)
        self.assertRedirects(self.client.get(reverse('checkout')), reverse('cart_detail'))

    def test_insufficient_stock(self):
        self.fill_cart((self.product, 6))
        resposta = self.checkout()
        self.assertRedirects(resposta, reverse('cart_detail'))
        self.assertTrue(any('estoque suficiente' in m for m in messages_of(resposta)))
        self.assertFalse(Order.objects.exists())

    def test_creates_one_order_per_item_and_clears_cart(self):
        mario = self.make_product('Mario', '50.00', seller=self.outsider)
        self.fill_cart((self.product, 2), (mario, 1))
        resposta = self.checkout()
        self.assertRedirects(resposta, reverse('mp_pay_next'), fetch_redirect_response=False)
        pedidos = Order.objects.order_by('pk')
        self.assertEqual([(p.product, p.quantity, p.total_price, p.status) for p in pedidos], [
            (self.product, 2, Decimal('200.00'), 'PENDING'), (mario, 1, Decimal('50.00'), 'PENDING'),
        ])
        self.assertEqual(self.client.session['mp_pending_orders'], [p.pk for p in pedidos])
        self.assertFalse(CartItem.objects.exists())
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.quantity, 5)

    def test_pickup_only_when_product_accepts(self):
        retirada = self.make_product('Mario', '50.00', accepts_pickup=True)
        cart = self.fill_cart((self.product, 1), (retirada, 1))
        dados = {f'pickup_{item.pk}': '1' for item in cart.items.all()}
        self.checkout(dados)
        self.assertEqual(dict(Order.objects.values_list('product__title', 'pickup')), {'Zelda': False, 'Mario': True})

    def test_expected_total(self):
        self.fill_cart((self.product, 1))
        for esperado in ('99.00', 'abc'):
            with self.subTest(esperado=esperado):
                resposta = self.checkout({'total_esperado': esperado})
                self.assertEqual(resposta.status_code, 200)
                self.assertFalse(Order.objects.exists())
        self.checkout({'total_esperado': '100.00'})
        self.assertEqual(Order.objects.count(), 1)

    def test_expected_total_helper(self):
        factory = RequestFactory()
        quote = {'total': Decimal('10.00')}
        self.assertTrue(_expected_total_matches(factory.post('/', {}), quote))
        self.assertTrue(_expected_total_matches(factory.post('/', {'total_esperado': '10'}), quote))
        self.assertFalse(_expected_total_matches(factory.post('/', {'total_esperado': '1e999999999'}), quote))

    def test_review_page_renders(self):
        self.fill_cart((self.product, 1))
        self.client.force_login(self.buyer)
        resposta = self.client.get(reverse('checkout'))
        self.assertEqual(resposta.context['quote']['total'], Decimal('100.00'))
        self.assertFalse(Order.objects.exists())

class RevenueProtectionTests(OrdersTestCase):
    def test_platform_discounts_never_exceed_commission(self):
        CoinTransaction.objects.create(user=self.buyer, kind='ADJUST', amount=100000, description='Teste')
        Coupon.objects.create(code='MEGA10', kind='PERCENT', value=Decimal('10'))
        mario = self.make_product('Mario', '37.33', seller=self.outsider)
        self.fill_cart((self.product, 1), (mario, 3))
        self.client.force_login(self.buyer)
        self.client.post(reverse('checkout'), {'use_coins': '1'})

        taxa = PlatformConfig.get_commission_rate()
        for pedido in Order.objects.all():
            with self.subTest(pedido=pedido.product.title):
                comissao = commission_for(pedido, taxa)['commission_amount']
                self.assertLessEqual(pedido.platform_discount, comissao)

    def test_coins_fill_only_the_commission_left(self):
        CoinTransaction.objects.create(user=self.buyer, kind='ADJUST', amount=100000, description='Teste')
        Coupon.objects.create(code='MEGA4', kind='PERCENT', value=Decimal('4'))
        self.fill_cart((self.product, 1))
        self.client.force_login(self.buyer)
        self.client.post(reverse('checkout'), {'use_coins': '1'})
        pedido = Order.objects.get()
        self.assertEqual(pedido.platform_coupon_discount, Decimal('4.00'))
        self.assertEqual(pedido.coins_discount, Decimal('6.00'))
        self.assertEqual(pedido.platform_discount, Decimal('10.00'))

    def test_marketplace_fee_never_negative(self):
        pedido = self.make_order('PENDING', coins_discount=Decimal('15.00'))
        with mock.patch('orders.views.requests.post', return_value=mock.Mock(status_code=201, json=lambda: {})) as post:
            _create_mp_preference(self.seller, [pedido], mock.Mock(access_token='x'), RequestFactory().get('/'))
        self.assertEqual(post.call_args.kwargs['json']['marketplace_fee'], 0.0)

    def test_dashboard_net_commission_discounts_platform_costs(self):
        pedido = self.make_order('PENDING', coins_used=300, coins_discount=Decimal('3.00'), platform_coupon_discount=Decimal('5.00'))
        pedido.status = 'SHIPPED'
        pedido.save()
        from .views import _finalize_delivery
        _finalize_delivery(pedido)
        self.client.force_login(self.staff)
        moedas = self.client.get(reverse('admin_dashboard')).context['moedas']
        self.assertEqual(moedas['comissao_liquida'], Decimal('2.00'))

class MercadoPagoPaymentTests(OrdersTestCase):
    def pay(self, *pedidos, resposta_api=None):
        self.client.force_login(self.buyer)
        sessao = self.client.session
        sessao['mp_pending_orders'] = [p.pk for p in pedidos]
        sessao.save()
        with mock.patch('orders.views.requests.post', return_value=resposta_api) as post:
            resposta = self.client.get(reverse('mp_pay_next'))
        return resposta, post

    def test_no_pending_orders_goes_to_my_orders(self):
        pago = self.make_order('PAID')
        resposta, post = self.pay(pago)
        self.assertRedirects(resposta, reverse('my_orders'), fetch_redirect_response=False)
        post.assert_not_called()
        self.assertNotIn('mp_pending_orders', self.client.session)

    def test_seller_without_mp_account_is_skipped(self):
        pedido = self.make_order('PENDING')
        resposta, post = self.pay(pedido)
        self.assertRedirects(resposta, reverse('mp_pay_next'), fetch_redirect_response=False)
        post.assert_not_called()
        self.assertEqual(self.client.session['mp_pending_orders'], [])
        self.assertTrue(any('ainda não conectou o Mercado Pago' in m for m in messages_of(resposta)))

    def test_api_failure_shows_error(self):
        self.connect_mp()
        pedido = self.make_order('PENDING')
        resposta, _ = self.pay(pedido, resposta_api=mock.Mock(status_code=500))
        self.assertRedirects(resposta, reverse('cart_detail'), fetch_redirect_response=False)
        self.assertIn('Não foi possível iniciar o pagamento. Tente novamente.', messages_of(resposta))
        pedido.refresh_from_db()
        self.assertEqual(pedido.status, 'PENDING')

    def test_success_redirects_to_checkout_and_sends_split(self):
        self.connect_mp()
        pedido = self.make_order('PENDING', quantity=2, total='200.00')
        api = mock.Mock(status_code=201, json=lambda: {'init_point': 'https://mp.test/real', 'sandbox_init_point': 'https://mp.test/sandbox'})
        resposta, post = self.pay(pedido, resposta_api=api)
        self.assertRedirects(resposta, 'https://mp.test/sandbox', fetch_redirect_response=False)

        corpo = post.call_args.kwargs['json']
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer token-teste')
        self.assertEqual(corpo['external_reference'], str(pedido.pk))
        self.assertEqual(corpo['marketplace_fee'], 20.0)
        self.assertEqual(corpo['items'], [{'title': 'Zelda — Padrão', 'quantity': 2, 'unit_price': 100.0, 'currency_id': 'BRL'}])
        self.assertIn(f'seller_id={self.seller.pk}', corpo['notification_url'])

    def test_only_first_seller_charged_per_round(self):
        self.connect_mp()
        meu = self.make_order('PENDING')
        de_outro = self.make_order('PENDING', product=self.make_product('Mario', '50.00', seller=self.outsider))
        api = mock.Mock(status_code=201, json=lambda: {'init_point': 'https://mp.test/x'})
        _, post = self.pay(de_outro, meu, resposta_api=api)
        self.assertEqual(post.call_args.kwargs['json']['external_reference'], str(meu.pk))

    def test_discounted_order_is_single_item(self):
        pedido = self.make_order('PENDING', quantity=2, total='200.00', seller_coupon_discount=Decimal('20.00'), coins_discount=Decimal('5.00'))
        with mock.patch('orders.views.requests.post', return_value=mock.Mock(status_code=200, json=lambda: {})) as post:
            _create_mp_preference(self.seller, [pedido], mock.Mock(access_token='x'), RequestFactory().get('/'))
        corpo = post.call_args.kwargs['json']
        self.assertEqual(corpo['items'][0]['quantity'], 1)
        self.assertEqual(corpo['items'][0]['unit_price'], 175.0)
        self.assertEqual(corpo['marketplace_fee'], 13.0)

    def test_return_url_goes_back_to_payment_queue(self):
        self.client.force_login(self.buyer)
        self.assertRedirects(self.client.get(reverse('mp_return')), reverse('mp_pay_next'), fetch_redirect_response=False)

    def test_resume_payment(self):
        pago = self.make_order('PAID')
        pendente = self.make_order('PENDING')
        self.client.force_login(self.buyer)
        self.assertRedirects(self.client.get(reverse('resume_payment', args=[pago.pk])), reverse('my_orders'), fetch_redirect_response=False)
        resposta = self.client.get(reverse('resume_payment', args=[pendente.pk]))
        self.assertRedirects(resposta, reverse('mp_pay_next'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['mp_pending_orders'], [pendente.pk])

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse('resume_payment', args=[pendente.pk])).status_code, 404)

class WebhookTests(OrdersTestCase):
    def notify(self, api=None, query='', body=None):
        url = reverse('mp_webhook') + query
        with mock.patch('orders.views.requests.get', return_value=api) as get:
            resposta = self.client.post(url, body or {}, content_type='application/json')
        return resposta, get

    def test_get_is_acknowledged(self):
        self.assertEqual(self.client.get(reverse('mp_webhook')).json(), {'status': 'ok'})

    def test_ignored_without_ids_or_known_seller(self):
        resposta, get = self.notify(query=f'?seller_id={self.seller.pk}')
        self.assertEqual(resposta.json(), {'status': 'ignored'})
        resposta, get = self.notify(query='?data.id=1')
        self.assertEqual(resposta.json(), {'status': 'ignored'})
        resposta, get = self.notify(query=f'?data.id=1&seller_id={self.seller.pk}')
        self.assertEqual(resposta.json(), {'status': 'ignored'})
        get.assert_not_called()

    def test_api_error_returns_502(self):
        self.connect_mp()
        resposta, _ = self.notify(mock.Mock(status_code=404), query=f'?data.id=1&seller_id={self.seller.pk}')
        self.assertEqual(resposta.status_code, 502)

    def test_approved_payment_marks_pending_orders_paid(self):
        self.connect_mp()
        pendente = self.make_order('PENDING')
        cancelado = self.make_order('CANCELLED')
        pagamento = {'status': 'approved', 'external_reference': f'{pendente.pk},{cancelado.pk}'}
        resposta, get = self.notify(
            mock.Mock(status_code=200, json=lambda: pagamento), query=f'?seller_id={self.seller.pk}', body={'data': {'id': '77'}},
        )
        self.assertEqual(resposta.json(), {'status': 'ok'})
        self.assertTrue(get.call_args.args[0].endswith('/v1/payments/77'))
        pendente.refresh_from_db()
        cancelado.refresh_from_db()
        self.assertEqual(pendente.status, 'PAID')
        self.assertEqual(cancelado.status, 'CANCELLED')

    def test_approved_payment_forwards_trade_orders(self):
        self.connect_mp()
        pagamento = {'status': 'approved', 'external_reference': '5,6'}
        with mock.patch('orders.views.mark_trade_paid') as mark:
            self.notify(mock.Mock(status_code=200, json=lambda: pagamento), query=f'?id=9&seller_id={self.seller.pk}')
        mark.assert_called_once_with(['5', '6'])

    def test_pending_payment_changes_nothing(self):
        self.connect_mp()
        pedido = self.make_order('PENDING')
        pagamento = {'status': 'in_process', 'external_reference': str(pedido.pk)}
        self.notify(mock.Mock(status_code=200, json=lambda: pagamento), query=f'?data.id=1&seller_id={self.seller.pk}')
        pedido.refresh_from_db()
        self.assertEqual(pedido.status, 'PENDING')

class SellerFlowTests(OrdersTestCase):
    def act(self, nome, order, user=None, dados=None):
        self.client.force_login(user or self.seller)
        resposta = self.client.post(reverse(nome, args=[order.pk]), dados or {})
        order.refresh_from_db()
        return resposta

    def test_full_shipping_flow(self):
        pedido = self.make_order('PAID')
        self.act('confirm_order', pedido)
        self.assertEqual(pedido.status, 'CONFIRMED')
        self.act('mark_preparing', pedido)
        self.assertEqual(pedido.status, 'PREPARING')
        self.act('mark_shipped', pedido, dados={'tracking_code': ' QB123456789BR '})
        self.assertEqual(pedido.status, 'SHIPPED')
        self.assertEqual(pedido.tracking_code, 'QB123456789BR')

    def test_generated_tracking_code(self):
        pedido = self.make_order('PREPARING')
        self.act('mark_shipped', pedido)
        self.assertRegex(pedido.tracking_code, r'^[A-Z]{2}\d{9}BR$')

    def test_steps_out_of_order_are_ignored(self):
        pedido = self.make_order('PENDING')
        for nome in ('confirm_order', 'mark_preparing', 'mark_shipped', 'mark_ready_pickup', 'confirm_delivery_seller'):
            with self.subTest(nome=nome):
                self.act(nome, pedido)
                self.assertEqual(pedido.status, 'PENDING')

    def test_pickup_orders(self):
        pedido = self.make_order('PREPARING', pickup=True)
        self.act('mark_shipped', pedido)
        self.assertEqual(pedido.status, 'PREPARING')
        self.act('mark_ready_pickup', pedido)
        self.assertEqual(pedido.status, 'READY_PICKUP')
        self.act('confirm_delivery_seller', pedido)
        self.assertEqual(pedido.status, 'DELIVERED')

        normal = self.make_order('PREPARING')
        self.act('mark_ready_pickup', normal)
        self.assertEqual(normal.status, 'PREPARING')

    def test_seller_cancel(self):
        for status, esperado in (('PAID', 'CANCELLED'), ('CONFIRMED', 'CANCELLED'), ('PREPARING', 'CANCELLED'), ('SHIPPED', 'SHIPPED'), ('PENDING', 'PENDING')):
            with self.subTest(status=status):
                pedido = self.make_order(status)
                self.act('cancel_order_seller', pedido)
                self.assertEqual(pedido.status, esperado)

    def test_buyer_cancel(self):
        for status, esperado in (('PENDING', 'CANCELLED'), ('PAID', 'CANCELLED'), ('CONFIRMED', 'CONFIRMED'), ('SHIPPED', 'SHIPPED')):
            with self.subTest(status=status):
                pedido = self.make_order(status)
                self.act('cancel_order_buyer', pedido, user=self.buyer)
                self.assertEqual(pedido.status, esperado)

    def test_only_participants_can_act(self):
        pedido = self.make_order('PAID')
        for nome in ('confirm_order', 'mark_preparing', 'mark_shipped', 'mark_ready_pickup', 'cancel_order_seller',
                     'confirm_delivery_seller', 'accept_return', 'accept_no_return', 'confirm_return_received'):
            with self.subTest(nome=nome):
                self.assertEqual(self.act(nome, pedido, user=self.buyer).status_code, 404)
        for nome in ('cancel_order_buyer', 'confirm_delivery', 'complete_order', 'choose_pickup', 'request_return', 'contest_decision'):
            with self.subTest(nome=nome):
                self.assertEqual(self.act(nome, pedido, user=self.outsider).status_code, 404)

    def test_choose_pickup(self):
        aceita = self.make_order('PAID', product=self.make_product('Mario', '50.00', accepts_pickup=True))
        self.act('choose_pickup', aceita, user=self.buyer)
        self.assertTrue(aceita.pickup)

        nao_aceita = self.make_order('PAID')
        self.act('choose_pickup', nao_aceita, user=self.buyer)
        self.assertFalse(nao_aceita.pickup)

        enviado = self.make_order('SHIPPED', product=aceita.product)
        self.act('choose_pickup', enviado, user=self.buyer)
        self.assertFalse(enviado.pickup)

class DeliveryTests(OrdersTestCase):
    def confirm(self, pedido):
        self.client.force_login(self.buyer)
        self.client.post(reverse('confirm_delivery', args=[pedido.pk]))
        pedido.refresh_from_db()
        self.variant.refresh_from_db()

    def test_delivery_lowers_stock_and_records_commission(self):
        pedido = self.make_order('SHIPPED', quantity=2, total='200.00', seller_coupon_discount=Decimal('20.00'))
        self.confirm(pedido)
        self.assertEqual(pedido.status, 'DELIVERED')
        self.assertEqual(self.variant.quantity, 3)
        comissao = pedido.commission
        self.assertEqual((comissao.rate, comissao.gross_amount, comissao.commission_amount, comissao.net_amount),
                         (Decimal('10.00'), Decimal('180.00'), Decimal('18.00'), Decimal('162.00')))

        self.confirm(pedido)
        self.assertEqual(self.variant.quantity, 3)
        self.assertEqual(Commission.objects.count(), 1)

    def test_delivery_uses_current_commission_rate(self):
        PlatformConfig.objects.create(commission_rate=Decimal('12.50'))
        pedido = self.make_order('READY_PICKUP', pickup=True)
        self.confirm(pedido)
        self.assertEqual(pedido.commission.commission_amount, Decimal('12.50'))

    def test_free_order_has_no_commission(self):
        pedido = self.make_order('SHIPPED', total='0.00')
        self.confirm(pedido)
        self.assertEqual(pedido.status, 'DELIVERED')
        self.assertFalse(Commission.objects.exists())

    def test_cannot_deliver_before_shipping(self):
        pedido = self.make_order('PREPARING')
        self.confirm(pedido)
        self.assertEqual(pedido.status, 'PREPARING')
        self.assertEqual(self.variant.quantity, 5)

    def test_complete_order(self):
        for status, esperado in (('DELIVERED', 'COMPLETED'), ('RETURN_WINDOW', 'COMPLETED'), ('SHIPPED', 'SHIPPED')):
            with self.subTest(status=status):
                pedido = self.make_order(status)
                self.client.force_login(self.buyer)
                self.client.post(reverse('complete_order', args=[pedido.pk]))
                pedido.refresh_from_db()
                self.assertEqual(pedido.status, esperado)

class ReturnTests(OrdersTestCase):
    def setUp(self):
        super().setUp()
        self.pedido = self.make_order('SHIPPED')
        from .views import _finalize_delivery
        _finalize_delivery(self.pedido)
        self.variant.refresh_from_db()
        self.url = reverse('request_return', args=[self.pedido.pk])

    def request_return(self, **extra):
        dados = {'reason_category': 'Produto com defeito', 'description': 'Não liga'}
        dados.update(extra)
        self.client.force_login(self.buyer)
        resposta = self.client.post(self.url, dados)
        self.pedido.refresh_from_db()
        return resposta

    def test_request_with_evidence(self):
        self.assertRedirects(self.request_return(images=[make_image()]), reverse('my_orders'), fetch_redirect_response=False)
        self.assertEqual(self.pedido.status, 'RETURN_REQUESTED')
        self.assertEqual(self.pedido.return_request.images.count(), 1)

        self.request_return()
        self.assertEqual(ReturnRequest.objects.count(), 1)

    def test_invalid_reason(self):
        resposta = self.request_return(reason_category='Inventado')
        self.assertIn('reason_category', resposta.context['form'].errors)
        self.assertEqual(self.pedido.status, 'DELIVERED')

    def test_invalid_evidence(self):
        texto = SimpleUploadedFile('nota.txt', b'nao sou imagem', content_type='text/plain')
        resposta = self.request_return(images=[texto])
        self.assertIn('nota.txt', resposta.context['image_error'])
        self.assertEqual(self.pedido.status, 'DELIVERED')

    def test_window_expired(self):
        self.backdate(self.pedido, 8)
        self.request_return()
        self.assertEqual(self.pedido.status, 'DELIVERED')
        self.assertFalse(ReturnRequest.objects.exists())

    def test_seller_accepts_and_receives_return(self):
        self.request_return()
        self.client.force_login(self.seller)
        self.client.post(reverse('accept_return', args=[self.pedido.pk]))
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status, 'RETURN_ACCEPTED')

        self.client.post(reverse('confirm_return_received', args=[self.pedido.pk]))
        self.pedido.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.pedido.status, 'RETURNED')
        self.assertEqual(self.variant.quantity, 5)
        self.assertFalse(Commission.objects.exists())

    def test_seller_refunds_without_return(self):
        self.request_return()
        self.client.force_login(self.seller)
        self.client.post(reverse('accept_no_return', args=[self.pedido.pk]))
        self.pedido.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.pedido.status, 'CANCELLED_NO_RETURN')
        self.assertEqual(self.variant.quantity, 4)
        self.assertFalse(Commission.objects.exists())

    def test_seller_actions_need_return_request(self):
        self.client.force_login(self.seller)
        for nome in ('accept_return', 'accept_no_return', 'confirm_return_received'):
            self.client.post(reverse(nome, args=[self.pedido.pk]))
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status, 'DELIVERED')
        self.assertTrue(Commission.objects.exists())

class EvidenceValidationTests(TestCase):
    def test_limits(self):
        self.assertIsNone(_validate_evidence([]))
        self.assertIsNone(_validate_evidence([make_image()]))
        self.assertIn('no máximo 5', _validate_evidence([make_image() for _ in range(6)]))
        self.assertIn('enorme.png', _validate_evidence([big_file()]))
        texto = SimpleUploadedFile('a.txt', b'texto', content_type='text/plain')
        self.assertIn('a.txt', _validate_evidence([make_image(), texto]))

class DisputeTests(OrdersTestCase):
    def setUp(self):
        super().setUp()
        self.pedido = self.make_order('RETURN_REQUESTED')
        Commission.objects.create(order=self.pedido, **commission_for(self.pedido, Decimal('10.00')))
        self.return_request = ReturnRequest.objects.create(order=self.pedido, reason_category='Produto com defeito', description='-')

    def requested_days_ago(self, dias):
        ReturnRequest.objects.filter(pk=self.return_request.pk).update(created_at=self.ago(days=dias))

    def open(self, user, **extra):
        dados = {'reason_category': 'Produto com defeito', 'reason': 'Vendedor não respondeu'}
        dados.update(extra)
        self.client.force_login(user)
        resposta = self.client.post(reverse('open_dispute', args=[self.pedido.pk]), dados)
        self.pedido.refresh_from_db()
        return resposta

    def make_dispute(self):
        self.pedido.status = 'DISPUTE_OPEN'
        self.pedido.save()
        return Dispute.objects.create(order=self.pedido, opened_by=self.buyer, reason_category='Outro', reason='-')

    def test_buyer_waits_for_seller_response(self):
        resposta = self.open(self.buyer)
        self.assertRedirects(resposta, reverse('my_orders'), fetch_redirect_response=False)
        self.assertTrue(any('para responder à solicitação' in m for m in messages_of(resposta)))
        self.assertFalse(Dispute.objects.exists())

        self.requested_days_ago(4)
        resposta = self.open(self.buyer, images=[make_image()])
        disputa = Dispute.objects.get()
        self.assertRedirects(resposta, reverse('dispute_detail', args=[disputa.pk]))
        self.assertEqual(self.pedido.status, 'DISPUTE_OPEN')
        self.assertEqual(disputa.opened_by, self.buyer)
        self.assertEqual(disputa.evidences.count(), 1)

    def test_seller_can_contest_immediately(self):
        self.open(self.seller)
        self.assertEqual(Dispute.objects.get().opened_by, self.seller)

    def test_outsider_redirected(self):
        self.requested_days_ago(4)
        self.assertRedirects(self.open(self.outsider), reverse('home'))
        self.assertFalse(Dispute.objects.exists())

    def test_expired_return_request_completes_order(self):
        self.requested_days_ago(11)
        resposta = self.open(self.buyer)
        self.assertEqual(self.pedido.status, 'COMPLETED')
        self.assertTrue(any('prazo para abrir disputa' in m for m in messages_of(resposta)))
        self.assertFalse(Dispute.objects.exists())

    def test_expiration_also_runs_on_order_pages(self):
        self.requested_days_ago(9)
        self.client.force_login(self.buyer)
        self.client.get(reverse('my_orders'))
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status, 'RETURN_REQUESTED')

        self.requested_days_ago(10)
        self.client.force_login(self.seller)
        self.client.get(reverse('seller_orders'))
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status, 'COMPLETED')

    def test_detail_access_and_messages(self):
        disputa = self.make_dispute()
        url = reverse('dispute_detail', args=[disputa.pk])

        self.client.force_login(self.outsider)
        self.assertRedirects(self.client.get(url), reverse('home'))

        self.client.force_login(self.seller)
        self.assertIsNone(self.client.get(url).context['resolution_form'])
        self.client.post(url, {'send_message': '1', 'message': '   '})
        self.assertFalse(DisputeMessage.objects.exists())
        self.client.post(url, {'send_message': '1', 'message': 'Produto saiu perfeito'})
        self.client.post(url, {'send_message': '1', 'message': '', 'images': [make_image()]})
        self.assertEqual(DisputeMessage.objects.count(), 2)
        self.assertEqual(DisputeEvidence.objects.get().message, DisputeMessage.objects.latest('pk'))

        self.client.force_login(self.staff)
        self.assertIsNotNone(self.client.get(url).context['resolution_form'])

    def resolve(self, disputa, decisao, user=None):
        self.client.force_login(user or self.staff)
        self.client.post(reverse('resolve_dispute', args=[disputa.pk]), {'resolution': decisao, 'resolution_notes': 'Analisado'})
        disputa.refresh_from_db()
        self.pedido.refresh_from_db()

    def test_only_staff_resolves(self):
        disputa = self.make_dispute()
        self.resolve(disputa, 'seller', user=self.seller)
        self.assertEqual(disputa.status, 'OPEN')

    def test_resolution_in_favor_of_seller(self):
        disputa = self.make_dispute()
        Commission.objects.all().delete()
        self.resolve(disputa, 'seller')
        self.assertEqual(disputa.status, 'RESOLVED_SELLER')
        self.assertEqual(disputa.resolved_by, self.staff)
        self.assertEqual(disputa.resolution_notes, 'Analisado')
        self.assertIsNotNone(disputa.resolved_at)
        self.assertEqual(self.pedido.status, 'COMPLETED')
        self.assertEqual(self.pedido.commission.commission_amount, Decimal('10.00'))

    def test_resolution_with_return(self):
        disputa = self.make_dispute()
        self.resolve(disputa, 'buyer_return')
        self.assertEqual(disputa.status, 'RESOLVED_BUYER_RETURN')
        self.assertEqual(self.pedido.status, 'RETURN_ACCEPTED')

    def test_refund_resolution_removes_commission_and_returns_coins(self):
        self.pedido.coins_used = 500
        disputa = self.make_dispute()
        self.resolve(disputa, 'buyer_refund')
        self.assertEqual(disputa.status, 'RESOLVED_BUYER_REFUND')
        self.assertEqual(self.pedido.status, 'CANCELLED_NO_RETURN')
        self.assertFalse(Commission.objects.exists())
        sync_wallet(self.buyer)
        self.assertEqual(balance(self.buyer), 500)

    def test_resolved_dispute_is_final(self):
        disputa = self.make_dispute()
        self.resolve(disputa, 'buyer_return')
        self.resolve(disputa, 'seller')
        self.assertEqual(disputa.status, 'RESOLVED_BUYER_RETURN')

    def test_invalid_resolution(self):
        disputa = self.make_dispute()
        self.resolve(disputa, 'qualquer')
        self.assertEqual(disputa.status, 'OPEN')

    def test_dispute_list(self):
        aberta = self.make_dispute()
        resolvido = self.make_order('DISPUTE_OPEN')
        Dispute.objects.create(order=resolvido, opened_by=self.buyer, reason='-', status='RESOLVED_SELLER')
        self.client.force_login(self.buyer)
        self.assertRedirects(self.client.get(reverse('dispute_list')), reverse('home'))
        self.client.force_login(self.staff)
        self.assertEqual(list(self.client.get(reverse('dispute_list')).context['disputes']), [aberta])

class ContestDecisionTests(OrdersTestCase):
    def contest(self, pedido):
        self.client.force_login(self.buyer)
        self.client.post(reverse('contest_decision', args=[pedido.pk]), {'reason_category': 'Outro', 'reason': 'Não concordo'})
        pedido.refresh_from_db()

    def test_within_window(self):
        pedido = self.make_order('CANCELLED_NO_RETURN')
        self.contest(pedido)
        self.assertEqual(pedido.status, 'DISPUTE_OPEN')
        self.assertEqual(pedido.dispute.reason, 'Não concordo')

    def test_after_window(self):
        pedido = self.make_order('CANCELLED_NO_RETURN')
        self.backdate(pedido, 8)
        self.contest(pedido)
        self.assertEqual(pedido.status, 'CANCELLED_NO_RETURN')
        self.assertFalse(Dispute.objects.exists())

    def test_other_statuses(self):
        pedido = self.make_order('COMPLETED')
        self.contest(pedido)
        self.assertFalse(Dispute.objects.exists())

class MyOrdersFlagsTests(OrdersTestCase):
    def orders(self):
        self.client.force_login(self.buyer)
        return {o.pk: o for o in self.client.get(reverse('my_orders')).context['orders']}

    def test_return_and_contest_flags(self):
        entregue = self.make_order('DELIVERED')
        antigo = self.make_order('DELIVERED')
        self.backdate(antigo, 8)
        cancelado = self.make_order('CANCELLED_NO_RETURN')
        pedidos = self.orders()
        self.assertTrue(pedidos[entregue.pk].can_request_return)
        self.assertFalse(pedidos[antigo.pk].can_request_return)
        self.assertTrue(pedidos[cancelado.pk].can_contest)

    def test_dispute_dates(self):
        pedido = self.make_order('RETURN_REQUESTED')
        ReturnRequest.objects.create(order=pedido, reason_category='Outro', description='-')
        info = self.orders()[pedido.pk]
        self.assertFalse(info.can_open_dispute)
        self.assertEqual(info.dispute_closes_at - info.dispute_opens_at, timedelta(days=7))

    def test_only_own_orders(self):
        self.make_order('PAID', buyer=self.outsider)
        self.assertEqual(self.orders(), {})

class TrackingTests(OrdersTestCase):
    def test_not_tracked(self):
        self.assertIsNone(simulate_tracking(self.make_order('SHIPPED', pickup=True, tracking_code='AB123456789BR')))
        self.assertIsNone(simulate_tracking(self.make_order('SHIPPED')))
        self.assertIsNone(simulate_tracking(self.make_order('PREPARING', tracking_code='AB123456789BR')))

    def test_shipped_just_now_only_posted(self):
        pedido = self.make_order('SHIPPED', tracking_code='AB123456789BR')
        rastreio = simulate_tracking(pedido)
        self.assertFalse(rastreio['entregue'])
        self.assertEqual([e['titulo'] for e in rastreio['eventos']], ['Objeto postado'])
        self.assertIsNotNone(rastreio['previsao'])
        self.assertEqual(simulate_tracking(pedido)['eventos'], rastreio['eventos'])

    def test_delivered_ends_with_delivery(self):
        pedido = self.make_order('SHIPPED', tracking_code='AB123456789BR')
        Order.objects.filter(pk=pedido.pk).update(status='DELIVERED', created_at=self.ago(days=5), updated_at=self.ago(days=1))
        pedido.refresh_from_db()
        rastreio = simulate_tracking(pedido)
        self.assertTrue(rastreio['entregue'])
        self.assertEqual(rastreio['eventos'][0]['titulo'], 'Objeto entregue ao destinatário')
        momentos = [e['momento'] for e in rastreio['eventos']]
        self.assertEqual(momentos, sorted(momentos, reverse=True))

    def test_route_skips_transfer_inside_same_state(self):
        self.assertEqual(len(_etapas(('Campinas', 'SP'), ('Ribeirão Preto', 'SP'))), 5)
        etapas = _etapas(('Campinas', 'SP'), ('Niterói', 'RJ'))
        self.assertEqual(len(etapas), 6)
        self.assertIn('SÃO PAULO - SP', etapas[2][3][0])

class SellerDashboardTests(OrdersTestCase):
    def test_totals(self):
        entregue = self.make_order('DELIVERED', quantity=2, total='200.00', seller_coupon_discount=Decimal('20.00'))
        concluido = self.make_order('COMPLETED', total='100.00')
        for pedido in (entregue, concluido):
            Commission.objects.create(order=pedido, **commission_for(pedido, Decimal('10.00')))
        self.make_order('PAID')
        self.make_order('PREPARING')
        self.make_order('CANCELLED')
        self.make_order('COMPLETED', product=self.make_product('De outro', '999.00', seller=self.outsider))

        self.client.force_login(self.seller)
        ctx = self.client.get(reverse('seller_dashboard')).context
        self.assertEqual(ctx['total_vendas'], 3)
        self.assertEqual(ctx['total_bruto'], Decimal('280.00'))
        self.assertEqual(ctx['total_cupons'], Decimal('20.00'))
        self.assertEqual(ctx['total_comissao'], Decimal('28.00'))
        self.assertEqual(ctx['total_liquido'], Decimal('252.00'))
        self.assertEqual(ctx['pendentes'], 2)
        self.assertEqual(ctx['produto_mais_vendido']['product__title'], 'Zelda')
        self.assertFalse(ctx['mp_connected'])
        self.connect_mp()
        self.assertTrue(self.client.get(reverse('seller_dashboard')).context['mp_connected'])

class ReportHelperTests(TestCase):
    def test_period_presets(self):
        factory = RequestFactory()
        hoje = timezone.now().date()
        periodo = _get_period_range(factory.get('/', {'periodo': '7d'}))
        self.assertEqual((periodo['inicio'], periodo['fim'], periodo['dias']), (hoje - timedelta(days=6), hoje, 7))
        self.assertEqual(periodo['fim_anterior'], periodo['inicio'] - timedelta(days=1))
        self.assertEqual((periodo['fim_anterior'] - periodo['inicio_anterior']).days + 1, 7)
        self.assertEqual(_get_period_range(factory.get('/', {'periodo': 'mes'}))['inicio'], hoje.replace(day=1))
        self.assertEqual(_get_period_range(factory.get('/', {'periodo': 'ano'}))['inicio'], hoje.replace(month=1, day=1))
        self.assertEqual(_get_period_range(factory.get('/', {'periodo': 'xyz'}))['preset'], '30d')

    def test_custom_period(self):
        factory = RequestFactory()
        periodo = _get_period_range(factory.get('/', {'periodo': 'personalizado', 'inicio': '2026-03-01', 'fim': '2026-03-10'}))
        self.assertEqual(periodo['dias'], 10)
        self.assertEqual(periodo['inicio_anterior'], date(2026, 2, 19))
        self.assertEqual(periodo['fim_anterior'], date(2026, 2, 28))
        invalido = _get_period_range(factory.get('/', {'periodo': 'personalizado', 'inicio': 'ontem'}))
        self.assertEqual((invalido['preset'], invalido['dias']), ('30d', 30))

        invertido = _get_period_range(factory.get('/', {'periodo': 'personalizado', 'inicio': '2026-03-10', 'fim': '2026-03-01'}))
        self.assertEqual((invertido['inicio'], invertido['fim'], invertido['dias']), (date(2026, 3, 1), date(2026, 3, 10), 10))

    def test_percentages(self):
        self.assertIsNone(_variacao(Decimal('10'), Decimal('0')))
        self.assertEqual(_variacao(Decimal('150'), Decimal('100')), 50.0)
        self.assertEqual(_variacao(Decimal('50'), Decimal('100')), -50.0)
        self.assertEqual(_pct(1, 4), 25.0)
        self.assertEqual(_pct(1, 0), 0.0)

    def test_concentration(self):
        self.assertIsNone(_concentracao([], 0))
        linhas = [{'participacao': p} for p in (50.0, 30.0, 20.0)]
        dados = _concentracao(linhas, 100)
        self.assertEqual((dados['hhi'], dados['nivel'], dados['pareto_n'], dados['pareto'], dados['top5']), (3800.0, 'alta', 1, 50.0, 100.0))
        self.assertEqual(_concentracao([{'participacao': 10.0}] * 10, 100)['nivel'], 'baixa')
        self.assertEqual(_concentracao([{'participacao': 40.0}, {'participacao': 30.0}, {'participacao': 30.0}], 100)['nivel'], 'alta')
        self.assertEqual(_concentracao([{'participacao': 20.0}] * 5, 100)['nivel'], 'moderada')

    def test_auction_outcome(self):
        def leilao(**kw):
            base = {'bought_now': False, 'order_id': None, 'status': 'UNSOLD', 'bid_count': 0, 'ended_early': False}
            base.update(kw)
            return SimpleNamespace(**base)
        self.assertEqual(_auction_outcome(leilao(bought_now=True, status='SOLD'), set()), 'comprar_agora')
        self.assertEqual(_auction_outcome(leilao(order_id=7, status='SOLD'), {7}), 'segunda_chance')
        self.assertEqual(_auction_outcome(leilao(order_id=7, status='SOLD'), set()), 'lance')
        self.assertEqual(_auction_outcome(leilao(), set()), 'sem_lances')
        self.assertEqual(_auction_outcome(leilao(bid_count=3), set()), 'reserva')
        self.assertEqual(_auction_outcome(leilao(bid_count=3, ended_early=True), set()), 'vendedor')

    def test_trade_charge_label(self):
        self.assertEqual(_trade_charge_label(Order(total_price=Decimal('10'), trade_fee=Decimal('0'))), 'Volta')
        self.assertEqual(_trade_charge_label(Order(total_price=Decimal('0'), trade_fee=Decimal('2.50'))), 'Taxa da troca')
        self.assertEqual(_trade_charge_label(Order(total_price=Decimal('10'), trade_fee=Decimal('2.50'))), 'Volta e taxa da troca')

class AdminDashboardTests(OrdersTestCase):
    def config_data(self, **extra):
        form = PlatformConfigForm(instance=PlatformConfig.load())
        dados = {nome: form[nome].value() for nome in form.fields if nome != 'home_categories'}
        dados.update(extra)
        return dados

    def test_staff_only(self):
        for nome in ('admin_dashboard', 'admin_dashboard_pdf'):
            with self.subTest(nome=nome):
                self.client.force_login(self.seller)
                self.assertRedirects(self.client.get(reverse(nome)), reverse('home'))

    def test_report_numbers(self):
        for status, total in (('COMPLETED', '100.00'), ('DELIVERED', '300.00')):
            pedido = self.make_order(status, total=total)
            Commission.objects.create(order=pedido, **commission_for(pedido, Decimal('10.00')))
        self.make_order('CANCELLED')
        self.client.force_login(self.staff)
        ctx = self.client.get(reverse('admin_dashboard')).context
        self.assertEqual(ctx['total_transacionado'], Decimal('400.00'))
        self.assertEqual(ctx['gmv_atual'], Decimal('400.00'))
        self.assertEqual(ctx['comissao_periodo'], Decimal('40.00'))
        self.assertEqual(ctx['pedidos_periodo'], 2)
        self.assertEqual(ctx['ticket_medio'], Decimal('200.00'))
        self.assertEqual(ctx['ranking']['linhas'][0]['vendedor'], 'vendedor')
        self.assertEqual(ctx['categorias'][0]['categoria'], 'Jogos')
        self.assertEqual(ctx['saude']['cancelados'], 1)

    def test_expenses_reduce_result(self):
        pedido = self.make_order('COMPLETED', total='500.00')
        Commission.objects.create(order=pedido, **commission_for(pedido, Decimal('10.00')))
        Expense.objects.create(description='Servidor', amount=Decimal('30.00'), date=timezone.localdate())
        self.client.force_login(self.staff)
        gastos = self.client.get(reverse('admin_dashboard')).context['gastos']
        self.assertEqual(gastos['receita'], Decimal('50.00'))
        self.assertEqual(gastos['total'], Decimal('30.00'))
        self.assertEqual(gastos['resultado'], Decimal('20.00'))
        self.assertEqual(gastos['margem'], 40.0)

    def test_save_config(self):
        self.client.force_login(self.staff)
        resposta = self.client.post(reverse('admin_dashboard'), self.config_data(commission_rate='12.00'))
        self.assertRedirects(resposta, reverse('admin_dashboard') + '#configuracoes', fetch_redirect_response=False)
        self.assertEqual(PlatformConfig.get_commission_rate(), Decimal('12.00'))

        resposta = self.client.post(reverse('admin_dashboard'), self.config_data(commission_rate='15.00', return_reasons=''))
        self.assertEqual(resposta.status_code, 200)
        self.assertIn('Configuração inválida', messages_of(resposta))
        self.assertEqual(PlatformConfig.get_commission_rate(), Decimal('12.00'))

    def test_pdf(self):
        self.client.force_login(self.staff)
        resposta = self.client.get(reverse('admin_dashboard_pdf'), {'periodo': 'personalizado', 'inicio': '2026-01-01', 'fim': '2026-01-31'})
        self.assertEqual(resposta['Content-Type'], 'application/pdf')
        self.assertIn('relatorio-megagame-2026-01-01-a-2026-01-31.pdf', resposta['Content-Disposition'])
        self.assertTrue(resposta.content.startswith(b'%PDF'))

    def test_month_buckets_for_long_periods(self):
        self.client.force_login(self.staff)
        pedido = self.make_order('COMPLETED')
        Commission.objects.create(order=pedido, **commission_for(pedido, Decimal('10.00')))
        ctx = self.client.get(reverse('admin_dashboard'), {'periodo': 'personalizado', 'inicio': '2020-01-01', 'fim': timezone.localdate().isoformat()}).context
        self.assertTrue(all(re.fullmatch(r'\d{2}/\d{4}', label) for label in ctx['serie']['labels']))

class ExpenseViewTests(OrdersTestCase):
    def dados(self, **extra):
        base = {'description': 'Servidor', 'category': 'INFRA', 'amount': '49.90', 'date': '2026-05-10'}
        base.update(extra)
        return base

    def test_post_only_and_staff_only(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('create_expense')).status_code, 405)
        self.client.force_login(self.seller)
        self.assertRedirects(self.client.post(reverse('create_expense'), self.dados()), reverse('home'))
        self.assertFalse(Expense.objects.exists())

    def test_create_edit_delete(self):
        self.client.force_login(self.staff)
        resposta = self.client.post(reverse('create_expense') + '?periodo=7d', self.dados())
        self.assertRedirects(resposta, reverse('admin_dashboard') + '?periodo=7d#gastos', fetch_redirect_response=False)
        gasto = Expense.objects.get()
        self.assertEqual(gasto.created_by, self.staff)

        self.client.post(reverse('edit_expense', args=[gasto.pk]), self.dados(amount='59.90', recurring='on'))
        gasto.refresh_from_db()
        self.assertEqual(gasto.amount, Decimal('59.90'))
        self.assertTrue(gasto.recurring)
        self.assertEqual(gasto.created_by, self.staff)

        self.client.post(reverse('delete_expense', args=[gasto.pk]))
        self.assertFalse(Expense.objects.exists())

    def test_invalid_expense_rerenders_dashboard(self):
        self.client.force_login(self.staff)
        resposta = self.client.post(reverse('create_expense'), self.dados(recurring='on', end_date='2026-01-01'))
        self.assertEqual(resposta.status_code, 200)
        self.assertIn('end_date', resposta.context['expense_form'].errors)
        self.assertFalse(Expense.objects.exists())

    def test_unknown_expense(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(reverse('edit_expense', args=[999]), self.dados()).status_code, 404)
        self.assertEqual(self.client.post(reverse('delete_expense', args=[999])).status_code, 404)