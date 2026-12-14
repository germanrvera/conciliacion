import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motor  # noqa: E402
from tests.datos_sinteticos import escribir  # noqa: E402


def _correr(tmp_path, **kw):
    pm, pb, saldo_sap, saldo_bco = escribir(tmp_path, **kw)
    av = []
    mayor = motor.leer_mayor(str(pm), avisos=av)
    extracto = motor.leer_extracto(str(pb), avisos=av)
    r = motor.conciliar(mayor, extracto, saldo_bco)
    por_doc = {}
    for s in mayor:
        info = r['cruces'].get(s['idx'])
        por_doc.setdefault(s['ndoc'], []).append(info['nivel'] if info else 'SIN_CRUCE')
    return r, por_doc, av, saldo_sap


def test_lectura(tmp_path):
    r, _, av, saldo_sap = _correr(tmp_path)
    assert len(r['mayor']) == 20
    assert len(r['extracto']) == 18
    assert r['SALDO_SAP'] == saldo_sap
    assert any('por encabezado' in a for a in av)


def test_cuadro_cierra_en_cero(tmp_path):
    r, *_ = _correr(tmp_path)
    assert r['dif'] == 0


def test_cruces_esperados(tmp_path):
    r, d, *_ = _correr(tmp_path)
    assert d['PR 7001'] == ['EXACTO']
    assert d['PP 5001'] == ['EXACTO']
    assert d['DP 300'] == ['DP']
    assert d['PP 5002'] == ['CANCELACION', 'CANCELACION']
    assert sorted(d['AS 100']) == ['REVERSION', 'REVERSION']
    assert sorted(d['AS 99']) == ['EXACTO', 'EXACTO']
    assert {x for n in ('PP 5010', 'PP 5011', 'PP 5012') for x in d[n]} == {'MULTI_SAP'}
    assert d['PP 5020'] == ['GASTOS']


def test_no_adivina_ambiguos(tmp_path):
    r, d, *_ = _correr(tmp_path)
    assert d['PR 7002'] == ['MULTIPLES'] and d['PR 7003'] == ['MULTIPLES']


def test_asignacion_global_por_nombre(tmp_path):
    r, *_ = _correr(tmp_path)
    for s in r['mayor']:
        if s['ndoc'] in ('PR 7010', 'PR 7011'):
            info = r['cruces'][s['idx']]
            assert info['nivel'] == 'EXACTO'
            assert s['nombre'].split()[0] in info['bco']['concepto']


def test_pendientes_con_causa(tmp_path):
    r, d, *_ = _correr(tmp_path)
    assert d['PR 7020'] == ['SIN_CRUCE'] and d['PP 5030'] == ['SIN_CRUCE'] and d['PR 7030'] == ['SIN_CRUCE']
    causas = {s['ndoc']: r['causas_sap'][s['idx']] for s in r['pend_sap_cuadro']}
    assert 'tránsito' in causas['PR 7020']
    assert 'vencimiento' in causas['PP 5030']
    assert 'fuera de la tolerancia' in causas['PR 7030']
    cb = [r['causas_bco'][e['idx']] for e in r['pend_bco_cuadro']]
    assert any('CUIT 30799999998' in c for c in cb)
    assert all(c for c in cb)


def test_trazabilidad_ids(tmp_path):
    r, *_ = _correr(tmp_path)
    for s in r['mayor']:
        info = r['cruces'].get(s['idx'])
        if info and info.get('bco') and info['nivel'] not in motor.NIVELES_PENDIENTES:
            assert info['id'].startswith('C')
            lista = info.get('bco_list') or [info['bco']]
            assert all(r['id_por_bco'][e['idx']] == info['id'] for e in lista)


def test_repetible_e_independiente_del_orden(tmp_path):
    pm, pb, _, saldo_bco = escribir(tmp_path)
    m1, e1 = motor.leer_mayor(str(pm)), motor.leer_extracto(str(pb))

    def firma(m, e):
        r = motor.conciliar(m, e, saldo_bco)
        return sorted((motor.sap_key(s), r['cruces'][s['idx']]['nivel'],
                       motor.bco_key(r['cruces'][s['idx']]['bco']) if r['cruces'][s['idx']].get('bco') else '')
                      for s in m if s['idx'] in r['cruces'])
    base = firma(m1, e1)
    for seed in range(5):
        m2, e2 = list(m1), list(e1)
        random.Random(seed).shuffle(m2)
        random.Random(seed + 100).shuffle(e2)
        # el saldo SAP se toma de la última fila: lo fijamos reordenando con la última al final
        m2.remove(m1[-1]); m2.append(m1[-1])
        assert firma(m2, e2) == base


def test_extracto_fechas_mes_dia(tmp_path):
    r, d, av, _ = _correr(tmp_path, formato_fecha_bco='mdy')
    assert any('mes/día' in a for a in av)
    assert r['dif'] == 0
    assert d['PR 7001'] == ['EXACTO']


def test_cruce_incorrecto_no_se_repite(tmp_path):
    pm, pb, _, saldo_bco = escribir(tmp_path)
    m, e = motor.leer_mayor(str(pm)), motor.leer_extracto(str(pb))
    r = motor.conciliar(m, e, saldo_bco)
    s = next(x for x in m if x['ndoc'] == 'PR 7001')
    bk = motor.bco_key(r['cruces'][s['idx']]['bco'])
    r2 = motor.conciliar(m, e, saldo_bco, feedback_reglas={'pares_bloqueados': [
        {'sap_key': motor.sap_key(s), 'bco_key': bk}]})
    assert s['idx'] not in r2['cruces']
    assert r2['dif'] == 0


def test_parse_num():
    assert motor.parse_num('1.234,56') == 1234.56
    assert motor.parse_num('-1.234.567,00') == -1234567.0
    assert motor.parse_num('1,234.56') == 1234.56
    assert motor.parse_num('(500,00)') == -500.0
    assert motor.parse_num('') == 0.0


def test_excel_trazable(tmp_path):
    import excel_export
    from openpyxl import load_workbook
    r, *_ = _correr(tmp_path)
    out = tmp_path / 'out.xlsx'
    excel_export.generar_excel(r, out_path=str(out))
    wb = load_workbook(out)
    assert wb.sheetnames == ['RESUMEN', 'PENDIENTES', 'CRUCES', 'REVERSIONES', 'GASTOS BANCARIOS', 'MAYOR', 'EXTRACTO']
    ids_cruces = {row[9] for row in wb['CRUCES'].iter_rows(min_row=3, values_only=True) if row[9]}
    ids_extracto = {row[5] for row in wb['EXTRACTO'].iter_rows(min_row=3, values_only=True) if row[5]}
    assert ids_cruces and ids_cruces == ids_extracto
    causas = [row[4] for row in wb['PENDIENTES'].iter_rows(min_row=3, values_only=True) if row[4]]
    assert any('tránsito' in str(c) for c in causas)
