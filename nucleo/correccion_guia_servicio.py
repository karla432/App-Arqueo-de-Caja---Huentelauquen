"""Corregir el medio de pago de una guía de despacho (Karla, 2026-12-23).

Caso real del 18-12-2026: la guía 21520 ($117.156, caja 1) se pagó en efectivo, pero la cajera la marcó como
débito en Resto. La app copiaba ese medio sin permitir corregirlo: la caja mostró un sobrante falso de $117.198
que, de autorizarse, iría al asiento de Odoo como ganancia a nombre de la cajera.

Dos partes:
1. Control: una guía con tarjeta sin su cobro del proveedor bloquea el cierre del día (`guias_sin_cobro`), y si
   el sobrante de la caja es parecido al monto, se sugiere un posible pago en efectivo (`pista_efectivo`).
2. Corrección con doble firma, como la anulación de carga: solicita la Encargada (OPERAR) con motivo; aprueba el
   Jefe de Contabilidad o la Gerente (VALIDAR), nunca quien la pidió. Si el medio está bien y el cobro no aparece
   por otra razón, se pide mantenerlo: al aprobarse queda justificada y deja de bloquear.

Lo que declaró Resto se conserva en la solicitud y en la bitácora. Solo en días no aprobados, cerrados ni exportados.
"""
from django.db import transaction
from django.utils import timezone

from nucleo.models import (
    ArqueoEfectivo, DiaArqueo, EventoAuditoria, PagoDeclarado, RegularizacionDocumento, SolicitudCorreccionGuia,
)
from nucleo.permisos import Permiso, exigir
from nucleo.umbrales import umbral

ESTADOS_BLOQUEADOS = (DiaArqueo.Estado.APROBADO, DiaArqueo.Estado.CERRADO, DiaArqueo.Estado.EXPORTADO)
MEDIOS = (
    PagoDeclarado.Medio.EFECTIVO, PagoDeclarado.Medio.DEBITO, PagoDeclarado.Medio.CREDITO,
    PagoDeclarado.Medio.TRANSFERENCIA,
)
MANTENER = "mantener"
Estado = SolicitudCorreccionGuia.Estado


class CorreccionInvalida(Exception):
    pass


def _foto(guia: RegularizacionDocumento) -> dict:
    return {"forma_pago": guia.forma_pago, "desglose_pagos": guia.desglose_pagos or {}, "texto": guia.forma_pago_texto}


def _justificada(guia: RegularizacionDocumento) -> bool:
    """La última corrección aprobada dejó el medio que la guía tiene hoy: una persona ya confirmó ese medio."""
    ultima = guia.correcciones.filter(estado=Estado.APROBADA).order_by("-resuelta_en", "-pk").first()
    return bool(ultima and ultima.confirma_medio)


def guias_sin_cobro(dia: DiaArqueo) -> list[RegularizacionDocumento]:
    """Guías con tarjeta sin cobro del proveedor. Antes de conciliar no se sabe: eso ya lo exige otro control."""
    if not dia.corridas_motor.exists():
        return []
    guias = RegularizacionDocumento.objects.filter(
        dia=dia, tipo=RegularizacionDocumento.Tipo.GUIA, movimiento=None).order_by("folio")
    return [g for g in guias if g.monto_tarjeta and not _justificada(g)]


def solicitudes_pendientes(dia: DiaArqueo):
    return SolicitudCorreccionGuia.objects.filter(documento__dia=dia, estado=Estado.PENDIENTE)


def pista_efectivo(guia: RegularizacionDocumento):
    """Sobrante de la caja si se parece a lo que la guía dice haber cobrado con tarjeta; None si no hay pista."""
    if guia.movimiento_id or not guia.monto_tarjeta or not guia.caja:
        return None
    arqueo = ArqueoEfectivo.objects.filter(dia=guia.dia, caja=guia.caja).exclude(contado=None).first()
    if arqueo is None or arqueo.diferencia is None or arqueo.diferencia <= 0:
        return None
    parecido = abs(arqueo.diferencia - guia.monto_tarjeta) <= umbral("umbral_diferencia_caja")
    return arqueo.diferencia if parecido else None


def motivo_para_no_corregir(guia: RegularizacionDocumento) -> str:
    if guia.tipo != RegularizacionDocumento.Tipo.GUIA:
        return "Solo se corrige el medio de pago de una guía de despacho."
    if guia.dia.estado in ESTADOS_BLOQUEADOS:
        return "El día ya está aprobado o cerrado: la Gerente debe reabrirlo antes de corregir la guía."
    if guia.movimiento_id:
        return "Esta guía ya tiene su cobro cotejado con el proveedor: su medio de pago está confirmado."
    return ""


@transaction.atomic
def solicitar(guia: RegularizacionDocumento, *, medio: str, motivo: str, usuario) -> SolicitudCorreccionGuia:
    exigir(usuario, Permiso.OPERAR, "Tu perfil no puede solicitar la corrección de una guía.")
    guia = RegularizacionDocumento.objects.select_for_update().select_related("dia").get(pk=guia.pk)
    razon = motivo_para_no_corregir(guia)
    if razon:
        raise CorreccionInvalida(razon)
    if medio == MANTENER or (medio and medio == guia.forma_pago):
        medio = ""  # el medio está bien: se justifica que no aparezca el cobro (sirve también para un pago mixto)
        if not guia.monto_tarjeta:
            raise CorreccionInvalida("Esta guía no tiene pago con tarjeta: no hay un cobro que justificar.")
    elif medio not in MEDIOS:
        raise CorreccionInvalida("Elige el medio con que realmente se pagó la guía.")
    motivo = (motivo or "").strip()
    if not motivo:
        raise CorreccionInvalida("Escribe el motivo y el respaldo de la corrección.")
    if guia.correcciones.filter(estado=Estado.PENDIENTE).exists():
        raise CorreccionInvalida("Esta guía ya tiene una corrección pendiente de aprobación.")
    solicitud = SolicitudCorreccionGuia.objects.create(
        documento=guia, medio_nuevo=medio, valor_anterior=_foto(guia), motivo=motivo, solicitada_por=usuario,
    )
    EventoAuditoria.objects.create(
        dia=guia.dia, entidad="RegularizacionDocumento", entidad_id=str(guia.pk), accion="solicitar_correccion_guia",
        valor_anterior=_foto(guia),
        valor_posterior={"solicitud": solicitud.pk, "forma_pago": medio or MANTENER, "motivo": motivo}, usuario=usuario,
    )
    return solicitud


def _tomar(solicitud: SolicitudCorreccionGuia, usuario, accion: str) -> SolicitudCorreccionGuia:
    exigir(usuario, Permiso.VALIDAR, f"Solo el Jefe de Contabilidad o la Gerente pueden {accion} esta corrección.")
    solicitud = SolicitudCorreccionGuia.objects.select_for_update().select_related(
        "documento__dia", "solicitada_por").get(pk=solicitud.pk)
    if solicitud.estado != Estado.PENDIENTE:
        raise CorreccionInvalida("Esta solicitud ya fue resuelta.")
    if solicitud.solicitada_por_id == usuario.pk:
        raise CorreccionInvalida(f"Quien solicita la corrección no puede {accion}la: debe hacerlo otra persona.")
    return solicitud


def _resolver(solicitud, estado, usuario, comentario) -> None:
    solicitud.estado, solicitud.resuelta_por = estado, usuario
    solicitud.resuelta_en, solicitud.comentario_resolucion = timezone.now(), comentario
    solicitud.save()


@transaction.atomic
def rechazar(solicitud: SolicitudCorreccionGuia, usuario, comentario: str) -> SolicitudCorreccionGuia:
    solicitud = _tomar(solicitud, usuario, "rechazar")
    comentario = (comentario or "").strip()
    if not comentario:
        raise CorreccionInvalida("Escribe por qué se rechaza la corrección.")
    _resolver(solicitud, Estado.RECHAZADA, usuario, comentario)
    guia = solicitud.documento
    EventoAuditoria.objects.create(
        dia=guia.dia, entidad="RegularizacionDocumento", entidad_id=str(guia.pk), accion="rechazar_correccion_guia",
        valor_anterior={"solicitud": solicitud.pk, "estado": "pendiente"},
        valor_posterior={"estado": "rechazada", "comentario": comentario}, usuario=usuario,
    )
    return solicitud


@transaction.atomic
def aprobar(solicitud: SolicitudCorreccionGuia, usuario, comentario: str = "") -> SolicitudCorreccionGuia:
    from nucleo.arqueo_servicio import preparar_arqueos_del_dia

    solicitud = _tomar(solicitud, usuario, "aprobar")
    guia = solicitud.documento
    dia = guia.dia
    razon = motivo_para_no_corregir(guia)
    if razon:
        raise CorreccionInvalida(razon)
    anterior = _foto(guia)
    if anterior != solicitud.valor_anterior:
        raise CorreccionInvalida("La guía cambió después de la solicitud: recházala y pide una nueva.")
    diferencias = dict(dia.arqueos_caja.values_list("caja", "diferencia"))

    if not solicitud.confirma_medio:
        guia.forma_pago, guia.desglose_pagos = solicitud.medio_nuevo, {}
        guia.save(update_fields=["forma_pago", "desglose_pagos"])
    _resolver(solicitud, Estado.APROBADA, usuario, (comentario or "").strip())
    EventoAuditoria.objects.create(
        dia=dia, entidad="RegularizacionDocumento", entidad_id=str(guia.pk), accion="corregir_medio_guia",
        valor_anterior=anterior,
        valor_posterior={
            **_foto(guia), "solicitud": solicitud.pk, "motivo": solicitud.motivo,
            "solicitada_por": solicitud.solicitada_por.username, "comentario": solicitud.comentario_resolucion,
        },
        usuario=usuario,
    )

    if not solicitud.confirma_medio:
        if dia.corridas_motor.exists():
            # A nombre de quien preparó la corrección: el Jefe no opera la conciliación y, si quedara como
            # preparador del día, después no podría aprobar su cierre. Quién aprobó queda en el evento anterior.
            from nucleo.conciliacion_servicio import ejecutar_conciliacion
            ejecutar_conciliacion(dia, solicitud.solicitada_por)
        else:
            preparar_arqueos_del_dia(dia)
        # Una autorización o visado no se arrastra a una diferencia distinta (misma regla que al recontar).
        for arqueo in dia.arqueos_caja.all():
            if arqueo.diferencia != diferencias.get(arqueo.caja):
                arqueo.autorizado_por = arqueo.motivo_autorizacion = arqueo.visado_por = arqueo.visado_en = None
                arqueo.save(update_fields=["autorizado_por", "motivo_autorizacion", "visado_por", "visado_en"])
    return solicitud
