from datetime import date
import motor, previa


def _l(fechas, **kw):
    l = motor.ListaConSaldo([{'fecha': f, 'importe': 1.0} for f in fechas])
    for k, v in kw.items():
        setattr(l, k, v)
    return l


def test_ok_y_corte():
    r = previa.resumen_lectura(_l([date(2026,1,2), date(2026,1,31)], saldo_apertura=100.0),
                               _l([date(2026,1,1), date(2026,1,25)], saldo_inicial=100.0))
    assert not r['errores'] and r['corte'] == date(2026,1,25)
    assert any('más lejos' in a for a in r['alertas'])


def test_sin_superposicion_y_vacios():
    r = previa.resumen_lectura(_l([date(2026,1,2)]), _l([date(2026,5,1)]))
    assert r['errores'] and r['corte'] is None
    assert previa.resumen_lectura(_l([]), _l([date(2026,5,1)]))['errores']


def test_saldos_iniciales_distintos():
    r = previa.resumen_lectura(_l([date(2026,1,2)], saldo_apertura=10.0), _l([date(2026,1,2)], saldo_inicial=12.0))
    assert any('saldos iniciales' in a for a in r['alertas'])


def test_plan_cierre():
    pc = previa.plan_cierre({'sin_sap': [{'importe': 5.0}], 'sin_bco': [], 'niveles': {'MULTIPLES': 2, 'DP_MULTIPLES': 1},
                             'dif_sin_explicar': 0.01})
    assert pc['sap_pend'] == 1 and pc['multiples'] == 3 and pc['cuadra']
