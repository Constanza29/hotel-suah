import threading
import logging
from django.core.mail import send_mail
from django.conf import settings

logger = logging.getLogger(__name__)


def _enviar_hilo_smtp(asunto, cuerpo, destinatario):
    """Ejecuta el envío SMTP de forma asíncrona (patrón Observer - PS-49) sin bloquear la petición HTTP."""
    try:
        send_mail(
            subject=asunto,
            message=cuerpo,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[destinatario],
            fail_silently=False,
        )
        logger.info("[SMTP OK] Correo '%s' enviado a %s", asunto, destinatario)
    except Exception as exc:
        logger.warning("[SMTP WARN] No se pudo enviar correo a %s: %s", destinatario, exc)


def enviar_correo_asincrono(asunto, cuerpo, destinatario):
    if not destinatario:
        return
    hilo = threading.Thread(target=_enviar_hilo_smtp, args=(asunto, cuerpo, destinatario), daemon=True)
    hilo.start()


def notificar_nueva_reserva(reserva):
    asunto = f"Hotel SUAH - Confirmación de Reserva {reserva.codigo_reserva}"
    cuerpo = (
        f"Hola {reserva.cliente.nombre_completo},\n\n"
        f"¡Tu reserva en Hotel SUAH & Resort ha sido confirmada con éxito!\n\n"
        f"• Código de Reserva: {reserva.codigo_reserva}\n"
        f"• Habitación: #{reserva.habitacion.numero} ({reserva.habitacion.tipo.nombre})\n"
        f"• Check-In: {reserva.fecha_checkin.strftime('%d/%m/%Y')} (desde las 15:00 hrs)\n"
        f"• Check-Out: {reserva.fecha_checkout.strftime('%d/%m/%Y')} (hasta las 12:00 hrs)\n\n"
        f"Puedes gestionar tu estadía, modificar fechas o descargar tu comprobante en PDF desde 'Mis Reservas' en nuestro portal.\n\n"
        f"Saludos cordiales,\nEquipo Hotel SUAH & Resort\ncontacto@suah.cl"
    )
    enviar_correo_asincrono(asunto, cuerpo, reserva.cliente.email)


def notificar_pago_webpay(reserva, monto, auth_code):
    asunto = f"Hotel SUAH - Comprobante de Pago Online ({reserva.codigo_reserva})"
    cuerpo = (
        f"Hola {reserva.cliente.nombre_completo},\n\n"
        f"Hemos recibido correctamente tu abono online vía Transbank Webpay Plus:\n\n"
        f"• Reserva: {reserva.codigo_reserva} (Habitación #{reserva.habitacion.numero})\n"
        f"• Monto Pagado: ${int(monto):,} CLP\n"
        f"• Código de Autorización: {auth_code}\n\n"
        f"Puedes descargar el comprobante oficial en PDF desde tu portal de huésped.\n\n"
        f"Hotel SUAH & Resort"
    )
    enviar_correo_asincrono(asunto, cuerpo, reserva.cliente.email)


def notificar_cancelacion_reserva(reserva):
    asunto = f"Hotel SUAH - Cancelación de Reserva {reserva.codigo_reserva}"
    cuerpo = (
        f"Hola {reserva.cliente.nombre_completo},\n\n"
        f"Confirmamos que tu reserva {reserva.codigo_reserva} (Habitación #{reserva.habitacion.numero}, "
        f"{reserva.fecha_checkin.strftime('%d/%m/%Y')} al {reserva.fecha_checkout.strftime('%d/%m/%Y')}) "
        f"fue cancelada sin penalidad conforme a nuestra política de cancelación anticipada.\n\n"
        f"Esperamos recibirte en una próxima oportunidad.\nHotel SUAH & Resort"
    )
    enviar_correo_asincrono(asunto, cuerpo, reserva.cliente.email)


def notificar_recuperacion_clave(email, nombre, codigo_6):
    asunto = "Hotel SUAH - Código de Recuperación de Contraseña"
    cuerpo = (
        f"Hola {nombre},\n\n"
        f"Recibimos una solicitud para restablecer la contraseña de tu cuenta en Hotel SUAH.\n\n"
        f"Tu código de verificación temporal (válido por 15 minutos) es:\n\n"
        f"    {codigo_6}\n\n"
        f"Si no solicitaste este cambio, puedes ignorar este correo de forma segura.\n\n"
        f"Equipo de Seguridad · Hotel SUAH"
    )
    enviar_correo_asincrono(asunto, cuerpo, email)
