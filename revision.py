"""
revision.py — Lógica de la pantalla de revisión de MÚLTIPLES
============================================================
Convierte los casos MÚLTIPLES del motor en filas revisables en tabla (con candidato
sugerido, categoría y antigüedad) y aplica decisiones en lote guardándolas como
feedback. Está separado de la interfaz para poder probarlo.
"""

import re

CATEGORIAS = ['Traspaso entre cuentas propias', 'Sueldos', 'Impuestos / ARCA',
              'Cobro (PR / DP)', 'Pago a proveedor (PP)', 'Otros']

_RE_TRASPASO = re.compile(
    r'^banco\b|entre cuentas|transf e ctas|transf.*(credicoop|galicia|icbc|ciudad|macro|franc[eé]s|santander|bbva)'
    r'|(al|del|a|de) (credicoop|galicia|icbc|ciudad|macro|franc[eé]s|santander|bbva)\b', re.I)
_RE_SUELDOS = re.compile(r'sueldo|haber|aguinaldo|jornal', re.I)
_RE_IMPUESTOS = re.compile(r'arca|afip|sicore|agip|iibb|moratoria|rentas|impuesto|monotributo|aut[oó]nomo|plan\b|facilidades|vep', re.I)


def categoria(s):
    txt = f"{s.get('nombre', '')} {s.get('comentario', '')}"
    if _RE_SUELDOS.search(txt):
        return 'Sueldos'
    if _RE_IMPUESTOS.search(txt):
        return 'Impuestos / ARCA'
    if _RE_TRASPASO.search(txt):
        return 'Traspaso entre cuentas propias'
    if s.get('tipo_doc') in ('PR', 'DP') or s['importe'] > 0:
        return 'Cobro (PR / DP)'
    if s.get('tipo_doc') == 'PP':
        return 'Pago a proveedor (PP)'
    return 'Otros'


def filas_multiples(r, sap_key_fn, bco_key_fn):
    """Una fila por partida SAP en estado MULTIPLES que tenga candidato sugerido."""
    filas = []
    for s in r['mayor']:
        info = r['cruces'].get(s['idx'])
        if not info or info['nivel'] != 'MULTIPLES':
            continue
        e = info.get('bco')
        cands = [c for c in info.get('candidatos', []) if (c['importe'] > 0) == (s['importe'] > 0)]
        filas.append({
            'Categoría': categoria(s),
            'Tipo': s.get('tipo_doc', ''),
            'Nº SAP': s['ndoc'],
            'Fecha': s['fecha'],
            'Mes': f"{s['fecha']:%Y-%m}",
            'Importe': s['importe'],
            'Descripción': (s['nombre'] or s['comentario'])[:45],
            'Candidatos': len(cands),
            'Sugerido (banco)': (f"{e['fecha']:%d/%m} · {e['concepto'][:55]}" if e else ''),
            'Días': info.get('dias', 0) if e else None,
            'Por qué': info.get('motivo', '')[:120],
            '_sidx': s['idx'], '_bidx': e['idx'] if e else None,
            '_sap_key': sap_key_fn(s), '_bco_key': bco_key_fn(e) if e else None,
            '_sap_desc': s['nombre'] or s['comentario'], '_bco_desc': e['concepto'] if e else '',
        })
    return filas


def filtrar(filas, categorias=None, tipos=None, meses=None, texto='', max_dias=None, solo_un_candidato=False):
    out = []
    t = texto.strip().lower()
    for f in filas:
        if categorias and f['Categoría'] not in categorias:
            continue
        if tipos and f['Tipo'] not in tipos:
            continue
        if meses and f['Mes'] not in meses:
            continue
        if t and t not in f"{f['Nº SAP']} {f['Descripción']} {f['Sugerido (banco)']}".lower():
            continue
        if max_dias is not None and (f['Días'] is None or f['Días'] > max_dias):
            continue
        if solo_un_candidato and f['Candidatos'] > 1:
            continue
        out.append(f)
    return out


def aceptar_lote(filas, fb, usuario='', motivo='Aceptado en lote (candidato sugerido)'):
    """Guarda como cruce_manual el candidato sugerido de cada fila. Si dos filas
    comparten el mismo movimiento de banco, solo se acepta la primera (no se
    duplica un movimiento). Devuelve (aceptadas, omitidas)."""
    usados, aceptadas, omitidas = set(), 0, []
    for f in sorted(filas, key=lambda f: (f['Fecha'], f['_sidx'])):
        if f['_bidx'] is None or f['_bidx'] in usados:
            omitidas.append(f)
            continue
        usados.add(f['_bidx'])
        fb.registrar_correccion(tipo='cruce_manual', sap_key=f['_sap_key'], bco_key=f['_bco_key'],
                                sap_desc=f['_sap_desc'], bco_desc=f['_bco_desc'],
                                motivo_operador=motivo, usuario=usuario)
        aceptadas += 1
    return aceptadas, omitidas


def descartar_lote(filas, fb, usuario='', motivo='Sin contraparte (decidido en lote)'):
    for f in filas:
        fb.registrar_correccion(tipo='sin_cruce_confirmado', sap_key=f['_sap_key'], sap_desc=f['_sap_desc'],
                                motivo_operador=motivo, usuario=usuario)
    return len(filas)
