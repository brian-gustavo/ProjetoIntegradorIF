import base64, hashlib, secrets, requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import User
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from urllib.parse import urlencode

from .forms import RegisterForm, ProfileForm, ProfileDetailForm, ReviewForm
from .models import Profile, SellerReview, MercadoPagoAccount

def register(request):
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            user.profile.city = form.cleaned_data['city']
            user.profile.uf = form.cleaned_data['uf']
            user.profile.save()
            return redirect('login')
    else:
        form = RegisterForm()

    return render(request, 'registration/register.html', {'form': form})

@login_required
def profile_settings(request):
    is_staff = request.user.is_staff
    profile_form = ProfileForm(instance=request.user)
    profile_detail_form = None if is_staff else ProfileDetailForm(instance=request.user.profile)
    password_form = PasswordChangeForm(user=request.user)

    if request.method == 'POST':
        if 'save_profile' in request.POST:
            profile_form = ProfileForm(request.POST, instance=request.user)
            if not is_staff:
                profile_detail_form = ProfileDetailForm(request.POST, instance=request.user.profile)

            if profile_form.is_valid() and (is_staff or profile_detail_form.is_valid()):
                profile_form.save()
                if not is_staff:
                    profile_detail_form.save()
                messages.success(request, 'Dados atualizados com sucesso')
                return redirect('profile_settings')
        elif 'save_password' in request.POST:
            password_form = PasswordChangeForm(user=request.user, data=request.POST)

            if password_form.is_valid():
                password_form.save()
                update_session_auth_hash(request, password_form.user)
                messages.success(request, 'Senha alterada com sucesso')
                return redirect('profile_settings')

    return render(request, 'accounts/profile_settings.html', {
        'profile_form': profile_form,
        'profile_detail_form': profile_detail_form,
        'password_form': password_form,
    })

@login_required
def review_seller(request, seller_id):
    seller = get_object_or_404(User, pk=seller_id)

    if request.user.is_staff:
        messages.error(request, 'Contas da equipe não podem avaliar vendedores.')
        return redirect('home')

    if seller == request.user:
        messages.error(request, 'Você não pode avaliar a si mesmo.')
        return redirect('my_orders')

    already_reviewed = SellerReview.objects.filter(
        seller=seller, reviewer=request.user
    ).exists()
    if already_reviewed:
        messages.error(request, 'Você já avaliou este vendedor.')
        return redirect('my_orders')

    POST_DELIVERY_STATUSES = ('DELIVERED', 'RETURN_WINDOW', 'RETURN_REQUESTED', 'RETURN_ACCEPTED', 'RETURNED', 'CANCELLED_NO_RETURN', 'COMPLETED')
    has_delivered_order = request.user.orders.filter(
        product__seller=seller, status__in=POST_DELIVERY_STATUSES
    ).exists()
    if not has_delivered_order:
        messages.error(request, 'Você só pode avaliar vendedores de pedidos entregues.')
        return redirect('my_orders')

    if request.method == 'POST':
        form = ReviewForm(request.POST)
        if form.is_valid():
            review = form.save(commit=False)
            review.seller = seller
            review.reviewer = request.user
            review.save()
            messages.success(request, f'Avaliação enviada para {seller.username}')
            return redirect('my_orders')
    else:
        form = ReviewForm()

    return render(request, 'accounts/review_seller.html', {
        'form': form,
        'seller': seller,
    })

@login_required
def edit_seller_review(request, seller_id):
    seller = get_object_or_404(User, pk=seller_id)
    review = get_object_or_404(SellerReview, seller=seller, reviewer=request.user)

    if review.edited:
        messages.error(request, 'Você só pode editar sua avaliação uma vez.')
        return redirect('my_orders')

    if request.method == 'POST':
        form = ReviewForm(request.POST, instance=review)
        if form.is_valid():
            r = form.save(commit=False)
            r.edited = True
            r.save()
            messages.success(request, f'Avaliação de {seller.username} atualizada com sucesso')
            return redirect('my_orders')
    else:
        form = ReviewForm(instance=review)

    return render(request, 'accounts/review_seller.html', {
        'form': form,
        'seller': seller,
        'editing': True,
    })

@login_required
def mp_connect(request):
    if request.user.is_staff:
        return redirect('home')

    code_verifier = secrets.token_urlsafe(64)[:128]
    state = secrets.token_urlsafe(16)
    request.session['mp_code_verifier'] = code_verifier
    request.session['mp_state'] = state

    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')

    redirect_uri = request.build_absolute_uri(reverse('mp_callback'))

    params = {
        'client_id': settings.MP_CLIENT_ID,
        'response_type': 'code',
        'platform_id': 'mp',
        'state': state,
        'redirect_uri': redirect_uri,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
    }
    return redirect(f'https://auth.mercadopago.com/authorization?{urlencode(params)}')

@login_required
def mp_callback(request):
    code = request.GET.get('code')
    state = request.GET.get('state')
    code_verifier = request.session.pop('mp_code_verifier', None)
    expected_state = request.session.pop('mp_state', None)

    if not code or not code_verifier or not state or state != expected_state:
        messages.error(request, 'Não foi possível conectar sua conta Mercado Pago')
        return redirect('seller_dashboard')

    redirect_uri = request.build_absolute_uri(reverse('mp_callback'))

    response = requests.post(
        'https://api.mercadopago.com/oauth/token',
        json={
            'client_id': settings.MP_CLIENT_ID,
            'client_secret': settings.MP_CLIENT_SECRET,
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect_uri,
            'code_verifier': code_verifier,
            'test_token': True,
        },
        headers={'Accept': 'application/json'},
        timeout=10,
    )

    if response.status_code != 200:
        messages.error(request, f'Erro do Mercado Pago (HTTP {response.status_code}): {response.text}')
        return redirect('seller_dashboard')

    data = response.json()

    MercadoPagoAccount.objects.update_or_create(
        user=request.user,
        defaults={
            'mp_user_id': str(data.get('user_id', '')),
            'access_token': data.get('access_token', ''),
            'refresh_token': data.get('refresh_token', ''),
            'public_key': data.get('public_key', ''),
        },
    )
    messages.success(request, 'Conta Mercado Pago conectada com sucesso')
    return redirect('seller_dashboard')