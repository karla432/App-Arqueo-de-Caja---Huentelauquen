"""Corregir el medio de pago de una guía y bloquear el cierre si falta su cobro (Karla, 2026-12-23).

Reproduce el caso real del 18-12-2026: guía 21520 de $117.156 pagada en efectivo y marcada como débito;
la caja 1 esperaba $77.462, contó $194.660 y mostró un sobrante falso de $117.198."""
from datetime import date, datetime, time
from decimal import Decimal

import pytest
from django.urls import reverse
from pruebas.perfiles_de_prueba import (
    GRUPO_ENCARGADO, GRUPO_GERENTE, GRUPO_JEFE, GRUPO_SOLO_LECTURA, crear_usuario,
)

from nucleo import correccion_guia_servicio as cg
from nucleo.arqueo_caja_servicio import generar_lineas_arqueo_caja
from nucleo.arqueo_servicio import autorizar_diferencia, preparar_arqueos_del_dia, registrar_conteo
from nucleo.cierre_servicio import CierreInvalido, aprobar_y_cerrar_dia, estado_checklist
from nucleo.conciliacion_servicio import ejecutar_conciliacion
from nucleo.models import (
    ArqueoEfectivo, Cajera, DiaArqueo, EventoAuditoria, LoteCarga, MotivoResolucion, MovimientoProveedor,
    PagoDeclarado, RegularizacionDocumento, Venta,
)
from nucleo.permisos import PermisoDenegado
from nucleo.regularizacion_servicio import avisos_efectivo_guias

FECHA = date(2026, 12, 18)


@pytest.fixture
def gente(db, django_user_model):
    return {n: crear_usuario(django_user_model, n, g) for n, g in (
        ("encargada", GRUPO_ENCARGADO), ("jefe", GRUPO_JEFE), ("gerente", GRUPO_GERENTE), ("lectura", GRUPO_SOLO_LECTURA))}


def _lote(dia, fuente, usuario):
    return LoteCarga.objects.create(
        dia=dia, fuente=fuente, nombre_archivo="x", huella_sha256=fuente, ruta_almacenamiento="/x",
        fecha_declarada=FECHA, cargado_por=usuario)


@pytest.fixture
def dia(gente):
    u = gente["encargada"]
    dia = DiaArqueo.objects.create(fecha=FECHA, operado_por=u)
    lote = _lote(dia, "pos", u)
    for n, hora, monto in ((713864, time(15, 0), 77000), (713866, time(15, 10), 462)):
        v = Venta.objects.create(
            dia=dia, lote=lote, n_interno=n, nro_comprobante=f"B{n}", tipo_doc="FAC", nro_comanda=str(n),
            estado="COBRADA", caja="CAJA 1", turno="T", hora_cierre=hora, total_comanda=monto, cliente="X")
        PagoDeclarado.objects.create(venta=v, medio="efectivo", monto=monto)
    RegularizacionDocumento.objects.create(
        dia=dia, tipo="DES", n_interno=713865, folio="21520", caja="CAJA 1", monto=117156, forma_pago="debito",
        estado="regularizado", documento_relacionado="52105", comprobante_nombre_original="FAC_052105.pdf",
        regularizado_por=u)
    preparar_arqueos_del_dia(dia)
    arqueo = ArqueoEfectivo.objects.get(dia=dia, caja="CAJA 1")
    arqueo.cajera = Cajera.objects.create(nombre="CAJERA DE PRUEBA")
    arqueo.save()
    ejecutar_conciliacion(dia, u)
    registrar_conteo(arqueo, fondo_inicial=Decimal(0), gastos_autorizados=Decimal(0), total_contado=Decimal(194660), usuario=u)
    dia.refresh_from_db()
    return dia


@pytest.fixture
def guia(dia):
    return RegularizacionDocumento.objects.get(dia=dia, folio="21520")


def _arqueo(dia):
    return ArqueoEfectivo.objects.get(dia=dia, caja="CAJA 1")


def _solicitar(guia, gente, medio="efectivo"):
    return cg.solicitar(guia, medio=medio, motivo="El cliente pagó en efectivo", usuario=gente["encargada"])


def test_la_guia_sin_cobro_bloquea_el_cierre_y_sugiere_efectivo(dia, guia, gente):
    assert _arqueo(dia).diferencia == 117198
    item = estado_checklist(dia)["guias_con_cobro"]
    assert item["ok"] is False and "21520" in item["detalle"]
    assert cg.pista_efectivo(guia) == 117198
    assert any("posible pago en efectivo" in a for a in avisos_efectivo_guias(dia))
    # Ni autorizando la diferencia se puede cerrar: iría a Odoo como ganancia de la cajera.
    motivo = MotivoResolucion.objects.filter(aplica_a="diferencia_caja", activo=True).first()
    autorizar_diferencia(_arqueo(dia), motivo_id=motivo.pk, comentario="x", usuario=gente["gerente"])
    with pytest.raises(CierreInvalido):
        aprobar_y_cerrar_dia(dia, gente["gerente"], "motivo")


def test_caso_real_corregir_a_efectivo_cuadra_la_caja(dia, guia, gente):
    s = _solicitar(guia, gente)
    guia.refresh_from_db()
    assert guia.forma_pago == "debito" and _arqueo(dia).diferencia == 117198  # pedir no cambia nada
    assert "por aprobar" in estado_checklist(dia)["guias_con_cobro"]["detalle"]

    cg.aprobar(s, gente["gerente"])
    guia.refresh_from_db()
    a = _arqueo(dia)
    assert (a.esperado, a.contado, a.diferencia) == (194618, 194660, 42)
    assert (guia.forma_pago, guia.estado, guia.documento_relacionado) == ("efectivo", "regularizado", "52105")
    assert guia.comprobante_nombre_original == "FAC_052105.pdf"
    lista = estado_checklist(dia)
    assert lista["guias_con_cobro"]["ok"] and lista["diferencias_autorizadas"]["ok"]
    montos = [f["Apuntes contables/Crédito"] for f in generar_lineas_arqueo_caja(dia) if f["Apuntes contables/Crédito"]]
    assert montos == [42]


def test_la_bitacora_guarda_lo_que_declaro_resto(dia, guia, gente):
    cg.aprobar(_solicitar(guia, gente), gente["jefe"], "revisado")
    e = EventoAuditoria.objects.get(dia=dia, accion="corregir_medio_guia")
    assert e.usuario == gente["jefe"] and e.valor_anterior["forma_pago"] == "debito"
    assert e.valor_posterior["forma_pago"] == "efectivo" and e.valor_posterior["solicitada_por"] == "encargada"


def test_el_jefe_que_aprueba_la_correccion_puede_cerrar_el_dia(dia, guia, gente):
    cg.aprobar(_solicitar(guia, gente), gente["jefe"])
    dia.refresh_from_db()
    assert aprobar_y_cerrar_dia(dia, gente["jefe"]).estado == DiaArqueo.Estado.CERRADO


def test_corregir_quita_la_autorizacion_de_la_diferencia_anterior(dia, guia, gente):
    motivo = MotivoResolucion.objects.filter(aplica_a="diferencia_caja", activo=True).first()
    autorizar_diferencia(_arqueo(dia), motivo_id=motivo.pk, comentario="x", usuario=gente["gerente"])
    cg.aprobar(_solicitar(guia, gente), gente["jefe"])
    assert _arqueo(dia).autorizado_por is None


def test_doble_firma_y_permisos(guia, gente):
    with pytest.raises(PermisoDenegado):
        cg.solicitar(guia, medio="efectivo", motivo="x", usuario=gente["lectura"])
    s = cg.solicitar(guia, medio="efectivo", motivo="x", usuario=gente["gerente"])
    with pytest.raises(cg.CorreccionInvalida):
        cg.aprobar(s, gente["gerente"])
    with pytest.raises(PermisoDenegado):
        cg.aprobar(s, gente["encargada"])
    cg.aprobar(s, gente["jefe"])
    with pytest.raises(cg.CorreccionInvalida):
        cg.aprobar(s, gente["jefe"])


def test_exige_motivo_medio_valido_y_una_sola_pendiente(guia, gente):
    for medio, motivo in (("efectivo", " "), ("", "x"), ("cheque", "x")):
        with pytest.raises(cg.CorreccionInvalida):
            cg.solicitar(guia, medio=medio, motivo=motivo, usuario=gente["encargada"])
    _solicitar(guia, gente)
    with pytest.raises(cg.CorreccionInvalida):
        _solicitar(guia, gente)


def test_rechazar_exige_comentario_y_no_cambia_la_guia(dia, guia, gente):
    s = _solicitar(guia, gente)
    with pytest.raises(cg.CorreccionInvalida):
        cg.rechazar(s, gente["jefe"], "")
    cg.rechazar(s, gente["jefe"], "Falta respaldo")
    guia.refresh_from_db()
    assert guia.forma_pago == "debito" and estado_checklist(dia)["guias_con_cobro"]["ok"] is False


@pytest.mark.parametrize("estado", ["aprobado", "cerrado", "exportado"])
def test_un_dia_cerrado_no_se_corrige(dia, guia, gente, estado):
    s = _solicitar(guia, gente)
    DiaArqueo.objects.filter(pk=dia.pk).update(estado=estado)
    with pytest.raises(cg.CorreccionInvalida):
        cg.aprobar(s, gente["jefe"])
    guia.refresh_from_db()
    assert guia.forma_pago == "debito"


@pytest.mark.parametrize("mixta", [False, True])
def test_justificar_el_cobro_que_falta_deja_cerrar_sin_mover_la_caja(dia, guia, gente, mixta):
    if mixta:
        guia.forma_pago, guia.desglose_pagos = "", {"debito": 100000.0, "efectivo": 17156.0}
        guia.save()
        preparar_arqueos_del_dia(dia)
    antes = _arqueo(dia).diferencia
    cg.aprobar(_solicitar(guia, gente, "mantener"), gente["jefe"])
    assert estado_checklist(dia)["guias_con_cobro"]["ok"] and _arqueo(dia).diferencia == antes
    ejecutar_conciliacion(dia, gente["encargada"])  # reconciliar no pierde la justificación
    assert estado_checklist(dia)["guias_con_cobro"]["ok"]


def test_corregir_debito_a_credito_calza_con_su_cobro(dia, guia, gente):
    cobro = MovimientoProveedor.objects.create(
        dia=dia, lote=_lote(dia, "transbank", gente["encargada"]), proveedor="transbank", tipo="Venta", estado="P",
        fecha_hora=datetime(2026, 12, 18, 15, 5), medio="credito", tipo_tarjeta="credito", monto_original=117156,
        monto_venta_valido_abono=117156, autorizacion="A", terminal="T")
    ejecutar_conciliacion(dia, gente["encargada"])
    cg.aprobar(_solicitar(guia, gente, "credito"), gente["jefe"])
    guia.refresh_from_db()
    assert guia.movimiento_id == cobro.pk and estado_checklist(dia)["guias_con_cobro"]["ok"]
    with pytest.raises(cg.CorreccionInvalida):  # con su cobro cotejado, el medio ya está confirmado
        _solicitar(guia, gente)


def test_sin_conciliar_todavia_no_se_acusa_a_la_guia(dia):
    dia.corridas_motor.all().delete()
    assert estado_checklist(dia)["guias_con_cobro"]["ok"]


def test_flujo_en_pantalla(client, dia, guia, gente):
    ver = reverse("regularizacion_documentos") + f"?estado=&documento={guia.pk}"
    client.force_login(gente["encargada"])
    html = client.get(ver).content.decode()
    assert "Posible pago en efectivo" in html and "Solicitar corrección" in html
    client.post(reverse("solicitar_correccion_guia", args=[guia.pk]), {"medio": "efectivo", "motivo": "Pagó en efectivo"})
    s = guia.correcciones.get()
    assert "Aprobar corrección" not in client.get(ver).content.decode()
    client.force_login(gente["gerente"])
    html = client.get(ver).content.decode()
    assert "Aprobar corrección" in html and "Corregir guía 21520" in html
    assert f"documento={guia.pk}" in client.get(reverse("cierre_y_exportacion", args=[FECHA.isoformat()])).content.decode()
    assert client.get(reverse("dashboard_dia", args=[FECHA.isoformat()])).status_code == 200
    client.post(reverse("aprobar_correccion_guia", args=[s.pk]))
    guia.refresh_from_db()
    assert guia.forma_pago == "efectivo" and "Corrección aprobada" in client.get(ver).content.decode()
