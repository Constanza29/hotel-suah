import io
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable


def generar_comprobante_folio_pdf(reserva):
    """
    Genera un comprobante / liquidación corporativa en formato PDF (bytes)
    para una reserva y su folio asociado (PS-47 / PS-65).
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=1.8 * cm,
        leftMargin=1.8 * cm,
        topMargin=1.5 * cm,
        bottomMargin=1.8 * cm,
        title=f"Comprobante SUAH - {reserva.codigo_reserva}",
    )

    styles = getSampleStyleSheet()
    navy = colors.HexColor("#111827")
    gold = colors.HexColor("#B48811")
    slate = colors.HexColor("#475569")
    light_bg = colors.HexColor("#F8FAFC")
    green = colors.HexColor("#15803D")
    red = colors.HexColor("#B91C1C")

    title_style = ParagraphStyle("SuahTitle", parent=styles["Heading1"], fontSize=18, textColor=gold, spaceAfter=2)
    subtitle_style = ParagraphStyle("SuahSub", parent=styles["Normal"], fontSize=9.5, textColor=slate, spaceAfter=8)
    section_style = ParagraphStyle("SuahSec", parent=styles["Heading3"], fontSize=11, textColor=navy, spaceBefore=10, spaceAfter=6)
    normal_style = ParagraphStyle("SuahNorm", parent=styles["Normal"], fontSize=9.5, textColor=navy, leading=13)
    footer_style = ParagraphStyle("SuahFoot", parent=styles["Normal"], fontSize=8, textColor=slate, alignment=1, leading=11)

    folio = getattr(reserva, "folio", None)
    cargos = list(folio.cargos.all().order_by("fecha")) if folio else []
    abonos = list(folio.abonos.all().order_by("fecha")) if folio else []
    total_cargos = int(folio.total_cargos) if folio else 0
    total_abonos = int(folio.total_abonos) if folio else 0
    saldo = int(folio.saldo_pendiente) if folio else 0

    estado_pago = "PAGADO EN SU TOTALIDAD" if saldo <= 0 else f"SALDO PENDIENTE: ${saldo:,} CLP"
    estado_color = green if saldo <= 0 else red
    fecha_emision = timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M hrs")

    elements = []

    # Encabezado corporativo
    header_data = [[
        Paragraph("<b>SUAH HOTEL &amp; RESORT</b><br/><font size='8.5' color='#475569'>Sistema Unificado de Administración Hotelera · Chile</font>", title_style),
        Paragraph(
            f"<b>COMPROBANTE DE ESTADÍA</b><br/>"
            f"<font size='9' color='#475569'>Código: <b>{reserva.codigo_reserva}</b><br/>Emisión: {fecha_emision}</font>",
            ParagraphStyle("RightH", parent=normal_style, alignment=2),
        ),
    ]]
    header_table = Table(header_data, colWidths=[10.5 * cm, 7.3 * cm])
    header_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    elements.append(header_table)
    elements.append(HRFlowable(width="100%", thickness=1.5, color=gold, spaceAfter=10))

    # Datos del huésped y reserva
    rut_txt = reserva.cliente.rut or "No informado"
    tel_txt = reserva.cliente.telefono or "No informado"
    info_data = [
        [Paragraph("<b>DATOS DEL HUÉSPED</b>", normal_style), Paragraph("<b>DETALLE DE LA RESERVA</b>", normal_style)],
        [
            Paragraph(
                f"Nombre: <b>{reserva.cliente.nombre_completo}</b><br/>"
                f"RUT / Doc.: {rut_txt}<br/>"
                f"Correo: {reserva.cliente.email}<br/>"
                f"Teléfono: {tel_txt}",
                normal_style,
            ),
            Paragraph(
                f"Habitación: <b>#{reserva.habitacion.numero} ({reserva.habitacion.tipo.nombre})</b><br/>"
                f"Check-In: {reserva.fecha_checkin.strftime('%d/%m/%Y')}<br/>"
                f"Check-Out: {reserva.fecha_checkout.strftime('%d/%m/%Y')}<br/>"
                f"Estado Reserva: <b>{reserva.get_estado_display()}</b>",
                normal_style,
            ),
        ],
    ]
    info_table = Table(info_data, colWidths=[8.9 * cm, 8.9 * cm])
    info_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), light_bg),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 12))

    # Tabla consolidada de movimientos del Folio
    elements.append(Paragraph("Desglose Financiero del Folio (CLP)", section_style))
    rows = [[
        Paragraph("<b>Concepto / Movimiento</b>", ParagraphStyle("Th", parent=normal_style, textColor=colors.white)),
        Paragraph("<b>Tipo</b>", ParagraphStyle("ThC", parent=normal_style, textColor=colors.white, alignment=1)),
        Paragraph("<b>Cargo (+)</b>", ParagraphStyle("ThR", parent=normal_style, textColor=colors.white, alignment=2)),
        Paragraph("<b>Abono (-)</b>", ParagraphStyle("ThR2", parent=normal_style, textColor=colors.white, alignment=2)),
    ]]

    for c in cargos:
        rows.append([
            Paragraph(c.descripcion, normal_style),
            Paragraph("Cargo", ParagraphStyle("C", parent=normal_style, alignment=1)),
            Paragraph(f"${int(c.monto):,}", ParagraphStyle("R", parent=normal_style, alignment=2)),
            Paragraph("-", ParagraphStyle("R", parent=normal_style, alignment=2, textColor=slate)),
        ])

    for a in abonos:
        rows.append([
            Paragraph(f"{a.descripcion} ({a.metodo_pago})", normal_style),
            Paragraph("Abono", ParagraphStyle("C", parent=normal_style, alignment=1, textColor=green)),
            Paragraph("-", ParagraphStyle("R", parent=normal_style, alignment=2, textColor=slate)),
            Paragraph(f"-${int(a.monto):,}", ParagraphStyle("R", parent=normal_style, alignment=2, textColor=green)),
        ])

    if len(rows) == 1:
        rows.append([Paragraph("Sin movimientos financieros registrados.", normal_style), "-", "$0", "$0"])

    mov_table = Table(rows, colWidths=[9.6 * cm, 2.4 * cm, 2.9 * cm, 2.9 * cm])
    mov_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, light_bg]),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    elements.append(mov_table)
    elements.append(Spacer(1, 10))

    # Cuadro de totales
    totals_data = [
        ["Total Cargos:", f"${total_cargos:,} CLP"],
        ["Total Abonos / Pagos:", f"-${total_abonos:,} CLP"],
        ["SALDO FINAL:", f"${saldo:,} CLP"],
    ]
    totals_table = Table(totals_data, colWidths=[13.8 * cm, 4.0 * cm])
    totals_table.setStyle(TableStyle([
        ("ALIGN", (0, 0), (0, -1), "RIGHT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTNAME", (0, 0), (-1, 1), "Helvetica"),
        ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 1), 9.5),
        ("FONTSIZE", (0, 2), (-1, 2), 11),
        ("TEXTCOLOR", (1, 1), (1, 1), green),
        ("TEXTCOLOR", (0, 2), (-1, 2), estado_color),
        ("LINEABOVE", (0, 2), (-1, 2), 1, navy),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    elements.append(totals_table)
    elements.append(Spacer(1, 10))

    # Sello de estado
    badge_table = Table([[Paragraph(f"<b>ESTADO DE CUENTA: {estado_pago}</b>", ParagraphStyle("B", parent=normal_style, alignment=1, textColor=estado_color))]], colWidths=[17.8 * cm])
    badge_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#DCFCE7") if saldo <= 0 else colors.HexColor("#FEE2E2")),
        ("BOX", (0, 0), (-1, -1), 1, estado_color),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    elements.append(badge_table)
    elements.append(Spacer(1, 18))

    # Pie de página legal
    elements.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#CBD5E1"), spaceAfter=6))
    elements.append(Paragraph(
        "Comprobante interno de estadía emitido por Hotel SUAH &amp; Resort (contacto@suah.cl · +56 2 2372 4000).<br/>"
        "Datos personales tratados conforme a la Ley N° 19.628 sobre Protección de la Vida Privada de Chile.<br/>"
        "Documento válido como respaldo de reserva y liquidación de folio interno.",
        footer_style,
    ))

    doc.build(elements)
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes
