"""Formato real exportado por SAP B1 / Credicoop en .xlsx (encabezados desalineados,
importes como texto con 'ARS', fechas mezcladas datetime/AAAAMMDD, anulaciones)."""
import sys
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motor  # noqa: E402

HDR_M = ['Fecha de contabilización', 'Fecha de vencimiento', 'Serie', 'Nº documento', 'Nº folio',
         'Nº de transacción', 'Cuenta asociada', 'Cuenta de mayor/Código SN', 'Comentarios',
         'Código de transacción', 'Proyecto', 'Cuenta de contrapartida', 'Nombre de la cuenta de contrapartida',
         'Cargo/Abono (ML)', 'Saldo acumulado (ML)', 'Cargo/Abono (ME)']
HDR_E = ['Fecha contable', 'Cod de Concepto', 'Concepto', 'Debito en $', 'Credito en $', 'Saldo Acumulado',
         'Informacion Complementaria', 'SALDO']


def _mayor(path):
    wb = Workbook(); ws = wb.active; ws.title = 'MAYOR'
    ws.append(HDR_M)
    ws.append(['Activo', '1.1.010.20.110', None, None, None, None, None, None, 'Banco Credicoop', None, None,
               None, None, None, '1.000,00 ARS', None])
    d = lambda day: datetime(2026, 1, day)
    ws.append([d(2), d(2), 'Primario', 'PR 1', None, 100, '', '', 'Pagos recibidos - C1', None, 'A', 'C1',
               'AMSEL RUBEN', '274.519,15  ARS', '275.519,15 ARS', None])
    ws.append([d(3), d(3), 'Primario', 'AS 7', None, 200, '', '', 'sueldos', None, 'A', 'S', 'Sueldos a pagar',
               '(500,00) ARS', '275.019,15 ARS', None])
    ws.append([d(4), d(4), 'Primario', 'AS 8', None, 201, '', '', 'sueldos(Anulación) - 200', None, 'A', 'S',
               'Sueldos a pagar', '500,00  ARS', '275.519,15 ARS', None])
    ws.append([d(5), d(5), 'Primario', 'PP 9', None, 300, '', '', 'Pagos efectuados', None, 'A', 'P',
               'BANCO CREDICOOP', '(300,00) ARS', '275.219,15 ARS', None])
    wb.save(path)


def _extracto(path):
    wb = Workbook(); ws = wb.active; ws.title = 'Hoja3'
    ws.append(HDR_E)
    ws.append([datetime(2026, 1, 1), 'SALDO INICIAL', None, None, None, None, None, 1000.0])
    ws.append([20251230, 'Impuesto Ley 25.413 Ali Gral s/Debitos ', None, -2.0, None, None, None, -2.0])
    ws.append([datetime(2026, 1, 2), 'Transf. Inmediata e/Ctas. Dist. Titular 2011-VAR-AMSEL RUBEN', 523449, None,
               274519.15, 5.0, 1872, 274519.15])
    ws.append([20260105, 'Impuesto Ley 25.413 Ali Gral s/Debitos ', None, 200.0, None, 5.0, 'IDCC3', -200.0])
    ws.append([20260105, 'Com. p/Transfs a Ot Banco Inmediatas', 1, 100.0, None, 5.0, 'X', -100.0])
    wb.save(path)


def test_lectura_xlsx_formato_real(tmp_path):
    pm, pe = tmp_path / 'm.xlsx', tmp_path / 'e.xlsx'
    _mayor(pm); _extracto(pe)
    av = []
    m = motor.leer_mayor(str(pm), avisos=av)
    e = motor.leer_extracto(str(pe), avisos=av)
    assert [round(s['importe'], 2) for s in m] == [274519.15, -500.0, 500.0, -300.0]
    assert m.saldo_apertura == 1000.0
    assert m[1]['trans'] == '200'
    assert len(e) == 3                      # el movimiento del 30/12 es anterior al saldo inicial
    assert e[0]['concepto'].startswith('Transf. Inmediata')
    assert e.saldo_inicial == 1000.0 and e.saldo_cierre == round(1000 + 274519.15 - 200 - 100, 2)
    assert e[1]['gasto'] and e[2]['gasto'] == 'Comisión bancaria'


def test_anulacion_por_referencia_y_gastos_agrupados(tmp_path):
    pm, pe = tmp_path / 'm.xlsx', tmp_path / 'e.xlsx'
    _mayor(pm); _extracto(pe)
    m = motor.leer_mayor(str(pm)); e = motor.leer_extracto(str(pe))
    r = motor.conciliar(m, e, e.saldo_cierre, saldos_iniciales=(e.saldo_inicial, m.saldo_apertura))
    niv = {s['ndoc']: r['cruces'][s['idx']]['nivel'] for s in m}
    assert niv['PR 1'] == 'EXACTO'
    assert niv['AS 7'] == 'CANCELACION' and niv['AS 8'] == 'CANCELACION'
    assert niv['PP 9'] == 'GASTOS'          # -300 = ley 25.413 (-200) + comisión (-100)
    assert r['dif_sin_explicar'] == 0
