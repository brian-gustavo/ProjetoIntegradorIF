import json, math, requests
from datetime import timedelta, date
from decimal import Decimal
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Min, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import DisputeForm, DisputeMessageForm, DisputeResolutionForm, ExpenseForm, PlatformConfigForm, ReturnRequestForm
from .models import Order, Cart, CartItem, generate_tracking_code, PlatformConfig, Commission, Dispute, Expense, DisputeMessage, DisputeEvidence, ReturnRequestImage, commission_for
from .reports import build_admin_report_pdf
from .tracking import simulate_tracking
from accounts.models import MercadoPagoAccount
from auctions.models import Auction, Bid, SecondChanceOffer
from auctions.services import close_expired_auctions
from catalog.models import Product, ProductVariant
from coupons.models import Coupon
from coupons.services import available_coupons, build_quote, parse_choice, redeem_code, save_redemptions, selected_ids, valid_now
from rewards.models import CoinTransaction
from rewards.services import annotate_orders, apply_redemption, coins_to_brl, sync_wallet
from trades.services import awaiting_payment as awaiting_trade_payment, fees_between as trade_fees_between, mark_paid as mark_trade_paid, report as trades_report

@login_required
def add_to_cart(request, product_id):
    if request.user.is_staff:
        return redirect('home')

    product = get_object_or_404(Product, pk=product_id)

    if product.seller == request.user:
        return redirect('home')

    if hasattr(product, 'auction'):
        return redirect('product_detail', product_id=product.pk)

    if request.method == 'POST':
        variant_id = request.POST.get('variant_id')
        variant = get_object_or_404(ProductVariant, pk=variant_id, product=product)
        try:
            quantity = int(request.POST.get('quantity', 1))
        except (TypeError, ValueError):
            return render(request, 'orders/add_to_cart.html', {
                'product': product,
                'error': 'Quantidade inválida',
            })

        if quantity < 1:
            return render(request, 'orders/add_to_cart.html', {
                'product': product,
                'error': 'A quantidade mínima é 1',
            })

        if quantity > variant.quantity:
            return render(request, 'orders/add_to_cart.html', {
                'product': product,
                'error': 'Quantidade indisponível em estoque',
            })

        cart, _ = Cart.objects.get_or_create(user=request.user)
        item, created = CartItem.objects.get_or_create(
            cart=cart,
            variant=variant,
            defaults={'product': product, 'quantity': quantity},
        )
        if not created:
            new_quantity = item.quantity + quantity
            if new_quantity > variant.quantity:
                return render(request, 'orders/add_to_cart.html', {
                    'product': product,
                    'error': 'Quantidade indisponível em estoque',
                })
            item.quantity = new_quantity
            item.save()

        messages.success(request, f'"{product.title} — {variant.name}" adicionado ao carrinho')
        return redirect('cart_detail')

    return render(request, 'orders/add_to_cart.html', {'product': product})

@login_required
def cart_detail(request):
    cart, _ = Cart.objects.get_or_create(user=request.user)
    items = cart.items.select_related('product', 'variant').all()
    total = sum(item.subtotal for item in items)
    cupons = len(available_coupons(request.user, {item.product.seller_id for item in items})) if items else 0
    return render(request, 'orders/cart.html', {'cart': cart, 'items': items, 'total': total, 'cupons_disponiveis': cupons})

@login_required
def remove_from_cart(request, item_id):
    item = get_object_or_404(CartItem, pk=item_id, cart__user=request.user)
    item.delete()
    return redirect('cart_detail')

def _checkout_choices(request):
    if request.method != 'POST':
        return {}
    return {
        chave: parse_choice(valor)
        for chave, valor in request.POST.items()
        if chave == 'cupom_plataforma' or chave.startswith('cupom_loja_')
    }

def _apply_code(request, items, escolhas):
    codigo = {'valor': request.POST.get('codigo', ''), 'erro': None, 'sucesso': None, 'cupom': None, 'campo': None}
    cupom, erro = redeem_code(request.user, codigo['valor'])
    if cupom and cupom.is_platform:
        codigo['campo'] = 'cupom_plataforma'
    elif cupom and any(item.product.seller_id == cupom.seller_id for item in items):
        codigo['campo'] = f'cupom_loja_{cupom.seller_id}'
    elif cupom:
        erro = f'Este cupom é da loja {cupom.seller.username}, que não está no seu carrinho. Ele foi guardado em Meus cupons.'

    if erro:
        codigo['erro'] = erro
    else:
        codigo['cupom'] = cupom
        escolhas[codigo['campo']] = cupom.pk
    return codigo

def _code_feedback(codigo, quote):
    if not codigo or not codigo['cupom']:
        return
    cupom = codigo['cupom']
    if selected_ids(quote).get(codigo['campo']) == cupom.pk:
        codigo['sucesso'] = f'Cupom {cupom.code} aplicado'
        codigo['valor'] = ''
        return

    if cupom.is_platform:
        opcoes = quote['plataforma']['opcoes']
    else:
        opcoes = next(loja['opcoes'] for loja in quote['lojas'] if loja['campo'] == codigo['campo'])
    opcao = next((o for o in opcoes if o['cupom'].pk == cupom.pk), None)
    motivo = opcao['motivo'] if opcao and opcao['motivo'] else 'ele não gera desconto nos itens do seu carrinho'
    codigo['erro'] = f'O cupom {cupom.code} foi guardado, mas não pode ser usado agora: {motivo[0].lower()}{motivo[1:]}'

def _expected_total_matches(request, quote):
    esperado = request.POST.get('total_esperado')
    if esperado is None:
        return True
    try:
        return Decimal(esperado) == quote['total']
    except ArithmeticError:
        return False

@login_required
def checkout(request):
    cart = get_object_or_404(Cart, user=request.user)
    items = list(cart.items.select_related('product__seller', 'product__category', 'variant').prefetch_related('product__images'))

    if not items:
        return redirect('cart_detail')

    out_of_stock = [item for item in items if item.quantity > item.variant.quantity]
    if out_of_stock:
        for item in out_of_stock:
            messages.error(request, f'"{item.product.title} — {item.variant.name}" não tem estoque suficiente')
        return redirect('cart_detail')

    escolhas = _checkout_choices(request)
    pickups = {item.pk: request.POST.get(f'pickup_{item.pk}') == '1' for item in items}
    acao = request.POST.get('action', 'confirmar') if request.method == 'POST' else None
    codigo = _apply_code(request, items, escolhas) if acao == 'codigo' else None

    if acao == 'confirmar':
        with transaction.atomic():
            list(Coupon.objects.select_for_update().filter(pk__in=[v for v in escolhas.values() if isinstance(v, int)]))
            quote = build_quote(request.user, items, escolhas, pickups)
            aplicados = selected_ids(quote)
            perdidos = [chave for chave, valor in escolhas.items() if isinstance(valor, int) and aplicados.get(chave) != valor]

            if not perdidos and _expected_total_matches(request, quote):
                save_redemptions(request.user, quote)
                for pedido in quote['pedidos']:
                    pedido.save()
                if request.POST.get('use_coins') == '1':
                    apply_redemption(request.user, quote['pedidos'])
                cart.items.all().delete()
                request.session['mp_pending_orders'] = [p.pk for p in quote['pedidos']]
                return redirect('mp_pay_next')

        messages.warning(request, 'Os descontos do seu pedido mudaram. Confira os valores atualizados antes de confirmar.')
    else:
        quote = build_quote(request.user, items, escolhas, pickups)

    _code_feedback(codigo, quote)
    sync_wallet(request.user)
    return render(request, 'orders/checkout.html', {
        'quote': quote,
        'moedas': quote['moedas'],
        'use_coins': request.method != 'POST' or request.POST.get('use_coins') == '1',
        'codigo': codigo,
    })

@login_required
def my_orders(request):
    from accounts.models import SellerReview
    from catalog.models import ProductReview

    _close_expired_return_requests()
    close_expired_auctions()
    orders = Order.objects.filter(buyer=request.user).select_related(
        'product__seller__profile', 'buyer__profile', 'return_request', 'seller_coupon__coupon', 'platform_coupon__coupon', 'auction'
    ).order_by('-created_at')

    reviewed_sellers = set(
        SellerReview.objects.filter(reviewer=request.user).values_list('seller_id', flat=True)
    )
    edited_seller_reviews = set(
        SellerReview.objects.filter(reviewer=request.user, edited=True).values_list('seller_id', flat=True)
    )
    reviewed_products = set(
        ProductReview.objects.filter(reviewer=request.user).values_list('product_id', flat=True)
    )
    edited_product_reviews = set(
        ProductReview.objects.filter(reviewer=request.user, edited=True).values_list('product_id', flat=True)
    )

    config = PlatformConfig.load()
    dispute_window = timedelta(days=config.dispute_window_days)
    return_window = timedelta(days=config.return_window_days)

    for order in orders:
        order.seller_reviewed = order.product.seller.pk in reviewed_sellers
        order.seller_review_edited = order.product.seller.pk in edited_seller_reviews
        order.product_reviewed = order.product.pk in reviewed_products
        order.product_review_edited = order.product.pk in edited_product_reviews
        order.can_contest = (
            order.status == 'CANCELLED_NO_RETURN'
            and not hasattr(order, 'dispute')
            and timezone.now() - order.updated_at <= dispute_window
        )
        order.can_request_return = (
            order.status in ('DELIVERED', 'RETURN_WINDOW')
            and timezone.now() - order.updated_at <= return_window
        )
        if order.status == 'RETURN_REQUESTED':
            order.dispute_opens_at = _dispute_opens_at(order, config)
            order.dispute_closes_at = _dispute_closes_at(order, config)
            order.can_open_dispute = timezone.now() >= order.dispute_opens_at
        order.tracking = simulate_tracking(order)

    sync_wallet(request.user)
    annotate_orders(request.user, orders)

    return render(request, 'orders/my_orders.html', {'orders': orders})

@login_required
def resume_payment(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.status != 'PENDING':
        return redirect('my_orders')

    if order.trade_id and not awaiting_trade_payment(order):
        return redirect('trade_detail', trade_id=order.trade_id)

    request.session['mp_pending_orders'] = [order.pk]
    return redirect('mp_pay_next')

@login_required
def cancel_order_buyer(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.trade_id:
        return _redirect_to_trade(request, order)

    if order.status in ('PENDING', 'PAID'):
        order.status = 'CANCELLED'
        order.save()

    return redirect('my_orders')

@login_required
def confirm_delivery(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.status in ('SHIPPED', 'READY_PICKUP'):
        _finalize_delivery(order)

    return redirect('my_orders')

@login_required
def confirm_delivery_seller(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status in ('SHIPPED', 'READY_PICKUP'):
        _finalize_delivery(order)

    return redirect('seller_orders')

def _finalize_delivery(order):
    variant = order.variant
    variant.quantity -= order.quantity
    variant.save()

    if order.total_price:
        Commission.objects.get_or_create(
            order=order,
            defaults=commission_for(order, PlatformConfig.get_commission_rate()),
        )

    order.status = 'DELIVERED'
    order.save()

@login_required
def request_return(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.status not in ('DELIVERED', 'RETURN_WINDOW') or hasattr(order, 'return_request'):
        return redirect('my_orders')

    config = PlatformConfig.load()
    if timezone.now() - order.updated_at > timedelta(days=config.return_window_days):
        messages.error(request, 'O prazo para solicitar devolução deste pedido já passou.')
        return redirect('my_orders')

    image_error = None
    if request.method == 'POST':
        form = ReturnRequestForm(request.POST)
        images = request.FILES.getlist('images')
        image_error = _validate_evidence(images)
        if form.is_valid() and not image_error:
            return_request = form.save(commit=False)
            return_request.order = order
            return_request.save()
            for image in images:
                ReturnRequestImage.objects.create(return_request=return_request, image=image)
            order.status = 'RETURN_REQUESTED'
            order.save()
            messages.success(request, 'Solicitação de devolução enviada ao vendedor')
            return redirect('my_orders')
    else:
        form = ReturnRequestForm()

    return render(request, 'orders/request_return.html', {
        'order': order,
        'form': form,
        'seller_response_days': config.seller_response_days,
        'image_error': image_error,
        'evidence_max_files': EVIDENCE_MAX_FILES,
    })

@login_required
def accept_return(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'RETURN_REQUESTED':
        order.status = 'RETURN_ACCEPTED'
        order.save()
        messages.success(request, 'Devolução aceita. Aguardando recebimento do produto.')

    return redirect('seller_orders')

@login_required
def accept_no_return(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'RETURN_REQUESTED':
        if hasattr(order, 'commission'):
            order.commission.delete()

        order.status = 'CANCELLED_NO_RETURN'
        order.save()
        messages.success(request, 'Cancelamento sem devolução registrado')

    return redirect('seller_orders')

@login_required
def confirm_return_received(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'RETURN_ACCEPTED':
        variant = order.variant
        variant.quantity += order.quantity
        variant.save()

        if hasattr(order, 'commission'):
            order.commission.delete()

        order.status = 'RETURNED'
        order.save()
        messages.success(request, 'Devolução concluída. Estoque restaurado.')

    return redirect('seller_orders')

@login_required
def complete_order(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.status in ('DELIVERED', 'RETURN_WINDOW'):
        order.status = 'COMPLETED'
        order.save()

    return redirect('my_orders')

@login_required
def seller_orders(request):
    _close_expired_return_requests()
    close_expired_auctions()
    orders = Order.objects.filter(product__seller=request.user).select_related(
        'return_request', 'seller_coupon__coupon'
    ).prefetch_related('return_request__images').order_by('-created_at')

    config = PlatformConfig.load()
    for order in orders:
        if order.status == 'RETURN_REQUESTED':
            order.dispute_opens_at = _dispute_opens_at(order, config)
            order.dispute_closes_at = _dispute_closes_at(order, config)

    return render(request, 'orders/seller_orders.html', {'orders': orders})

@login_required
def confirm_order(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'PAID':
        order.status = 'CONFIRMED'
        order.save()

    return redirect('seller_orders')

@login_required
def mark_preparing(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'CONFIRMED':
        order.status = 'PREPARING'
        order.save()

    return redirect('seller_orders')

@login_required
def mark_shipped(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'PREPARING' and not order.pickup:
        tracking_code = request.POST.get('tracking_code', '').strip()
        order.tracking_code = tracking_code if tracking_code else generate_tracking_code()
        order.status = 'SHIPPED'
        order.save()

    return redirect('seller_orders')

@login_required
def mark_ready_pickup(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.status == 'PREPARING' and order.pickup:
        order.status = 'READY_PICKUP'
        order.save()

    return redirect('seller_orders')

@login_required
def cancel_order_seller(request, order_id):
    order = get_object_or_404(Order, pk=order_id, product__seller=request.user)

    if order.trade_id:
        return _redirect_to_trade(request, order)

    if order.status in ('PAID', 'CONFIRMED', 'PREPARING'):
        order.status = 'CANCELLED'
        order.save()

    return redirect('seller_orders')

def _redirect_to_trade(request, order):
    messages.info(request, 'Este pedido faz parte de uma troca. Para desfazê-la, cancele a troca inteira por aqui.')
    return redirect('trade_detail', trade_id=order.trade_id)

@login_required
def seller_dashboard(request):
    _close_expired_return_requests()
    orders =Order.objects.filter(product__seller=request.user)
    delivered_orders = orders.filter(status__in=['DELIVERED', 'RETURN_WINDOW', 'COMPLETED'])

    total_vendas = delivered_orders.aggregate(total=Sum('quantity'))['total'] or 0

    total_bruto = delivered_orders.aggregate(
        total=Sum(F('total_price') - F('seller_coupon_discount'))
    )['total'] or Decimal('0')

    total_cupons = delivered_orders.aggregate(total=Sum('seller_coupon_discount'))['total'] or Decimal('0')

    total_comissao = Commission.objects.filter(
        order__product__seller=request.user
    ).aggregate(total=Sum('commission_amount'))['total'] or Decimal('0')

    total_liquido = total_bruto - total_comissao

    pendentes = orders.filter(status__in=['PAID', 'CONFIRMED', 'PREPARING']).count()

    produto_mais_vendido = (
        delivered_orders
        .values('product__title')
        .annotate(total=Sum('quantity'))
        .order_by('-total')
        .first()
    )

    return render(request, 'orders/seller_dashboard.html', {
        'total_vendas': total_vendas,
        'total_bruto': total_bruto,
        'total_comissao': total_comissao,
        'total_liquido': total_liquido,
        'total_cupons': total_cupons,
        'pendentes': pendentes,
        'produto_mais_vendido': produto_mais_vendido,
        'mp_connected': hasattr(request.user, 'mp_account'),
    })

def _get_period_range(request):
    preset = request.GET.get('periodo', '30d')
    hoje = timezone.now().date()

    if preset == '7d':
        inicio, fim = hoje - timedelta(days=6), hoje
    elif preset == 'mes':
        inicio, fim = hoje.replace(day=1), hoje
    elif preset == 'ano':
        inicio, fim = hoje.replace(month=1, day=1), hoje
    elif preset == 'personalizado':
        try:
            inicio = date.fromisoformat(request.GET.get('inicio', ''))
            fim = date.fromisoformat(request.GET.get('fim', ''))
            if fim < inicio:
                inicio, fim = fim, inicio
        except ValueError:
            preset = '30d'
            inicio, fim = hoje - timedelta(days=29), hoje
    else:
        preset = '30d'
        inicio, fim = hoje - timedelta(days=29), hoje

    dias = (fim - inicio).days + 1
    inicio_anterior = inicio - timedelta(days=dias)
    fim_anterior = inicio - timedelta(days=1)

    return {
        'preset': preset,
        'inicio': inicio, 'fim': fim,
        'inicio_anterior': inicio_anterior, 'fim_anterior': fim_anterior,
        'dias': dias,
    }

def _variacao(atual, anterior):
    if not anterior:
        return None
    return float((atual - anterior) / anterior * 100)

def _diferenca_pp(atual, anterior, base_anterior):
    if not base_anterior:
        return None
    return atual - anterior

def _pct(parte, total):
    return float(parte / total * 100) if total else 0.0

PERIODO_OPCOES = [('7d', '7 dias'), ('30d', '30 dias'), ('mes', 'Este mês'), ('ano', 'Este ano')]
RETURN_FLOW_STATUSES = ['RETURN_REQUESTED', 'RETURN_ACCEPTED', 'RETURNED', 'CANCELLED_NO_RETURN', 'DISPUTE_OPEN']

def _commissions_between(inicio, fim):
    return Commission.objects.filter(created_at__date__gte=inicio, created_at__date__lte=fim)

def _concentracao(linhas, total):
    ativos = len(linhas)
    if not ativos:
        return None

    pareto_n = max(1, math.ceil(ativos * 0.2))
    hhi = sum(l['participacao'] ** 2 for l in linhas)

    if hhi < 1500:
        nivel = 'baixa'
    elif hhi <= 2500:
        nivel = 'moderada'
    else:
        nivel = 'alta'

    return {
        'ativos': ativos,
        'top1': linhas[0]['participacao'],
        'top5': sum(l['participacao'] for l in linhas[:5]),
        'pareto_n': pareto_n,
        'pareto': sum(l['participacao'] for l in linhas[:pareto_n]),
        'hhi': hhi,
        'nivel': nivel,
    }

def _ranking_vendedores(commissions, limite):
    linhas = list(
        commissions
        .values('order__product__seller__username')
        .annotate(gmv=Sum('gross_amount'), comissao=Sum('commission_amount'), pedidos=Count('id'))
        .order_by('-gmv')
    )
    total = sum((l['gmv'] for l in linhas), Decimal('0'))

    acumulado = Decimal('0')
    for posicao, linha in enumerate(linhas, 1):
        acumulado += linha['gmv']
        linha['posicao'] = posicao
        linha['vendedor'] = linha.pop('order__product__seller__username')
        linha['ticket_medio'] = linha['gmv'] / linha['pedidos']
        linha['participacao'] = _pct(linha['gmv'], total)
        linha['acumulado'] = _pct(acumulado, total)

    demais = linhas[limite:]
    demais_resumo = None
    if demais:
        gmv_demais = sum((l['gmv'] for l in demais), Decimal('0'))
        demais_resumo = {
            'quantidade': len(demais),
            'gmv': gmv_demais,
            'comissao': sum((l['comissao'] for l in demais), Decimal('0')),
            'pedidos': sum(l['pedidos'] for l in demais),
            'participacao': _pct(gmv_demais, total),
        }

    return {
        'linhas': linhas[:limite],
        'demais': demais_resumo,
        'concentracao': _concentracao(linhas, total),
    }

def _vendas_por_categoria(commissions, commissions_anterior):
    def agrupar(qs):
        return {
            r['order__product__category__name']: r
            for r in qs.values('order__product__category__name')
            .annotate(gmv=Sum('gross_amount'), pedidos=Count('id'))
        }

    atual, anterior = agrupar(commissions), agrupar(commissions_anterior)
    total = sum((r['gmv'] for r in atual.values()), Decimal('0'))

    linhas = []
    for nome in set(atual) | set(anterior):
        gmv = atual[nome]['gmv'] if nome in atual else Decimal('0')
        pedidos = atual[nome]['pedidos'] if nome in atual else 0
        linhas.append({
            'categoria': nome,
            'gmv': gmv,
            'pedidos': pedidos,
            'ticket_medio': gmv / pedidos if pedidos else Decimal('0'),
            'participacao': _pct(gmv, total),
            'variacao': _variacao(gmv, anterior[nome]['gmv'] if nome in anterior else None),
        })

    linhas.sort(key=lambda l: l['gmv'], reverse=True)
    return linhas

def _saude_operacional(inicio, fim):
    pedidos = Order.objects.filter(
        created_at__date__gte=inicio, created_at__date__lte=fim
    ).exclude(status='PENDING')

    total = pedidos.count()
    cancelados = pedidos.filter(status='CANCELLED').count()
    devolucoes = pedidos.filter(Q(status__in=RETURN_FLOW_STATUSES) | Q(dispute__isnull=False)).count()
    disputas = pedidos.filter(dispute__isnull=False).count()

    resolvidas = list(
        Dispute.objects.filter(resolved_at__date__gte=inicio, resolved_at__date__lte=fim)
        .values_list('status', 'created_at', 'resolved_at')
    )
    tempos = [(resolvido - criado).total_seconds() / 86400 for _, criado, resolvido in resolvidas]
    favor_comprador = sum(1 for status, _, _ in resolvidas if status != 'RESOLVED_SELLER')

    abertas_periodo = Dispute.objects.filter(created_at__date__gte=inicio, created_at__date__lte=fim)
    total_abertas = abertas_periodo.count()
    motivos = [
        {
            'motivo': m['reason_category'] or 'Não informado',
            'disputas': m['disputas'],
            'participacao': _pct(m['disputas'], total_abertas),
        }
        for m in abertas_periodo.values('reason_category').annotate(disputas=Count('id')).order_by('-disputas')
    ]

    return {
        'pedidos': total,
        'cancelados': cancelados,
        'taxa_cancelamento': _pct(cancelados, total),
        'devolucoes': devolucoes,
        'taxa_devolucao': _pct(devolucoes, total),
        'disputas': disputas,
        'taxa_disputa': _pct(disputas, total),
        'disputas_resolvidas': len(resolvidas),
        'tempo_medio_resolucao': sum(tempos) / len(tempos) if tempos else None,
        'favor_comprador': favor_comprador,
        'favor_vendedor': len(resolvidas) - favor_comprador,
        'pct_favor_comprador': _pct(favor_comprador, len(resolvidas)),
        'motivos': motivos,
    }

def _compradores(commissions, inicio, primeiras_compras):
    novos = {'compradores': 0, 'gmv': Decimal('0'), 'pedidos': 0}
    recorrentes = {'compradores': 0, 'gmv': Decimal('0'), 'pedidos': 0}

    for r in commissions.values('order__buyer').annotate(gmv=Sum('gross_amount'), pedidos=Count('id')):
        grupo = novos if timezone.localtime(primeiras_compras[r['order__buyer']]).date() >= inicio else recorrentes
        grupo['compradores'] += 1
        grupo['gmv'] += r['gmv']
        grupo['pedidos'] += r['pedidos']

    for grupo in (novos, recorrentes):
        grupo['gmv_por_comprador'] = grupo['gmv'] / grupo['compradores'] if grupo['compradores'] else Decimal('0')

    ativos = novos['compradores'] + recorrentes['compradores']
    gmv_total = novos['gmv'] + recorrentes['gmv']
    return {
        'ativos': ativos,
        'novos': novos,
        'recorrentes': recorrentes,
        'pct_recorrentes': _pct(recorrentes['compradores'], ativos),
        'pct_gmv_recorrentes': _pct(recorrentes['gmv'], gmv_total),
    }

COIN_EMISSION_KINDS = ('PURCHASE', 'REVIEW', 'CHECKIN', 'ADJUST')

def _programa_moedas(periodo, commissions_periodo, commissions_anterior, comissao_periodo, comissao_anterior, pedidos_periodo):
    def descontos(qs):
        return qs.aggregate(total=Sum('order__coins_discount'))['total'] or Decimal('0')

    def custeado_pela_plataforma(qs):
        return qs.aggregate(total=Sum(F('order__coins_discount') + F('order__platform_coupon_discount')))['total'] or Decimal('0')

    desconto_atual = descontos(commissions_periodo)
    desconto_anterior = descontos(commissions_anterior)
    liquida_atual = comissao_periodo - custeado_pela_plataforma(commissions_periodo)
    liquida_anterior = comissao_anterior - custeado_pela_plataforma(commissions_anterior)
    pedidos_com_moedas = commissions_periodo.filter(order__coins_used__gt=0).count()

    movimentos = CoinTransaction.objects.filter(
        created_at__date__gte=periodo['inicio'], created_at__date__lte=periodo['fim']
    )
    nomes = dict(CoinTransaction.KIND_CHOICES)
    por_origem = list(
        movimentos.filter(kind__in=COIN_EMISSION_KINDS, amount__gt=0)
        .values('kind').annotate(moedas=Sum('amount')).order_by('-moedas')
    )
    emitidas = sum(o['moedas'] for o in por_origem)
    origens = [
        {
            'origem': nomes[o['kind']],
            'moedas': o['moedas'],
            'valor': coins_to_brl(o['moedas']),
            'participacao': _pct(o['moedas'], emitidas),
        }
        for o in por_origem
    ]

    resgatadas = -(movimentos.filter(kind='REDEEM').aggregate(total=Sum('amount'))['total'] or 0)
    devolvidas = movimentos.filter(kind='REFUND').aggregate(total=Sum('amount'))['total'] or 0
    em_circulacao = CoinTransaction.objects.aggregate(total=Sum('amount'))['total'] or 0

    return {
        'descontos': desconto_atual,
        'descontos_variacao': _variacao(desconto_atual, desconto_anterior),
        'descontos_historico': Commission.objects.aggregate(total=Sum('order__coins_discount'))['total'] or Decimal('0'),
        'comissao_liquida': liquida_atual,
        'comissao_liquida_anterior': liquida_anterior,
        'comissao_liquida_variacao': _variacao(liquida_atual, liquida_anterior),
        'pct_comissao': _pct(desconto_atual, comissao_periodo),
        'pedidos_com_moedas': pedidos_com_moedas,
        'pct_pedidos_com_moedas': _pct(pedidos_com_moedas, pedidos_periodo),
        'emitidas': emitidas,
        'emitidas_valor': coins_to_brl(emitidas),
        'origens': origens,
        'resgatadas_liquidas': resgatadas - devolvidas,
        'resgatadas_liquidas_valor': coins_to_brl(resgatadas - devolvidas),
        'em_circulacao': em_circulacao,
        'em_circulacao_valor': coins_to_brl(em_circulacao),
    }

def _programa_cupons(commissions_periodo, commissions_anterior, comissao_periodo, pedidos_periodo, limite):
    def somar(qs, campo):
        return qs.aggregate(total=Sum(f'order__{campo}'))['total'] or Decimal('0')

    plataforma = somar(commissions_periodo, 'platform_coupon_discount')
    lojas = somar(commissions_periodo, 'seller_coupon_discount')
    com_cupom = commissions_periodo.filter(Q(order__seller_coupon__isnull=False) | Q(order__platform_coupon__isnull=False))
    pedidos_com_cupom = com_cupom.count()
    gmv_com_cupom = com_cupom.aggregate(total=Sum('gross_amount'))['total'] or Decimal('0')
    gmv_total = commissions_periodo.aggregate(total=Sum('gross_amount'))['total'] or Decimal('0')

    ranking = []
    for prefixo in ('seller_coupon', 'platform_coupon'):
        for r in (
            commissions_periodo.filter(**{f'order__{prefixo}__isnull': False})
            .values(f'order__{prefixo}__coupon__code', f'order__{prefixo}__coupon__seller__username')
            .annotate(pedidos=Count('id'), desconto=Sum(f'order__{prefixo}_discount'), gmv=Sum('gross_amount'))
        ):
            loja = r[f'order__{prefixo}__coupon__seller__username']
            ranking.append({
                'codigo': r[f'order__{prefixo}__coupon__code'],
                'origem': f'Loja {loja}' if loja else 'MegaGame',
                'plataforma': not loja,
                'pedidos': r['pedidos'],
                'desconto': r['desconto'],
                'gmv': r['gmv'],
            })
    ranking.sort(key=lambda r: r['desconto'], reverse=True)

    ativos = list(valid_now(Coupon.objects.all()).values_list('seller_id', flat=True))
    return {
        'plataforma': plataforma,
        'plataforma_variacao': _variacao(plataforma, somar(commissions_anterior, 'platform_coupon_discount')),
        'lojas': lojas,
        'lojas_variacao': _variacao(lojas, somar(commissions_anterior, 'seller_coupon_discount')),
        'pct_comissao': _pct(plataforma, comissao_periodo),
        'pedidos_com_cupom': pedidos_com_cupom,
        'pct_pedidos_com_cupom': _pct(pedidos_com_cupom, pedidos_periodo),
        'gmv_com_cupom': gmv_com_cupom,
        'pct_gmv_com_cupom': _pct(gmv_com_cupom, gmv_total),
        'ativos_plataforma': sum(1 for s in ativos if s is None),
        'ativos_lojas': sum(1 for s in ativos if s is not None),
        'ranking': ranking[:limite],
    }

AUCTION_OUTCOMES = [
    ('lance', 'Vendidos pelo maior lance'),
    ('comprar_agora', 'Vendidos pelo Comprar agora'),
    ('segunda_chance', 'Vendidos por segunda chance'),
    ('reserva', 'Sem venda: reserva não atingida'),
    ('sem_lances', 'Sem venda: nenhum lance'),
    ('vendedor', 'Sem venda: encerrados pelo vendedor'),
]

def _auction_outcome(leilao, por_segunda_chance):
    if leilao.bought_now:
        return 'comprar_agora'
    if leilao.order_id and leilao.order_id in por_segunda_chance:
        return 'segunda_chance'
    if leilao.status == 'SOLD':
        return 'lance'
    if not leilao.bid_count:
        return 'sem_lances'
    return 'vendedor' if leilao.ended_early else 'reserva'

def _leiloes_encerrados(inicio, fim):
    leiloes = list(Auction.objects.filter(closed_at__date__gte=inicio, closed_at__date__lte=fim))
    por_segunda_chance = set(
        SecondChanceOffer.objects.filter(status='ACCEPTED', auction__in=leiloes).values_list('order_id', flat=True)
    )
    for leilao in leiloes:
        leilao.desfecho = _auction_outcome(leilao, por_segunda_chance)
    vendidos = [l for l in leiloes if l.status == 'SOLD']
    return leiloes, vendidos

def _programa_leiloes(periodo, commissions_periodo, commissions_anterior, gmv_atual, gmv_anterior):
    inicio, fim = periodo['inicio'], periodo['fim']
    leiloes, vendidos = _leiloes_encerrados(inicio, fim)
    leiloes_ant, vendidos_ant = _leiloes_encerrados(periodo['inicio_anterior'], periodo['fim_anterior'])

    def gmv(qs):
        return qs.filter(order__product__auction__isnull=False).aggregate(total=Sum('gross_amount'))['total'] or Decimal('0')

    gmv_leiloes = gmv(commissions_periodo)
    gmv_leiloes_ant = gmv(commissions_anterior)

    por_lance = [l for l in vendidos if l.desfecho == 'lance']
    valorizacoes = [float((l.current_price / l.start_price - 1) * 100) for l in por_lance]

    contagem = {chave: 0 for chave, _ in AUCTION_OUTCOMES}
    for leilao in leiloes:
        contagem[leilao.desfecho] += 1
    desfechos = [
        {'desfecho': rotulo, 'leiloes': contagem[chave], 'participacao': _pct(contagem[chave], len(leiloes))}
        for chave, rotulo in AUCTION_OUTCOMES if contagem[chave]
    ]

    lances = Bid.objects.filter(created_at__date__gte=inicio, created_at__date__lte=fim, is_auto=False)
    total_lances = lances.count()
    retirados = Bid.objects.filter(retracted_at__date__gte=inicio, retracted_at__date__lte=fim).count()

    pedidos = Order.objects.filter(
        product__auction__isnull=False, created_at__date__gte=inicio, created_at__date__lte=fim
    )
    total_pedidos = pedidos.count()
    nao_pagos = pedidos.filter(status='CANCELLED').count()

    ofertas = SecondChanceOffer.objects.filter(created_at__date__gte=inicio, created_at__date__lte=fim)
    ofertas_respondidas = ofertas.exclude(status='PENDING').count()
    ofertas_aceitas = ofertas.filter(status='ACCEPTED').count()

    taxa_venda = _pct(len(vendidos), len(leiloes))
    return {
        'encerrados': len(leiloes),
        'encerrados_variacao': _variacao(len(leiloes), len(leiloes_ant)),
        'vendidos': len(vendidos),
        'taxa_venda': taxa_venda,
        'taxa_venda_diferenca': _diferenca_pp(taxa_venda, _pct(len(vendidos_ant), len(leiloes_ant)), len(leiloes_ant)),
        'gmv': gmv_leiloes,
        'gmv_variacao': _variacao(gmv_leiloes, gmv_leiloes_ant),
        'pct_gmv': _pct(gmv_leiloes, gmv_atual),
        'pct_gmv_diferenca': _diferenca_pp(_pct(gmv_leiloes, gmv_atual), _pct(gmv_leiloes_ant, gmv_anterior), gmv_anterior),
        'valorizacao_media': sum(valorizacoes) / len(valorizacoes) if valorizacoes else None,
        'lances_por_leilao': sum(l.bid_count for l in leiloes) / len(leiloes) if leiloes else None,
        'lances': total_lances,
        'participantes': lances.values('bidder').distinct().count(),
        'retirados': retirados,
        'pct_retirados': _pct(retirados, total_lances),
        'pedidos': total_pedidos,
        'nao_pagos': nao_pagos,
        'taxa_nao_pagamento': _pct(nao_pagos, total_pedidos),
        'ofertas': ofertas.count(),
        'ofertas_aceitas': ofertas_aceitas,
        'taxa_aceite': _pct(ofertas_aceitas, ofertas_respondidas),
        'desfechos': desfechos,
        'ativos_agora': Auction.objects.filter(status='ACTIVE').count(),
        'ofertas_pendentes_agora': SecondChanceOffer.objects.filter(status='PENDING', expires_at__gt=timezone.now()).count(),
    }

def _total_gastos(lancamentos, inicio, fim):
    return sum((gasto.amount * len(gasto.occurrences(inicio, fim)) for gasto in lancamentos), Decimal('0'))

def _gastos(periodo, receita, receita_anterior):
    inicio, fim = periodo['inicio'], periodo['fim']
    lancamentos = list(Expense.between(inicio, fim))
    for gasto in lancamentos:
        gasto.ocorrencias = len(gasto.occurrences(inicio, fim))
        gasto.total_periodo = gasto.amount * gasto.ocorrencias

    total = sum((gasto.total_periodo for gasto in lancamentos), Decimal('0'))
    total_anterior = _total_gastos(
        Expense.between(periodo['inicio_anterior'], periodo['fim_anterior']), periodo['inicio_anterior'], periodo['fim_anterior'],
    )
    resultado = receita - total
    resultado_anterior = receita_anterior - total_anterior

    nomes = dict(Expense.CATEGORY_CHOICES)
    agrupado = {}
    for gasto in lancamentos:
        if gasto.ocorrencias:
            grupo = agrupado.setdefault(gasto.category, {'categoria': nomes[gasto.category], 'lancamentos': 0, 'total': Decimal('0')})
            grupo['lancamentos'] += 1
            grupo['total'] += gasto.total_periodo
    por_categoria = sorted(agrupado.values(), key=lambda g: g['total'], reverse=True)
    for grupo in por_categoria:
        grupo['participacao'] = _pct(grupo['total'], total)

    hoje = timezone.localdate()
    custo_fixo_mensal = Expense.objects.filter(recurring=True, date__lte=hoje).filter(
        Q(end_date__isnull=True) | Q(end_date__gte=hoje)
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0')

    return {
        'total': total,
        'total_variacao': _variacao(total, total_anterior),
        'receita': receita,
        'receita_variacao': _variacao(receita, receita_anterior),
        'resultado': resultado,
        'resultado_variacao': _variacao(resultado, resultado_anterior) if resultado_anterior > 0 else None,
        'margem': _pct(resultado, receita),
        'custo_fixo_mensal': custo_fixo_mensal,
        'por_categoria': por_categoria,
        'lancamentos': lancamentos,
    }

def _build_report_data(periodo):
    _close_expired_return_requests()
    close_expired_auctions()
    total_vendas = Order.objects.filter(
        status__in=['DELIVERED', 'RETURN_WINDOW', 'COMPLETED']
    ).aggregate(total=Sum('quantity'))['total'] or 0

    total_transacionado = Order.objects.filter(
        status__in=['DELIVERED', 'RETURN_WINDOW', 'COMPLETED']
    ).aggregate(total=Sum('total_price'))['total'] or Decimal('0')

    total_comissao = Commission.objects.aggregate(
        total=Sum('commission_amount')
    )['total'] or Decimal('0')

    taxa_atual = PlatformConfig.get_commission_rate()

    commissions_periodo = _commissions_between(periodo['inicio'], periodo['fim'])
    commissions_anterior = _commissions_between(periodo['inicio_anterior'], periodo['fim_anterior'])

    gmv_atual = commissions_periodo.aggregate(total=Sum('gross_amount'))['total'] or Decimal('0')
    gmv_anterior = commissions_anterior.aggregate(total=Sum('gross_amount'))['total'] or Decimal('0')

    comissao_periodo = commissions_periodo.aggregate(total=Sum('commission_amount'))['total'] or Decimal('0')
    comissao_periodo_anterior = commissions_anterior.aggregate(total=Sum('commission_amount'))['total'] or Decimal('0')

    pedidos_periodo = commissions_periodo.count()
    pedidos_periodo_anterior = commissions_anterior.count()

    ticket_medio = (gmv_atual / pedidos_periodo) if pedidos_periodo else Decimal('0')
    ticket_medio_anterior = (gmv_anterior / pedidos_periodo_anterior) if pedidos_periodo_anterior else Decimal('0')

    trunc_fn = TruncMonth if periodo['dias'] > 62 else TruncDate
    serie = list(
        commissions_periodo
        .annotate(bucket=trunc_fn('created_at'))
        .values('bucket')
        .annotate(total=Sum('gross_amount'))
        .order_by('bucket')
    )
    fmt = '%m/%Y' if trunc_fn is TruncMonth else '%d/%m'
    serie_labels = [item['bucket'].strftime(fmt) for item in serie]
    serie_valores = [float(item['total']) for item in serie]

    config = PlatformConfig.load()
    ranking = _ranking_vendedores(commissions_periodo, config.ranking_size)
    ranking_anterior = _ranking_vendedores(commissions_anterior, config.ranking_size)
    concentracao = ranking['concentracao']
    concentracao_anterior = ranking_anterior['concentracao']
    if concentracao:
        tem_anterior = concentracao_anterior is not None
        concentracao['top5_diferenca'] = concentracao['top5'] - concentracao_anterior['top5'] if tem_anterior else None
        concentracao['pareto_diferenca'] = concentracao['pareto'] - concentracao_anterior['pareto'] if tem_anterior else None
        concentracao['hhi_anterior'] = concentracao_anterior['hhi'] if tem_anterior else None

    categorias = _vendas_por_categoria(commissions_periodo, commissions_anterior)

    saude = _saude_operacional(periodo['inicio'], periodo['fim'])
    saude_anterior = _saude_operacional(periodo['inicio_anterior'], periodo['fim_anterior'])
    for chave in ('taxa_cancelamento', 'taxa_devolucao', 'taxa_disputa'):
        saude[f'{chave}_diferenca'] = _diferenca_pp(saude[chave], saude_anterior[chave], saude_anterior['pedidos'])

    primeiras_compras = dict(
        Commission.objects.values('order__buyer')
        .annotate(primeira=Min('created_at'))
        .values_list('order__buyer', 'primeira')
    )
    compradores = _compradores(commissions_periodo, periodo['inicio'], primeiras_compras)
    compradores_anterior = _compradores(commissions_anterior, periodo['inicio_anterior'], primeiras_compras)
    compradores['novos_variacao'] = _variacao(compradores['novos']['compradores'], compradores_anterior['novos']['compradores'])
    compradores['recorrentes_variacao'] = _variacao(compradores['recorrentes']['compradores'], compradores_anterior['recorrentes']['compradores'])
    compradores['pct_recorrentes_diferenca'] = _diferenca_pp(
        compradores['pct_recorrentes'], compradores_anterior['pct_recorrentes'], compradores_anterior['ativos']
    )

    moedas = _programa_moedas(
        periodo, commissions_periodo, commissions_anterior,
        comissao_periodo, comissao_periodo_anterior, pedidos_periodo,
    )
    trocas = trades_report(periodo)
    receita = moedas['comissao_liquida'] + trocas['taxas']
    receita_anterior = moedas['comissao_liquida_anterior'] + trade_fees_between(periodo['inicio_anterior'], periodo['fim_anterior'])

    return {
        'total_vendas': total_vendas,
        'total_transacionado': total_transacionado,
        'total_comissao': total_comissao,
        'taxa_atual': taxa_atual,
        'gmv_atual': gmv_atual,
        'gmv_variacao': _variacao(gmv_atual, gmv_anterior),
        'comissao_periodo': comissao_periodo,
        'comissao_variacao': _variacao(comissao_periodo, comissao_periodo_anterior),
        'pedidos_periodo': pedidos_periodo,
        'pedidos_variacao': _variacao(pedidos_periodo, pedidos_periodo_anterior),
        'ticket_medio': ticket_medio,
        'ticket_medio_variacao': _variacao(ticket_medio, ticket_medio_anterior),
        'serie': {'labels': serie_labels, 'valores': serie_valores},
        'ranking': ranking,
        'categorias': categorias,
        'categorias_grafico': {
            'labels': [c['categoria'] for c in categorias],
            'valores': [float(c['gmv']) for c in categorias],
        },
        'saude': saude,
        'disputas_abertas_agora': Dispute.objects.filter(status='OPEN').count(),
        'compradores': compradores,
        'moedas': moedas,
        'cupons': _programa_cupons(
            commissions_periodo, commissions_anterior, comissao_periodo, pedidos_periodo, config.ranking_size,
        ),
        'leiloes': _programa_leiloes(periodo, commissions_periodo, commissions_anterior, gmv_atual, gmv_anterior),
        'trocas': trocas,
        'gastos': _gastos(periodo, receita, receita_anterior),
    }

@login_required
def admin_dashboard(request):
    if not request.user.is_staff:
        return redirect('home')

    config = PlatformConfig.load()
    if request.method == 'POST':
        config_form = PlatformConfigForm(request.POST, instance=config)
        if config_form.is_valid():
            config_form.save()
            messages.success(request, 'Configurações atualizadas com sucesso')
            return redirect(reverse('admin_dashboard') + '#configuracoes')
        messages.error(request, 'Configuração inválida')
    else:
        config_form = PlatformConfigForm(instance=config)

    return _render_admin_dashboard(request, config_form)

def _render_admin_dashboard(request, config_form=None, expense_form=None, expense_action=None):
    periodo = _get_period_range(request)
    return render(request, 'orders/admin_dashboard.html', {
        **_build_report_data(periodo),
        'periodo': periodo,
        'periodo_opcoes': PERIODO_OPCOES,
        'config_form': config_form or PlatformConfigForm(instance=PlatformConfig.load()),
        'expense_form': expense_form or ExpenseForm(initial={'date': timezone.localdate()}),
        'expense_action': expense_action,
    })

def _dashboard_url(request, ancora):
    query = request.GET.urlencode()
    return reverse('admin_dashboard') + (f'?{query}' if query else '') + ancora

@login_required
@require_POST
def save_expense(request, expense_id=None):
    if not request.user.is_staff:
        return redirect('home')

    gasto = get_object_or_404(Expense, pk=expense_id) if expense_id else None
    form = ExpenseForm(request.POST, instance=gasto)
    if not form.is_valid():
        messages.error(request, 'Não foi possível salvar o gasto; confira os campos destacados')
        return _render_admin_dashboard(request, expense_form=form, expense_action=request.get_full_path())

    novo = form.save(commit=False)
    if gasto is None:
        novo.created_by = request.user
    novo.save()
    messages.success(request, f'Gasto "{novo.description}" {"atualizado" if gasto else "lançado"}')
    return redirect(_dashboard_url(request, '#gastos'))

@login_required
@require_POST
def delete_expense(request, expense_id):
    if not request.user.is_staff:
        return redirect('home')

    gasto = get_object_or_404(Expense, pk=expense_id)
    gasto.delete()
    messages.success(request, f'Gasto "{gasto.description}" excluído')
    return redirect(_dashboard_url(request, '#gastos'))

@login_required
def admin_dashboard_pdf(request):
    if not request.user.is_staff:
        return redirect('home')

    periodo = _get_period_range(request)
    pdf = build_admin_report_pdf(_build_report_data(periodo), periodo)

    nome = f"relatorio-megagame-{periodo['inicio']:%Y-%m-%d}-a-{periodo['fim']:%Y-%m-%d}.pdf"
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{nome}"'
    return response

@login_required
def update_cart_item(request, item_id):
    item = get_object_or_404(CartItem, pk=item_id, cart__user=request.user)

    if request.method == 'POST':
        try:
            quantity = int(request.POST.get('quantity', 1))
        except ValueError:
            messages.error(request, 'Quantidade inválida')
            return redirect('cart_detail')

        if quantity < 1:
            messages.error(request, 'A quantidade mínima é 1')
        elif quantity > item.variant.quantity:
            messages.error(request, f'Quantidade indisponível em estoque (máximo: {item.variant.quantity})')
        else:
            item.quantity = quantity
            item.save()

    return redirect('cart_detail')

EVIDENCE_MAX_FILES = 5
EVIDENCE_MAX_SIZE = 10 * 1024 * 1024

def _return_requested_at(order):
    return order.return_request.created_at if hasattr(order, 'return_request') else order.updated_at

def _dispute_opens_at(order, config):
    return _return_requested_at(order) + timedelta(days=config.seller_response_days)

def _dispute_closes_at(order, config):
    return _dispute_opens_at(order, config) + timedelta(days=config.escalation_window_days)

def _close_expired_return_requests():
    config = PlatformConfig.load()
    now = timezone.now()
    cutoff = now - timedelta(days=config.seller_response_days + config.escalation_window_days)
    Order.objects.filter(status='RETURN_REQUESTED').filter(
        Q(return_request__created_at__lte=cutoff) | Q(return_request__isnull=True, updated_at__lte=cutoff)
    ).update(status='COMPLETED', updated_at=now)

def _validate_evidence(files):
    if len(files) > EVIDENCE_MAX_FILES:
        return f'Envie no máximo {EVIDENCE_MAX_FILES} imagens por vez'

    grandes = [f.name for f in files if f.size > EVIDENCE_MAX_SIZE]
    if grandes:
        return f'As seguintes imagens excedem o limite de 10MB: {", ".join(grandes)}'

    invalidas = []
    for f in files:
        try:
            forms.ImageField().clean(f)
        except forms.ValidationError:
            invalidas.append(f.name)
    if invalidas:
        return f'Os seguintes arquivos não são imagens válidas: {", ".join(invalidas)}'

    return None

def _save_evidence(dispute, user, files, message=None):
    for f in files:
        DisputeEvidence.objects.create(dispute=dispute, message=message, uploaded_by=user, image=f)

@login_required
def open_dispute(request, order_id):
    order = get_object_or_404(Order, pk=order_id)

    if request.user != order.buyer and request.user != order.product.seller:
        return redirect('home')

    is_seller = request.user == order.product.seller
    _close_expired_return_requests()
    order.refresh_from_db()

    if order.status != 'RETURN_REQUESTED' or hasattr(order, 'dispute'):
        if order.status == 'COMPLETED' and not is_seller:
            messages.error(request, 'O prazo para abrir disputa sobre esta devolução terminou e o pedido foi concluído.')
        return redirect('my_orders')

    if not is_seller:
        opens_at = _dispute_opens_at(order, PlatformConfig.load())
        if timezone.now() < opens_at:
            messages.error(
                request,
                f'O vendedor tem até {timezone.localtime(opens_at):%d/%m/%Y às %H:%M} para responder à solicitação de devolução. '
                'Se o problema não for resolvido até lá, você poderá abrir uma disputa.'
            )
            return redirect('my_orders')

    image_error = None
    if request.method == 'POST':
        form = DisputeForm(request.POST)
        images = request.FILES.getlist('images')
        image_error = _validate_evidence(images)
        if form.is_valid() and not image_error:
            dispute = form.save(commit=False)
            dispute.order = order
            dispute.opened_by = request.user
            dispute.save()
            _save_evidence(dispute, request.user, images)
            order.status = 'DISPUTE_OPEN'
            order.save()
            if is_seller:
                messages.success(request, 'Contestação registrada. A equipe do MegaGame vai analisar o caso.')
            else:
                messages.success(request, 'Disputa aberta. A equipe do MegaGame vai analisar o caso.')
            return redirect('dispute_detail', dispute_id=dispute.pk)
    else:
        form = DisputeForm()

    return render(request, 'orders/open_dispute.html', {
        'order': order,
        'form': form,
        'heading': 'Contestar devolução' if is_seller else 'Abrir disputa',
        'submit_label': 'Enviar contestação' if is_seller else 'Abrir disputa',
        'return_request': getattr(order, 'return_request', None),
        'image_error': image_error,
        'evidence_max_files': EVIDENCE_MAX_FILES,
    })

@login_required
def contest_decision(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.status != 'CANCELLED_NO_RETURN' or hasattr(order, 'dispute'):
        return redirect('my_orders')

    if timezone.now() - order.updated_at > timedelta(days=PlatformConfig.load().dispute_window_days):
        messages.error(request, 'O prazo para contestar essa decisão já passou.')
        return redirect('my_orders')

    image_error = None
    if request.method == 'POST':
        form = DisputeForm(request.POST)
        images = request.FILES.getlist('images')
        image_error = _validate_evidence(images)
        if form.is_valid() and not image_error:
            dispute = form.save(commit=False)
            dispute.order = order
            dispute.opened_by = request.user
            dispute.save()
            _save_evidence(dispute, request.user, images)
            order.status = 'DISPUTE_OPEN'
            order.save()
            messages.success(request, 'Contestação registrada. A equipe do MegaGame vai analisar o caso.')
            return redirect('dispute_detail', dispute_id=dispute.pk)
    else:
        form = DisputeForm()

    return render(request, 'orders/open_dispute.html', {
        'order': order,
        'form': form,
        'heading': 'Contestar decisão',
        'submit_label': 'Enviar contestação',
        'image_error': image_error,
        'evidence_max_files': EVIDENCE_MAX_FILES,
    })

@login_required
def dispute_detail(request, dispute_id):
    dispute = get_object_or_404(Dispute, pk=dispute_id)
    order = dispute.order

    is_participant = request.user in (order.buyer, order.product.seller)
    if not is_participant and not request.user.is_staff:
        return redirect('home')

    image_error = None
    if request.method == 'POST' and 'send_message' in request.POST:
        images = request.FILES.getlist('images')
        image_error = _validate_evidence(images)
        message_form = DisputeMessageForm(request.POST, has_images=bool(images))
        if message_form.is_valid() and not image_error:
            msg = message_form.save(commit=False)
            msg.dispute = dispute
            msg.author = request.user
            msg.save()
            _save_evidence(dispute, request.user, images, message=msg)
            return redirect('dispute_detail', dispute_id=dispute.pk)
    else:
        message_form = DisputeMessageForm()

    resolution_form = DisputeResolutionForm() if request.user.is_staff and dispute.status == 'OPEN' else None

    return render(request, 'orders/dispute_detail.html', {
        'dispute': dispute,
        'order': order,
        'initial_evidences': dispute.evidences.filter(message__isnull=True),
        'return_request': getattr(order, 'return_request', None),
        'thread': dispute.messages.select_related('author').prefetch_related('images'),
        'message_form': message_form,
        'resolution_form': resolution_form,
        'image_error': image_error,
        'evidence_max_files': EVIDENCE_MAX_FILES,
    })

@login_required
def resolve_dispute(request, dispute_id):
    if not request.user.is_staff:
        return redirect('home')

    dispute = get_object_or_404(Dispute, pk=dispute_id)
    order = dispute.order

    if dispute.status != 'OPEN':
        return redirect('dispute_detail', dispute_id=dispute.pk)

    if request.method == 'POST':
        form = DisputeResolutionForm(request.POST)
        if form.is_valid():
            resolution = form.cleaned_data['resolution']
            dispute.resolution_notes = form.cleaned_data['resolution_notes']
            dispute.resolved_by = request.user
            dispute.resolved_at = timezone.now()

            if resolution == 'buyer_return':
                dispute.status = 'RESOLVED_BUYER_RETURN'
                order.status = 'RETURN_ACCEPTED'
            elif resolution == 'buyer_refund':
                dispute.status = 'RESOLVED_BUYER_REFUND'
                order.status = 'CANCELLED_NO_RETURN'
                if hasattr(order, 'commission'):
                    order.commission.delete()
            else:
                dispute.status = 'RESOLVED_SELLER'
                order.status = 'COMPLETED'
                if not hasattr(order, 'commission') and order.total_price:
                    Commission.objects.create(order=order, **commission_for(order, PlatformConfig.get_commission_rate()))

            dispute.save()
            order.save()
            messages.success(request, 'Disputa resolvida')
            return redirect('dispute_detail', dispute_id=dispute.pk)

    return redirect('dispute_detail', dispute_id=dispute.pk)

@login_required
def dispute_list(request):
    if not request.user.is_staff:
        return redirect('home')

    disputes = Dispute.objects.filter(status='OPEN').select_related(
        'order', 'order__product', 'order__buyer'
    ).order_by('created_at')
    return render(request, 'orders/dispute_list.html', {'disputes': disputes})

# Rastreio real via API do SiteRastreio/Wonca, desativado por ser pago por requisição.
# O rastreio exibido ao usuário é simulado em orders/tracking.py.
#
# @login_required
# def track_order(request, order_id):
#     order = get_object_or_404(Order, pk=order_id)
#
#     if request.user not in (order.buyer, order.product.seller):
#         return JsonResponse({'error': 'Não autorizado'}, status=403)
#
#     if not order.tracking_code:
#         return JsonResponse({'error': 'Este pedido não possui código de rastreio'}, status=400)
#
#     try:
#         response = requests.post(
#             'https://api-labs.wonca.com.br/wonca.labs.v1.LabsService/Track',
#             json={'code': order.tracking_code},
#             headers={
#                 'Content-Type': 'application/json',
#                 'Authorization': f'Apikey {settings.SITERASTREIO_API_KEY}',
#                 'User-Agent': 'Mozilla/5.0 (compatible; MegaGame/1.0)',
#                 'Accept': 'application/json',
#             },
#             timeout=10,
#         )
#         response.raise_for_status()
#         data = response.json()
#     except requests.exceptions.HTTPError:
#         return JsonResponse({'error': f'Erro ao consultar rastreio (HTTP {response.status_code})'}, status=502)
#     except requests.exceptions.RequestException:
#         return JsonResponse({'error': 'Não foi possível consultar o rastreio no momento'}, status=502)
#
#     return JsonResponse(data, safe=False)

def _trade_charge_label(order):
    partes = []
    if order.total_price:
        partes.append('volta')
    if order.trade_fee:
        partes.append('taxa da troca')
    return ' e '.join(partes).capitalize()

def _create_mp_preference(seller, seller_orders, mp_account, request):
    rate = PlatformConfig.get_commission_rate()
    total = sum(o.sale_amount for o in seller_orders)
    marketplace_fee = (total * rate / Decimal('100')).quantize(Decimal('0.01'))
    marketplace_fee = max(marketplace_fee - sum(o.platform_discount for o in seller_orders), Decimal('0'))
    marketplace_fee += sum(o.trade_fee for o in seller_orders)

    items = [{
        'title': f'Troca #{o.trade_id} — {_trade_charge_label(o)}',
        'quantity': 1,
        'unit_price': float(o.amount_charged),
        'currency_id': 'BRL',
    } if o.trade_id else {
        'title': f'{o.product.title} — {o.variant.name}',
        'quantity': o.quantity,
        'unit_price': float(o.variant.price),
        'currency_id': 'BRL',
    } if o.amount_paid == o.total_price else {
        'title': f'{o.product.title} — {o.variant.name} ({o.quantity}×, com desconto)',
        'quantity': 1,
        'unit_price': float(o.amount_paid),
        'currency_id': 'BRL',
    } for o in seller_orders]

    order_ids_str = ','.join(str(o.pk) for o in seller_orders)
    notification_url = request.build_absolute_uri(reverse('mp_webhook')) + f'?seller_id={seller.pk}'
    return_url = request.build_absolute_uri(reverse('mp_return'))

    response = requests.post(
        'https://api.mercadopago.com/checkout/preferences',
        json={
            'items': items,
            'marketplace_fee': float(marketplace_fee),
            'external_reference': order_ids_str,
            'back_urls': {
                'success': return_url,
                'failure': return_url,
                'pending': return_url,
            },
            'auto_return': 'approved',
            'notification_url': notification_url,
        },
        headers={
            'Authorization': f'Bearer {mp_account.access_token}',
            'Content-Type': 'application/json',
        },
        timeout=10,
    )

    if response.status_code not in (200, 201):
        return None
    return response.json()

@login_required
def mp_pay_next(request):
    order_ids = request.session.get('mp_pending_orders', [])
    orders = list(Order.objects.filter(
        pk__in=order_ids, buyer=request.user, status='PENDING'
    ).select_related('product__seller', 'variant').order_by('pk'))

    if not orders:
        request.session.pop('mp_pending_orders', None)
        return redirect('my_orders')

    seller = orders[0].product.seller
    seller_orders = [o for o in orders if o.product.seller_id == seller.pk]
    mp_account = getattr(seller, 'mp_account', None)

    if not mp_account:
        remaining = [o.pk for o in orders if o.product.seller_id != seller.pk]
        request.session['mp_pending_orders'] = remaining
        messages.error(request, f'"{seller.username}" ainda não conectou o Mercado Pago; esses itens não puderam ser cobrados.')
        return redirect('mp_pay_next')

    preference = _create_mp_preference(seller, seller_orders, mp_account, request)
    if not preference:
        messages.error(request, 'Não foi possível iniciar o pagamento. Tente novamente.')
        return redirect('cart_detail')

    init_point = preference.get('sandbox_init_point') or preference.get('init_point')
    return redirect(init_point)

@login_required
def mp_return(request):
    return redirect('mp_pay_next')

@csrf_exempt
def mp_webhook(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'ok'})

    payment_id = request.GET.get('data.id') or request.GET.get('id')
    if not payment_id:
        try:
            body = json.loads(request.body.decode('utf-8'))
            payment_id = body.get('data', {}).get('id')
        except (json.JSONDecodeError, AttributeError):
            payment_id = None

    seller_id = request.GET.get('seller_id')
    if not payment_id or not seller_id:
        return JsonResponse({'status': 'ignored'})

    mp_account = MercadoPagoAccount.objects.filter(user_id=seller_id).first()
    if not mp_account:
        return JsonResponse({'status': 'ignored'})

    response = requests.get(
        f'https://api.mercadopago.com/v1/payments/{payment_id}',
        headers={'Authorization': f'Bearer {mp_account.access_token}'},
        timeout=10,
    )
    if response.status_code != 200:
        return JsonResponse({'status': 'error'}, status=502)

    payment = response.json()
    if payment.get('status') == 'approved':
        order_ids = payment.get('external_reference', '').split(',')
        Order.objects.filter(pk__in=order_ids, status='PENDING', trade__isnull=True).update(status='PAID')
        mark_trade_paid(order_ids)

    return JsonResponse({'status': 'ok'})

@login_required
def choose_pickup(request, order_id):
    order = get_object_or_404(Order, pk=order_id, buyer=request.user)

    if order.status == 'PAID' and order.product.accepts_pickup and not order.pickup:
        order.pickup = True
        order.save()
        messages.success(request, 'Pedido atualizado para retirada em mãos')

    return redirect('my_orders')