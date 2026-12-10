import json
import datetime
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User, Group
from django.contrib.auth.decorators import login_required
import random
from django.http import JsonResponse, HttpResponseForbidden, HttpResponse
from django.views.decorators.http import require_POST
from django.db import transaction
from django.utils import timezone

from habitaciones.models import Habitación, TipoHabitacion
from reservas.models import Reserva, Cliente, Folio, Cargo, Abono
from operaciones.models import TareaLimpieza, OrdenMantenimiento, MensajeContacto
from core.security_validators import validar_politica_contrasena_chile
from core.rut_and_email_validators import validar_documento_identidad, validar_correo_real, validar_telefono_chileno
from core.mfa_service import generar_datos_mfa, validar_codigo_mfa
from core.webpay_service import iniciar_pago_webpay, confirmar_pago_webpay
from core.pdf_service import generar_comprobante_folio_pdf
from core.email_service import (
    notificar_nueva_reserva,
    notificar_pago_webpay,
    notificar_cancelacion_reserva,
    notificar_recuperacion_clave,
)


def es_recepcionista(user):
    return user.is_authenticated and (user.groups.filter(name='recepcion').exists() or user.is_superuser)

def es_housekeeping(user):
    return user.is_authenticated and (user.groups.filter(name='housekeeping').exists() or user.is_superuser)

def es_mantenimiento(user):
    return user.is_authenticated and (user.groups.filter(name='mantenimiento').exists() or user.is_superuser)

def obtener_rol_usuario(user):
    if user.is_superuser:
        return 'admin'
    if user.groups.filter(name='recepcion').exists():
        return 'recepcion'
    if user.groups.filter(name='housekeeping').exists():
        return 'housekeeping'
    if user.groups.filter(name='mantenimiento').exists():
        return 'mantenimiento'
    return 'cliente'

def obtener_camarera_disponible():
    staff_aseo = list(User.objects.filter(groups__name='housekeeping').order_by('id'))
    if not staff_aseo:
        return None
    cargas = {u: TareaLimpieza.objects.filter(responsable=u, estado__in=['Pendiente', 'EnProceso']).count() for u in staff_aseo}
    return min(cargas, key=cargas.get)

def obtener_tecnico_disponible():
    staff_mant = list(User.objects.filter(groups__name='mantenimiento').order_by('id'))
    if not staff_mant:
        return None
    cargas = {u: OrdenMantenimiento.objects.filter(asignado_a=u, estado__in=['Abierta', 'EnReparacion']).count() for u in staff_mant}
    return min(cargas, key=cargas.get)


def sincronizar_reservas_y_habitaciones_automatico():
    hoy = datetime.date.today()
    reservas_vencidas = Reserva.objects.filter(
        fecha_checkout__lt=hoy,
        estado__in=['Confirmada', 'CheckIn']
    ).select_related('habitacion')

    for r in reservas_vencidas:
        r.estado = 'CheckOut'
        r.save()
        hab = r.habitacion
        if hab.estado == 'Ocupada':
            hab.estado = 'Sucia'
            hab.save()
            t, created = TareaLimpieza.objects.get_or_create(habitacion=hab, estado='Pendiente')
            if created or not t.responsable:
                t.responsable = obtener_camarera_disponible()
                t.save()

    for hab in Habitación.objects.filter(estado='Ocupada'):
        if not hab.reservas.filter(estado__in=['Confirmada', 'CheckIn']).exists():
            ultima_res = hab.reservas.order_by('-id').first()
            if ultima_res and hasattr(ultima_res, 'folio'):
                ultima_res.fecha_checkin = hoy - datetime.timedelta(days=1)
                ultima_res.fecha_checkout = hoy + datetime.timedelta(days=2)
                ultima_res.estado = 'CheckIn'
                ultima_res.save()
                ultima_res.folio.abierto = True
                ultima_res.folio.save()
            else:
                hab.estado = 'Disponible'
                hab.save()


def index(request):
    sincronizar_reservas_y_habitaciones_automatico()
    hoy = datetime.date.today()

    tipos = TipoHabitacion.objects.all()
    habitaciones = Habitación.objects.all()
    cliente_nombre = None
    cliente_obj = None
    reserva_activa = None
    reserva_futura = None
    folio_huesped = None
    folio_futura = None

    if request.user.is_authenticated:
        c = Cliente.objects.filter(email=request.user.email).first()
        cliente_obj = c
        cliente_nombre = c.nombre_completo if c else request.user.first_name or request.user.username

        if c:
            reserva_activa = Reserva.objects.filter(
                cliente=c,
                estado='CheckIn',
            ).order_by('-id').first()

            if reserva_activa and hasattr(reserva_activa, 'folio'):
                folio_huesped = reserva_activa.folio

            if not reserva_activa:
                reserva_futura = Reserva.objects.filter(
                    cliente=c,
                    estado='Confirmada',
                    fecha_checkout__gte=hoy
                ).order_by('fecha_checkin', '-id').first()
                if reserva_futura and hasattr(reserva_futura, 'folio'):
                    folio_futura = reserva_futura.folio

    return render(request, 'publico/index.html', {
        'tipos': tipos,
        'habitaciones': habitaciones,
        'cliente_nombre': cliente_nombre,
        'cliente_obj': cliente_obj,
        'reserva_activa': reserva_activa,
        'reserva_futura': reserva_futura,
        'folio_huesped': folio_huesped,
        'folio_futura': folio_futura,
        'hoy': hoy,
    })


def buscar_disponibilidad_api(request):
    sincronizar_reservas_y_habitaciones_automatico()
    hoy = datetime.date.today()

    checkin_str = request.GET.get('checkin')
    checkout_str = request.GET.get('checkout')

    if not checkin_str or not checkout_str:
        return JsonResponse({'status': 'error', 'message': 'Debes seleccionar fecha de llegada y salida.'}, status=400)

    try:
        f_in = datetime.datetime.strptime(checkin_str, '%Y-%m-%d').date()
        f_out = datetime.datetime.strptime(checkout_str, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Formato de fecha inválido (AAAA-MM-DD).'}, status=400)

    if f_in < hoy:
        return JsonResponse({'status': 'error', 'message': f'La fecha de llegada ({f_in.strftime("%d/%m/%Y")}) no puede ser anterior al día de hoy ({hoy.strftime("%d/%m/%Y")}).'}, status=400)

    if f_out <= f_in:
        return JsonResponse({'status': 'error', 'message': f'La fecha de salida ({f_out.strftime("%d/%m/%Y")}) debe ser posterior a la fecha de llegada ({f_in.strftime("%d/%m/%Y")}).'}, status=400)

    reservas_solapadas = set(Reserva.objects.filter(
        estado__in=['Confirmada', 'CheckIn'],
        fecha_checkin__lt=f_out,
        fecha_checkout__gt=f_in
    ).values_list('habitacion__numero', flat=True))

    habitaciones = Habitación.objects.exclude(numero__in=reservas_solapadas).exclude(estado__in=['Mantenimiento', 'Sucia', 'EnLimpieza']).select_related('tipo').order_by('numero')

    data = []
    for h in habitaciones:
        data.append({
            'numero': h.numero,
            'tipo': h.tipo.nombre,
            'precio': int(h.tipo.precio_base),
            'capacidad': h.tipo.capacidad_personas,
            'descripcion': h.tipo.descripcion or '',
            'imagen': h.tipo.imagen_url or ''
        })
    return JsonResponse({'status': 'ok', 'habitaciones': data, 'noches': (f_out - f_in).days})


@require_POST
def cliente_registro_api(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos malformados.'}, status=400)

    nombre = data.get('nombre', '').strip()
    email = data.get('email', '').strip().lower()
    telefono = data.get('telefono', '').strip()
    rut = data.get('rut', '').strip()
    password = data.get('password', '')
    password_confirm = data.get('password_confirm', '')

    acepto_terminos = data.get('acepto_terminos', False)
    if not acepto_terminos:
        return JsonResponse({'status': 'error', 'message': 'Debes aceptar los Términos de Uso y la Política de Privacidad para registrarte.'}, status=400)

    if not nombre or not email or not password or not password_confirm:
        return JsonResponse({'status': 'error', 'message': 'Todos los campos obligatorios deben ser completados.'}, status=400)

    correo_valido, msg_correo = validar_correo_real(email)
    if not correo_valido:
        return JsonResponse({'status': 'error', 'message': msg_correo}, status=400)

    tipo_doc = data.get('tipo_doc', 'rut')
    doc_valido, msg_doc, rut_limpio = validar_documento_identidad(tipo_doc, rut)
    if not doc_valido:
        return JsonResponse({'status': 'error', 'message': msg_doc}, status=400)
    rut = rut_limpio

    tel_valido, msg_tel, tel_formateado = validar_telefono_chileno(telefono)
    if not tel_valido:
        return JsonResponse({'status': 'error', 'message': msg_tel}, status=400)
    telefono = tel_formateado

    errores_clave = validar_politica_contrasena_chile(password, password_confirm)
    if errores_clave:
        return JsonResponse({'status': 'error', 'message': ' | '.join(errores_clave)}, status=400)

    if User.objects.filter(username=email).exists() or Cliente.objects.filter(email=email).exists():
        return JsonResponse({'status': 'error', 'message': 'El correo electrónico ya se encuentra registrado.'}, status=400)

    with transaction.atomic():
        user = User.objects.create_user(username=email, email=email, password=password, first_name=nombre)
        grupo_cliente, _ = Group.objects.get_or_create(name='cliente')
        user.groups.add(grupo_cliente)
        Cliente.objects.create(
            user=user,
            nombre_completo=nombre,
            email=email,
            telefono=telefono,
            rut=rut,
            acepto_terminos=True,
            fecha_aceptacion_terminos=timezone.now(),
        )

    return JsonResponse({'status': 'ok', 'message': '¡Cuenta creada con éxito! Ahora puedes iniciar sesión de forma segura.'})


@require_POST
def cliente_login_api(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos malformados.'}, status=400)

    paso = data.get('paso', 'credenciales')
    email = data.get('email', '').strip().lower()

    if paso == 'credenciales':
        password = data.get('password', '')
        user = authenticate(request, username=email, password=password)
        if user is not None:
            mfa_data = generar_datos_mfa(user)
            request.session['mfa_pending_user_id'] = user.id
            cliente = Cliente.objects.filter(email=email).first()
            tel_oculto = ""
            if cliente and cliente.telefono:
                t = cliente.telefono
                tel_oculto = t[:4] + " **** " + t[-4:] if len(t) >= 8 else t

            return JsonResponse({
                'status': 'mfa_required',
                'message': 'Credenciales verificadas. Ingrese el segundo factor de autenticación (MFA).',
                'email': email,
                'telefono_oculto': tel_oculto,
                'qr_b64': mfa_data['qr_b64'],
                'codigo_demo': mfa_data['current_otp'],
                'secret': mfa_data['secret']
            })
        else:
            return JsonResponse({'status': 'error', 'message': 'Correo o contraseña incorrectos. Por favor verifique sus datos.'}, status=400)

    elif paso == 'mfa':
        codigo_otp = data.get('codigo_otp', '').strip()
        user_id = request.session.get('mfa_pending_user_id')
        if not user_id:
            return JsonResponse({'status': 'error', 'message': 'La sesión de autenticación ha expirado. Reintente desde el inicio.'}, status=400)

        user = User.objects.filter(id=user_id).first()
        if not user:
            return JsonResponse({'status': 'error', 'message': 'Usuario no válido.'}, status=400)

        if validar_codigo_mfa(user, codigo_otp):
            login(request, user)
            if 'mfa_pending_user_id' in request.session:
                del request.session['mfa_pending_user_id']
            cliente = Cliente.objects.filter(email=user.email).first()
            nombre = cliente.nombre_completo if cliente else user.first_name or user.username
            return JsonResponse({'status': 'ok', 'nombre': nombre, 'email': user.email, 'message': '¡Autenticación en 2 pasos exitosa!'})
        else:
            return JsonResponse({'status': 'error', 'message': 'Código de seguridad incorrecto o expirado (30s). Intente nuevamente.'}, status=400)

    return JsonResponse({'status': 'error', 'message': 'Paso no reconocido.'}, status=400)


@require_POST
def cliente_logout_api(request):
    logout(request)
    return JsonResponse({'status': 'ok', 'message': 'Sesión cerrada.'})


@require_POST
def reservar_publico_api(request):
    sincronizar_reservas_y_habitaciones_automatico()
    hoy = datetime.date.today()

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos malformados.'}, status=400)

    numero_hab = data.get('habitacion_id')
    nombre = data.get('nombre')
    email = data.get('email')
    checkin_str = data.get('checkin')
    checkout_str = data.get('checkout')

    if data.get('acepto_terminos') is False:
        return JsonResponse({'status': 'error', 'message': 'Debes aceptar los Términos y Condiciones de estadía para confirmar tu reserva.'}, status=400)

    if not checkin_str or not checkout_str:
        return JsonResponse({'status': 'error', 'message': 'Debes especificar las fechas de llegada y salida para reservar.'}, status=400)

    try:
        f_in = datetime.datetime.strptime(checkin_str, '%Y-%m-%d').date()
        f_out = datetime.datetime.strptime(checkout_str, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Formato de fecha inválido.'}, status=400)

    if f_in < hoy:
        return JsonResponse({'status': 'error', 'message': f'La fecha de llegada ({f_in.strftime("%d/%m/%Y")}) no puede ser anterior a hoy ({hoy.strftime("%d/%m/%Y")}).'}, status=400)

    if f_out <= f_in:
        return JsonResponse({'status': 'error', 'message': 'La fecha de salida debe ser posterior a la de llegada.'}, status=400)

    if request.user.is_authenticated:
        c = Cliente.objects.filter(email=request.user.email).first()
        if c:
            nombre = c.nombre_completo
            email = c.email
        else:
            nombre = request.user.first_name or request.user.username
            email = request.user.email

    if not nombre or not email:
        return JsonResponse({'status': 'error', 'message': 'Debes iniciar sesión con tu cuenta de huésped para reservar.'}, status=400)

    hab = get_object_or_404(Habitación, numero=numero_hab)

    solapada = Reserva.objects.filter(
        habitacion=hab,
        estado__in=['Confirmada', 'CheckIn'],
        fecha_checkin__lt=f_out,
        fecha_checkout__gt=f_in
    ).exists()

    if solapada or hab.estado in ['Mantenimiento', 'Sucia', 'EnLimpieza']:
        return JsonResponse({'status': 'error', 'message': f'La habitación #{numero_hab} no está disponible para las fechas seleccionadas.'}, status=400)

    noches = max(1, (f_out - f_in).days)
    monto_total = hab.tipo.precio_base * noches

    with transaction.atomic():
        cliente, _ = Cliente.objects.get_or_create(
            email=email,
            defaults={'nombre_completo': nombre}
        )
        codigo = f"RES-{hab.numero}-{int(timezone.now().timestamp()) % 10000}"

        # Toda reserva web nace en estado Confirmada; el Check-In físico lo confirma Recepción al llegar el huésped
        reserva = Reserva.objects.create(
            codigo_reserva=codigo,
            cliente=cliente,
            habitacion=hab,
            fecha_checkin=f_in,
            fecha_checkout=f_out,
            num_huespedes=hab.tipo.capacidad_personas,
            estado='Confirmada'
        )
        folio = Folio.objects.create(reserva=reserva)
        Cargo.objects.create(
            folio=folio,
            descripcion=f"Alojamiento {hab.tipo.nombre} ({noches} noche{'s' if noches > 1 else ''}: {f_in.strftime('%d/%m')} al {f_out.strftime('%d/%m')})",
            monto=monto_total
        )

    notificar_nueva_reserva(reserva)
    msg_extra = f"Tu reserva quedó confirmada para el {f_in.strftime('%d/%m/%Y')}. Al llegar al hotel, preséntate en Recepción para confirmar tu Check-In y retirar tu llave."
    return JsonResponse({'status': 'ok', 'codigo_reserva': codigo, 'message': f'¡Reserva {codigo} creada con éxito! {msg_extra}'})


@login_required
@require_POST
def huesped_solicitar_servicio(request):
    c = Cliente.objects.filter(email=request.user.email).first()
    if not c:
        return JsonResponse({'status': 'error', 'message': 'Perfil de huésped no encontrado.'}, status=400)

    reserva = Reserva.objects.filter(cliente=c, estado='CheckIn').order_by('-id').first()
    if not reserva or not hasattr(reserva, 'folio'):
        if Reserva.objects.filter(cliente=c, estado='Confirmada').exists():
            return JsonResponse({'status': 'error', 'message': 'Tu reserva está confirmada, pero debes realizar el Check-In en Recepción antes de solicitar servicios a la habitación.'}, status=400)
        return JsonResponse({'status': 'error', 'message': 'No tienes una estadía activa para cargar servicios.'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    tipo_solicitud = data.get('tipo', 'consumo')
    detalle = data.get('detalle', '').strip()
    monto = int(data.get('monto', 0))

    with transaction.atomic():
        if tipo_solicitud == 'aseo':
            TareaLimpieza.objects.create(
                habitacion=reserva.habitacion,
                estado='Pendiente',
                observaciones=f"[Solicitud Huésped - Hab {reserva.habitacion.numero}] {detalle}"
            )
            return JsonResponse({'status': 'ok', 'message': f'Solicitud enviada a Housekeeping: "{detalle}". El personal acudirá a tu habitación a la brevedad.'})

        elif tipo_solicitud == 'mantenimiento':
            OrdenMantenimiento.objects.create(
                habitacion=reserva.habitacion,
                descripcion_falla=f"[Reporte Huésped - Hab {reserva.habitacion.numero}] {detalle}",
                estado='Abierta',
                reportado_por=request.user
            )
            return JsonResponse({'status': 'ok', 'message': f'Falla técnica reportada: "{detalle}". El equipo de Mantenimiento fue notificado.'})

        else:
            servicio = data.get('servicio', 'Servicio a la Habitación')
            if monto <= 0:
                monto = 15000
            Cargo.objects.create(folio=reserva.folio, descripcion=f"Solicitud Web: {servicio}", monto=monto)
            return JsonResponse({'status': 'ok', 'message': f'¡{servicio} solicitado y cargado a tu folio de habitación!'})


@login_required
@require_POST
def huesped_abono_online(request):
    c = Cliente.objects.filter(email=request.user.email).first()
    if not c:
        return JsonResponse({'status': 'error', 'message': 'Perfil de huésped no encontrado.'}, status=400)

    reserva = Reserva.objects.filter(cliente=c, estado__in=['CheckIn', 'Confirmada']).order_by('-id').first()
    if not reserva or not hasattr(reserva, 'folio'):
        return JsonResponse({'status': 'error', 'message': 'No tienes una reserva activa con folio abierto.'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    monto = int(data.get('monto', 0))
    if monto <= 0:
        return JsonResponse({'status': 'error', 'message': 'Monto de pago inválido.'}, status=400)

    ts = int(timezone.now().timestamp()) % 100000
    buy_order = f"SUAH-{reserva.folio.id}-{ts}"
    session_id = f"SESS-{request.user.id}-{ts}"
    return_url = request.build_absolute_uri('/webpay/retorno/')

    try:
        wp_res = iniciar_pago_webpay(buy_order, session_id, monto, return_url)
        request.session['webpay_pending'] = {
            'folio_id': reserva.folio.id,
            'monto': monto,
            'buy_order': buy_order,
            'token': wp_res['token']
        }
        return JsonResponse({
            'status': 'ok',
            'action': 'redirect_webpay',
            'url': wp_res['url'],
            'token_ws': wp_res['token']
        })
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Error al conectar con Transbank Webpay Developers: {str(e)}'}, status=500)


def webpay_retorno_view(request):
    token_ws = request.POST.get('token_ws') or request.GET.get('token_ws')
    tbk_token = request.POST.get('TBK_TOKEN') or request.GET.get('TBK_TOKEN')

    if tbk_token and not token_ws:
        return render(request, 'publico/webpay_resultado.html', {
            'exito': False,
            'buy_order': request.POST.get('TBK_ORDEN_COMPRA', 'N/A'),
            'monto': 0,
            'mensaje_error': 'La transacción fue anulada por el usuario en el portal de Transbank.'
        })

    if not token_ws:
        return render(request, 'publico/webpay_resultado.html', {
            'exito': False,
            'monto': 0,
            'mensaje_error': 'No se recibió el token de confirmación de Transbank.'
        })

    try:
        commit_res = confirmar_pago_webpay(token_ws)
        status = commit_res.get('status')
        response_code = commit_res.get('response_code')
        amount = commit_res.get('amount', 0)
        buy_order = commit_res.get('buy_order', 'N/A')
        auth_code = commit_res.get('authorization_code', 'N/A')
        card_detail = commit_res.get('card_detail', {})
        last_digits = card_detail.get('card_number', '****')

        if status == 'AUTHORIZED' and response_code == 0:
            pending = request.session.get('webpay_pending', {})
            folio_id = pending.get('folio_id')
            if folio_id:
                folio = Folio.objects.filter(id=folio_id).first()
                if folio:
                    with transaction.atomic():
                        Abono.objects.create(
                            folio=folio,
                            descripcion=f'Pago Online Transbank Webpay Plus (Aut: {auth_code})',
                            monto=amount,
                            metodo_pago='Webpay Plus'
                        )
                    notificar_pago_webpay(folio.reserva, amount, auth_code)
            if 'webpay_pending' in request.session:
                del request.session['webpay_pending']

            return render(request, 'publico/webpay_resultado.html', {
                'exito': True,
                'monto': f"{int(amount):,}",
                'buy_order': buy_order,
                'auth_code': auth_code,
                'last_digits': last_digits,
                'payment_type': 'Tarjeta Débito / Crédito (Webpay Plus)',
                'fecha': timezone.now().strftime('%d-%m-%Y %H:%M:%S')
            })
        else:
            return render(request, 'publico/webpay_resultado.html', {
                'exito': False,
                'monto': f"{int(amount):,}",
                'buy_order': buy_order,
                'mensaje_error': f'Transbank rechazó el pago (Código: {response_code}). Verifique los datos de la tarjeta de prueba.'
            })
    except Exception as e:
        return render(request, 'publico/webpay_resultado.html', {
            'exito': False,
            'monto': 0,
            'mensaje_error': f'Error de comunicación con Transbank: {str(e)}'
        })


def login_admin_view(request):
    if request.user.is_authenticated and (request.user.groups.filter(name__in=['recepcion', 'housekeeping', 'mantenimiento']).exists() or request.user.is_superuser):
        return redirect('panel_operativo')

    if request.method == 'POST':
        paso = request.POST.get('paso', 'credenciales')

        if paso == 'credenciales':
            email = request.POST.get('email', '').strip()
            password = request.POST.get('password', '')
            user = authenticate(request, username=email, password=password)
            if user is not None:
                if not (user.is_superuser or user.groups.filter(name__in=['recepcion', 'housekeeping', 'mantenimiento']).exists()):
                    return render(request, 'admin/login.html', {'error': 'Acceso denegado: cuenta no pertenece al personal del hotel.'})

                mfa_data = generar_datos_mfa(user)
                request.session['mfa_pending_staff_user_id'] = user.id

                return render(request, 'admin/login.html', {
                    'paso': 'mfa',
                    'mfa_email': user.email or user.username,
                    'mfa_qr': mfa_data['qr_b64']
                })
            else:
                return render(request, 'admin/login.html', {'error': 'Credenciales incorrectas o usuario no autorizado.'})

        elif paso == 'mfa':
            user_id = request.session.get('mfa_pending_staff_user_id')
            if not user_id:
                return render(request, 'admin/login.html', {'error': 'La sesión de autenticación ha expirado. Reintente desde el inicio.'})

            user = User.objects.filter(id=user_id).first()
            if not user:
                return render(request, 'admin/login.html', {'error': 'Usuario no válido.'})

            codigo_otp = request.POST.get('codigo_otp', '').strip()
            if validar_codigo_mfa(user, codigo_otp):
                login(request, user)
                if 'mfa_pending_staff_user_id' in request.session:
                    del request.session['mfa_pending_staff_user_id']
                return redirect('panel_operativo')
            else:
                mfa_data = generar_datos_mfa(user)
                return render(request, 'admin/login.html', {
                    'paso': 'mfa',
                    'mfa_email': user.email or user.username,
                    'mfa_qr': mfa_data['qr_b64'],
                    'error': 'Código de seguridad incorrecto o expirado (30s). Intente nuevamente.'
                })

    return render(request, 'admin/login.html')


def logout_admin_view(request):
    logout(request)
    return redirect('login_admin')


@login_required
def panel_operativo(request):
    sincronizar_reservas_y_habitaciones_automatico()
    rol = obtener_rol_usuario(request.user)
    habitaciones = Habitación.objects.all().select_related('tipo').order_by('numero')

    total = habitaciones.count()
    disponibles = habitaciones.filter(estado='Disponible').count()
    ocupadas = habitaciones.filter(estado='Ocupada').count()
    sucias = habitaciones.filter(estado='Sucia').count()
    en_limpieza = habitaciones.filter(estado='EnLimpieza').count()
    mantenimiento = habitaciones.filter(estado='Mantenimiento').count()
    ocupacion_pct = int((ocupadas / total * 100)) if total > 0 else 0

    solicitudes_aseo_ocupadas = TareaLimpieza.objects.filter(
        habitacion__estado='Ocupada',
        estado__in=['Pendiente', 'EnProceso']
    ).select_related('habitacion').order_by('-id')

    tickets_mantenimiento = OrdenMantenimiento.objects.filter(
        estado__in=['Abierta', 'EnReparacion']
    ).select_related('habitacion', 'reportado_por').order_by('-id')

    mensajes_contacto = MensajeContacto.objects.all().select_related('respondido_por').order_by('-fecha_envio')
    mensajes_pendientes_count = mensajes_contacto.filter(estado='Pendiente').count()

    staff_aseo = User.objects.filter(groups__name='housekeeping').order_by('first_name')
    staff_mant = User.objects.filter(groups__name='mantenimiento').order_by('first_name')
    nomina_personal = User.objects.filter(
        groups__name__in=['recepcion', 'housekeeping', 'mantenimiento']
    ).distinct().order_by('first_name')

    historial_limpiezas = TareaLimpieza.objects.filter(
        estado='Finalizada'
    ).select_related('habitacion', 'responsable').order_by('-fecha_actualizacion')[:40]

    historial_mantenimientos = OrdenMantenimiento.objects.filter(
        estado='Resuelta'
    ).select_related('habitacion', 'reportado_por', 'asignado_a').order_by('-fecha_resolucion')[:40]

    hoy_panel = datetime.date.today()
    reservas_web_pendientes = Reserva.objects.filter(
        estado='Confirmada'
    ).select_related('cliente', 'habitacion', 'habitacion__tipo', 'folio').order_by('fecha_checkin', 'id')

    dict_tareas = {t.habitacion.numero: t for t in TareaLimpieza.objects.filter(estado__in=['Pendiente', 'EnProceso']).select_related('responsable')}
    habitaciones_json_data = []
    for h in habitaciones:
        t = dict_tareas.get(h.numero)
        habitaciones_json_data.append({
            'id': h.numero,
            'type': h.tipo.nombre,
            'price': int(h.tipo.precio_base),
            'status': h.estado,
            'ticket': h.ticket_falla or None,
            'tarea_id': t.id if t else None,
            'responsable_id': t.responsable.id if (t and t.responsable) else None,
            'responsable_nombre': (t.responsable.get_full_name() or t.responsable.username) if (t and t.responsable) else 'Sin Asignar',
        })

    return render(request, 'admin/panel.html', {
        'rol': rol,
        'habitaciones': habitaciones,
        'habitaciones_json': json.dumps(habitaciones_json_data),
        'total': total,
        'disponibles': disponibles,
        'ocupadas': ocupadas,
        'sucias': sucias,
        'en_limpieza': en_limpieza,
        'mantenimiento': mantenimiento,
        'ocupacion_pct': ocupacion_pct,
        'solicitudes_aseo_ocupadas': solicitudes_aseo_ocupadas,
        'tickets_mantenimiento': tickets_mantenimiento,
        'mensajes_contacto': mensajes_contacto,
        'mensajes_pendientes_count': mensajes_pendientes_count,
        'staff_aseo': staff_aseo,
        'staff_mant': staff_mant,
        'nomina_personal': nomina_personal,
        'historial_limpiezas': historial_limpiezas,
        'historial_mantenimientos': historial_mantenimientos,
        'reservas_web_pendientes': reservas_web_pendientes,
        'hoy_panel': hoy_panel,
    })


@login_required
def get_room_folio(request, numero):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado: solo personal de Recepción puede ver folios.")

    hab = get_object_or_404(Habitación, numero=numero)
    reserva_activa = hab.reservas.filter(estado__in=['Confirmada', 'CheckIn']).last()

    folio_data = None
    if reserva_activa and hasattr(reserva_activa, 'folio'):
        f = reserva_activa.folio
        dias = max(1, (reserva_activa.fecha_checkout - reserva_activa.fecha_checkin).days)
        folio_data = {
            'codigo_reserva': reserva_activa.codigo_reserva,
            'guest': reserva_activa.cliente.nombre_completo,
            'email': reserva_activa.cliente.email,
            'rut': reserva_activa.cliente.rut or 'No informado',
            'telefono': reserva_activa.cliente.telefono or 'No informado',
            'checkin': reserva_activa.fecha_checkin.strftime('%d/%m/%Y'),
            'checkout': reserva_activa.fecha_checkout.strftime('%d/%m/%Y'),
            'noches': dias,
            'cargos': [{'desc': c.descripcion, 'amount': int(c.monto)} for c in f.cargos.all()],
            'payments': [{
                'desc': a.descripcion,
                'amount': int(a.monto),
                'metodo': a.metodo_pago,
                'fecha': timezone.localtime(a.fecha).strftime('%d/%m/%Y %H:%M'),
                'cajero': (a.registrado_por.get_full_name() or a.registrado_por.username) if a.registrado_por else ('Webpay Online' if 'Webpay' in a.metodo_pago else 'Recepción / Sistema'),
            } for a in f.abonos.select_related('registrado_por').order_by('-fecha')],
            'total_charges': int(f.total_cargos),
            'total_payments': int(f.total_abonos),
            'balance': int(f.saldo_pendiente),
            'es_anticipado': (datetime.date.today() < reserva_activa.fecha_checkout),
            'penalidad_anticipada': int(round(float(hab.tipo.precio_base) * 0.30)),
            'penalidad_ya_aplicada': f.cargos.filter(descripcion__icontains='Penalidad').exists(),
        }

    return JsonResponse({
        'numero': hab.numero,
        'tipo': hab.tipo.nombre,
        'precio': int(hab.tipo.precio_base),
        'estado': hab.estado,
        'ticket': hab.ticket_falla,
        'folio': folio_data
    })


@login_required
@require_POST
def agregar_consumo(request, numero):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado.")

    hab = get_object_or_404(Habitación, numero=numero)
    reserva = hab.reservas.filter(estado__in=['Confirmada', 'CheckIn']).last()
    if not reserva or not hasattr(reserva, 'folio'):
        return JsonResponse({'status': 'error', 'message': 'No hay reserva o folio activo.'}, status=400)

    data = json.loads(request.body)
    desc = data.get('desc', 'Consumo Extra')
    monto = int(data.get('amount', 15000))

    Cargo.objects.create(folio=reserva.folio, descripcion=desc, monto=monto)
    return JsonResponse({'status': 'ok', 'message': 'Consumo añadido con éxito.'})


@login_required
@require_POST
def abonar_folio(request, numero):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado.")

    hab = get_object_or_404(Habitación, numero=numero)
    reserva = hab.reservas.filter(estado__in=['Confirmada', 'CheckIn']).last()
    if not reserva or not hasattr(reserva, 'folio'):
        return JsonResponse({'status': 'error', 'message': 'El folio ya se encuentra cerrado o no existe una estadía activa.'}, status=409)

    if not reserva.folio.abierto or reserva.folio.saldo_pendiente <= 0:
        return JsonResponse({'status': 'error', 'message': 'Operación rechazada (409): el folio ya está cerrado o liquidado ($0 CLP). No admite nuevos pagos.'}, status=409)

    data = json.loads(request.body)
    try:
        monto = int(data.get('monto', 0))
    except (TypeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Formato numérico inválido.'}, status=400)

    if monto <= 0:
        return JsonResponse({'status': 'error', 'message': 'El monto a abonar debe ser mayor a cero.'}, status=400)

    metodo = data.get('metodo', 'Efectivo en Caja')
    Abono.objects.create(
        folio=reserva.folio,
        descripcion=f'Abono en Caja ({metodo})',
        monto=monto,
        metodo_pago=metodo,
        registrado_por=request.user,
    )
    return JsonResponse({'status': 'ok', 'message': 'Abono registrado con éxito.'})


@login_required
@require_POST
def checkin_manual(request, numero):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado: solo personal de Recepción.")

    hab = get_object_or_404(Habitación, numero=numero)
    if hab.estado != 'Disponible':
        return JsonResponse({'status': 'error', 'message': 'La habitación no está disponible.'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos malformados.'}, status=400)

    nombre = data.get('nombre', '').strip()
    rut = data.get('rut', '').strip()
    email = data.get('email', '').strip().lower()
    telefono = data.get('telefono', '').strip()
    noches = int(data.get('noches', 1))

    if not nombre or not email:
        return JsonResponse({'status': 'error', 'message': 'El nombre y el correo del huésped son obligatorios.'}, status=400)

    correo_valido, msg_correo = validar_correo_real(email)
    if not correo_valido:
        return JsonResponse({'status': 'error', 'message': msg_correo}, status=400)

    tipo_doc = data.get('tipo_doc', 'rut')
    doc_valido, msg_doc, rut_limpio = validar_documento_identidad(tipo_doc, rut)
    if not doc_valido:
        return JsonResponse({'status': 'error', 'message': msg_doc}, status=400)
    rut = rut_limpio

    tel_valido, msg_tel, tel_formateado = validar_telefono_chileno(telefono)
    if not tel_valido:
        return JsonResponse({'status': 'error', 'message': msg_tel}, status=400)
    telefono = tel_formateado

    with transaction.atomic():
        cliente, _ = Cliente.objects.get_or_create(
            email=email,
            defaults={'nombre_completo': nombre, 'rut': rut, 'telefono': telefono}
        )
        if rut and not cliente.rut:
            cliente.rut = rut
        if telefono and not cliente.telefono:
            cliente.telefono = telefono
        if nombre:
            cliente.nombre_completo = nombre
        cliente.save()

        hoy = datetime.date.today()
        salida = hoy + datetime.timedelta(days=max(1, noches))

        codigo = f"RES-{hab.numero}-{int(timezone.now().timestamp()) % 10000}"
        reserva = Reserva.objects.create(
            codigo_reserva=codigo,
            cliente=cliente,
            habitacion=hab,
            fecha_checkin=hoy,
            fecha_checkout=salida,
            num_huespedes=hab.tipo.capacidad_personas,
            estado='CheckIn'
        )

        folio = Folio.objects.create(reserva=reserva)
        monto_alojamiento = hab.tipo.precio_base * noches
        Cargo.objects.create(
            folio=folio,
            descripcion=f"Alojamiento ({noches} noche{'s' if noches > 1 else ''}) - Tarifa Mostrador",
            monto=monto_alojamiento
        )

        abono_inicial = int(data.get('abono_inicial', 0))
        if abono_inicial > 0:
            metodo = data.get('metodo_abono', 'Efectivo en Caja')
            Abono.objects.create(
                folio=folio,
                descripcion='Abono Inicial Check-in',
                monto=abono_inicial,
                metodo_pago=metodo
            )

        hab.estado = 'Ocupada'
        hab.save()

    return JsonResponse({'status': 'ok', 'message': f'¡Check-in realizado con éxito para {nombre}! Habitación #{hab.numero} ocupada.'})


def finalizar_checkout(request, numero):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado.")

    hab = get_object_or_404(Habitación, numero=numero)
    reserva = hab.reservas.filter(estado__in=['Confirmada', 'CheckIn']).last()

    with transaction.atomic():
        if reserva and hasattr(reserva, 'folio'):
            if reserva.folio.saldo_pendiente > 0:
                return JsonResponse({'status': 'error', 'message': f'Saldo pendiente de ${int(reserva.folio.saldo_pendiente):,} CLP. Debe liquidar antes del check-out.'}, status=400)
            reserva.estado = 'CheckOut'
            reserva.folio.abierto = False
            reserva.folio.fecha_cierre = timezone.now()
            reserva.folio.save()
            reserva.save()

        hab.estado = 'Sucia'
        hab.save()
        TareaLimpieza.objects.create(habitacion=hab, estado='Pendiente', responsable=obtener_camarera_disponible())

    return JsonResponse({'status': 'ok', 'message': 'Check-out listo. Habitación enviada a Housekeeping (SUCIA).'})


@login_required
@require_POST
def reportar_falla(request, numero):
    hab = get_object_or_404(Habitación, numero=numero)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}
    desc = data.get('descripcion', 'Falla técnica no especificada').strip() or 'Falla técnica no especificada'
    severidad = data.get('severidad', 'Grave')
    if severidad not in ['Leve', 'Grave']:
        severidad = 'Grave'

    mantener_ocupada = (hab.estado == 'Ocupada')
    bloquear = (severidad == 'Grave' and not mantener_ocupada)

    with transaction.atomic():
        if bloquear:
            hab.estado = 'Mantenimiento'
            hab.ticket_falla = desc
            hab.save()

        prefijo = "[Habitación Ocupada] " if mantener_ocupada else ""
        tecnico_auto = obtener_tecnico_disponible()
        orden = OrdenMantenimiento.objects.create(
            habitacion=hab,
            descripcion_falla=f"{prefijo}{desc}",
            severidad=severidad,
            reportado_por=request.user,
            asignado_a=tecnico_auto
        )

    if severidad == 'Leve':
        return JsonResponse({
            'status': 'ok',
            'orden_id': orden.id,
            'severidad': 'Leve',
            'message': f'Falla LEVE registrada en Habitación {numero} (ticket #{orden.id}). La habitación permanece operativa sin bloqueo.'
        })
    if mantener_ocupada:
        return JsonResponse({'status': 'ok', 'orden_id': orden.id, 'severidad': 'Grave', 'message': f'Ticket de falla reportado a Mantenimiento para la Habitación {numero} (manteniendo huésped alojado).'})
    return JsonResponse({'status': 'ok', 'orden_id': orden.id, 'severidad': 'Grave', 'message': f'Falla GRAVE registrada y habitación {numero} bloqueada preventivamente.'})


@login_required
@require_POST
def recepcion_solicitar_aseo_ocupada(request, numero):
    hab = get_object_or_404(Habitación, numero=numero)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}
    detalle = data.get('detalle', 'Insumos / Aseo solicitado en mostrador').strip()

    with transaction.atomic():
        TareaLimpieza.objects.create(
            habitacion=hab,
            estado='Pendiente',
            observaciones=f"[Recepción - Hab {numero}] {detalle}"
        )

    return JsonResponse({'status': 'ok', 'message': f'Solicitud de aseo/insumos enviada a Housekeeping para la Habitación {numero}.'})


@login_required
@require_POST
def atender_solicitud_aseo_ocupada(request, tarea_id):
    if not es_housekeeping(request.user):
        return HttpResponseForbidden("Acceso denegado: solo personal de Housekeeping.")

    tarea = get_object_or_404(TareaLimpieza, id=tarea_id)
    tarea.estado = 'Finalizada'
    tarea.responsable = request.user
    tarea.save()

    return JsonResponse({'status': 'ok', 'message': f'Solicitud #{tarea_id} de insumos/aseo completada con éxito.'})


@login_required
@require_POST
def cambiar_estado_aseo(request, numero):
    if not es_housekeeping(request.user):
        return HttpResponseForbidden("Acceso denegado: solo personal de Housekeeping.")

    hab = get_object_or_404(Habitación, numero=numero)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos malformados.'}, status=400)

    accion = data.get('accion')

    with transaction.atomic():
        if accion == 'iniciar':
            hab.estado = 'EnLimpieza'
            hab.save()
            tarea = TareaLimpieza.objects.filter(habitacion=hab, estado__in=['Pendiente', 'EnProceso']).order_by('-id').first()
            if not tarea:
                tarea = TareaLimpieza.objects.create(habitacion=hab, estado='EnProceso', responsable=request.user)
            else:
                tarea.estado = 'EnProceso'
                tarea.responsable = request.user
                tarea.save()
            return JsonResponse({'status': 'ok', 'message': f'Aseo iniciado en habitación {numero}.', 'estado': hab.estado})

        elif accion == 'finalizar':
            checklist = data.get('checklist', {})
            observaciones = data.get('observaciones', '').strip()

            hab.estado = 'Disponible'
            hab.save()

            tarea = TareaLimpieza.objects.filter(habitacion=hab, estado__in=['EnProceso', 'Pendiente']).last()
            if not tarea:
                tarea = TareaLimpieza.objects.create(habitacion=hab, responsable=request.user)

            tarea.estado = 'Finalizada'
            tarea.responsable = request.user
            tarea.sabanas_cambiadas = bool(checklist.get('sabanas', True))
            tarea.toallas_repuestas = bool(checklist.get('toallas', True))
            tarea.bano_desinfectado = bool(checklist.get('bano', True))
            tarea.amenities_completos = bool(checklist.get('amenities', True))
            tarea.piso_aspirado = bool(checklist.get('piso', True))
            if observaciones:
                tarea.observaciones = observaciones
            tarea.save()

            return JsonResponse({'status': 'ok', 'message': f'Limpieza e insumos completados. Habitación {numero} marcada como DISPONIBLE.', 'estado': hab.estado})

        elif accion == 'reportar_desperfecto':
            falla = data.get('falla', 'Desperfecto detectado por personal de aseo')
            hab.estado = 'Mantenimiento'
            hab.ticket_falla = falla
            hab.save()

            OrdenMantenimiento.objects.create(
                habitacion=hab,
                descripcion_falla=falla,
                reportado_por=request.user
            )

            tarea = TareaLimpieza.objects.filter(habitacion=hab, estado='EnProceso').first()
            if tarea:
                tarea.observaciones = f"Aseo suspendido por desperfecto: {falla}"
                tarea.save()

            return JsonResponse({'status': 'ok', 'message': f'Desperfecto reportado. Habitación {numero} bloqueada y transferida a Mantenimiento.', 'estado': hab.estado})

    return JsonResponse({'status': 'error', 'message': 'Acción no válida.'}, status=400)


@login_required
@require_POST
def resolver_mantenimiento(request, numero):
    if not es_mantenimiento(request.user):
        return HttpResponseForbidden("Acceso denegado: solo personal de Mantenimiento.")

    hab = get_object_or_404(Habitación, numero=numero)
    with transaction.atomic():
        orden = OrdenMantenimiento.objects.filter(habitacion=hab, estado__in=['Abierta', 'EnReparacion']).last()
        if orden:
            orden.estado = 'Resuelta'
            orden.fecha_resolucion = timezone.now()
            if not orden.asignado_a:
                orden.asignado_a = request.user
            orden.save()

        if hab.estado == 'Ocupada':
            return JsonResponse({'status': 'ok', 'message': f'Falla resuelta con éxito en Habitación {numero} (el huésped continúa alojado).'})

        hab.estado = 'Sucia'
        hab.ticket_falla = None
        hab.save()
        TareaLimpieza.objects.create(habitacion=hab, estado='Pendiente', responsable=obtener_camarera_disponible())

    return JsonResponse({'status': 'ok', 'message': 'Falla resuelta. Habitación derivada a Limpieza para sanitización.'})


@require_POST
def enviar_mensaje_contacto_api(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos malformados.'}, status=400)

    nombre = data.get('nombre', '').strip()
    email = data.get('email', '').strip().lower()
    mensaje = data.get('mensaje', '').strip()

    if not nombre or not email or not mensaje:
        return JsonResponse({'status': 'error', 'message': 'Por favor completa todos los campos del formulario.'}, status=400)

    correo_valido, msg_correo = validar_correo_real(email)
    if not correo_valido:
        return JsonResponse({'status': 'error', 'message': msg_correo}, status=400)

    if len(mensaje) > 300:
        return JsonResponse({'status': 'error', 'message': 'El mensaje no debe superar los 300 caracteres.'}, status=400)

    if len(mensaje) < 10:
        return JsonResponse({'status': 'error', 'message': 'Por favor escribe un mensaje de al menos 10 caracteres.'}, status=400)

    with transaction.atomic():
        MensajeContacto.objects.create(
            nombre=nombre,
            email=email,
            mensaje=mensaje,
            estado='Pendiente'
        )

    return JsonResponse({
        'status': 'ok',
        'message': f'¡Gracias {nombre}! Tu mensaje ha sido recibido por nuestro equipo de Recepción y Administración.'
    })


@login_required
@require_POST
def responder_mensaje_contacto_api(request, mensaje_id):
    if not (es_recepcionista(request.user) or request.user.is_superuser):
        return HttpResponseForbidden("Solo Recepción y Administración pueden responder mensajes de contacto.")

    msg = get_object_or_404(MensajeContacto, id=mensaje_id)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}

    respuesta = data.get('respuesta', '').strip()
    if not respuesta:
        return JsonResponse({'status': 'error', 'message': 'Por favor ingresa el texto de respuesta.'}, status=400)

    with transaction.atomic():
        msg.respuesta = respuesta
        msg.estado = 'Respondido'
        msg.respondido_por = request.user
        msg.fecha_respuesta = timezone.now()
        msg.save()

    return JsonResponse({
        'status': 'ok',
        'message': f'Respuesta registrada y enviada con éxito al correo {msg.email}.'
    })


@login_required
def consultar_disponibilidad_recepcion_api(request):
    if not (es_recepcionista(request.user) or request.user.is_superuser):
        return HttpResponseForbidden("Acceso denegado: solo personal de Recepción.")

    desde_str = request.GET.get('desde')
    hasta_str = request.GET.get('hasta')

    habitaciones = Habitación.objects.all().select_related('tipo').order_by('numero')

    if not desde_str or not hasta_str:
        data = []
        for h in habitaciones:
            data.append({
                'id': h.numero,
                'type': h.tipo.nombre,
                'price': int(h.tipo.precio_base),
                'status': h.estado,
                'ticket': h.ticket_falla or None,
                'disponible_rango': h.estado == 'Disponible'
            })
        return JsonResponse({'status': 'ok', 'modo': 'en_vivo', 'habitaciones': data})

    try:
        f_desde = datetime.datetime.strptime(desde_str, '%Y-%m-%d').date()
        f_hasta = datetime.datetime.strptime(hasta_str, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Formato de fecha inválido (AAAA-MM-DD).'}, status=400)

    hoy = datetime.date.today()
    if f_desde < hoy:
        return JsonResponse({'status': 'error', 'message': f'La fecha de entrada no puede ser anterior al día de hoy ({hoy.strftime("%d/%m/%Y")}).'}, status=400)

    if f_hasta <= f_desde:
        return JsonResponse({'status': 'error', 'message': 'La fecha de salida debe ser posterior a la de entrada.'}, status=400)

    reservas_solapadas = set(Reserva.objects.filter(
        estado__in=['Confirmada', 'CheckIn'],
        fecha_checkin__lt=f_hasta,
        fecha_checkout__gt=f_desde
    ).values_list('habitacion__numero', flat=True))

    data = []
    for h in habitaciones:
        tiene_reserva_cruzada = h.numero in reservas_solapadas
        es_realmente_disponible = (not tiene_reserva_cruzada) and (h.estado == 'Disponible')

        data.append({
            'id': h.numero,
            'type': h.tipo.nombre,
            'price': int(h.tipo.precio_base),
            'status': h.estado,
            'ticket': h.ticket_falla or None,
            'disponible_rango': es_realmente_disponible,
            'motivo_bloqueo': 'Reserva cruzada (RN-01)' if tiene_reserva_cruzada else (f'Estado actual: {h.estado} (RN-02/RN-03)' if h.estado != 'Disponible' else None)
        })

    return JsonResponse({
        'status': 'ok',
        'modo': 'filtro_fechas',
        'desde': desde_str,
        'hasta': hasta_str,
        'habitaciones': data
    })


@login_required
@require_POST
def asignar_tarea_aseo(request, tarea_id):
    if not (es_housekeeping(request.user) or es_recepcionista(request.user) or request.user.is_superuser):
        return HttpResponseForbidden("No tienes permiso para asignar tareas de aseo.")

    tarea = get_object_or_404(TareaLimpieza, id=tarea_id)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}

    user_id = data.get('usuario_id')
    if user_id:
        usuario = get_object_or_404(User, id=user_id)
        tarea.responsable = usuario
        nombre_resp = usuario.get_full_name() or usuario.username
    else:
        tarea.responsable = None
        nombre_resp = "Sin asignar"
    tarea.save()

    return JsonResponse({'status': 'ok', 'message': f'Tarea asignada exitosamente a {nombre_resp}.'})


@login_required
@require_POST
def asignar_orden_mantenimiento(request, orden_id):
    if not (es_mantenimiento(request.user) or es_recepcionista(request.user) or request.user.is_superuser):
        return HttpResponseForbidden("No tienes permiso para asignar órdenes de mantenimiento.")

    orden = get_object_or_404(OrdenMantenimiento, id=orden_id)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}

    user_id = data.get('usuario_id')
    if user_id:
        usuario = get_object_or_404(User, id=user_id)
        orden.asignado_a = usuario
        nombre_resp = usuario.get_full_name() or usuario.username
    else:
        orden.asignado_a = None
        nombre_resp = "Sin asignar"
    orden.save()

    return JsonResponse({'status': 'ok', 'message': f'Orden asignada exitosamente al técnico {nombre_resp}.'})


@login_required
@require_POST
def crear_personal_api(request):
    if not (request.user.is_superuser or request.user.groups.filter(name='admin').exists()):
        return HttpResponseForbidden("Solo el Administrador General puede dar de alta nuevo personal.")

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    nombre = data.get('nombre', '').strip()
    apellido = data.get('apellido', '').strip()
    email = data.get('email', '').strip().lower()
    rol = data.get('rol', '').strip()
    password = data.get('password', '').strip()

    if not nombre or not apellido or not email or not rol or not password:
        return JsonResponse({'status': 'error', 'message': 'Todos los campos son obligatorios.'}, status=400)

    if rol not in ['recepcion', 'housekeeping', 'mantenimiento']:
        return JsonResponse({'status': 'error', 'message': 'El rol seleccionado no es válido.'}, status=400)

    if User.objects.filter(username=email).exists():
        return JsonResponse({'status': 'error', 'message': f'Ya existe un usuario registrado con el correo {email}.'}, status=400)

    if len(password) < 4:
        return JsonResponse({'status': 'error', 'message': 'La contraseña inicial debe tener al menos 4 caracteres.'}, status=400)

    with transaction.atomic():
        nuevo_user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            first_name=nombre,
            last_name=apellido
        )
        grupo = Group.objects.filter(name=rol).first()
        if grupo:
            nuevo_user.groups.add(grupo)

    return JsonResponse({
        'status': 'ok',
        'message': f'Empleado/a {nombre} {apellido} registrado/a exitosamente en el área de {rol.capitalize()}.'
    })


# ========================================================
# RELEASE FINAL: PDF, RECUPERACIÓN SMTP Y PORTAL HUÉSPED
# ========================================================

@login_required
def descargar_comprobante_pdf(request, codigo_reserva):
    reserva = get_object_or_404(Reserva.objects.select_related('cliente', 'habitacion__tipo'), codigo_reserva=codigo_reserva)

    es_staff = es_recepcionista(request.user)
    es_dueno = (reserva.cliente.email.lower() == (request.user.email or '').lower())
    if not (es_staff or es_dueno):
        return HttpResponseForbidden("Acceso denegado: no tiene permisos para descargar este comprobante.")

    try:
        pdf_bytes = generar_comprobante_folio_pdf(reserva)
    except Exception:
        return JsonResponse({'status': 'error', 'message': 'No se pudo generar el comprobante PDF en este momento. Intente nuevamente.'}, status=500)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="Comprobante_SUAH_{reserva.codigo_reserva}.pdf"'
    return response


@require_POST
def cliente_recuperar_clave_api(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    email = data.get('email', '').strip().lower()
    if not email:
        return JsonResponse({'status': 'error', 'message': 'Ingresa el correo electrónico registrado en tu cuenta.'}, status=400)

    user = User.objects.filter(email=email).first() or User.objects.filter(username=email).first()
    if user:
        codigo = f"{random.randint(100000, 999999)}"
        expira_ts = int(timezone.now().timestamp()) + 900  # 15 minutos
        request.session['pwd_reset_data'] = {
            'user_id': user.id,
            'email': email,
            'codigo': codigo,
            'expira_ts': expira_ts,
        }
        nombre = user.first_name or user.username
        notificar_recuperacion_clave(email, nombre, codigo)

    # Respuesta uniforme OWASP (no revela si el correo existe o no en la BD)
    return JsonResponse({
        'status': 'ok',
        'message': 'Si el correo está registrado, enviamos un código temporal de 6 dígitos (válido por 15 minutos). Revisa tu bandeja de entrada.'
    })


@require_POST
def cliente_restablecer_clave_api(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    email = data.get('email', '').strip().lower()
    codigo = data.get('codigo', '').strip()
    nueva_clave = data.get('password', '')
    confirmar_clave = data.get('password_confirm', '')

    reset_info = request.session.get('pwd_reset_data')
    if not reset_info or reset_info.get('email') != email:
        return JsonResponse({'status': 'error', 'message': 'No existe una solicitud de recuperación activa para este correo.'}, status=400)

    if int(timezone.now().timestamp()) > int(reset_info.get('expira_ts', 0)):
        del request.session['pwd_reset_data']
        return JsonResponse({'status': 'error', 'message': 'El código temporal ha expirado. Solicita uno nuevo.'}, status=400)

    if codigo != reset_info.get('codigo'):
        return JsonResponse({'status': 'error', 'message': 'El código de verificación ingresado es incorrecto.'}, status=400)

    errores_clave = validar_politica_contrasena_chile(nueva_clave, confirmar_clave)
    if errores_clave:
        return JsonResponse({'status': 'error', 'message': ' | '.join(errores_clave)}, status=400)

    user = User.objects.filter(id=reset_info.get('user_id')).first()
    if not user:
        return JsonResponse({'status': 'error', 'message': 'Cuenta de usuario no encontrada.'}, status=400)

    user.set_password(nueva_clave)
    user.save()
    del request.session['pwd_reset_data']

    return JsonResponse({'status': 'ok', 'message': '¡Contraseña restablecida con éxito! Ya puedes iniciar sesión con tu nueva clave.'})


@login_required
def huesped_mis_reservas_api(request):
    sincronizar_reservas_y_habitaciones_automatico()
    hoy = datetime.date.today()
    c = Cliente.objects.filter(email=request.user.email).first()
    if not c:
        return JsonResponse({'status': 'ok', 'reservas': []})

    reservas = Reserva.objects.filter(cliente=c).select_related('habitacion__tipo').order_by('-fecha_creacion')
    lista = []
    for r in reservas:
        folio = getattr(r, 'folio', None)
        total = int(folio.total_cargos) if folio else 0
        abonos = int(folio.total_abonos) if folio else 0
        saldo = int(folio.saldo_pendiente) if folio else 0
        puede_cancelar_gratis = (r.estado in ['Confirmada', 'Pendiente'] and r.fecha_checkin > hoy)
        puede_modificar = (r.estado in ['Confirmada', 'Pendiente'] and r.fecha_checkin > hoy)
        lista.append({
            'codigo': r.codigo_reserva,
            'habitacion': r.habitacion.numero,
            'tipo': r.habitacion.tipo.nombre,
            'checkin': r.fecha_checkin.strftime('%d/%m/%Y'),
            'checkout': r.fecha_checkout.strftime('%d/%m/%Y'),
            'checkin_iso': r.fecha_checkin.strftime('%Y-%m-%d'),
            'checkout_iso': r.fecha_checkout.strftime('%Y-%m-%d'),
            'estado': r.estado,
            'estado_label': r.get_estado_display(),
            'total': total,
            'abonos': abonos,
            'saldo': saldo,
            'puede_cancelar_gratis': puede_cancelar_gratis,
            'es_mismo_dia': (r.estado in ['Confirmada', 'Pendiente'] and r.fecha_checkin <= hoy),
            'puede_modificar': puede_modificar,
            'pdf_url': f'/comprobante/pdf/{r.codigo_reserva}/',
            'pagos': [{
                'desc': a.descripcion,
                'monto': int(a.monto),
                'metodo': a.metodo_pago,
                'fecha': timezone.localtime(a.fecha).strftime('%d/%m/%Y %H:%M'),
            } for a in folio.abonos.all().order_by('-fecha')] if folio else [],
        })
    return JsonResponse({'status': 'ok', 'reservas': lista})


@login_required
@require_POST
def huesped_perfil_api(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    nombre = data.get('nombre', '').strip()
    telefono = data.get('telefono', '').strip()

    if len(nombre) < 3:
        return JsonResponse({'status': 'error', 'message': 'Ingresa tu nombre completo (mínimo 3 caracteres).'}, status=400)

    tel_valido, msg_tel, tel_fmt = validar_telefono_chileno(telefono)
    if not tel_valido:
        return JsonResponse({'status': 'error', 'message': msg_tel}, status=400)

    c = Cliente.objects.filter(email=request.user.email).first()
    with transaction.atomic():
        request.user.first_name = nombre
        request.user.save()
        if c:
            c.nombre_completo = nombre
            c.telefono = tel_fmt
            c.save()

    return JsonResponse({'status': 'ok', 'message': '¡Perfil actualizado correctamente!', 'nombre': nombre, 'telefono': tel_fmt})


@login_required
@require_POST
def huesped_cancelar_reserva_api(request, codigo_reserva):
    hoy = datetime.date.today()
    reserva = get_object_or_404(Reserva, codigo_reserva=codigo_reserva)

    es_staff = es_recepcionista(request.user)
    es_dueno = (reserva.cliente.email.lower() == (request.user.email or '').lower())
    if not (es_staff or es_dueno):
        return HttpResponseForbidden("Acceso denegado.")

    if reserva.estado not in ['Confirmada', 'Pendiente']:
        return JsonResponse({'status': 'error', 'message': f'No es posible cancelar una reserva en estado "{reserva.get_estado_display()}".'}, status=400)

    # Política PS-61 vs PS-62: Cancelación anticipada gratuita (> 0 días); mismo día bloqueada en autoservicio
    if reserva.fecha_checkin <= hoy and not es_staff:
        return JsonResponse({
            'status': 'error',
            'message': 'Cancelación fuera de plazo: las reservas con llegada hoy no admiten cancelación gratuita web. Comunícate con Recepción (+56 2 2372 4000).'
        }, status=400)

    with transaction.atomic():
        reserva.estado = 'Cancelada'
        reserva.save()
        if hasattr(reserva, 'folio'):
            reserva.folio.abierto = False
            reserva.folio.fecha_cierre = timezone.now()
            reserva.folio.save()
        if reserva.habitacion.estado == 'Ocupada' and not reserva.habitacion.reservas.filter(estado__in=['CheckIn']).exists():
            reserva.habitacion.estado = 'Disponible'
            reserva.habitacion.save()

    notificar_cancelacion_reserva(reserva)
    return JsonResponse({'status': 'ok', 'message': f'Reserva {reserva.codigo_reserva} cancelada sin penalidad. Se envió confirmación a tu correo.'})


@login_required
@require_POST
def huesped_modificar_reserva_api(request, codigo_reserva):
    hoy = datetime.date.today()
    reserva = get_object_or_404(Reserva.objects.select_related('habitacion__tipo'), codigo_reserva=codigo_reserva)

    es_staff = es_recepcionista(request.user)
    es_dueno = (reserva.cliente.email.lower() == (request.user.email or '').lower())
    if not (es_staff or es_dueno):
        return HttpResponseForbidden("Acceso denegado.")

    if reserva.estado not in ['Confirmada', 'Pendiente']:
        return JsonResponse({'status': 'error', 'message': 'Solo se pueden modificar reservas confirmadas antes del Check-In.'}, status=400)

    try:
        data = json.loads(request.body)
        f_in = datetime.datetime.strptime(data.get('checkin', ''), '%Y-%m-%d').date()
        f_out = datetime.datetime.strptime(data.get('checkout', ''), '%Y-%m-%d').date()
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Fechas inválidas. Selecciona llegada y salida correctas.'}, status=400)

    if f_in < hoy:
        return JsonResponse({'status': 'error', 'message': 'La nueva fecha de llegada no puede ser anterior al día de hoy.'}, status=400)
    if f_out <= f_in:
        return JsonResponse({'status': 'error', 'message': 'La nueva fecha de salida debe ser posterior a la llegada.'}, status=400)

    # Validar solapamiento excluyendo la propia reserva (PS-20 vs PS-21)
    conflicto = Reserva.objects.filter(
        habitacion=reserva.habitacion,
        estado__in=['Confirmada', 'CheckIn'],
        fecha_checkin__lt=f_out,
        fecha_checkout__gt=f_in,
    ).exclude(id=reserva.id).exists()

    if conflicto:
        return JsonResponse({
            'status': 'error',
            'message': f'Conflicto de disponibilidad: la habitación #{reserva.habitacion.numero} ya está reservada en las fechas solicitadas.'
        }, status=400)

    noches = max(1, (f_out - f_in).days)
    nuevo_monto = reserva.habitacion.tipo.precio_base * noches

    with transaction.atomic():
        reserva.fecha_checkin = f_in
        reserva.fecha_checkout = f_out
        reserva.save()
        if hasattr(reserva, 'folio'):
            cargo_aloj = reserva.folio.cargos.filter(descripcion__icontains='Alojamiento').first()
            if cargo_aloj:
                cargo_aloj.descripcion = f"Alojamiento {reserva.habitacion.tipo.nombre} ({noches} noche{'s' if noches > 1 else ''}: {f_in.strftime('%d/%m')} al {f_out.strftime('%d/%m')})"
                cargo_aloj.monto = nuevo_monto
                cargo_aloj.save()

    return JsonResponse({
        'status': 'ok',
        'message': f'¡Reserva {reserva.codigo_reserva} reprogramada al {f_in.strftime("%d/%m/%Y")} - {f_out.strftime("%d/%m/%Y")} (${int(nuevo_monto):,} CLP)!'
    })


# ========================================================
# COBERTURA 100%: ESCALAR FALLA (PS-40), PENALIDAD (PS-46), FOLIO GRUPAL (PS-50)
# ========================================================

@login_required
@require_POST
def escalar_orden_mantenimiento_api(request, orden_id):
    if not (es_mantenimiento(request.user) or es_recepcionista(request.user)):
        return HttpResponseForbidden("Acceso denegado.")

    orden = get_object_or_404(OrdenMantenimiento.objects.select_related('habitacion'), id=orden_id)
    if orden.estado == 'Resuelta':
        return JsonResponse({'status': 'error', 'message': 'No se puede escalar una orden ya resuelta.'}, status=400)

    with transaction.atomic():
        orden.severidad = 'Grave'
        orden.save()
        hab = orden.habitacion
        if hab.estado != 'Ocupada':
            hab.estado = 'Mantenimiento'
            hab.ticket_falla = orden.descripcion_falla
            hab.save()

    return JsonResponse({
        'status': 'ok',
        'message': f'Orden #{orden.id} (Habitación #{orden.habitacion.numero}) escalada a GRAVE. Habitación bloqueada para mantenimiento mayor.'
    })


@login_required
@require_POST
def aplicar_penalidad_checkout_anticipado_api(request, numero):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado.")

    hab = get_object_or_404(Habitación.objects.select_related('tipo'), numero=numero)
    reserva = hab.reservas.filter(estado__in=['Confirmada', 'CheckIn']).last()
    if not reserva or not hasattr(reserva, 'folio'):
        return JsonResponse({'status': 'error', 'message': 'No existe un folio activo para aplicar penalidad.'}, status=400)

    hoy = datetime.date.today()
    if hoy >= reserva.fecha_checkout:
        return JsonResponse({'status': 'error', 'message': 'La estadía se encuentra en su fecha normal de salida; no aplica penalidad anticipada.'}, status=400)

    folio = reserva.folio
    if folio.cargos.filter(descripcion__icontains='Penalidad').exists():
        return JsonResponse({'status': 'error', 'message': 'La penalidad por check-out anticipado ya fue aplicada a este folio.'}, status=400)

    monto_penalidad = int(round(float(hab.tipo.precio_base) * 0.30))
    Cargo.objects.create(
        folio=folio,
        descripcion=f'Penalidad Check-Out Anticipado (30% tarifa {hab.tipo.nombre})',
        monto=monto_penalidad,
    )

    return JsonResponse({
        'status': 'ok',
        'monto_penalidad': monto_penalidad,
        'nuevo_saldo': int(folio.saldo_pendiente),
        'message': f'Penalidad por check-out anticipado (+${monto_penalidad:,} CLP) cargada al folio. Saldo actualizado: ${int(folio.saldo_pendiente):,} CLP.'
    })


def _normalizar_rut_busqueda(texto):
    return (texto or '').upper().replace('.', '').replace('-', '').replace(' ', '').strip()


@login_required
def consultar_folio_grupal_api(request, rut):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado.")

    rut_norm = _normalizar_rut_busqueda(rut)
    if not rut_norm:
        return JsonResponse({'status': 'error', 'message': 'Ingresa un RUT o correo para consultar el folio grupal.'}, status=400)

    reservas_activas = Reserva.objects.filter(
        estado__in=['Confirmada', 'CheckIn']
    ).select_related('cliente', 'habitacion__tipo', 'folio')

    grupo = []
    titular = None
    total_cargos_grp = 0
    total_abonos_grp = 0
    saldo_grp = 0

    for r in reservas_activas:
        cli_rut_norm = _normalizar_rut_busqueda(r.cliente.rut)
        cli_email_norm = (r.cliente.email or '').lower().strip()
        if (cli_rut_norm and cli_rut_norm == rut_norm) or (cli_email_norm == rut.lower().strip()):
            if not hasattr(r, 'folio'):
                continue
            f = r.folio
            titular = r.cliente
            tc = int(f.total_cargos)
            ta = int(f.total_abonos)
            sal = int(f.saldo_pendiente)
            total_cargos_grp += tc
            total_abonos_grp += ta
            saldo_grp += sal
            grupo.append({
                'codigo_reserva': r.codigo_reserva,
                'habitacion': r.habitacion.numero,
                'tipo': r.habitacion.tipo.nombre,
                'checkin': r.fecha_checkin.strftime('%d/%m/%Y'),
                'checkout': r.fecha_checkout.strftime('%d/%m/%Y'),
                'total_cargos': tc,
                'total_abonos': ta,
                'saldo': sal,
            })

    if not grupo:
        return JsonResponse({'status': 'error', 'message': f'No se encontraron reservas activas asociadas a "{rut}".'}, status=404)

    return JsonResponse({
        'status': 'ok',
        'titular': {
            'nombre': titular.nombre_completo,
            'rut': titular.rut or 'No informado',
            'email': titular.email,
        },
        'habitaciones': grupo,
        'cantidad_habitaciones': len(grupo),
        'total_cargos': total_cargos_grp,
        'total_abonos': total_abonos_grp,
        'saldo_total': saldo_grp,
    })


@login_required
@require_POST
def liquidar_folio_grupal_api(request):
    if not es_recepcionista(request.user):
        return HttpResponseForbidden("Acceso denegado.")

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Datos inválidos.'}, status=400)

    rut = data.get('rut', '').strip()
    metodo = data.get('metodo', 'Transferencia Bancaria')
    rut_norm = _normalizar_rut_busqueda(rut)
    if not rut_norm:
        return JsonResponse({'status': 'error', 'message': 'Debe especificar el RUT titular del grupo.'}, status=400)

    reservas_activas = Reserva.objects.filter(
        estado__in=['Confirmada', 'CheckIn']
    ).select_related('cliente', 'habitacion', 'folio')

    objetivo = []
    for r in reservas_activas:
        cli_rut_norm = _normalizar_rut_busqueda(r.cliente.rut)
        cli_email_norm = (r.cliente.email or '').lower().strip()
        if (cli_rut_norm and cli_rut_norm == rut_norm) or (cli_email_norm == rut.lower().strip()):
            if hasattr(r, 'folio'):
                objetivo.append(r)

    if not objetivo:
        return JsonResponse({'status': 'error', 'message': 'No hay habitaciones activas para liquidar bajo ese RUT.'}, status=404)

    monto_cobrado_total = 0
    habs_liberadas = []

    with transaction.atomic():
        for r in objetivo:
            f = r.folio
            saldo = int(f.saldo_pendiente)
            if saldo > 0:
                Abono.objects.create(
                    folio=f,
                    descripcion=f'Liquidación Folio Grupal ({metodo})',
                    monto=saldo,
                    metodo_pago=metodo,
                    registrado_por=request.user,
                )
                monto_cobrado_total += saldo
            f.abierto = False
            f.fecha_cierre = timezone.now()
            f.save()
            r.estado = 'CheckOut'
            r.save()

            hab = r.habitacion
            hab.estado = 'Sucia'
            hab.save()
            TareaLimpieza.objects.create(habitacion=hab, estado='Pendiente', responsable=obtener_camarera_disponible())
            habs_liberadas.append(hab.numero)

    return JsonResponse({
        'status': 'ok',
        'habitaciones_liberadas': habs_liberadas,
        'monto_cobrado': monto_cobrado_total,
        'message': f'¡Folio Grupal liquidado! {len(habs_liberadas)} habitación(es) ({", ".join(habs_liberadas)}) cerradas y derivadas a Housekeeping. Total cobrado: ${monto_cobrado_total:,} CLP.'
    })


@login_required
@require_POST
def confirmar_llegada_reserva_api(request, codigo_reserva):
    """Confirma la llegada física (Check-In) de una reserva web Confirmada desde Recepción."""
    if not es_recepcionista(request.user):
        return HttpResponseForbidden('Acceso denegado: solo Recepción o Administración pueden confirmar llegadas.')

    reserva = get_object_or_404(Reserva.objects.select_related('cliente', 'habitacion'), codigo_reserva=codigo_reserva)
    if reserva.estado != 'Confirmada':
        return JsonResponse({'status': 'error', 'message': f'La reserva {codigo_reserva} ya se encuentra en estado "{reserva.estado}".'}, status=400)

    with transaction.atomic():
        hab = Habitación.objects.select_for_update().get(pk=reserva.habitacion_id)
        if hab.estado != 'Disponible':
            return JsonResponse({
                'status': 'error',
                'message': f'La habitación #{hab.numero} está en estado "{hab.estado}". Debe estar "Disponible" antes de confirmar el Check-In.'
            }, status=400)

        reserva.estado = 'CheckIn'
        reserva.save()

        hab.estado = 'Ocupada'
        hab.save()

    return JsonResponse({
        'status': 'ok',
        'codigo_reserva': reserva.codigo_reserva,
        'habitacion': hab.numero,
        'message': f'¡Check-In confirmado! {reserva.cliente.nombre_completo} ingresó a la Habitación #{hab.numero} ({reserva.codigo_reserva}).'
    })
