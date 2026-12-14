"""Previsualización de lo leído (antes de conciliar) y resumen de cierre del período.

Lógica pura (sin Streamlit) para poder testearla.
"""


def resumen_lectura(mayor, extracto):
    """Resume lo que se leyó de cada archivo y detecta señales de archivo equivocado.

    Devuelve dict con 'mayor', 'extracto' (conteos, rango, saldos), 'corte' (último día en común),
    'errores' (impiden conciliar) y 'alertas' (conviene mirar).
    """
    errores, alertas = [], []

    def _rango(lista):
        if not lista:
            return None, None
        fs = [x['fecha'] for x in lista]
        return min(fs), max(fs)

    m_ini, m_fin = _rango(mayor)
    e_ini, e_fin = _rango(extracto)
    res = {
        'mayor': {'n': len(mayor), 'desde': m_ini, 'hasta': m_fin,
                  'apertura': getattr(mayor, 'saldo_apertura', None),
                  'saldo_cierre': getattr(mayor, 'saldo_cierre', None)},
        'extracto': {'n': len(extracto), 'desde': e_ini, 'hasta': e_fin,
                     'saldo_inicial': getattr(extracto, 'saldo_inicial', None),
                     'saldo_cierre': getattr(extracto, 'saldo_cierre', None)},
        'corte': None, 'errores': errores, 'alertas': alertas,
    }
    if not mayor:
        errores.append("No se leyó ningún movimiento del Mayor: revisá que sea el export del Mayor de SAP.")
    if not extracto:
        errores.append("No se leyó ningún movimiento del extracto: revisá que sea el extracto del banco.")
    if errores:
        return res

    desde, hasta = max(m_ini, e_ini), min(m_fin, e_fin)
    if desde > hasta:
        errores.append(f"Los períodos no se superponen: Mayor {m_ini:%d/%m/%Y}–{m_fin:%d/%m/%Y}, "
                       f"extracto {e_ini:%d/%m/%Y}–{e_fin:%d/%m/%Y}. ¿Son del mismo período?")
        return res
    res['corte'] = hasta

    if m_fin > e_fin:
        dias = (m_fin - e_fin).days
        alertas.append(f"El Mayor llega {dias} días más lejos que el extracto (hasta {m_fin:%d/%m/%Y}): "
                       f"se concilia hasta el {e_fin:%d/%m/%Y}.")
    elif e_fin > m_fin:
        dias = (e_fin - m_fin).days
        alertas.append(f"El extracto llega {dias} días más lejos que el Mayor (hasta {e_fin:%d/%m/%Y}): "
                       f"se concilia hasta el {m_fin:%d/%m/%Y}.")
    if (m_ini - e_ini).days > 45 or (e_ini - m_ini).days > 45:
        alertas.append(f"Los archivos empiezan en fechas muy distintas ({m_ini:%d/%m/%Y} vs {e_ini:%d/%m/%Y}).")

    ap, si = res['mayor']['apertura'], res['extracto']['saldo_inicial']
    if ap is not None and si is not None and abs(ap - si) > 0.005:
        alertas.append(f"Los saldos iniciales no coinciden: Mayor ${ap:,.2f} vs banco ${si:,.2f} "
                       f"(diferencia ${si - ap:,.2f}). Se mostrará aparte en el cuadro.")
    return res


def plan_cierre(r):
    """Qué queda para el próximo período al cerrar: partidas abiertas y su peso."""
    sin_sap = [s for s in r.get('sin_sap', [])]
    sin_bco = [e for e in r.get('sin_bco', [])]
    niv = r.get('niveles', {})
    return {
        'sap_pend': len(sin_sap),
        'bco_pend': len(sin_bco),
        'sap_importe': round(sum(s['importe'] for s in sin_sap), 2),
        'bco_importe': round(sum(e['importe'] for e in sin_bco), 2),
        'multiples': niv.get('MULTIPLES', 0) + niv.get('DP_MULTIPLES', 0),
        'gastos_nc': r.get('gastos_nc_total', 0),
        'dif_sin_explicar': r.get('dif_sin_explicar', 0),
        'cuadra': abs(r.get('dif_sin_explicar', 0)) < 1,
    }
