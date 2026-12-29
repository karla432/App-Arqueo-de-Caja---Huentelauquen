"""Tótem Wibo (Karla, 2026-12-29): Resto registra sus pedidos con el cliente «carlos wibo-pedido» y el libro contable
trae la forma de pago WIBO. En la app el cliente es CLIENTE OCASIONAL y a Odoo va «Tarjeta Mercado Pago»."""
from datetime import date, datetime, time

import pandas as pd
import pytest

from arqueo_diario.importadores.pos import importar_ventas_con_libro_contable, importar_ventas_por_articulo
from nucleo.arqueo_caja_servicio import _proveedor_del_pago
from nucleo.carga import cargar_pos_con_libro_contable
from nucleo.exportacion_servicio import _filas_de_venta
from nucleo.medios_libro_servicio import completar_desde_libro
from nucleo.models import DiaArqueo, LoteCarga, MovimientoProveedor, PagoDeclarado, Venta
from pruebas.perfiles_de_prueba import GRUPO_ENCARGADO, crear_usuario

DIA = date(2026, 12, 23)
COMPROBANTE = "B0390301700001"


def _archivos(tmp_path, *, cuentas=(("WIBO", 5000),), cliente="carlos  wibo-pedido", cod="FAC", **medios):
    total = sum(m for _, m in cuentas)
    ventas, libro = tmp_path / "ventas.xlsx", tmp_path / "libro.xlsx"
    pd.DataFrame([{
        "SUCURSAL": "Huentelauquen", "CLIENTE": cliente, "NRO. COMPROBANTE": COMPROBANTE, "TIPO_DOC": "FAC",
        "NRO. COMANDA": 1, "ESTADO COMANDA": "COBRADA", "HORA APERTURA": "11:00 HS.", "HORA CIERRE": "11:01 HS.",
        "CAJA CIERRE": "CAJA 1", "FECHA": pd.Timestamp(DIA), "ARTíCULO": "EMPANADA", "CANTIDAD": 1,
        "PRECIO UNITARIO": total, "TOTAL POR ARTICULO": total, "TOTAL_COMADA": total,
        "EFECTVO": medios.get("efectivo", 0), "TRANSFERENCIAS": 0, "TARJETA DE DEBITO": medios.get("debito", 0),
        "TARJETA DE CREDITO": medios.get("credito", 0), "TURNO": "T", "N_INTERNO": 700001,
    }]).to_excel(ventas, sheet_name="VENTAS POR ARTICULO", index=False)
    pd.DataFrame([{
        "N_INTERNO": 700001, "FEC_COMPR": pd.Timestamp(DIA), "COD_COMP": cod, "N_COMP": COMPROBANTE, "COD_CAJA": 1,
        "DESC_CTA": cuenta, "DEBE": monto, "HABER": 0,
    } for cuenta, monto in cuentas]).to_excel(libro, index=False)
    return ventas, libro


@pytest.fixture
def encargada(django_user_model):
    return crear_usuario(django_user_model, "nathaly", GRUPO_ENCARGADO)


def _cargar(tmp_path, usuario, **kw):
    cargar_pos_con_libro_contable(*_archivos(tmp_path, **kw), DIA, usuario)
    return Venta.objects.get()


def _calzar(venta, usuario, proveedor):
    lote = LoteCarga.objects.create(dia=venta.dia, fuente=proveedor, nombre_archivo="m", huella_sha256="m",
                                    ruta_almacenamiento="/m", fecha_declarada=DIA, cargado_por=usuario)
    MovimientoProveedor.objects.create(
        dia=venta.dia, lote=lote, proveedor=proveedor, tipo="Venta", estado="Pago aprobado",
        fecha_hora=datetime.combine(DIA, time(11, 1)), medio="debito", tipo_tarjeta="debito",
        monto_original=venta.total_comanda, monto_venta_valido_abono=venta.total_comanda, terminal="T")
    from nucleo.conciliacion_servicio import ejecutar_conciliacion
    ejecutar_conciliacion(venta.dia, usuario)


@pytest.mark.parametrize("cliente", ["carlos  wibo-pedido", "Carlos Wibo-Pedido", "WIBO"])
def test_el_cliente_del_totem_queda_como_ocasional(tmp_path, cliente):
    ventas, _ = _archivos(tmp_path, cliente=cliente, debito=5000)
    assert importar_ventas_por_articulo(ventas, DIA).ventas[0].cliente == "CLIENTE OCASIONAL"


@pytest.mark.parametrize("cliente", ["TRABAJADOR", "carlos perez"])
def test_los_demas_clientes_no_cambian(tmp_path, cliente):
    ventas, _ = _archivos(tmp_path, cliente=cliente, debito=5000)
    assert importar_ventas_por_articulo(ventas, DIA).ventas[0].cliente == cliente


@pytest.mark.parametrize("cuenta", ["WIBO", "Wibo ", "TARJETA WIBO"])
def test_wibo_del_libro_sale_como_tarjeta_mercado_pago_aun_sin_cobro_calzado(db, tmp_path, encargada, cuenta):
    fila = _filas_de_venta(_cargar(tmp_path, encargada, cuentas=((cuenta, 5000),)))[0]
    assert (fila["Cliente"], fila["Tipo de pago externo"]) == ("CLIENTE OCASIONAL", "Tarjeta Mercado Pago")


@pytest.mark.parametrize("columna, medio", [("debito", "debito"), ("credito", "credito"), ("efectivo", "debito")])
def test_manda_el_libro_aunque_ventas_traiga_otra_columna(db, tmp_path, encargada, columna, medio):
    venta = _cargar(tmp_path, encargada, **{columna: 5000})
    assert [(p.medio, p.monto) for p in venta.pagos.all()] == [(medio, 5000)]
    assert _filas_de_venta(venta)[0]["Tipo de pago externo"] == "Tarjeta Mercado Pago"


@pytest.mark.parametrize("proveedor", ["mercado_pago", "transbank"])
def test_wibo_calzado_sale_como_mercado_pago(db, tmp_path, encargada, proveedor):
    venta = _cargar(tmp_path, encargada)
    _calzar(venta, encargada, proveedor)
    assert venta.pagos.get().coincidencias.exists()
    assert _filas_de_venta(venta)[0]["Tipo de pago externo"] == "Tarjeta Mercado Pago"


def test_una_tarjeta_que_no_es_wibo_sigue_igual(db, tmp_path, encargada):
    venta = _cargar(tmp_path, encargada, cuentas=(("TARJETA DE DEBITO", 5000),), debito=5000)
    assert _filas_de_venta(venta)[0]["Tipo de pago externo"] == "Tarjeta Transbank"


def test_wibo_corregido_a_efectivo_sale_como_efectivo(db, tmp_path, encargada):
    venta = _cargar(tmp_path, encargada)
    venta.pagos.update(medio_aprobado="efectivo")
    assert _filas_de_venta(venta)[0]["Tipo de pago externo"] == "Efectivo"


def test_la_diferencia_de_un_pago_wibo_va_a_la_cuenta_de_mercado_pago(db, tmp_path, encargada):
    assert _proveedor_del_pago(_cargar(tmp_path, encargada).pagos.get()) == "mercado_pago"


def test_pago_mixto_wibo_y_efectivo_conserva_los_dos_medios(db, tmp_path, encargada):
    venta = _cargar(tmp_path, encargada, cuentas=(("WIBO", 3000), ("EFECTIVO", 2000)), efectivo=2000)
    assert set(venta.pagos.values_list("medio", "monto", "proveedor_declarado")) == {
        ("debito", 3000, "mercado_pago"), ("efectivo", 2000, "")}


def test_completar_un_dia_ya_cargado_reconoce_wibo(db, tmp_path, encargada):
    ventas, libro = _archivos(tmp_path)
    dia = DiaArqueo.objects.create(fecha=DIA, estado=DiaArqueo.Estado.CONCILIADO_CON_EXCEPCIONES)
    lote = LoteCarga.objects.create(dia=dia, fuente="pos", nombre_archivo="v", huella_sha256="v",
                                    ruta_almacenamiento=str(ventas), ruta_almacenamiento_secundario=str(libro),
                                    fecha_declarada=DIA, cargado_por=encargada)
    Venta.objects.create(dia=dia, lote=lote, n_interno=700001, nro_comprobante=COMPROBANTE, tipo_doc="FAC",
                         estado="COBRADA", caja="CAJA 1", total_comanda=5000)
    completar_desde_libro(dia, encargada)
    assert PagoDeclarado.objects.get().proveedor_declarado == "mercado_pago"


def test_una_guia_pagada_con_wibo_no_pierde_su_medio(tmp_path):
    r = importar_ventas_con_libro_contable(*_archivos(tmp_path, cod="DES", debito=5000), DIA)
    assert [(p.medio, p.monto) for p in r.guias[0].pagos] == [("debito", 5000)]
