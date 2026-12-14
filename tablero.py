"""Tablero de control del período y muestreo de cruces (lógica pura, sin Streamlit)."""
import random
from collections import defaultdict

BUCKETS = [('0-30 días', 0, 30), ('31-60 días', 31, 60), ('61-90 días', 61, 90), ('más de 90 días', 91, 10**6)]


def antiguedad(partidas, corte):
    """Agrupa partidas pendientes por antigüedad respecto de la fecha de corte."""
    out = []
    for nombre, lo, hi in BUCKETS:
        sel = [p for p in partidas if lo <= max((corte - p['fecha']).days, 0) <= hi]
        out.append({'rango': nombre, 'cantidad': len(sel), 'importe': round(sum(p['importe'] for p in sel), 2)})
    return out


def gastos_por_mes(gastos_nc):
    """Gastos bancarios sin contabilizar por mes y tipo."""
    d = defaultdict(lambda: defaultdict(float))
    for g in gastos_nc:
        d[f"{g['fecha']:%Y-%m}"][g.get('gasto') or 'Otros'] += g['importe']
    return [{'mes': m, 'tipo': t, 'importe': round(v, 2)} for m in sorted(d) for t, v in sorted(d[m].items())]


def muestra_fecha(r, n=20, semilla=1):
    """Muestra reproducible de cruces de nivel FECHA (importe igual, fecha distinta) para control por muestreo."""
    sap_por_idx = {s['idx']: s for s in r['mayor']}
    filas = []
    for idx, info in r['cruces'].items():
        if info['nivel'] != 'FECHA' or not info.get('bco'):
            continue
        s = sap_por_idx.get(idx)
        if not s:
            continue
        filas.append({'id': info.get('id', ''), 'sap_key': r['sap_key_fn'](s), 'bco_key': r['bco_key_fn'](info['bco']),
                      'sap_fecha': s['fecha'], 'bco_fecha': info['bco']['fecha'], 'dias': info.get('dias'),
                      'importe': s['importe'], 'sap': s.get('nombre') or s.get('comentario') or '',
                      'banco': info['bco']['concepto'], 'sap_desc': s.get('nombre') or s.get('comentario') or '',
                      'bco_desc': info['bco']['concepto']})
    filas.sort(key=lambda f: f['id'])
    random.Random(semilla).shuffle(filas)
    return filas[:n], len(filas)
