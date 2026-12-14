import datetime as dt
import tablero, feedback


def test_antiguedad_y_gastos():
    c = dt.date(2026, 11, 26)
    a = tablero.antiguedad([{'fecha': dt.date(2026, 11, 20), 'importe': 5.0}, {'fecha': dt.date(2026, 1, 1), 'importe': 7.0}], c)
    assert a[0]['cantidad'] == 1 and a[3]['importe'] == 7.0
    g = tablero.gastos_por_mes([{'fecha': dt.date(2026, 1, 2), 'gasto': 'IVA', 'importe': -1.0},
                                {'fecha': dt.date(2026, 1, 9), 'gasto': 'IVA', 'importe': -2.0}])
    assert g == [{'mes': '2026-01', 'tipo': 'IVA', 'importe': -3.0}]


def test_deshacer(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, 'FEEDBACK_DIR', str(tmp_path))
    monkeypatch.setattr(feedback, 'FEEDBACK_FILE', str(tmp_path / 'f.jsonl'))
    r = feedback.registrar_correccion('cruce_manual', sap_key='a', bco_key='b')
    feedback.registrar_correccion('sin_cruce_confirmado', sap_key='c')
    assert len(feedback.reglas_desde_feedback()['cruces_manuales']) == 1
    feedback.deshacer(r['timestamp'])
    assert feedback.reglas_desde_feedback()['cruces_manuales'] == []
    assert len(feedback.cargar_feedback()) == 3 and len(feedback.cargar_feedback_activo()) == 1


