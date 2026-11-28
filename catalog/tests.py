import io
from datetime import timedelta
from decimal import Decimal
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .forms import ProductForm, ProductReviewForm, ProductVariantForm
from .models import Category, Product, ProductImage, ProductReview, ProductVariant
from .templatetags.catalog_extras import brl
from .views import _facet_url, _parse_preco
from accounts.models import SellerReview
from auctions.models import Auction
from auctions.services import place_bid, publish as publish_auction
from orders.models import Order, PlatformConfig
from rewards.services import balance

def make_image(nome='foto.png'):
    buffer = io.BytesIO()
    Image.new('RGB', (2, 2), 'red').save(buffer, 'PNG')
    return SimpleUploadedFile(nome, buffer.getvalue(), content_type='image/png')

def big_file(nome='enorme.png'):
    return SimpleUploadedFile(nome, b'0' * (10 * 1024 * 1024 + 1), content_type='image/png')

class CatalogTestCase(TestCase):
    def setUp(self):
        self.seller = User.objects.create_user('vendedor', password='senha12345')
        self.buyer = User.objects.create_user('comprador', password='senha12345')
        self.jogos = Category.objects.create(name='Jogos', slug='jogos')
        self.consoles = Category.objects.create(name='Consoles', slug='consoles')

    def make_product(self, title='Zelda', price='200.00', quantity=5, seller=None, category=None, **kwargs):
        dados = {'published': True}
        dados.update(kwargs)
        product = Product.objects.create(
            category=category or self.jogos, seller=seller or self.seller, title=title, description='-', **dados,
        )
        if price is not None:
            ProductVariant.objects.create(product=product, name='Padrão', price=Decimal(price), quantity=quantity)
        return product

    def make_auction(self, title='Cartucho raro'):
        product = Product.objects.create(category=self.jogos, seller=self.seller, title=title, description='-')
        publish_auction(product, Auction(start_price=Decimal('50.00'), duration_days=7))
        return product

    def deliver(self, product, buyer=None, status='COMPLETED'):
        return Order.objects.create(
            buyer=buyer or self.buyer, product=product, variant=product.variants.first(),
            total_price=Decimal('100.00'), status=status,
        )

class PureHelperTests(TestCase):
    def test_parse_preco(self):
        casos = {
            '10': Decimal('10.00'), '1.234,56': Decimal('1234.56'), 'R$ 99,9': Decimal('99.90'),
            '12.5': Decimal('12.50'), '': None, 'abc': None, '-5': None, 'Infinity': None, 'NaN': None, None: None,
        }
        for entrada, esperado in casos.items():
            with self.subTest(entrada=entrada):
                self.assertEqual(_parse_preco(entrada), esperado)

    def test_facet_url(self):
        request = RequestFactory().get('/', {'q': 'zelda', 'page': '3', 'avaliacao': '4.0'})
        self.assertEqual(_facet_url(request, formato='leilao'), '?q=zelda&avaliacao=4.0&formato=leilao')
        self.assertEqual(_facet_url(request, avaliacao=None), '?q=zelda')
        self.assertEqual(_facet_url(RequestFactory().get('/', {'page': '2'})), '?')

    def test_brl(self):
        self.assertEqual(brl(1234.5), '1.234,50')
        self.assertEqual(brl(Decimal('0')), '0,00')
        self.assertEqual(brl('1000000'), '1.000.000,00')
        self.assertIsNone(brl(None))
        self.assertEqual(brl('abc'), 'abc')

class FormTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Jogos', slug='jogos')

    def dados(self, **extra):
        base = {'title': 'Zelda', 'category': self.category.pk, 'description': '-', 'condition': 'NEW'}
        base.update(extra)
        return base

    def test_trade_preferences_cleared_without_trade(self):
        form = ProductForm(self.dados(trade_preferences='PS5'))
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['trade_preferences'], '')

        form = ProductForm(self.dados(accepts_trade='on', trade_preferences='PS5'))
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['trade_preferences'], 'PS5')

    def test_auction_form_hides_trade_fields(self):
        form = ProductForm(auction=True)
        self.assertNotIn('accepts_trade', form.fields)
        self.assertNotIn('trade_preferences', form.fields)

    def test_variant_limits(self):
        self.assertFalse(ProductVariantForm({'name': 'A', 'price': '0', 'quantity': 1}).is_valid())
        self.assertFalse(ProductVariantForm({'name': 'A', 'price': '10', 'quantity': 0}).is_valid())
        self.assertTrue(ProductVariantForm({'name': 'A', 'price': '0.01', 'quantity': 1}).is_valid())

    def test_review_rating_steps(self):
        for nota, valido in (('3.5', True), ('3.7', False), ('0.4', False), ('5.1', False)):
            with self.subTest(nota=nota):
                self.assertEqual(ProductReviewForm({'rating': nota, 'comment': ''}).is_valid(), valido)

class CreateProductTests(CatalogTestCase):
    def dados(self, **extra):
        base = {'title': 'GTA VI', 'category': self.jogos.pk, 'description': 'Jogo novo', 'condition': 'NEW'}
        base.update(extra)
        return base

    def test_requires_login(self):
        url = reverse('create_product')
        self.assertRedirects(self.client.post(url, {}), f"{reverse('login')}?next={url}")

    def test_staff_redirected(self):
        staff = User.objects.create_user('equipe', password='senha12345', is_staff=True)
        self.client.force_login(staff)
        self.assertRedirects(self.client.post(reverse('create_product'), self.dados()), reverse('home'))
        self.assertFalse(Product.objects.exists())

    def test_creates_draft_and_goes_to_variants(self):
        self.client.force_login(self.seller)
        resposta = self.client.post(reverse('create_product'), self.dados())
        product = Product.objects.get(title='GTA VI')
        self.assertRedirects(resposta, reverse('manage_variants', args=[product.pk]))
        self.assertEqual(product.seller, self.seller)
        self.assertFalse(product.published)

    def test_auction_format_drops_trade(self):
        self.client.force_login(self.seller)
        resposta = self.client.post(reverse('create_product'), self.dados(formato='leilao', accepts_trade='on', trade_preferences='PS5'))
        product = Product.objects.get()
        self.assertRedirects(resposta, reverse('setup_auction', args=[product.pk]))
        self.assertFalse(product.accepts_trade)
        self.assertEqual(product.trade_preferences, '')

    def test_invalid_form(self):
        self.client.force_login(self.seller)
        resposta = self.client.post(reverse('create_product'), self.dados(title=''))
        self.assertEqual(resposta.status_code, 200)
        self.assertFalse(Product.objects.exists())

class ManageVariantsTests(CatalogTestCase):
    def setUp(self):
        super().setUp()
        self.product = self.make_product(price=None, published=False)
        self.url = reverse('manage_variants', args=[self.product.pk])

    def formset(self, *variantes):
        dados = {
            'variants-TOTAL_FORMS': str(len(variantes)), 'variants-INITIAL_FORMS': '0',
            'variants-MIN_NUM_FORMS': '1', 'variants-MAX_NUM_FORMS': '1000',
        }
        for i, (nome, preco, quantidade) in enumerate(variantes):
            dados.update({f'variants-{i}-name': nome, f'variants-{i}-price': preco, f'variants-{i}-quantity': quantidade})
        return dados

    def test_publishes_with_variants_and_images(self):
        self.client.force_login(self.seller)
        dados = self.formset(('PS5', '300.00', '2'), ('Xbox', '280.00', '1'))
        dados['images'] = [make_image('a.png'), make_image('b.png')]
        self.assertRedirects(self.client.post(self.url, dados), reverse('home'))
        self.product.refresh_from_db()
        self.assertTrue(self.product.published)
        self.assertEqual(self.product.variants.count(), 2)
        self.assertEqual(self.product.base_price, Decimal('280.00'))
        self.assertEqual(self.product.total_stock, 3)
        self.assertEqual(self.product.images.count(), 2)

    def test_requires_one_variant(self):
        self.client.force_login(self.seller)
        resposta = self.client.post(self.url, self.formset())
        self.assertEqual(resposta.status_code, 200)
        self.product.refresh_from_db()
        self.assertFalse(self.product.published)

    def test_image_limits(self):
        self.client.force_login(self.seller)
        dados = self.formset(('PS5', '300.00', '1'))
        dados['images'] = [make_image(f'{i}.png') for i in range(6)]
        resposta = self.client.post(self.url, dados)
        self.assertIn('no máximo 5', resposta.context['image_error'])

        dados = self.formset(('PS5', '300.00', '1'))
        dados['images'] = [big_file()]
        resposta = self.client.post(self.url, dados)
        self.assertIn('enorme.png', resposta.context['image_error'])
        self.assertFalse(self.product.variants.exists())

    def test_only_owner(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_auction_redirects_to_edit(self):
        leilao = self.make_auction()
        self.client.force_login(self.seller)
        self.assertRedirects(self.client.get(reverse('manage_variants', args=[leilao.pk])), reverse('edit_product', args=[leilao.pk]))

class EditProductTests(CatalogTestCase):
    def setUp(self):
        super().setUp()
        self.product = self.make_product()
        self.variant = self.product.variants.get()
        self.url = reverse('edit_product', args=[self.product.pk])

    def dados(self, **extra):
        base = {
            'title': 'Zelda TOTK', 'category': self.jogos.pk, 'description': '-', 'condition': 'USED',
            'variants-TOTAL_FORMS': '1', 'variants-INITIAL_FORMS': '1',
            'variants-MIN_NUM_FORMS': '1', 'variants-MAX_NUM_FORMS': '1000',
            'variants-0-id': self.variant.pk, 'variants-0-name': 'Padrão',
            'variants-0-price': '150.00', 'variants-0-quantity': '3',
        }
        base.update(extra)
        return base

    def test_owner_updates_product_and_variant(self):
        self.client.force_login(self.seller)
        self.assertRedirects(self.client.post(self.url, self.dados()), reverse('product_detail', args=[self.product.pk]))
        self.product.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.product.title, 'Zelda TOTK')
        self.assertEqual(self.variant.price, Decimal('150.00'))
        self.assertEqual(self.variant.quantity, 3)

    def test_other_user_gets_404(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.post(self.url, self.dados()).status_code, 404)

    def test_image_count_considers_deletions(self):
        imagens = [ProductImage.objects.create(product=self.product, image=make_image(f'{i}.png')) for i in range(5)]
        self.client.force_login(self.seller)
        resposta = self.client.post(self.url, self.dados(images=[make_image('nova.png')]))
        self.assertIn('no máximo 5', resposta.context['image_error'])

        dados = self.dados(images=[make_image('nova.png')], delete_images=[imagens[0].pk])
        self.client.post(self.url, dados)
        self.assertEqual(self.product.images.count(), 5)
        self.assertFalse(ProductImage.objects.filter(pk=imagens[0].pk).exists())

    def test_auction_edit_locked_after_bid(self):
        leilao = self.make_auction()
        url = reverse('edit_product', args=[leilao.pk])
        self.client.force_login(self.seller)
        dados = {'title': 'Cartucho', 'category': self.jogos.pk, 'description': '-', 'condition': 'USED', 'start_price': '80', 'duration_days': 3}
        self.client.post(url, dados)
        leilao.auction.refresh_from_db()
        self.assertEqual(leilao.auction.current_price, Decimal('80.00'))

        place_bid(leilao.auction.pk, self.buyer, Decimal('100.00'))
        dados.update(title='Cartucho editado', start_price='10')
        self.client.post(url, dados)
        leilao.refresh_from_db()
        leilao.auction.refresh_from_db()
        self.assertEqual(leilao.title, 'Cartucho editado')
        self.assertEqual(leilao.auction.start_price, Decimal('80.00'))

class PublicationTests(CatalogTestCase):
    def test_unpublish_and_republish(self):
        product = self.make_product()
        self.client.force_login(self.seller)
        self.client.get(reverse('unpublish_product', args=[product.pk]))
        product.refresh_from_db()
        self.assertTrue(product.published)

        self.client.post(reverse('unpublish_product', args=[product.pk]))
        product.refresh_from_db()
        self.assertFalse(product.published)

        self.client.post(reverse('republish_product', args=[product.pk]))
        product.refresh_from_db()
        self.assertTrue(product.published)

    def test_republish_requires_stock(self):
        product = self.make_product(quantity=0, published=False)
        self.client.force_login(self.seller)
        self.client.post(reverse('republish_product', args=[product.pk]))
        product.refresh_from_db()
        self.assertFalse(product.published)

    def test_auction_cannot_be_paused_or_republished(self):
        leilao = self.make_auction()
        self.client.force_login(self.seller)
        self.client.post(reverse('unpublish_product', args=[leilao.pk]))
        leilao.refresh_from_db()
        self.assertTrue(leilao.published)
        Product.objects.filter(pk=leilao.pk).update(published=False)
        self.client.post(reverse('republish_product', args=[leilao.pk]))
        leilao.refresh_from_db()
        self.assertFalse(leilao.published)

    def test_only_owner_can_change_publication(self):
        product = self.make_product()
        self.client.force_login(self.buyer)
        for nome in ('unpublish_product', 'republish_product', 'delete_product'):
            with self.subTest(nome=nome):
                self.assertEqual(self.client.post(reverse(nome, args=[product.pk])).status_code, 404)

class DeleteProductTests(CatalogTestCase):
    def test_draft_is_really_deleted(self):
        rascunho = self.make_product(price=None, published=False)
        self.client.force_login(self.seller)
        self.client.post(reverse('delete_product', args=[rascunho.pk]))
        self.assertFalse(Product.objects.filter(pk=rascunho.pk).exists())

    def test_listed_product_is_soft_deleted(self):
        product = self.make_product()
        self.deliver(product)
        self.client.force_login(self.seller)
        self.client.get(reverse('delete_product', args=[product.pk]))
        product.refresh_from_db()
        self.assertFalse(product.deleted)

        self.client.post(reverse('delete_product', args=[product.pk]))
        product.refresh_from_db()
        self.assertTrue(product.deleted)
        self.assertFalse(product.published)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(self.client.get(reverse('product_detail', args=[product.pk])).status_code, 404)

    def test_auction_with_bids_cannot_be_deleted(self):
        leilao = self.make_auction()
        place_bid(leilao.auction.pk, self.buyer, Decimal('60.00'))
        self.client.force_login(self.seller)
        self.client.post(reverse('delete_product', args=[leilao.pk]))
        leilao.refresh_from_db()
        self.assertFalse(leilao.deleted)
        self.assertEqual(leilao.auction.status, 'ACTIVE')

    def test_auction_without_bids_is_closed_and_deleted(self):
        leilao = self.make_auction()
        self.client.force_login(self.seller)
        self.client.post(reverse('delete_product', args=[leilao.pk]))
        leilao.refresh_from_db()
        leilao.auction.refresh_from_db()
        self.assertTrue(leilao.deleted)
        self.assertNotEqual(leilao.auction.status, 'ACTIVE')

class MyProductsTests(CatalogTestCase):
    def test_requires_login(self):
        url = reverse('my_products')
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")

    def test_lists_products_and_drafts(self):
        self.make_product('Publicado')
        self.make_product('Rascunho', price=None, published=False)
        self.make_product('Excluído', deleted=True)
        self.make_product('De outro', seller=self.buyer)
        self.client.force_login(self.seller)
        resposta = self.client.get(reverse('my_products'))
        self.assertEqual([p.title for p in resposta.context['produtos']], ['Publicado'])
        self.assertEqual([p.title for p in resposta.context['rascunhos']], ['Rascunho'])

class ProductDetailTests(CatalogTestCase):
    def test_review_flags(self):
        product = self.make_product()
        url = reverse('product_detail', args=[product.pk])
        self.assertFalse(self.client.get(url).context['can_review_product'])

        self.client.force_login(self.buyer)
        self.assertFalse(self.client.get(url).context['can_review_product'])
        self.deliver(product, status='DELIVERED')
        contexto = self.client.get(url).context
        self.assertTrue(contexto['can_review_product'])
        self.assertTrue(contexto['can_review_seller'])

        ProductReview.objects.create(product=product, reviewer=self.buyer, rating=Decimal('4.0'))
        contexto = self.client.get(url).context
        self.assertFalse(contexto['can_review_product'])
        self.assertTrue(contexto['already_reviewed_product'])

        self.client.force_login(self.seller)
        self.assertFalse(self.client.get(url).context['can_review_seller'])

    def test_ratings_are_averaged(self):
        product = self.make_product()
        outro = User.objects.create_user('outro', password='senha12345')
        ProductReview.objects.create(product=product, reviewer=self.buyer, rating=Decimal('5.0'))
        ProductReview.objects.create(product=product, reviewer=outro, rating=Decimal('4.0'))
        SellerReview.objects.create(seller=self.seller, reviewer=self.buyer, rating=Decimal('3.0'))
        contexto = self.client.get(reverse('product_detail', args=[product.pk])).context
        self.assertEqual(contexto['product_rating'], Decimal('4.5'))
        self.assertEqual(contexto['seller_rating'], Decimal('3.0'))

    def test_unknown_product(self):
        self.assertEqual(self.client.get(reverse('product_detail', args=[9999])).status_code, 404)

class ProductReviewTests(CatalogTestCase):
    def setUp(self):
        super().setUp()
        self.product = self.make_product()
        self.url = reverse('review_product', args=[self.product.pk])

    def test_requires_delivered_order(self):
        self.deliver(self.product, status='PAID')
        self.client.force_login(self.buyer)
        self.client.post(self.url, {'rating': '5.0'})
        self.assertFalse(ProductReview.objects.exists())

    def test_seller_and_staff_blocked(self):
        staff = User.objects.create_user('equipe', password='senha12345', is_staff=True)
        self.deliver(self.product, buyer=staff)
        for user in (self.seller, staff):
            self.client.force_login(user)
            self.client.post(self.url, {'rating': '5.0'})
        self.assertFalse(ProductReview.objects.exists())

    def test_review_with_comment_and_reward(self):
        self.deliver(self.product)
        self.client.force_login(self.buyer)
        self.assertRedirects(self.client.post(self.url, {'rating': '4.5', 'comment': 'Ótimo'}), reverse('product_detail', args=[self.product.pk]))
        review = ProductReview.objects.get()
        self.assertEqual(review.comment, 'Ótimo')
        self.assertEqual(balance(self.buyer), 20)

        self.client.post(self.url, {'rating': '1.0'})
        self.assertEqual(ProductReview.objects.count(), 1)

    def test_edit_only_once(self):
        ProductReview.objects.create(product=self.product, reviewer=self.buyer, rating=Decimal('2.0'))
        url = reverse('edit_product_review', args=[self.product.pk])
        self.client.force_login(self.buyer)
        self.client.post(url, {'rating': '4.0', 'comment': 'Melhorou'})
        review = ProductReview.objects.get()
        self.assertEqual(review.rating, Decimal('4.0'))
        self.assertTrue(review.edited)
        self.client.post(url, {'rating': '1.0', 'comment': ''})
        review.refresh_from_db()
        self.assertEqual(review.rating, Decimal('4.0'))

    def test_edit_without_review(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse('edit_product_review', args=[self.product.pk])).status_code, 404)

class SearchTests(CatalogTestCase):
    def search(self, **params):
        params.setdefault('q', 'jogo')
        resposta = self.client.get(reverse('home'), params)
        return [p.title for p in resposta.context['produtos']]

    def test_only_published_listed_with_stock(self):
        self.make_product('Jogo visível')
        self.make_product('Jogo rascunho', published=False)
        self.make_product('Jogo excluído', deleted=True)
        self.make_product('Jogo esgotado', quantity=0)
        self.make_product('Jogo sem variação', price=None)
        self.assertEqual(self.search(), ['Jogo visível'])

    def test_price_filter_accepts_br_format_and_swaps(self):
        self.make_product('Jogo barato', price='50.00')
        self.make_product('Jogo médio', price='1500.00')
        self.make_product('Jogo caro', price='3000.00')
        self.assertEqual(self.search(preco_min='1.000,00', preco_max='2.000,00'), ['Jogo médio'])
        self.assertEqual(self.search(preco_min='2000', preco_max='1000'), ['Jogo médio'])
        self.assertEqual(sorted(self.search(preco_min='abc')), ['Jogo barato', 'Jogo caro', 'Jogo médio'])

    def test_rating_filter(self):
        bom = self.make_product('Jogo bom')
        ruim = self.make_product('Jogo ruim')
        ProductReview.objects.create(product=bom, reviewer=self.buyer, rating=Decimal('4.5'))
        ProductReview.objects.create(product=ruim, reviewer=self.buyer, rating=Decimal('3.0'))
        self.assertEqual(self.search(avaliacao='4.5'), ['Jogo bom'])
        self.assertEqual(len(self.search(avaliacao='9')), 2)

    def test_format_filter(self):
        self.make_product('Jogo comum')
        self.make_product('Jogo troca', accepts_trade=True)
        self.make_auction('Jogo leilão')
        self.assertEqual(self.search(formato='leilao'), ['Jogo leilão'])
        self.assertEqual(sorted(self.search(formato='imediata')), ['Jogo comum', 'Jogo troca'])
        self.assertEqual(self.search(formato='troca'), ['Jogo troca'])

    def test_location_filter_uses_viewer_profile(self):
        vizinho = User.objects.create_user('vizinho', password='senha12345')
        vizinho.profile.city, vizinho.profile.uf = 'Taubaté', 'SP'
        vizinho.profile.save()
        longe = User.objects.create_user('longe', password='senha12345')
        longe.profile.city, longe.profile.uf = 'Recife', 'PE'
        longe.profile.save()
        mesmo_estado = User.objects.create_user('estado', password='senha12345')
        mesmo_estado.profile.city, mesmo_estado.profile.uf = 'Campinas', 'SP'
        mesmo_estado.profile.save()
        self.make_product('Jogo perto', seller=vizinho)
        self.make_product('Jogo longe', seller=longe)
        self.make_product('Jogo no estado', seller=mesmo_estado)

        self.buyer.profile.city, self.buyer.profile.uf = 'Taubaté', 'SP'
        self.buyer.profile.save()
        self.assertEqual(len(self.search(local='cidade')), 3)
        self.client.force_login(self.buyer)
        self.assertEqual(self.search(local='cidade'), ['Jogo perto'])
        self.assertEqual(sorted(self.search(local='estado')), ['Jogo no estado', 'Jogo perto'])

    def test_sorting(self):
        antigo = self.make_product('Jogo B', price='30.00')
        Product.objects.filter(pk=antigo.pk).update(created_at=timezone.now() - timedelta(days=1))
        self.make_product('Jogo A', price='90.00')
        sem_nota = self.make_product('Jogo C', price='60.00')
        ProductReview.objects.create(product=antigo, reviewer=self.buyer, rating=Decimal('5.0'))
        self.assertEqual(self.search(ordem='menor_preco'), ['Jogo B', 'Jogo C', 'Jogo A'])
        self.assertEqual(self.search(ordem='maior_preco'), ['Jogo A', 'Jogo C', 'Jogo B'])
        self.assertEqual(self.search(ordem='avaliacao')[0], 'Jogo B')
        self.assertEqual(self.search(ordem='qualquer')[-1], 'Jogo B')
        self.assertIn(sem_nota.title, self.search())

    def test_pagination(self):
        for i in range(25):
            self.make_product(f'Jogo {i}')
        self.assertEqual(len(self.search()), 24)
        self.assertEqual(len(self.search(page=2)), 1)

    def test_chips_and_clear_url(self):
        self.make_product('Jogo')
        filtros = self.client.get(reverse('home'), {'q': 'jogo', 'preco_min': '10', 'ordem': 'menor_preco'}).context['filtros']
        self.assertEqual([c['label'] for c in filtros['chips']], ['A partir de R$ 10,00'])
        self.assertEqual(filtros['limpar_url'], '?q=jogo&ordem=menor_preco')

    def test_category_page(self):
        self.make_product('Zelda')
        self.make_product('Switch', category=self.consoles)
        resposta = self.client.get(reverse('category_detail', args=['consoles']))
        self.assertEqual([p.title for p in resposta.context['produtos']], ['Switch'])
        self.assertEqual(self.client.get(reverse('category_detail', args=['nada'])).status_code, 404)
        self.assertContains(self.client.get(reverse('category_list')), 'Consoles')

class HomeShelvesTests(CatalogTestCase):
    def shelves(self):
        return {p['titulo']: [x.title for x in p['produtos']] for p in self.client.get(reverse('home')).context['prateleiras']}

    def test_best_sellers_ignore_unsold_orders(self):
        vendido = self.make_product('Vendido')
        cancelado = self.make_product('Cancelado')
        self.deliver(vendido)
        self.deliver(cancelado, status='CANCELLED')
        self.deliver(cancelado, status='PENDING')
        self.assertEqual(self.shelves()['Mais vendidos'], ['Vendido'])

    def test_empty_shelves_are_hidden(self):
        self.make_product('Único')
        prateleiras = self.shelves()
        self.assertNotIn('Mais vendidos', prateleiras)
        self.assertNotIn('Leilões terminando em breve', prateleiras)
        self.assertEqual(prateleiras['Novidades'], ['Único'])

    def test_home_categories_from_config(self):
        self.make_product('Zelda')
        self.make_product('Switch', category=self.consoles)
        self.assertIn('Jogos', self.shelves())
        PlatformConfig.load().home_categories.set([self.consoles])
        prateleiras = self.shelves()
        self.assertIn('Consoles', prateleiras)
        self.assertNotIn('Jogos', prateleiras)

    def test_shelf_size(self):
        for i in range(7):
            self.make_product(f'Jogo {i}')
        PlatformConfig.objects.update_or_create(pk=PlatformConfig.load().pk, defaults={'shelf_size': 5})
        self.assertEqual(len(self.shelves()['Novidades']), 5)

class AutocompleteTests(CatalogTestCase):
    def test_autocomplete(self):
        self.assertEqual(self.client.get(reverse('autocomplete')).json(), [])
        for i in range(10):
            self.make_product(f'Mario {i}')
        self.make_product('Mario oculto', published=False)
        resultado = self.client.get(reverse('autocomplete'), {'q': 'mario'}).json()
        self.assertEqual(len(resultado), 8)
        self.assertNotIn('Mario oculto', resultado)

class ManualContextTests(CatalogTestCase):
    def test_manual_template_present_for_known_pages(self):
        self.assertEqual(self.client.get(reverse('home')).context['manual_template'], 'manual/home.html')
        self.client.force_login(self.seller)
        self.assertEqual(self.client.get(reverse('my_products')).context['manual_template'], 'manual/my_products.html')