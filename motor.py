"""
motor.py — Motor de conciliación bancaria (SAP Business One vs extracto)
========================================================================
Lógica consolidada:
- Lectura robusta: encabezados por nombre, encoding y formato de fecha
  detectados automáticamente, perfiles por banco.
- Cancelaciones contables (pares +/- que suman $0)
- Reversiones AS (asientos duplicados el mismo día)
- DP 1-a-varios (depósitos que cruzan con varias acreditaciones banco),
  solo si la combinación es ÚNICA
- Cruce 1-a-1 con asignación GLOBAL (mejor par primero) y detección de
  ambigüedad en ambos lados -> MULTIPLES en vez de adivinar
- Multi-SAP-a-1-banco (varias partidas del mismo proveedor suman 1 movimiento)
- Gastos bancarios agrupados contra el asiento de gastos de SAP
- Causa probable para cada partida pendiente
- ID de cruce que vincula cada partida SAP con su(s) línea(s) banco

Principio rector: cero cruces falsos. Ante la duda, el motor NO cruza y
deja la partida como MULTIPLES con el candidato sugerido.

El motor es Python puro y determinístico: los mismos archivos producen
siempre el mismo resultado.
"""

import csv
import re
import unicodedata
from datetime import date, datetime
from collections import defaultdict, Counter
from itertools import combinations


TOL_IMPORTE = 0.01        # tolerancia de importe para cruces automáticos
UMBRAL_AMBIGUEDAD = 0.88  # competidor con puntaje >= 88% del mejor => ambiguo

# Niveles que NO son cruce con banco y deben quedar en el cuadro como pendientes
NIVELES_PENDIENTES = ('MULTIPLES', 'DP_MULTIPLES', 'REVERSION', 'SIN_CRUCE_CONFIRMADO')


# ══════════════════════════════════════════════════════════════════════
# PARSERS BÁSICOS
# ══════════════════════════════════════════════════════════════════════
def parse_num(s):
    """Convierte importes en formato AR ('1.234,56'), US ('1,234.56') o simple."""
    if s is None:
        return 0.0
    s = str(s).strip().replace(' ', '').replace('$', '').replace('\xa0', '')
    if s in ('', '-', 'None', 'nan'):
        return 0.0
    neg = False
    if s.startswith('(') and s.endswith(')'):
        neg, s = True, s[1:-1]
    if s.endswith('-'):
        neg, s = True, s[:-1]
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'):      # 1.234,56
            s = s.replace('.', '').replace(',', '.')
        else:                                # 1,234.56
            s = s.replace(',', '')
    elif ',' in s:
        s = s.replace(',', '.')              # 1234,56
    elif s.count('.') > 1:
        s = s.replace('.', '')               # 1.234.567
    elif '.' in s and len(s.split('.')[1]) == 3 and len(s.split('.')[0].lstrip('-')) <= 3:
        s = s.replace('.', '')               # 1.234 (miles AR sin decimales)
    try:
        v = float(s)
    except ValueError:
        return 0.0
    return -v if neg else v


def _norm(txt):
    """Normaliza encabezados: minúsculas, sin acentos, solo alfanumérico."""
    t = unicodedata.normalize('NFKD', str(txt)).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]', '', t.lower())


def detectar_formato_fechas(textos):
    """Devuelve 'dmy', 'mdy' o 'ambiguo' para fechas con barras."""
    a_gt12 = b_gt12 = False
    for t in textos:
        m = re.match(r'^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})', str(t))
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        a_gt12 |= a > 12
        b_gt12 |= b > 12
    if a_gt12 and not b_gt12:
        return 'dmy'
    if b_gt12 and not a_gt12:
        return 'mdy'
    return 'ambiguo'


def parse_fecha(s, formato='dmy'):
    s = str(s).strip()
    if not s:
        return None
    s = s.split(' ')[0]  # descarta hora
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            return None
    m = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})$', s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r'^(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})$', s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        d, mth = (b, a) if formato == 'mdy' else (a, b)
        try:
            return date(y, mth, d)
        except ValueError:
            return None
    return None


# Compatibilidad con código existente
def parse_fecha_sap(s):
    return parse_fecha(s, 'dmy')


def parse_fecha_bco(s):
    return parse_fecha(s, 'dmy')


def _leer_texto(src):
    """Lee path o file-like y decodifica probando utf-8-sig, cp1252, latin-1."""
    if hasattr(src, 'read'):
        content = src.read()
        if hasattr(src, 'seek'):
            try:
                src.seek(0)
            except Exception:
                pass
    else:
        with open(src, 'rb') as f:
            content = f.read()
    if isinstance(content, str):
        return content, 'str'
    if content[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return content.decode('utf-16'), 'utf-16'
    for enc in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            return content.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return content.decode('latin-1', errors='replace'), 'latin-1'


def _filas_csv(texto):
    lineas = [l for l in texto.splitlines()]
    muestra = '\n'.join(lineas[:20])
    sep = max([';', ',', '\t', '|'], key=lambda c: muestra.count(c))
    return list(csv.reader(lineas, delimiter=sep)), sep


def _buscar_col(headers, patrones, excluir=(), usados=()):
    """Primer índice cuyo encabezado normalizado contiene algún patrón."""
    for pat in patrones:
        for i, h in enumerate(headers):
            if i in usados or not h:
                continue
            if any(x in h for x in excluir):
                continue
            if pat.startswith('='):
                if h == pat[1:]:
                    return i
            elif pat in h:
                return i
    return None


def _fila_encabezado(filas, requeridos, max_filas=25):
    for i, f in enumerate(filas[:max_filas]):
        hs = [_norm(c) for c in f]
        if all(any(any(p in h for p in grupo) for h in hs) for grupo in requeridos):
            return i, hs
    return None, None


# ══════════════════════════════════════════════════════════════════════
# PERFILES DE BANCO
# ══════════════════════════════════════════════════════════════════════
GASTOS_COMUNES = [
    (r'iva.*(ali adic|alicuota|comis|percep|rg)|percep.*iva|^iva\b|i\.v\.a', 'IVA bancario'),
    (r'sircreb|ingresos brutos|\biibb\b|percepcion.*brutos|perc\.? ?iibb', 'IIBB/SIRCREB'),
    (r'ley 25\.?413|impuesto ley 25|imp\.? ?(s/|sobre )?(deb|cred)|impuesto.*(debitos|creditos)'
     r'|ali gral s/(debitos|creditos)|imp\.? ?deb\.? ?cred', 'Imp.Ley25.413'),
    (r'(echq|echeq).*comis|comision|com\.? (mant|transf|cheq|serv)', 'Comisión bancaria'),
    (r'mantenimiento|mant\.? ?(de )?cta|cargo (por )?servicio|paquete', 'Mantenimiento de cuenta'),
    (r'^debito gestion de documentos', 'Gtos gestión docs'),
    (r'interes(es)? (deudor|por descubierto|sobregiro|acuerdo)|intereses s/saldo deudor', 'Intereses'),
]

PERFILES_BANCO = {
    'Credicoop': {
        'gastos': GASTOS_COMUNES,
        # layout legacy por posición si no hay encabezado reconocible
        'legacy': {'fecha': 0, 'concepto': 1, 'debito': 3, 'credito': 4,
                   'saldo': 5, 'info': 6, 'importe': 7},
        'validado': True,
    },
    'ICBC': {'gastos': GASTOS_COMUNES, 'legacy': None, 'validado': False},
    'Galicia': {'gastos': GASTOS_COMUNES, 'legacy': None, 'validado': False},
    'Genérico': {'gastos': GASTOS_COMUNES, 'legacy': None, 'validado': False},
}

_PERFIL_ACTIVO = {'gastos': GASTOS_COMUNES}


def es_gasto(concepto, perfil=None):
    c = str(concepto).lower()
    # Las transferencias/cheques nunca son gasto aunque mencionen "comisión"
    if re.search(r'transf|echq rec|deposito|acreditac', c) and not re.search(r'comis|iva|imp', c):
        return None
    patrones = (perfil or _PERFIL_ACTIVO)['gastos']
    for pat, tipo in patrones:
        if re.search(pat, c):
            return tipo
    return None


def tolerancia(concepto):
    """Tolerancia de días según el tipo de concepto bancario.

    Muchos cobros (PR) son cheques diferidos: se registran en SAP al recibirlos
    y el banco los acredita al vencimiento. Por eso los conceptos de
    acreditación de valores tienen tolerancias amplias.
    """
    c = concepto.lower()
    if re.search(r'debito.*(automatico|directo)', c): return 90
    if re.search(r'transf.*igual.*(tit|titular)', c): return 90
    if re.search(r'echeq|echq', c): return 180
    if re.search(r'debito.?credito.automatico', c): return 90
    if re.search(r'deposito por caja', c): return 180
    if re.search(r'acreditacion de valores.*camara', c): return 180
    if re.search(r'(pago|debito).*cheque|cheque.*(camara|clearing|pagado|compensac)', c): return 90
    if re.search(r'credito inmediato.*debin|debin', c): return 30
    if re.search(r'pago de obligaciones.*arca|\bvep\b|afip|arca', c): return 30
    if re.search(r'gestion de documentos diferidos', c): return 10
    if re.search(r'transf.*interbanking|interbanking', c): return 90
    if re.search(r'transf.*inmediata.*dist.*tit', c): return 5
    if re.search(r'transfer.*e/cuenta|transf.*e/cta.*dist', c): return 45
    return 3


def extraer_cuit(texto):
    m = re.search(r'\b(\d{2}-?\d{8}-?\d)\b', str(texto))
    return m.group(1).replace('-', '') if m else None


def sim_palabras(a, b):
    wa = set(re.findall(r'[a-z0-9]{3,}', a.lower()))
    wb = set(re.findall(r'[a-z0-9]{3,}', b.lower()))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / max(len(wa), len(wb))


_STOP_NGRAM = {'sociedadanonima', 'srl', 'sa', 'sas'}


def sim_ngrams_recall(a, b, n=4):
    """Recall de 4-gramas del nombre SAP dentro del texto banco. Robusto ante
    abreviaturas ('MURESCO S.A.' vs 'MURESCO SOCIEDAD ANONIMA')."""
    na = re.sub(r'[^a-z0-9]', '', a.lower())
    nb = re.sub(r'[^a-z0-9]', '', b.lower())
    if len(na) < n or len(nb) < n:
        return 0.0
    ga = set(na[i:i + n] for i in range(len(na) - n + 1))
    gb = set(nb[i:i + n] for i in range(len(nb) - n + 1))
    if not ga:
        return 0.0
    return len(ga & gb) / len(ga)


def es_redondo(importe):
    """Importe sin decimales significativos (termina en ,00)."""
    try:
        v = abs(float(importe))
        return v >= 1000 and round(v % 1, 2) == 0.0
    except (TypeError, ValueError):
        return False


def es_hab(concepto):
    return bool(re.search(r'-hab-|pago de haberes|haberes', concepto.lower()))


def _num_doc(ndoc):
    m = re.search(r'(\d+)', str(ndoc))
    return int(m.group(1)) if m else 0


# ══════════════════════════════════════════════════════════════════════
# LECTURA DE ARCHIVOS
# ══════════════════════════════════════════════════════════════════════
def leer_mayor(file_bytes_or_path, encoding=None, avisos=None):
    """Lee el Mayor exportado de SAP B1. Detecta columnas por encabezado;
    si no las encuentra, usa el layout por posición conocido."""
    avisos = avisos if avisos is not None else []
    texto, enc = _leer_texto(file_bytes_or_path)
    filas, sep = _filas_csv(texto)

    hi, hs = _fila_encabezado(filas, [('fecha',), ('cargoabono', 'debe', 'importe', 'debito', 'saldo')])
    cols = None
    if hi is not None:
        c = {}
        c['fecha'] = _buscar_col(hs, ['fechadecontabilizacion', 'fechacontabilizacion', 'fechacontable',
                                      '=fecha', 'fecha'], excluir=('venc', 'doc'))
        c['fecha_vcto'] = _buscar_col(hs, ['vencimiento', 'venc'])
        c['tipo'] = _buscar_col(hs, ['=origen', '=tipo', 'tipodedocumento', 'tipodoc', 'clasedoc'])
        c['nro'] = _buscar_col(hs, ['nodedocumento', 'nodocumento', 'nodoc', 'ndoc', 'nrodoc', 'numerodoc',
                                    'numerodedoc', 'nodeorigen', 'noorigen', 'nroorigen', 'numerodeorigen',
                                    'origenno', 'numerotransaccion', 'notransaccion', 'transaccion'],
                               usados={c['tipo']})
        c['folio'] = _buscar_col(hs, ['folio'])
        c['comentario'] = _buscar_col(hs, ['coment', 'detalle', 'glosa', 'memo', 'referencia'])
        c['nombre'] = _buscar_col(hs, ['nombrecuentacontrapartida', 'nombredecuentadecontrapartida',
                                       'nombredecontrapartida', 'nombrecontrapartida', 'nombresocio',
                                       'razonsocial', 'nombre'])
        c['importe'] = _buscar_col(hs, ['cargoabono', 'importe', 'monto'], excluir=('saldo',))
        c['debe'] = _buscar_col(hs, ['=debe', '=debito', 'debeml', 'debitoml', '=cargo', 'cargoml'])
        c['haber'] = _buscar_col(hs, ['=haber', '=credito', 'haberml', 'creditoml', '=abono', 'abonoml'])
        c['saldo'] = _buscar_col(hs, ['saldoacumulado', 'saldo'])
        if c['fecha'] is not None and (c['importe'] is not None or (c['debe'] is not None and c['haber'] is not None)):
            cols = c
        else:
            avisos.append('MAYOR: encabezado encontrado pero sin columnas de fecha/importe reconocibles; '
                          'se usa el layout por posición.')

    datos = filas[hi + 1:] if cols else filas[1:]
    fcol = cols['fecha'] if cols else 0
    formato = detectar_formato_fechas(f[fcol] for f in datos if len(f) > fcol)
    if formato == 'ambiguo':
        formato = 'dmy'
    elif formato == 'mdy':
        avisos.append('MAYOR: las fechas vienen en formato mes/día/año (archivo guardado desde Excel '
                      'con configuración de EE.UU.); se interpretaron así.')

    def g(f, k):
        i = cols.get(k) if cols else None
        return f[i].strip() if i is not None and i < len(f) else ''

    mayor, descartadas = [], 0
    base = (hi + 1) if cols else 1
    for j, f in enumerate(datos):
        i = base + j
        if all(x.strip() == '' for x in f):
            continue
        if cols:
            fecha = parse_fecha(g(f, 'fecha'), formato)
            fecha_vcto = parse_fecha(g(f, 'fecha_vcto'), formato) if cols.get('fecha_vcto') is not None else None
            if cols.get('importe') is not None:
                imp = parse_num(g(f, 'importe'))
            else:
                imp = parse_num(g(f, 'debe')) - parse_num(g(f, 'haber'))
            saldo = parse_num(g(f, 'saldo'))
            comentario, nombre = g(f, 'comentario'), g(f, 'nombre')
            tipo_col, nro_col = g(f, 'tipo'), g(f, 'nro')
            folio = g(f, 'folio')
        else:
            # Layout por posición (export SAP de 20 columnas / reducido)
            fecha = parse_fecha(f[0], formato) if f else None
            fecha_vcto = parse_fecha(f[1], formato) if len(f) > 1 else None
            if len(f) >= 15:
                imp, saldo = parse_num(f[13]), parse_num(f[14])
                comentario, nombre = f[8].strip(), f[12].strip()
            else:
                imp = parse_num(f[9]) if len(f) > 9 else 0
                saldo = parse_num(f[10]) if len(f) > 10 else 0
                comentario = f[6].strip() if len(f) > 6 else ''
                nombre = f[8].strip() if len(f) > 8 else ''
            tipo_col, nro_col = '', (f[3].strip() if len(f) > 3 else '')
            folio = f[4].strip() if len(f) > 4 else ''
        if not fecha:
            if imp:
                descartadas += 1
            continue
        if imp == 0:
            continue
        if fecha_vcto == fecha:
            fecha_vcto = None
        # Nº doc: si el número ya trae prefijo (PR 123) se usa; si no, se combina con el tipo
        m_pref = re.match(r'^([A-Z]{2,3})\b', nro_col)
        if m_pref:
            nro_doc, tipo_doc = nro_col, m_pref.group(1)
        else:
            tipo_doc = tipo_col.strip()
            nro_doc = f"{tipo_doc} {nro_col}".strip()
        mayor.append({
            'idx': i, 'fecha': fecha, 'fecha_vcto': fecha_vcto,
            'ndoc': nro_doc, 'nro_doc': nro_doc, 'tipo_doc': tipo_doc,
            'folio': folio, 'comentario': comentario, 'nombre': nombre,
            'importe': round(imp, 2), 'saldo': saldo,
        })
    if descartadas:
        avisos.append(f'MAYOR: {descartadas} filas con importe se descartaron por fecha ilegible.')
    if mayor:
        avisos.append(f"MAYOR: {len(mayor)} movimientos leídos ({enc}, columnas "
                      f"{'por encabezado' if cols else 'por posición'}), del "
                      f"{min(s['fecha'] for s in mayor):%d/%m/%Y} al {max(s['fecha'] for s in mayor):%d/%m/%Y}.")
    else:
        avisos.append('MAYOR: no se leyó ningún movimiento. Verificá que subiste el export del Mayor de SAP.')
    return mayor


def leer_extracto(file_bytes_or_path, encoding=None, banco='Credicoop', avisos=None):
    """Lee el extracto bancario. Detecta columnas por encabezado (sirve para
    cualquier banco); si no hay encabezado usa el layout del perfil."""
    avisos = avisos if avisos is not None else []
    perfil = PERFILES_BANCO.get(banco, PERFILES_BANCO['Genérico'])
    texto, enc = _leer_texto(file_bytes_or_path)
    filas, sep = _filas_csv(texto)

    hi, hs = _fila_encabezado(filas, [('fecha',), ('debito', 'credito', 'importe', 'monto', 'debe', 'haber')])
    cols = None
    if hi is not None:
        c = {}
        c['fecha'] = _buscar_col(hs, ['=fecha', 'fechamov', 'fechaoperacion', 'fechadeoperacion', 'fecha'],
                                 excluir=('valor',))
        if c['fecha'] is None:
            c['fecha'] = _buscar_col(hs, ['fecha'])
        c['concepto'] = _buscar_col(hs, ['=concepto', '=descripcion', 'descripcion', 'concepto', 'detalle',
                                         'leyenda', 'movimiento'])
        c['debito'] = _buscar_col(hs, ['debito', '=debe', 'egreso'])
        c['credito'] = _buscar_col(hs, ['credito', '=haber', 'ingreso'])
        c['importe'] = _buscar_col(hs, ['importe', 'monto'], excluir=('saldo',))
        c['saldo'] = _buscar_col(hs, ['saldo'])
        usados = {v for v in c.values() if v is not None}
        info_cols = [i for i, h in enumerate(hs)
                     if i not in usados and h and re.search(
                         r'info|complement|referencia|observ|leyenda|causal|comprobante|concepto|'
                         r'descripcion|detalle|grupo|origen', h)]
        c['info'] = info_cols
        if c['fecha'] is not None and (c['importe'] is not None or c['debito'] is not None or c['credito'] is not None):
            cols = c
    if cols is None and perfil.get('legacy'):
        cols = dict(perfil['legacy'])
        cols['info'] = [cols['info']]
        hi = -1
    if cols is None:
        avisos.append(f'EXTRACTO: no se reconocieron las columnas del archivo de {banco}. '
                      'Pasá un extracto de muestra para configurar este banco.')
        return []
    if not perfil.get('validado'):
        avisos.append(f'EXTRACTO: el formato de {banco} se leyó por encabezados genéricos; '
                      'validá los primeros resultados.')

    datos = filas[hi + 1:]
    fcol = cols['fecha']
    formato = detectar_formato_fechas(f[fcol] for f in datos if len(f) > fcol)
    if formato == 'mdy':
        avisos.append('EXTRACTO: fechas con barras en formato mes/día/año (archivo guardado desde Excel); '
                      'se interpretaron así. Lo ideal es subir el CSV tal cual lo baja el banco.')
    elif formato == 'ambiguo':
        formato = 'dmy'

    def g(f, k):
        i = cols.get(k)
        return f[i].strip() if i is not None and i < len(f) else ''

    extracto, descartadas = [], 0
    for j, f in enumerate(datos):
        i = hi + 1 + j
        if all(x.strip() == '' for x in f):
            continue
        fecha = parse_fecha(g(f, 'fecha'), formato)
        conc = g(f, 'concepto')
        debito = abs(parse_num(g(f, 'debito')))
        credito = abs(parse_num(g(f, 'credito')))
        imp_txt = g(f, 'importe')
        imp = parse_num(imp_txt) if imp_txt else round(credito - debito, 2)
        if not fecha:
            if imp or debito or credito:
                descartadas += 1
            continue
        if 'SALDO INICIAL' in conc.upper() or 'SALDO ANTERIOR' in conc.upper():
            continue
        if imp == 0 and debito == 0 and credito == 0:
            continue
        info = ' | '.join(f[k].strip() for k in cols.get('info', [])
                          if k is not None and k < len(f) and f[k].strip())
        extracto.append({
            'idx': i, 'fecha': fecha, 'concepto': conc, 'info': info,
            'debito': debito, 'credito': credito, 'saldo': parse_num(g(f, 'saldo')),
            'importe': round(imp, 2), 'gasto': es_gasto(conc, perfil),
        })
    if descartadas:
        avisos.append(f'EXTRACTO: {descartadas} filas con importe se descartaron por fecha ilegible.')
    if extracto:
        avisos.append(f"EXTRACTO: {len(extracto)} movimientos leídos ({enc}), del "
                      f"{min(e['fecha'] for e in extracto):%d/%m/%Y} al {max(e['fecha'] for e in extracto):%d/%m/%Y}.")
    else:
        avisos.append('EXTRACTO: no se leyó ningún movimiento. Verificá que subiste el extracto del banco.')
    return extracto


def diagnostico_dp(mayor, extracto):
    """Texto de diagnóstico para entender por qué DP = 0."""
    dp_sap = [s for s in mayor if s['nro_doc'].startswith('DP')]
    acred_bco = [e for e in extracto if not e['gasto'] and e['importe'] > 0 and _PAT_ACRED.search(e['concepto'])]
    lines = [f"SAP total rows: {len(mayor)}", f"SAP DP rows: {len(dp_sap)}",
             f"Banco acreditaciones ECHQ/GDD: {len(acred_bco)}"]
    if not dp_sap:
        lines.append(f"Muestra ndoc SAP (primeros 30): {sorted({s['ndoc'] for s in mayor[:30]})}")
    for s in dp_sap[:5]:
        lines.append(f"  SAP DP: ndoc={s['ndoc']} fecha={s['fecha']} importe={s['importe']:,.2f}")
    if not acred_bco:
        lines.append("Conceptos banco (acreditaciones, muestra): "
                     f"{sorted({e['concepto'] for e in extracto if not e['gasto'] and e['importe'] > 0})[:20]}")
    for e in acred_bco[:5]:
        lines.append(f"  BCO acred: fecha={e['fecha']} importe={e['importe']:,.2f} concepto={e['concepto'][:50]}")
    return "\n".join(lines)


_PAT_ACRED = re.compile(
    r'echq|echeq|acreditac.*valores|gestion de documentos diferidos|deposito por caja|deposito de cheque'
    r'|dep\.? cheq|deposito',
    re.IGNORECASE)


# ══════════════════════════════════════════════════════════════════════
# CAUSA PROBABLE
# ══════════════════════════════════════════════════════════════════════
def _causa_sap(s, info, ctx):
    nivel = info['nivel'] if info else None
    pref = f"[Arrastrada de {s.get('periodo_origen')}] " if s.get('periodo_origen') else ''
    if nivel == 'MULTIPLES' or nivel == 'DP_MULTIPLES':
        return pref + 'Varios movimientos banco posibles: elegir el correcto en Corregir.'
    if nivel == 'REVERSION':
        return pref + 'Asiento duplicado en SAP (mismos importes, mismo día): verificar y revertir.'
    if nivel == 'SIN_CRUCE_CONFIRMADO':
        return pref + 'Confirmado sin contraparte por el equipo: ' + info.get('motivo', '')
    imp = round(s['importe'], 2)
    mismos = ctx['bco_por_imp_abs'].get(abs(imp), [])
    opuesto = [e for e in mismos if (e['importe'] > 0) != (imp > 0)]
    igual = [e for e in mismos if (e['importe'] > 0) == (imp > 0)]
    if igual:
        e = min(igual, key=lambda e: abs((e['fecha'] - s['fecha']).days))
        dias = abs((e['fecha'] - s['fecha']).days)
        estado = 'ya cruzado con otra partida' if e['idx'] in ctx['usados'] else 'libre'
        return (pref + f"Hay un movimiento banco por el mismo importe a {dias} días ({e['fecha']:%d/%m}, {estado}), "
                       f"fuera de la tolerancia de fecha: verificar.")
    if opuesto:
        return pref + 'Hay un movimiento banco por el mismo importe con signo contrario: posible error de imputación debe/haber.'
    cerca = ctx['cercano_bco'](s)
    if cerca:
        e, dif = cerca
        return pref + f"Movimiento banco similar ({e['fecha']:%d/%m}, dif ${dif:,.2f}): posible retención, redondeo o error de importe."
    tipo = s.get('tipo_doc', '')
    corte = ctx['fin_bco']
    if imp > 0:
        if corte and s['fecha'] >= corte - _td(5):
            return pref + 'Depósito/cobro en tránsito: se registró cerca del cierre y se acreditará después.'
        if tipo == 'DP':
            return pref + 'Depósito sin acreditación identificable: cheque rechazado, en custodia o depositado en otra cuenta.'
        return pref + 'Cobro registrado en SAP sin acreditación en el extracto: verificar cuenta bancaria o rechazo.'
    if s.get('fecha_vcto') and corte and s['fecha_vcto'] > corte:
        return pref + f"Cheque diferido con vencimiento {s['fecha_vcto']:%d/%m/%Y}, posterior al extracto."
    if tipo == 'PP':
        return pref + 'Pago emitido no debitado aún (cheque pendiente de cobro o transferencia rechazada).'
    if tipo == 'AS':
        return pref + 'Asiento manual sin movimiento bancario: verificar si corresponde a esta cuenta.'
    return pref + 'Débito registrado en SAP sin movimiento en el extracto.'


def _causa_bco(e, ctx):
    pref = f"[Arrastrado de {e.get('periodo_origen')}] " if e.get('periodo_origen') else ''
    if e['gasto']:
        return pref + f"Gasto bancario ({e['gasto']}) no contabilizado en SAP: registrar asiento de gastos."
    if e['idx'] in ctx['bloqueados']:
        return pref + 'Candidato de un caso MÚLTIPLE: se resuelve al elegir el cruce en Corregir.'
    if ctx['fin_sap'] and e['fecha'] > ctx['fin_sap']:
        return pref + 'Movimiento posterior al último registro del Mayor: entra en el próximo período.'
    imp = round(e['importe'], 2)
    mismos = ctx['sap_por_imp_abs'].get(abs(imp), [])
    igual = [s for s in mismos if (s['importe'] > 0) == (imp > 0)]
    opuesto = [s for s in mismos if (s['importe'] > 0) != (imp > 0)]
    if igual:
        s = min(igual, key=lambda s: abs((e['fecha'] - s['fecha']).days))
        dias = abs((e['fecha'] - s['fecha']).days)
        return pref + f"Partida SAP {s['ndoc']} por el mismo importe a {dias} días, fuera de tolerancia: verificar."
    if opuesto:
        return pref + 'Partida SAP por el mismo importe con signo contrario: posible error de imputación debe/haber.'
    cerca = ctx['cercano_sap'](e)
    if cerca:
        s, dif = cerca
        return pref + f"Partida SAP {s['ndoc']} similar (dif ${dif:,.2f}): posible retención o error de importe."
    txt = (e['concepto'] + ' ' + e.get('info', '')).lower()
    cuit = extraer_cuit(txt)
    if imp > 0:
        return pref + (f"Cobro no registrado en SAP (CUIT {cuit}): registrar recibo." if cuit
                       else 'Crédito no registrado en SAP: identificar cliente y registrar recibo.')
    if re.search(r'debito.*(automatico|directo)', txt):
        return pref + 'Débito automático no registrado en SAP.'
    if re.search(r'arca|afip|vep', txt):
        return pref + 'Pago de impuestos (VEP/ARCA) no registrado en SAP.'
    return pref + (f"Débito no registrado en SAP (CUIT {cuit})." if cuit
                   else 'Débito no registrado en SAP: identificar proveedor o concepto.')


def _td(d):
    from datetime import timedelta
    return timedelta(days=d)


# ══════════════════════════════════════════════════════════════════════
# MOTOR DE CRUCE
# ══════════════════════════════════════════════════════════════════════
def sap_key(s):
    return f"{s['ndoc']}|{s['fecha']}|{round(s['importe'], 2)}"


def bco_key(e):
    return f"{e['fecha']}|{round(e['importe'], 2)}|{e['concepto'][:30]}"


def _suma(items):
    return round(sum(x['importe'] for x in items), 2)


def _buscar_subconjuntos(cands, objetivo, max_r=4, max_sol=2):
    """Busca subconjuntos (tamaño 1..max_r) que sumen exacto. Corta al encontrar
    max_sol soluciones: solo interesa saber si hay 0, 1 o más de 1."""
    sols = []
    cents = [round(e['importe'] * 100) for e in cands]
    obj = round(objetivo * 100)
    for r in range(1, min(len(cands), max_r) + 1):
        for combo in combinations(range(len(cands)), r):
            if sum(cents[k] for k in combo) == obj:
                sols.append([cands[k] for k in combo])
                if len(sols) >= max_sol:
                    return sols
    return sols


def conciliar(mayor, extracto, saldo_banco, feedback_reglas=None, cruces_historicos=None):
    """
    Corre el motor completo de conciliación.

    feedback_reglas:   dict con 'cruces_manuales', 'sin_cruce_confirmados' y
                       'pares_bloqueados' (cruces marcados como incorrectos).
    cruces_historicos: dict sap_key→info de historial.cargar_historial().

    Retorna un dict con cruces, pendientes, causas, estadísticas y cuadro.
    """
    feedback_reglas = feedback_reglas or {}
    cruces_historicos = cruces_historicos or {}
    _curr = [s for s in mayor if s.get('idx', 0) >= 0]
    SALDO_SAP = _curr[-1]['saldo'] if _curr else (mayor[-1]['saldo'] if mayor else 0)
    SALDO_BCO = saldo_banco
    # Orden canónico: el resultado no depende del orden de las filas del archivo
    sap_real = sorted(mayor, key=lambda s: (s['fecha'], s['ndoc'], s['importe'], s['idx']))
    extracto = sorted(extracto, key=lambda e: (e['fecha'], e['importe'], e['concepto'], e['idx']))

    cruces = {}       # idx_sap -> info
    cruces_bco = {}   # idx_bco -> idx_sap
    used_bco = set()
    bloqueados = set()   # banco reservado para un caso MULTIPLES (no se usa en automático)
    excluir_idx = set()
    pares_bloq = {(p['sap_key'], p['bco_key']) for p in feedback_reglas.get('pares_bloqueados', [])}

    sap_by_key = {sap_key(s): s for s in sap_real}
    bco_by_key = {bco_key(e): e for e in extracto}

    def usar(e, idx_s):
        cruces_bco[e['idx']] = idx_s
        used_bco.add(e['idx'])

    # ── FASE -2: cruces ya confirmados en el historial ────────────────
    for sk, h in sorted(cruces_historicos.items()):
        s = sap_by_key.get(sk)
        if not s or s['idx'] in cruces:
            continue
        e = bco_by_key.get(h.get('bco_key', ''))
        if e and e['idx'] in used_bco:
            e = None
        cruces[s['idx']] = {'nivel': 'HISTORICO', 'bco': e, 'dias': 0,
                            'motivo': f"Confirmado en período {h.get('periodo', '?')} — {h.get('nivel', '?')}"}
        excluir_idx.add(s['idx'])
        if e:
            usar(e, s['idx'])

    # ── FASE -1: feedback manual previo (máxima prioridad) ────────────
    for regla in feedback_reglas.get('cruces_manuales', []):
        s = sap_by_key.get(regla.get('sap_key'))
        bks = regla.get('bco_keys') or [regla.get('bco_key')]
        es = [bco_by_key.get(k) for k in bks]
        if s and all(es) and s['idx'] not in cruces and not any(e['idx'] in used_bco for e in es):
            cruces[s['idx']] = {
                'nivel': 'MANUAL', 'bco': es[0], 'bco_list': es if len(es) > 1 else None,
                'dias': abs((s['fecha'] - es[0]['fecha']).days),
                'motivo': f"Cruce manual confirmado por el equipo: {regla.get('motivo_operador', '')}"}
            for e in es:
                usar(e, s['idx'])
            excluir_idx.add(s['idx'])

    for regla in feedback_reglas.get('sin_cruce_confirmados', []):
        s = sap_by_key.get(regla.get('sap_key'))
        if s and s['idx'] not in cruces:
            cruces[s['idx']] = {'nivel': 'SIN_CRUCE_CONFIRMADO', 'bco': None, 'dias': 0,
                                'motivo': regla.get('motivo_operador', '')}
            excluir_idx.add(s['idx'])

    # ── FASE 0a: cancelaciones contables (par +/- mismo ndoc+fecha+prov) ──
    por_ndoc_fecha = defaultdict(list)
    for s in sap_real:
        if s['idx'] in excluir_idx:
            continue
        por_ndoc_fecha[(s['ndoc'], s['fecha'], (s['nombre'] or s['comentario']).lower().strip())].append(s)
    for clave, items in por_ndoc_fecha.items():
        if len(items) == 2 and abs(items[0]['importe'] + items[1]['importe']) < TOL_IMPORTE \
                and abs(items[0]['importe']) > 0.01:
            for x in items:
                cruces[x['idx']] = {'nivel': 'CANCELACION', 'bco': None, 'dias': 0,
                                    'motivo': 'Par de cancelación contable — sin movimiento bancario propio'}
                excluir_idx.add(x['idx'])

    # ── FASE 0b: reversiones AS (duplicado exacto de un asiento) ──────
    grupos_ident = defaultdict(list)
    for s in sap_real:
        if s['idx'] in excluir_idx:
            continue
        grupos_ident[(s['fecha'], (s['nombre'] or s['comentario']).lower().strip())].append(s)
    for clave, items in grupos_ident.items():
        por_ndoc = defaultdict(list)
        for s in items:
            por_ndoc[s['ndoc']].append(s)
        ndocs = sorted(por_ndoc, key=lambda n: (_num_doc(n), n))
        if len(ndocs) < 2:
            continue
        for i in range(len(ndocs)):
            for j in range(i + 1, len(ndocs)):
                imp_i = sorted(round(x['importe'], 2) for x in por_ndoc[ndocs[i]])
                imp_j = sorted(round(x['importe'], 2) for x in por_ndoc[ndocs[j]])
                if imp_i == imp_j and len(imp_i) >= 2:
                    original = ndocs[i]
                    for x in por_ndoc[ndocs[j]]:   # el de número mayor es el duplicado
                        if x['idx'] in excluir_idx:
                            continue
                        cruces[x['idx']] = {
                            'nivel': 'REVERSION', 'bco': None, 'dias': 0,
                            'motivo': f'Duplica el asiento {original} (mismos importes, mismo día)'}
                        excluir_idx.add(x['idx'])

    # ── FASE 1: DP — 1 SAP a varias acreditaciones banco ──────────────
    # Solo se cruza si la combinación es ÚNICA. Se busca primero en ventanas
    # cortas y se amplía; si en la primera ventana con solución hay más de
    # una combinación posible, queda DP_MULTIPLES para que decida el operador.
    acred_bco = [e for e in extracto if not e['gasto'] and e['importe'] > 0 and _PAT_ACRED.search(e['concepto'])]
    _re_dep = re.compile(r'\bDep:?\s*(\d+)', re.IGNORECASE)
    dep_grupos = defaultdict(list)
    for e in acred_bco:
        m = _re_dep.search(e['concepto'] + ' ' + e.get('info', ''))
        if m:
            dep_grupos[m.group(1)].append(e)

    dp_sap = sorted([s for s in sap_real if s['nro_doc'].startswith('DP') and s['idx'] not in excluir_idx
                     and s['importe'] > 0], key=lambda s: (s['fecha'], s['idx']))
    for s in dp_sap:
        objetivo = round(s['importe'], 2)
        found, motivo, ambiguo = None, '', None
        # A) mismo número de depósito, dentro de ±15 días, suma exacta
        grupos_ok = []
        for dep_id in sorted(dep_grupos):
            g = [e for e in dep_grupos[dep_id] if e['idx'] not in used_bco and e['idx'] not in bloqueados
                 and abs((e['fecha'] - s['fecha']).days) <= 15]
            if g and abs(_suma(g) - objetivo) < TOL_IMPORTE:
                grupos_ok.append((dep_id, g))
        if len(grupos_ok) == 1:
            found = grupos_ok[0][1]
            motivo = f"DP: {len(found)} líneas del depósito Nº {grupos_ok[0][0]} suman ${objetivo:,.2f}"
        elif len(grupos_ok) > 1:
            ambiguo = [g for _, g in grupos_ok]
        # B) subconjunto único de acreditaciones en ventanas crecientes
        if not found and not ambiguo:
            for ventana in (3, 15, 60, 180):
                cands = [e for e in acred_bco if e['idx'] not in used_bco and e['idx'] not in bloqueados
                         and -5 <= (e['fecha'] - s['fecha']).days <= ventana
                         and e['importe'] <= objetivo + TOL_IMPORTE]
                cands = sorted(cands, key=lambda e: (abs((e['fecha'] - s['fecha']).days), e['idx']))[:30]
                sols = _buscar_subconjuntos(cands, objetivo)
                if len(sols) == 1:
                    found = sols[0]
                    motivo = (f"DP: combinación única de {len(found)} acreditaciones "
                              f"(ventana {ventana} días) suma ${objetivo:,.2f}")
                    break
                if len(sols) > 1:
                    ambiguo = sols
                    break
        if found:
            found = sorted(found, key=lambda e: (e['fecha'], e['importe'], e['concepto'], e['idx']))
            dias = max(abs((e['fecha'] - s['fecha']).days) for e in found)
            cruces[s['idx']] = {'nivel': 'DP', 'bco': found[0], 'bco_list': found, 'dias': dias, 'motivo': motivo}
            for e in found:
                usar(e, s['idx'])
        elif ambiguo:
            cruces[s['idx']] = {
                'nivel': 'DP_MULTIPLES', 'bco': ambiguo[0][0], 'bco_list': ambiguo[0], 'dias': 0,
                'candidatos': ambiguo,
                'motivo': f"DP: {len(ambiguo)}+ combinaciones de acreditaciones suman ${objetivo:,.2f} — elegir"}

    # ── FASE 2: cruce 1-a-1 con asignación global ─────────────────────
    sap_f2 = [s for s in sap_real if s['idx'] not in excluir_idx and s['idx'] not in cruces
              and not s['nro_doc'].startswith('DP')]
    imp_cnt_sap = Counter(round(abs(s['importe']), 2) for s in sap_f2)
    imp_cnt_bco = Counter(round(abs(e['importe']), 2) for e in extracto if not e['gasto'])
    bco_by_imp = defaultdict(list)
    for e in extracto:
        if not e['gasto'] and e['idx'] not in used_bco:
            bco_by_imp[round(abs(e['importe']), 2)].append(e)

    pares = []
    for s in sap_f2:
        imp_abs = round(abs(s['importe']), 2)
        usa_vcto = s.get('tipo_doc') == 'PP' and bool(s.get('fecha_vcto'))
        fecha_ref = s['fecha_vcto'] if usa_vcto else s['fecha']
        ds = (s['comentario'] + ' ' + s['nombre']).lower()
        cuit_s = extraer_cuit(ds)
        for e in bco_by_imp.get(imp_abs, []):
            if (s['importe'] > 0) != (e['importe'] > 0):
                continue
            if (sap_key(s), bco_key(e)) in pares_bloq:
                continue
            dias = abs((fecha_ref - e['fecha']).days)
            if dias > tolerancia(e['concepto']):
                continue
            de = (e['concepto'] + ' ' + e['info']).lower()
            cuit_e = extraer_cuit(de)
            match_cuit = bool(cuit_s and cuit_e and cuit_s == cuit_e)
            sim_d = max(sim_palabras(s['nombre'], de), sim_ngrams_recall(s['nombre'], de)) if s['nombre'] else 0.0
            es_sueldo = 'sueldo' in ds and es_hab(e['concepto'])
            score = max(0.3, 0.6 - dias * 0.003) + 0.1
            if match_cuit: score += 0.35
            if sim_d >= 0.15: score += 0.2 + sim_d * 0.2
            if dias <= 2: score += 0.15
            if es_sueldo: score += 0.3
            if usa_vcto: score += 0.25
            fuerte = match_cuit or sim_d >= 0.15 or es_sueldo
            nivel = 'EXACTO' if (fuerte or usa_vcto) else 'FECHA'
            partes = ['importe', f"{'vcto' if usa_vcto else 'fecha'}±{dias}d"]
            if match_cuit: partes.append('CUIT')
            if sim_d >= 0.15: partes.append(f'desc({sim_d:.0%})')
            if es_sueldo: partes.append('HAB')
            pares.append({'s': s, 'e': e, 'score': round(score, 4), 'dias': dias, 'nivel': nivel,
                          'motivo': ' + '.join(partes), 'fuerte': fuerte, 'cuit': match_cuit})

    pares.sort(key=lambda p: (-p['score'], p['dias'], p['s']['idx'], p['e']['idx']))
    por_sap = defaultdict(list)
    por_bco = defaultdict(list)
    for p in pares:
        por_sap[p['s']['idx']].append(p)
        por_bco[p['e']['idx']].append(p)
    decididos = set()   # SAP ya resueltos (cruce o MULTIPLES)
    sap_multiples = set()

    def compite(p, q):
        """q le disputa el cruce a p si su puntaje es comparable. Un par con
        fecha exacta solo cede ante competidores a menos de 3 días."""
        if q['score'] < p['score'] * UMBRAL_AMBIGUEDAD:
            return False
        if p['dias'] == 0 and q['dias'] >= 3:
            return False
        if p['fuerte'] and not q['fuerte'] and p['score'] - q['score'] >= 0.15:
            return False
        return True

    for p in pares:
        s, e = p['s'], p['e']
        if s['idx'] in decididos or e['idx'] in used_bco or e['idx'] in bloqueados:
            continue
        rivales_bco = [q for q in por_sap[s['idx']]
                       if q is not p and q['e']['idx'] not in used_bco and q['e']['idx'] not in bloqueados
                       and compite(p, q)]
        # Una partida que quedó MULTIPLES sigue reclamando sus candidatos: si
        # disputa este banco, tampoco se cruza automático (evita efecto cascada).
        rivales_sap = [q for q in por_bco[e['idx']]
                       if q is not p and (q['s']['idx'] not in decididos or q['s']['idx'] in sap_multiples)
                       and compite(p, q)]
        imp_abs = round(abs(s['importe']), 2)
        motivo, nivel = p['motivo'], p['nivel']
        if rivales_bco or rivales_sap:
            grupo_s = [s] + [q['s'] for q in rivales_sap]
            grupo_e = [e] + [q['e'] for q in rivales_bco]
            for sx in grupo_s:
                if sx['idx'] in decididos:
                    continue
                sap_multiples.add(sx['idx'])
                cands = [q['e'] for q in por_sap[sx['idx']]
                         if q['e']['idx'] not in used_bco]
                cruces[sx['idx']] = {
                    'nivel': 'MULTIPLES', 'bco': e, 'dias': p['dias'], 'candidatos': cands,
                    'motivo': f"{motivo} — {len(grupo_s)} partida(s) SAP y {len(grupo_e)} movimiento(s) banco "
                              f"compatibles: elegir"}
                decididos.add(sx['idx'])
            for ex in grupo_e:
                bloqueados.add(ex['idx'])
            continue
        if es_redondo(s['importe']) and not p['fuerte'] \
                and (imp_cnt_sap[imp_abs] > 1 or imp_cnt_bco[imp_abs] > 1):
            cruces[s['idx']] = {
                'nivel': 'MULTIPLES', 'bco': e, 'dias': p['dias'],
                'candidatos': [q['e'] for q in por_sap[s['idx']] if q['e']['idx'] not in used_bco],
                'motivo': f"{motivo} (importe redondo sin CUIT ni nombre — SAP×{imp_cnt_sap[imp_abs]} BCO×{imp_cnt_bco[imp_abs]})"}
            decididos.add(s['idx'])
            sap_multiples.add(s['idx'])
            bloqueados.add(e['idx'])
            continue
        cruces[s['idx']] = {'nivel': nivel, 'motivo': motivo, 'bco': e, 'dias': p['dias'],
                            'score': p['score']}
        decididos.add(s['idx'])
        usar(e, s['idx'])

    # ── FASE 3: multi-SAP a 1 banco ───────────────────────────────────
    sin_cruce_ahora = [s for s in sap_real if s['idx'] not in cruces and s['idx'] not in excluir_idx]
    por_prov_fecha = defaultdict(list)
    for s in sin_cruce_ahora:
        prov = (s['nombre'] or s['comentario']).lower().strip()[:25]
        if prov:
            por_prov_fecha[(prov, s['fecha'])].append(s)
    for clave in sorted(por_prov_fecha, key=lambda k: (k[1], k[0])):
        items = por_prov_fecha[clave]
        if len(items) < 2:
            continue
        suma = _suma(items)
        if abs(suma) < 1:
            continue
        cands = [e for e in extracto if not e['gasto'] and e['idx'] not in used_bco and e['idx'] not in bloqueados
                 and abs(e['importe'] - suma) < TOL_IMPORTE
                 and abs((e['fecha'] - clave[1]).days) <= 90]
        if len(cands) == 1:
            be = cands[0]
            for s in items:
                cruces[s['idx']] = {
                    'nivel': 'MULTI_SAP', 'bco': be, 'dias': abs((be['fecha'] - clave[1]).days),
                    'motivo': f'{len(items)} partidas SAP mismo proveedor suman ${suma:,.2f} = banco'}
            usar(be, items[0]['idx'])

    # ── FASE 4: gastos bancarios agrupados contra el asiento de gastos ─
    gastos = [e for e in extracto if e['gasto']]
    gastos_libres = [e for e in gastos if e['idx'] not in used_bco]
    agrupaciones = []
    if gastos_libres:
        por_mes = defaultdict(list)
        por_mes_tipo = defaultdict(list)
        por_dia = defaultdict(list)
        for e in gastos_libres:
            por_mes[(e['fecha'].year, e['fecha'].month)].append(e)
            por_mes_tipo[(e['fecha'].year, e['fecha'].month, e['gasto'])].append(e)
            por_dia[e['fecha']].append(e)
        agrupaciones = ([('período completo', gastos_libres)]
                        + [(f'mes {k[1]:02d}/{k[0]}', v) for k, v in sorted(por_mes.items())]
                        + [(f'{k[2]} {k[1]:02d}/{k[0]}', v) for k, v in sorted(por_mes_tipo.items())]
                        + [(f'día {k:%d/%m}', v) for k, v in sorted(por_dia.items())])
        # misma combinación de líneas con distinto nombre de grupo cuenta una sola vez
        _vistas, _unicas = set(), []
        for nombre_g, g in agrupaciones:
            k = frozenset(e['idx'] for e in g)
            if k not in _vistas:
                _vistas.add(k)
                _unicas.append((nombre_g, g))
        agrupaciones = _unicas
    _pat_txt_gasto = re.compile(r'banc|gasto|comis|impuest|iva|ley|sircreb|iibb|credicoop|icbc|galicia|santander|macro|nacion', re.I)
    for s in [s for s in sap_real if s['idx'] not in cruces and s['idx'] not in excluir_idx and s['importe'] < 0
              and _pat_txt_gasto.search(s['nombre'] + ' ' + s['comentario'])]:
        ok = [(n, g) for n, g in agrupaciones
              if abs(_suma(g) - s['importe']) < TOL_IMPORTE and not any(e['idx'] in used_bco for e in g)]
        if len(ok) == 1:
            nombre_g, g = ok[0]
            cruces[s['idx']] = {'nivel': 'GASTOS', 'bco': g[0], 'bco_list': g,
                                'dias': max(abs((e['fecha'] - s['fecha']).days) for e in g),
                                'motivo': f'Asiento de gastos = {len(g)} gastos bancarios ({nombre_g})'}
            for e in g:
                usar(e, s['idx'])

    # ── IDs de cruce (trazabilidad) ───────────────────────────────────
    id_por_bco = {}
    n = 0
    vistos_bco = {}
    for s in sorted(sap_real, key=lambda s: s['idx']):
        info = cruces.get(s['idx'])
        if not info or info['nivel'] in NIVELES_PENDIENTES or info['nivel'] == 'CANCELACION':
            continue
        lista = info.get('bco_list') or ([info['bco']] if info.get('bco') else [])
        clave_b = tuple(sorted(e['idx'] for e in lista))
        if clave_b and clave_b in vistos_bco:      # MULTI_SAP: mismo ID para todo el grupo
            info['id'] = vistos_bco[clave_b]
            continue
        n += 1
        info['id'] = f"C{n:04d}"
        if clave_b:
            vistos_bco[clave_b] = info['id']
        for e in lista:
            id_por_bco[e['idx']] = info['id']

    # ── Resultado final y cuadro ──────────────────────────────────────
    sin_sap = [s for s in sap_real if s['idx'] not in cruces]
    sin_bco = [e for e in extracto if e['idx'] not in cruces_bco and not e['gasto']]
    gastos_nc = [e for e in gastos if e['idx'] not in cruces_bco]
    # Para el cuadro: toda partida SAP sin contraparte banco en estos archivos
    pend_sap_cuadro = sin_sap + [s for s in sap_real if s['idx'] in cruces
                                 and cruces[s['idx']]['nivel'] in NIVELES_PENDIENTES]
    pend_bco_cuadro = sin_bco + gastos_nc
    niveles = Counter(v['nivel'] for v in cruces.values())

    db_nc = round(sum(e['importe'] for e in sin_bco if e['importe'] < 0), 2)
    cr_nc = round(sum(e['importe'] for e in sin_bco if e['importe'] > 0), 2)
    gastos_nc_total = round(sum(e['importe'] for e in gastos_nc), 2)
    db_c = round(sum(s['importe'] for s in pend_sap_cuadro if s['importe'] < 0), 2)
    cr_c = round(sum(s['importe'] for s in pend_sap_cuadro if s['importe'] > 0), 2)
    sc_bco = round(SALDO_BCO + db_c + cr_c, 2)
    sc_sap = round(SALDO_SAP + db_nc + cr_nc + gastos_nc_total, 2)
    diferencia = round(sc_bco - sc_sap, 2)

    # Causas probables
    sap_por_imp_abs = defaultdict(list)
    for s in pend_sap_cuadro:
        sap_por_imp_abs[round(abs(s['importe']), 2)].append(s)
    bco_por_imp_abs = defaultdict(list)
    for e in extracto:
        if not e['gasto']:
            bco_por_imp_abs[round(abs(e['importe']), 2)].append(e)
    fechas_sap = [s['fecha'] for s in sap_real if s.get('idx', 0) >= 0]
    fechas_bco = [e['fecha'] for e in extracto if e.get('idx', 0) >= 0]

    def cercano_bco(s):
        mejor = None
        for e in sin_bco:
            if (e['importe'] > 0) != (s['importe'] > 0) or abs((e['fecha'] - s['fecha']).days) > 10:
                continue
            dif = abs(abs(e['importe']) - abs(s['importe']))
            if 0 < dif <= max(1.0, abs(s['importe']) * 0.005) and (mejor is None or dif < mejor[1]):
                mejor = (e, round(dif, 2))
        return mejor

    def cercano_sap(e):
        mejor = None
        for s in sin_sap:
            if (e['importe'] > 0) != (s['importe'] > 0) or abs((e['fecha'] - s['fecha']).days) > 10:
                continue
            dif = abs(abs(e['importe']) - abs(s['importe']))
            if 0 < dif <= max(1.0, abs(e['importe']) * 0.005) and (mejor is None or dif < mejor[1]):
                mejor = (s, round(dif, 2))
        return mejor

    ctx = {'bco_por_imp_abs': bco_por_imp_abs, 'sap_por_imp_abs': sap_por_imp_abs,
           'usados': used_bco, 'bloqueados': bloqueados,
           'fin_bco': max(fechas_bco) if fechas_bco else None,
           'fin_sap': max(fechas_sap) if fechas_sap else None,
           'cercano_bco': cercano_bco, 'cercano_sap': cercano_sap}
    causas_sap = {s['idx']: _causa_sap(s, cruces.get(s['idx']), ctx) for s in pend_sap_cuadro}
    causas_bco = {e['idx']: _causa_bco(e, ctx) for e in pend_bco_cuadro}

    # Estadísticas de cobertura
    resueltos_sap = [s for s in sap_real if s['idx'] in cruces
                     and cruces[s['idx']]['nivel'] not in NIVELES_PENDIENTES]
    bco_total = [e for e in extracto]
    bco_resuelto = [e for e in extracto if e['idx'] in cruces_bco]
    stats = {
        'sap_total': len(sap_real),
        'sap_conciliado': len(resueltos_sap),
        'sap_pct': round(100 * len(resueltos_sap) / len(sap_real), 1) if sap_real else 0.0,
        'bco_total': len(bco_total),
        'bco_conciliado': len(bco_resuelto),
        'bco_pct': round(100 * len(bco_resuelto) / len(bco_total), 1) if bco_total else 0.0,
        'sap_pendientes': len(pend_sap_cuadro),
        'bco_pendientes': len(pend_bco_cuadro),
        'multiples': niveles.get('MULTIPLES', 0) + niveles.get('DP_MULTIPLES', 0),
    }

    return {
        'mayor': mayor, 'extracto': extracto,
        'cruces': cruces, 'cruces_bco': cruces_bco, 'id_por_bco': id_por_bco,
        'sin_sap': sin_sap, 'sin_bco': sin_bco, 'gastos': gastos, 'gastos_nc': gastos_nc,
        'pend_sap_cuadro': pend_sap_cuadro, 'pend_bco_cuadro': pend_bco_cuadro,
        'bloqueados': bloqueados,
        'causas_sap': causas_sap, 'causas_bco': causas_bco,
        'niveles': dict(niveles), 'stats': stats,
        'SALDO_SAP': SALDO_SAP, 'SALDO_BCO': SALDO_BCO,
        'db_nc': db_nc, 'cr_nc': cr_nc, 'gastos_nc_total': gastos_nc_total,
        'db_c': db_c, 'cr_c': cr_c,
        'sc_bco': sc_bco, 'sc_sap': sc_sap, 'dif': diferencia,
        'sap_key_fn': sap_key, 'bco_key_fn': bco_key,
    }
