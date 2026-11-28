from decimal import Decimal
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from unittest import mock
from urllib.parse import parse_qs, urlparse

from .forms import ProfileDetailForm, ReviewForm
from .models import MercadoPagoAccount, Profile, SellerReview
from catalog.models import Category, Product, ProductVariant
from orders.models import Order
from rewards.services import balance

class AccountsTestCase(TestCase):
    def setUp(self):
        self.seller = User.objects.create_user('vendedor', email='vendedor@exemplo.com', password='senha12345')
        self.buyer = User.objects.create_user('comprador', email='comprador@exemplo.com', password='senha12345')
        categoria = Category.objects.create(name='Jogos', slug='jogos')
        self.product = Product.objects.create(category=categoria, seller=self.seller, title='Zelda', description='-', published=True)
        self.variant = ProductVariant.objects.create(product=self.product, name='Padrão', price=Decimal('200.00'), quantity=5)

    def make_order(self, status='COMPLETED', buyer=None):
        return Order.objects.create(
            buyer=buyer or self.buyer, product=self.product, variant=self.variant,
            total_price=Decimal('200.00'), status=status,
        )

class RegisterTests(TestCase):
    def dados(self, **extra):
        base = {
            'username': 'exemplo', 'email': 'exemplo@gmail.com',
            'password1': 'loremipsum123', 'password2': 'loremipsum123',
            'city': 'Campos do Jordão', 'uf': 'SP',
        }
        base.update(extra)
        return base

    def test_valid_registration_saves_profile(self):
        resposta = self.client.post(reverse('register'), self.dados())
        self.assertRedirects(resposta, reverse('login'))
        user = User.objects.get(username='exemplo')
        self.assertEqual(user.profile.city, 'Campos do Jordão')
        self.assertEqual(user.profile.uf, 'SP')

    def test_duplicate_email(self):
        User.objects.create_user('outro', email='exemplo@gmail.com', password='321loremipsum')
        resposta = self.client.post(reverse('register'), self.dados())
        self.assertEqual(resposta.status_code, 200)
        self.assertIn('email', resposta.context['form'].errors)
        self.assertFalse(User.objects.filter(username='exemplo').exists())

    def test_password_mismatch(self):
        resposta = self.client.post(reverse('register'), self.dados(password2='outrasenha123'))
        self.assertIn('password2', resposta.context['form'].errors)
        self.assertFalse(User.objects.filter(username='exemplo').exists())

    def test_city_and_uf_required(self):
        resposta = self.client.post(reverse('register'), self.dados(city='', uf=''))
        erros = resposta.context['form'].errors
        self.assertIn('city', erros)
        self.assertIn('uf', erros)

    def test_invalid_uf(self):
        resposta = self.client.post(reverse('register'), self.dados(uf='XX'))
        self.assertIn('uf', resposta.context['form'].errors)

    def test_form_page_renders(self):
        self.assertEqual(self.client.get(reverse('register')).status_code, 200)

class ProfileSignalTests(TestCase):
    def test_profile_created_with_user(self):
        user = User.objects.create_user('novo', password='senha12345')
        self.assertTrue(Profile.objects.filter(user=user).exists())
        user.first_name = 'Novo'
        user.save()
        self.assertEqual(Profile.objects.filter(user=user).count(), 1)

class ProfileSettingsTests(AccountsTestCase):
    def test_requires_login(self):
        url = reverse('profile_settings')
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")

    def test_update_profile(self):
        self.client.force_login(self.buyer)
        resposta = self.client.post(reverse('profile_settings'), {
            'save_profile': '1', 'username': 'comprador2', 'email': 'novo@exemplo.com', 'city': 'Taubaté', 'uf': 'SP',
        })
        self.assertRedirects(resposta, reverse('profile_settings'))
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.username, 'comprador2')
        self.assertEqual(self.buyer.profile.city, 'Taubaté')

    def test_email_taken_by_another_user(self):
        self.client.force_login(self.buyer)
        resposta = self.client.post(reverse('profile_settings'), {
            'save_profile': '1', 'username': 'comprador', 'email': 'vendedor@exemplo.com', 'city': 'Taubaté', 'uf': 'SP',
        })
        self.assertEqual(resposta.status_code, 200)
        self.assertIn('email', resposta.context['profile_form'].errors)

    def test_keeping_own_email_is_allowed(self):
        self.client.force_login(self.buyer)
        resposta = self.client.post(reverse('profile_settings'), {
            'save_profile': '1', 'username': 'comprador', 'email': 'comprador@exemplo.com', 'city': 'Taubaté', 'uf': 'SP',
        })
        self.assertRedirects(resposta, reverse('profile_settings'))

    def test_blank_city_rejected(self):
        self.client.force_login(self.buyer)
        resposta = self.client.post(reverse('profile_settings'), {
            'save_profile': '1', 'username': 'comprador', 'email': 'comprador@exemplo.com', 'city': '   ', 'uf': 'SP',
        })
        self.assertIn('city', resposta.context['profile_detail_form'].errors)

    def test_staff_has_no_location_form(self):
        staff = User.objects.create_user('equipe', email='equipe@exemplo.com', password='senha12345', is_staff=True)
        self.client.force_login(staff)
        self.assertIsNone(self.client.get(reverse('profile_settings')).context['profile_detail_form'])
        resposta = self.client.post(reverse('profile_settings'), {
            'save_profile': '1', 'username': 'equipe', 'email': 'equipe2@exemplo.com',
        })
        self.assertRedirects(resposta, reverse('profile_settings'))
        staff.refresh_from_db()
        self.assertEqual(staff.email, 'equipe2@exemplo.com')

    def test_password_change_keeps_session(self):
        self.client.login(username='comprador', password='senha12345')
        resposta = self.client.post(reverse('profile_settings'), {
            'save_password': '1', 'old_password': 'senha12345',
            'new_password1': 'novaSenha!2026', 'new_password2': 'novaSenha!2026',
        })
        self.assertRedirects(resposta, reverse('profile_settings'))
        self.buyer.refresh_from_db()
        self.assertTrue(self.buyer.check_password('novaSenha!2026'))
        self.assertEqual(self.client.get(reverse('profile_settings')).status_code, 200)

    def test_wrong_old_password(self):
        self.client.force_login(self.buyer)
        resposta = self.client.post(reverse('profile_settings'), {
            'save_password': '1', 'old_password': 'errada',
            'new_password1': 'novaSenha!2026', 'new_password2': 'novaSenha!2026',
        })
        self.assertIn('old_password', resposta.context['password_form'].errors)

class ProfileDetailFormTests(TestCase):
    def test_strips_city(self):
        form = ProfileDetailForm({'city': '  Taubaté  ', 'uf': 'SP'})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['city'], 'Taubaté')

    def test_uf_required(self):
        self.assertIn('uf', ProfileDetailForm({'city': 'Taubaté', 'uf': ''}).errors)

class ReviewFormTests(TestCase):
    def test_rating_steps(self):
        for nota, valido in (('4.5', True), ('5.0', True), ('0.5', True), ('4.3', False), ('0', False), ('5.5', False)):
            with self.subTest(nota=nota):
                self.assertEqual(ReviewForm({'rating': nota}).is_valid(), valido)

class SellerReviewTests(AccountsTestCase):
    def url(self, seller=None):
        return reverse('review_seller', args=[(seller or self.seller).pk])

    def test_requires_delivered_order(self):
        self.make_order('SHIPPED')
        self.client.force_login(self.buyer)
        resposta = self.client.post(self.url(), {'rating': '5.0'})
        self.assertRedirects(resposta, reverse('my_orders'), fetch_redirect_response=False)
        self.assertFalse(SellerReview.objects.exists())

    def test_cannot_review_self(self):
        self.client.force_login(self.seller)
        self.client.post(self.url(), {'rating': '5.0'})
        self.assertFalse(SellerReview.objects.exists())

    def test_staff_cannot_review(self):
        staff = User.objects.create_user('equipe', password='senha12345', is_staff=True)
        self.make_order(buyer=staff)
        self.client.force_login(staff)
        resposta = self.client.post(self.url(), {'rating': '5.0'})
        self.assertRedirects(resposta, reverse('home'))
        self.assertFalse(SellerReview.objects.exists())

    def test_review_saves_and_rewards_once(self):
        self.make_order('DELIVERED')
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.url()).status_code, 200)
        self.client.post(self.url(), {'rating': '4.5'})
        review = SellerReview.objects.get()
        self.assertEqual(review.rating, Decimal('4.5'))
        self.assertEqual(review.reviewer, self.buyer)
        self.assertEqual(balance(self.buyer), 20)

        self.client.post(self.url(), {'rating': '1.0'})
        self.assertEqual(SellerReview.objects.count(), 1)
        self.assertEqual(balance(self.buyer), 20)

    def test_every_post_delivery_status_allows_review(self):
        for status in ('DELIVERED', 'RETURN_WINDOW', 'RETURN_REQUESTED', 'RETURN_ACCEPTED', 'RETURNED', 'CANCELLED_NO_RETURN', 'COMPLETED'):
            with self.subTest(status=status):
                SellerReview.objects.all().delete()
                Order.objects.all().delete()
                self.make_order(status)
                self.client.force_login(self.buyer)
                self.client.post(self.url(), {'rating': '4.0'})
                self.assertTrue(SellerReview.objects.exists())

    def test_invalid_rating_rerenders(self):
        self.make_order()
        self.client.force_login(self.buyer)
        resposta = self.client.post(self.url(), {'rating': '4.2'})
        self.assertEqual(resposta.status_code, 200)
        self.assertFalse(SellerReview.objects.exists())

    def test_unknown_seller(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse('review_seller', args=[9999])).status_code, 404)

    def test_edit_only_once(self):
        SellerReview.objects.create(seller=self.seller, reviewer=self.buyer, rating=Decimal('3.0'))
        self.client.force_login(self.buyer)
        url = reverse('edit_seller_review', args=[self.seller.pk])
        self.client.post(url, {'rating': '5.0'})
        review = SellerReview.objects.get()
        self.assertEqual(review.rating, Decimal('5.0'))
        self.assertTrue(review.edited)

        self.client.post(url, {'rating': '1.0'})
        review.refresh_from_db()
        self.assertEqual(review.rating, Decimal('5.0'))

    def test_edit_without_review(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse('edit_seller_review', args=[self.seller.pk])).status_code, 404)

@override_settings(MP_CLIENT_ID='cliente-teste', MP_CLIENT_SECRET='segredo-teste')
class MercadoPagoOAuthTests(AccountsTestCase):
    def connect(self):
        self.client.force_login(self.seller)
        return self.client.get(reverse('mp_connect'))

    def test_connect_redirects_with_pkce(self):
        resposta = self.connect()
        destino = urlparse(resposta['Location'])
        params = parse_qs(destino.query)
        self.assertEqual(destino.netloc, 'auth.mercadopago.com')
        self.assertEqual(params['client_id'], ['cliente-teste'])
        self.assertEqual(params['code_challenge_method'], ['S256'])
        self.assertEqual(params['state'], [self.client.session['mp_state']])
        self.assertTrue(self.client.session['mp_code_verifier'])

    def test_staff_cannot_connect(self):
        staff = User.objects.create_user('equipe', password='senha12345', is_staff=True)
        self.client.force_login(staff)
        self.assertRedirects(self.client.get(reverse('mp_connect')), reverse('home'), fetch_redirect_response=False)

    def callback(self, resposta_api=None, **params):
        with mock.patch('accounts.views.requests.post', return_value=resposta_api) as post:
            resposta = self.client.get(reverse('mp_callback'), params)
        return resposta, post

    def test_callback_rejects_missing_code_or_wrong_state(self):
        self.connect()
        state = self.client.session['mp_state']
        resposta, post = self.callback(state=state)
        self.assertRedirects(resposta, reverse('seller_dashboard'), fetch_redirect_response=False)
        post.assert_not_called()

        self.connect()
        resposta, post = self.callback(code='abc', state='forjado')
        post.assert_not_called()
        self.assertFalse(MercadoPagoAccount.objects.exists())

    def test_callback_without_session(self):
        self.client.force_login(self.seller)
        _, post = self.callback(code='abc', state='qualquer')
        post.assert_not_called()

    def test_callback_api_error_shows_status(self):
        self.connect()
        state = self.client.session['mp_state']
        resposta, _ = self.callback(mock.Mock(status_code=400, text='invalid_grant'), code='abc', state=state)
        mensagens = [str(m) for m in resposta.wsgi_request._messages]
        self.assertTrue(any('HTTP 400' in m and 'invalid_grant' in m for m in mensagens))
        self.assertFalse(MercadoPagoAccount.objects.exists())

    def test_callback_success_saves_and_updates_account(self):
        for token in ('token-1', 'token-2'):
            self.connect()
            state = self.client.session['mp_state']
            verifier = self.client.session['mp_code_verifier']
            dados = {'user_id': 123, 'access_token': token, 'refresh_token': 'r', 'public_key': 'pk'}
            _, post = self.callback(mock.Mock(status_code=200, json=lambda: dados), code='abc', state=state)
            corpo = post.call_args.kwargs['json']
            self.assertEqual(corpo['code_verifier'], verifier)
            self.assertEqual(corpo['client_secret'], 'segredo-teste')

        conta = MercadoPagoAccount.objects.get()
        self.assertEqual(conta.user, self.seller)
        self.assertEqual(conta.mp_user_id, '123')
        self.assertEqual(conta.access_token, 'token-2')
        self.assertNotIn('mp_state', self.client.session)