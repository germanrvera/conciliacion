import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import feedback as fb  # noqa: E402
import motor  # noqa: E402
import revision as rv  # noqa: E402
from tests.datos_sinteticos import escribir  # noqa: E402


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, 'FEEDBACK_DIR', str(tmp_path / 'fb'))
    monkeypatch.setattr(fb, 'FEEDBACK_FILE', str(tmp_path / 'fb' / 'f.jsonl'))
    pm, pb, _, saldo_bco = escribir(tmp_path)
    m, e = motor.leer_mayor(str(pm)), motor.leer_extracto(str(pb))
    return m, e, saldo_bco


def test_categorias():
    s = lambda **k: {'nombre': '', 'comentario': '', 'tipo_doc': 'PP', 'importe': -1.0, **k}
    assert rv.categoria(s(nombre='Banco Galicia', comentario='transf del credicoop al galicia', tipo_doc='AS')) \
        == 'Traspaso entre cuentas propias'
    assert rv.categoria(s(comentario='sueldos abril', tipo_doc='AS')) == 'Sueldos'
    assert rv.categoria(s(nombre='Mis Facilidades Impositivas', tipo_doc='AS')) == 'Impuestos / ARCA'
    assert rv.categoria(s(tipo_doc='PR', importe=5.0)) == 'Cobro (PR / DP)'
    assert rv.categoria(s(nombre='PROVEEDOR SA')) == 'Pago a proveedor (PP)'


def test_aceptar_lote_aplica_y_cuadra(tmp_path, monkeypatch):
    m, e, saldo = _setup(tmp_path, monkeypatch)
    r = motor.conciliar(m, e, saldo)
    filas = rv.filas_multiples(r, r['sap_key_fn'], r['bco_key_fn'])
    assert {f['Nº SAP'] for f in filas} == {'PR 7002', 'PR 7003'}
    ok, omitidas = rv.aceptar_lote(filas, fb, 'tester')
    assert ok == 1 and len(omitidas) == 1        # los dos comparten el mismo movimiento sugerido
    r2 = motor.conciliar(m, e, saldo, feedback_reglas=fb.reglas_desde_feedback())
    assert r2['niveles'].get('MANUAL') == 1
    assert r2['dif'] == 0


def test_filtrar_y_descartar(tmp_path, monkeypatch):
    m, e, saldo = _setup(tmp_path, monkeypatch)
    r = motor.conciliar(m, e, saldo)
    filas = rv.filas_multiples(r, r['sap_key_fn'], r['bco_key_fn'])
    assert len(rv.filtrar(filas, categorias=['Sueldos'])) == 0
    assert len(rv.filtrar(filas, texto='cliente uno')) == 1
    assert rv.descartar_lote(rv.filtrar(filas, texto='cliente uno'), fb, 'tester') == 1
    r2 = motor.conciliar(m, e, saldo, feedback_reglas=fb.reglas_desde_feedback())
    assert r2['niveles'].get('SIN_CRUCE_CONFIRMADO') == 1 and r2['dif'] == 0
