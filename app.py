"""
app.py — Conciliación Bancaria WLG
====================================
App Streamlit para que el equipo de administración haga la conciliación
sin necesidad de usar Claude directamente. Todo el motor es Python puro.

Flujo: Cargar archivos -> Ver resultado -> Corregir dudosos -> Descargar Excel
Cada corrección queda guardada en feedback/feedback.jsonl para revisión
periódica y mejora del motor (esa parte sí se hace con ayuda de Claude,
en una sesión aparte, no en tiempo real dentro de la app).

Correr con: streamlit run app.py
"""

import io
import os
import sys
from datetime import datetime

import streamlit as st
import pandas as pd
import yaml
import streamlit_authenticator as stauth
from yaml.loader import SafeLoader

sys.path.insert(0, os.path.dirname(__file__))
import motor
import excel_export
import feedback as fb
import historial as hist
import notas as nt
import revision as rv
import previa
import tablero as tb
from datetime import date as _date_cls

st.set_page_config(page_title="Conciliación Bancaria WLG", layout="wide", page_icon="🏦")

# ══════════════════════════════════════════════════════════════════════
# AUTENTICACIÓN — lee desde st.secrets (Streamlit Cloud) o users.yaml (local)
# ══════════════════════════════════════════════════════════════════════
def _cargar_config_auth():
    # 1. Streamlit Cloud: leer desde st.secrets
    try:
        if 'credentials' in st.secrets:
            return {
                'credentials': st.secrets['credentials'].to_dict(),
                'cookie': st.secrets['cookie'].to_dict(),
            }
    except Exception:
        pass
    # 2. Desarrollo local: leer desde users.yaml
    _users_file = os.path.join(os.path.dirname(__file__), 'users.yaml')
    if os.path.exists(_users_file):
        with open(_users_file) as f:
            return yaml.load(f, Loader=SafeLoader)
    # 3. Sin configuración: mostrar instrucciones
    return None

_config = _cargar_config_auth()

if _config is None:
    st.error("⚙️ **La app no tiene credenciales configuradas.**")
    st.info(
        "Si estás en **Streamlit Cloud**, andá a **Settings → Secrets** y pegá el contenido "
        "del archivo `.streamlit/secrets.toml.example` del repositorio, reemplazando los valores. "
        "\n\nSi estás en local, creá el archivo `users.yaml` basándote en `users.yaml.example`."
    )
    st.stop()

authenticator = stauth.Authenticate(
    _config['credentials'],
    _config['cookie']['name'],
    _config['cookie']['key'],
    _config['cookie']['expiry_days'],
)

authenticator.login()

if st.session_state.get('authentication_status') is False:
    st.error('Usuario o contraseña incorrectos.')
    st.stop()
elif st.session_state.get('authentication_status') is None:
    st.warning('Ingresá tu usuario y contraseña para continuar.')
    st.stop()

def _recalcular():
    """Vuelve a correr el motor con las decisiones recién guardadas (sin volver a subir archivos)."""
    viejo = st.session_state.resultado
    inp = viejo['_inputs']
    nuevo = motor.conciliar(inp['mayor'], inp['extracto'], inp['saldo'],
                            feedback_reglas=fb.reglas_desde_feedback(), cruces_historicos=inp['hist'],
                            fecha_corte=inp['corte'], saldos_iniciales=inp['saldos_iniciales'])
    for k in ('_diag_dp', '_pend_sap', '_pend_bco', '_mayor_base', '_avisos', '_inputs'):
        nuevo[k] = viejo.get(k)
    st.session_state.resultado = nuevo


# ══════════════════════════════════════════════════════════════════════
# ESTADO DE SESIÓN
# ══════════════════════════════════════════════════════════════════════
if 'resultado' not in st.session_state:
    st.session_state.resultado = None
if 'banco_nombre' not in st.session_state:
    st.session_state.banco_nombre = 'Credicoop'

# El usuario que concilió viene del login
_usuario_logueado = st.session_state.get('name', st.session_state.get('username', ''))

st.title("🏦 Conciliación Bancaria")
st.caption("SAP (Mayor) vs Extracto bancario — motor automático + corrección manual")

tab_cargar, tab_resultado, tab_corregir, tab_descargar = st.tabs(
    ["📤 1. Cargar", "📊 2. Resultado", "✏️ 3. Corregir", "⬇️ 4. Descargar"]
)

# ══════════════════════════════════════════════════════════════════════
# TAB 1 — CARGAR
# ══════════════════════════════════════════════════════════════════════
with tab_cargar:
    st.subheader("Subí los dos archivos del período")

    col1, col2 = st.columns(2)
    with col1:
        archivo_mayor = st.file_uploader("MAYOR (export de SAP, .csv o .xlsx)", type=['csv', 'xlsx'])
    with col2:
        archivo_extracto = st.file_uploader("EXTRACTO (extracto del banco, .csv o .xlsx)", type=['csv', 'xlsx'])

    # ── Previsualización: se lee una vez por archivo y se muestra lo leído antes de conciliar ──
    _saldo_auto = 0.0
    _previa = None
    if archivo_mayor and archivo_extracto:
        _pk = f"previa_{archivo_mayor.name}_{archivo_mayor.size}_{archivo_extracto.name}_{archivo_extracto.size}"
        if _pk not in st.session_state:
            _av = []
            try:
                archivo_mayor.seek(0)
                _m = motor.leer_mayor(archivo_mayor, avisos=_av)
                archivo_extracto.seek(0)
                _e = motor.leer_extracto(archivo_extracto, banco='Credicoop', avisos=_av)
                st.session_state[_pk] = dict(previa=previa.resumen_lectura(_m, _e), avisos=_av,
                                             saldo=getattr(_e, 'saldo_cierre', None) or 0.0, error=None)
            except Exception as ex:
                st.session_state[_pk] = dict(previa=None, avisos=_av, saldo=0.0, error=str(ex))
        _info = st.session_state[_pk]
        _previa = _info['previa']
        _saldo_auto = _info['saldo']
        archivo_mayor.seek(0)
        archivo_extracto.seek(0)

    _paso = 1 + bool(archivo_mayor and archivo_extracto) + bool(st.session_state.resultado)
    st.progress(min(_paso, 3) / 3, text=["Paso 1 de 3: cargá los dos archivos",
                                         "Paso 2 de 3: revisá lo leído y conciliá",
                                         "Paso 3 de 3: resolvé lo pendiente y descargá"][min(_paso, 3) - 1])

    if archivo_mayor and archivo_extracto:
        if _info['error']:
            st.error(f"No se pudieron leer los archivos: {_info['error']}")
        elif _previa:
            st.markdown("**Esto es lo que se leyó** (confirmá que son los archivos correctos):")
            pm, pe = _previa['mayor'], _previa['extracto']
            fm = lambda d: f"{d:%d/%m/%Y}" if d else "—"
            c1, c2 = st.columns(2)
            c1.metric("Mayor SAP", f"{pm['n']:,} movimientos", f"{fm(pm['desde'])} → {fm(pm['hasta'])}", delta_color="off")
            c2.metric("Extracto banco", f"{pe['n']:,} movimientos", f"{fm(pe['desde'])} → {fm(pe['hasta'])}", delta_color="off")
            if pm['apertura'] is not None or pe['saldo_inicial'] is not None:
                st.caption(
                    f"Saldo inicial: Mayor {'${:,.2f}'.format(pm['apertura']) if pm['apertura'] is not None else 'n/d'} · "
                    f"banco {'${:,.2f}'.format(pe['saldo_inicial']) if pe['saldo_inicial'] is not None else 'n/d'}"
                    + (f" · se concilia hasta el {_previa['corte']:%d/%m/%Y}" if _previa['corte'] else ""))
            for t in _previa['errores']:
                st.error(t)
            for t in _previa['alertas']:
                st.warning(t)
            _av_otros = [a for a in _info['avisos'] if 'leídos' not in a]
            if _av_otros:
                with st.expander(f"Avisos de lectura ({len(_av_otros)})"):
                    for a in _av_otros:
                        st.write("• " + a)
            if not _previa['errores'] and not _previa['alertas']:
                st.success("Los archivos se leyeron bien y los períodos coinciden.")
    _bloquear = bool(_previa and _previa['errores'])

    col3, col4 = st.columns(2)
    with col3:
        banco_nombre = st.text_input("Nombre del banco", value=st.session_state.banco_nombre)
    with col4:
        saldo_banco = st.number_input(
            "Saldo banco de cierre ($)",
            value=float(_saldo_auto), step=0.01, format="%.2f",
            help="Se completa automáticamente desde el extracto. Podés editarlo si el período no coincide."
        )
        if _saldo_auto > 0 and saldo_banco == _saldo_auto:
            st.caption("📋 Auto-leído del extracto")

    cortar = st.checkbox(
        "Conciliar hasta el último día que tienen en común el Mayor y el extracto", value=True,
        help="Si el Mayor llega más lejos que el extracto (o al revés), lo posterior no puede cruzarse todavía: "
             "se deja afuera y el saldo del banco se calcula a esa fecha.")

    if st.button("🔄 Hacer conciliación", type="primary",
                  disabled=not (archivo_mayor and archivo_extracto) or _bloquear):
        with st.spinner("Cruzando movimientos..."):
            avisos_lectura = []
            mayor    = motor.leer_mayor(archivo_mayor, avisos=avisos_lectura)
            archivo_extracto.seek(0)
            extracto = motor.leer_extracto(archivo_extracto, banco='Credicoop', avisos=avisos_lectura)
            # Agregar partidas abiertas de períodos anteriores
            pend_sap = hist.cargar_pendientes_sap()
            pend_bco = hist.cargar_pendientes_bco()
            mayor_completo    = mayor    + pend_sap
            extracto_completo = extracto + pend_bco
            reglas   = fb.reglas_desde_feedback()
            historico = hist.cargar_historial()
            corte = None
            saldo_usar = saldo_banco
            if cortar and mayor and extracto:
                corte = min(max(s['fecha'] for s in mayor), max(e['fecha'] for e in extracto))
                if getattr(extracto, 'saldo_inicial', None) is not None and abs(saldo_banco - _saldo_auto) < 0.005:
                    saldo_usar = motor.saldo_banco_a_fecha(extracto, corte)
                if corte < max(s['fecha'] for s in mayor):
                    avisos_lectura.append(f"MAYOR: se conciliaron los movimientos hasta el {corte:%d/%m/%Y}; "
                                          "lo posterior queda para el próximo período.")
                if corte < max(e['fecha'] for e in extracto):
                    avisos_lectura.append(f"EXTRACTO: movimientos posteriores al {corte:%d/%m/%Y} fuera de esta conciliación.")
            resultado = motor.conciliar(
                mayor_completo, extracto_completo, saldo_usar,
                feedback_reglas=reglas,
                cruces_historicos=historico,
                fecha_corte=corte,
                saldos_iniciales=(getattr(extracto, 'saldo_inicial', None), getattr(mayor, 'saldo_apertura', None)),
            )
            resultado['_diag_dp']   = motor.diagnostico_dp(mayor_completo, extracto_completo)
            resultado['_avisos']    = avisos_lectura
            resultado['_pend_sap']  = len(pend_sap)
            resultado['_pend_bco']  = len(pend_bco)
            resultado['_mayor_base'] = mayor
            resultado['_inputs'] = dict(mayor=mayor_completo, extracto=extracto_completo, saldo=saldo_usar,
                                        corte=corte, hist=historico,
                                        saldos_iniciales=(getattr(extracto, 'saldo_inicial', None),
                                                          getattr(mayor, 'saldo_apertura', None)))
            st.session_state.resultado = resultado
            st.session_state.banco_nombre = banco_nombre
            st.session_state.usuario = _usuario_logueado
        n_pend = len(pend_sap) + len(pend_bco)
        msg = "Conciliación completa. Mirá la pestaña Resultado."
        if n_pend:
            msg += f" (incluye {len(pend_sap)} SAP y {len(pend_bco)} banco de períodos anteriores)"
        st.success(msg)

# ══════════════════════════════════════════════════════════════════════
# TAB 2 — RESULTADO
# ══════════════════════════════════════════════════════════════════════
with tab_resultado:
    r = st.session_state.resultado
    if not r:
        st.info("Todavía no corriste ninguna conciliación. Andá a la pestaña Cargar.")
    else:
        if r['SALDO_BCO'] == 0:
            st.info(
                "ℹ El saldo banco de cierre es $0 — el cuadro de control no puede verificarse. "
                "Si necesitás la diferencia exacta, ingresá el saldo en la pestaña **Cargar** y volvé a correr."
            )

        if r.get('_pend_sap', 0) or r.get('_pend_bco', 0):
            st.info(
                f"📂 Se incluyeron **{r.get('_pend_sap',0)} partidas SAP** y "
                f"**{r.get('_pend_bco',0)} movimientos banco** de períodos anteriores."
            )

        for a in r.get('_avisos', []):
            if 'leídos' in a:
                st.caption(a)
            else:
                st.warning(a)
        stt = r.get('stats')
        if stt:
            k1, k2, k3 = st.columns(3)
            k1.metric("SAP conciliado", f"{stt['sap_pct']}%", f"{stt['sap_conciliado']}/{stt['sap_total']}", delta_color="off")
            k2.metric("Banco conciliado", f"{stt['bco_pct']}%", f"{stt['bco_conciliado']}/{stt['bco_total']}", delta_color="off")
            k3.metric("Partidas pendientes", f"{stt['sap_pendientes']} SAP / {stt['bco_pendientes']} banco")
            st.caption(f"De las {stt['sap_conciliado']} partidas SAP conciliadas, {stt['sap_con_banco']} cruzan con un "
                       f"movimiento del banco y {stt['sap_anuladas']} son anulaciones/compensaciones internas.")

        dif = r['dif']
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Saldo banco", f"${r['SALDO_BCO']:,.2f}")
        c2.metric("Saldo SAP", f"${r['SALDO_SAP']:,.2f}")
        c3.metric("Diferencia sin explicar", f"${r['dif_sin_explicar']:,.2f}",
                   delta="✓ Cierra" if abs(r['dif_sin_explicar']) < 1 else "⚠ Revisar", delta_color="off")
        total_cruzado = sum(v for k, v in r['niveles'].items()
                             if k not in ('REVERSION', 'CANCELACION', 'SIN_CRUCE_CONFIRMADO', 'MULTIPLES', 'DP_MULTIPLES'))
        c4.metric("Cruzados automáticamente", total_cruzado)

        st.divider()
        niveles = dict(r['niveles'])
        niveles['MULTIPLES'] = niveles.get('MULTIPLES', 0) + niveles.get('DP_MULTIPLES', 0)
        cols = st.columns(7)
        etiquetas = [
            ('HISTORICO', '📂 Historial'), ('EXACTO', '✅ Exacto'), ('FECHA', '📅 Fecha'),
            ('DP', '🏦 DP'), ('MULTI_SAP', '➕ Multi-SAP'), ('MANUAL', '✋ Manual'),
            ('MULTIPLES', '⚠️ Múltiples'),
        ]
        for col, (key, lbl) in zip(cols, etiquetas):
            col.metric(lbl, niveles.get(key, 0))

        if niveles.get('DP', 0) == 0 and r.get('_diag_dp'):
            with st.expander("🔍 Diagnóstico DP (por qué cruza 0)", expanded=False):
                st.code(r['_diag_dp'])

        st.divider()

        # ── Tablero de control ─────────────────────────────────────────
        with st.expander("📈 Tablero: antigüedad de pendientes y gastos por mes", expanded=False):
            _corte = r.get('fecha_corte') or max(s['fecha'] for s in r['mayor'])
            ta, tb2 = st.columns(2)
            with ta:
                st.markdown("**Pendientes SAP por antigüedad**")
                st.dataframe(pd.DataFrame(tb.antiguedad(r['sin_sap'], _corte)), hide_index=True, width='stretch')
            with tb2:
                st.markdown("**Pendientes banco por antigüedad**")
                st.dataframe(pd.DataFrame(tb.antiguedad(r['sin_bco'], _corte)), hide_index=True, width='stretch')
            _g = tb.gastos_por_mes(r['gastos_nc'])
            if _g:
                st.markdown("**Gastos bancarios sin contabilizar, por mes**")
                _gd = pd.DataFrame(_g).pivot_table(index='mes', columns='tipo', values='importe', aggfunc='sum', fill_value=0)
                st.bar_chart(_gd.abs())
                _gd['Total'] = _gd.sum(axis=1)
                st.dataframe(_gd.round(2), width='stretch')
            else:
                st.caption("No hay gastos bancarios sin contabilizar.")

        # ── Cerrar período ─────────────────────────────────────────────
        with st.expander("💾 Cerrar período — guardar cruces en el historial", expanded=False):
            periodos_guardados = hist.listar_periodos()
            if periodos_guardados:
                st.caption(f"Períodos ya cerrados: {', '.join(periodos_guardados)}")

            _pc = previa.plan_cierre(r)
            st.markdown("**Qué se lleva al próximo período**")
            q1, q2, q3 = st.columns(3)
            q1.metric("SAP abiertas", _pc['sap_pend'], f"${_pc['sap_importe']:,.2f}", delta_color="off")
            q2.metric("Banco abiertos", _pc['bco_pend'], f"${_pc['bco_importe']:,.2f}", delta_color="off")
            q3.metric("Sin resolver (múltiples)", _pc['multiples'], delta_color="off")
            if _pc['multiples']:
                st.warning(f"Hay {_pc['multiples']} partidas MÚLTIPLES sin resolver: se cerrarían como pendientes. "
                           "Conviene resolverlas en la pestaña Corregir antes de cerrar.")
            if not _pc['cuadra']:
                st.warning(f"El cuadro no cierra: diferencia sin explicar ${_pc['dif_sin_explicar']:,.2f}.")
            if _pc['gastos_nc']:
                st.caption(f"Gastos bancarios sin contabilizar en SAP: ${_pc['gastos_nc']:,.2f} (se arrastran como pendientes del banco).")

            from datetime import date as _date
            _hoy = _date.today()
            periodo_default = f"{_hoy.year}-{_hoy.month:02d}"
            col_p1, col_p2 = st.columns([2, 1])
            with col_p1:
                periodo_input = st.text_input(
                    "Período a cerrar (AAAA-MM)",
                    value=periodo_default, key="periodo_cierre"
                )
            with col_p2:
                reemplazar = st.checkbox("Reemplazar si ya existe", key="reemplazar_periodo")

            if st.button("💾 Cerrar período y guardar", type="primary", key="btn_cerrar_periodo"):
                if reemplazar and periodo_input in periodos_guardados:
                    eliminados = hist.borrar_periodo(periodo_input)
                    st.info(f"Se eliminaron {eliminados} cruces previos del período {periodo_input}.")
                # Armar lista de cruces a guardar
                cruces_a_guardar = []
                for s in r['mayor']:
                    if s['idx'] not in r['cruces']:
                        continue
                    info = r['cruces'][s['idx']]
                    if info['nivel'] in ('REVERSION', 'CANCELACION', 'HISTORICO', 'MULTIPLES', 'DP_MULTIPLES'):
                        continue
                    bco = info.get('bco')
                    cruces_a_guardar.append({
                        'sap_key':  r['sap_key_fn'](s),
                        'bco_key':  r['bco_key_fn'](bco) if bco else '',
                        'nivel':    info['nivel'],
                        'sap_desc': s['nombre'] or s['comentario'],
                        'bco_desc': bco['concepto'] if bco else '',
                    })
                hist.guardar_periodo(cruces_a_guardar, periodo_input, usuario=_usuario_logueado)

                # Actualizar partidas abiertas: quitar cruzadas, agregar nuevas pendientes
                sap_keys_cruzadas = {c['sap_key'] for c in cruces_a_guardar if c['sap_key']}
                bco_keys_cruzadas = {c['bco_key'] for c in cruces_a_guardar if c['bco_key']}
                n_pend_sap, n_pend_bco = hist.actualizar_pendientes(
                    r['sin_sap'], r['sin_bco'],
                    sap_keys_cruzadas, bco_keys_cruzadas,
                    periodo_input,
                    r['sap_key_fn'], r['bco_key_fn'],
                )
                st.success(
                    f"✅ Período {periodo_input} cerrado — "
                    f"{len(cruces_a_guardar)} cruces guardados. "
                    f"Partidas abiertas para el próximo mes: "
                    f"{n_pend_sap} SAP / {n_pend_bco} banco."
                )

        st.divider()

        # ── Cuadro de conciliación formal ──────────────────────────────
        st.subheader("📋 Cuadro de conciliación")
        _saldo_bco  = r['SALDO_BCO']
        _saldo_sap  = r['SALDO_SAP']
        _db_c       = r['db_c']   # débitos SAP sin banco (negativo)
        _cr_c       = r['cr_c']   # créditos SAP sin banco (positivo)
        _db_nc      = r['db_nc']  # débitos banco sin SAP (negativo)
        _cr_nc      = r['cr_nc']  # créditos banco sin SAP (positivo)
        _sc_bco     = r['sc_bco']
        _sc_sap     = r['sc_sap']
        _cierra     = abs(r['dif_sin_explicar']) < 1

        col_bco, col_sap = st.columns(2)
        with col_bco:
            st.markdown("**Desde el extracto banco**")
            rows_bco = [
                ("Saldo extracto banco",                     _saldo_bco),
                ("(+) Créditos SAP no acreditados en banco", _cr_c),
                ("(+) Débitos SAP no debitados en banco",    _db_c),
                ("= **Saldo ajustado banco**",               _sc_bco),
            ]
            df_bco = pd.DataFrame(rows_bco, columns=["Concepto", "Importe"])
            df_bco["Importe"] = df_bco["Importe"].apply(lambda x: f"${x:,.2f}")
            st.table(df_bco.set_index("Concepto"))

        with col_sap:
            st.markdown("**Desde el Mayor SAP**")
            rows_sap = [
                ("Saldo Mayor SAP",                          _saldo_sap),
                ("(+) Créditos banco no contabilizados",     _cr_nc),
                ("(+) Débitos banco no contabilizados",      _db_nc),
                ("(+) Gastos bancarios no contabilizados",   r.get('gastos_nc_total', 0.0)),
                ("= **Saldo ajustado libros**",              _sc_sap),
            ]
            df_sap = pd.DataFrame(rows_sap, columns=["Concepto", "Importe"])
            df_sap["Importe"] = df_sap["Importe"].apply(lambda x: f"${x:,.2f}")
            st.table(df_sap.set_index("Concepto"))

        if abs(r['dif_apertura']) >= 0.005:
            st.info(f"Diferencia ya existente en los saldos iniciales (banco vs Mayor): ${r['dif_apertura']:,.2f}. "
                    "Es anterior a este período; se muestra aparte.")
        if _cierra:
            st.success(f"✅ La conciliación cierra — diferencia sin explicar: ${r['dif_sin_explicar']:,.2f}")
        else:
            st.error(f"⚠ Diferencia sin explicar: ${r['dif_sin_explicar']:,.2f} — revisá las partidas pendientes")

        st.divider()

        # ── Tabla de cruces automáticos ────────────────────────────────
        st.subheader("✅ Cruces automáticos")
        cruces_tabla = []
        for s in r['mayor']:
            if s['idx'] not in r['cruces']:
                continue
            info = r['cruces'][s['idx']]
            nivel = info['nivel']
            if nivel in ('REVERSION', 'CANCELACION', 'SIN_CRUCE_CONFIRMADO', 'MULTIPLES', 'DP_MULTIPLES'):
                continue
            bco = info.get('bco')
            bco_list = info.get('bco_list') or ([bco] if bco else [])
            bco_fecha  = bco['fecha']    if bco else '—'
            bco_conc   = (bco['concepto'] if len(bco_list) == 1 else
                          f"({len(bco_list)} líneas) " + (bco['concepto'] if bco else ''))
            bco_imp    = sum(e['importe'] for e in bco_list) if bco_list else 0
            dif_imp = round(s['importe'] - bco_imp, 2)
            cruces_tabla.append({
                'ID':             info.get('id', ''),
                'Nivel':          nivel,
                'Nº SAP':         s['ndoc'],
                'Fecha SAP':      s['fecha'],
                'Desc SAP':       (s['nombre'] or s['comentario'])[:40],
                'Importe SAP':    s['importe'],
                'Fecha banco':    bco_fecha,
                'Concepto banco': str(bco_conc)[:50],
                'Importe banco':  bco_imp,
                'Diferencia':     dif_imp,
                'Días dif':       info.get('dias', 0),
            })
        if cruces_tabla:
            df_cruces = pd.DataFrame(cruces_tabla)
            col_f1, col_f2 = st.columns([2, 1])
            with col_f1:
                filtro_nivel = st.multiselect(
                    "Filtrar por nivel",
                    options=sorted(df_cruces['Nivel'].unique()),
                    default=sorted(df_cruces['Nivel'].unique()),
                    key="filtro_nivel_cruces"
                )
            with col_f2:
                solo_dif = st.checkbox("Solo con diferencia de importe", key="filtro_dif_cruces")
            df_show = df_cruces[df_cruces['Nivel'].isin(filtro_nivel)]
            if solo_dif:
                df_show = df_show[df_show['Diferencia'].abs() > 1.0]
            st.dataframe(df_show, width='stretch', hide_index=True)

            # Totales de control
            tot_sap = df_show['Importe SAP'].sum()
            tot_bco = df_show['Importe banco'].sum()
            tot_dif = tot_sap - tot_bco
            c1, c2, c3 = st.columns(3)
            c1.metric("Total SAP cruzado", f"${tot_sap:,.2f}")
            c2.metric("Total banco cruzado", f"${tot_bco:,.2f}")
            c3.metric("Diferencia total", f"${tot_dif:,.2f}",
                      delta="✓ Cuadra" if abs(tot_dif) < 1 else "⚠ Revisar", delta_color="off")
            st.caption(f"{len(df_show)} cruces mostrados de {len(df_cruces)} totales")
        else:
            st.info("No hay cruces automáticos aún.")

        st.divider()
        st.subheader(f"⚠ Pendientes — {len(r['sin_sap'])} SAP / {len(r['sin_bco'])} banco")

        _hoy        = _date_cls.today()
        _notas_dict = nt.cargar_notas()

        def _edad_label(fecha):
            if not fecha or not hasattr(fecha, 'toordinal'):
                return 0
            return (_hoy - fecha).days

        def _semaforo(dias):
            if dias <= 30:  return "🟢"
            if dias <= 60:  return "🟡"
            return "🔴"

        sub1, sub2, sub3 = st.tabs(["Múltiples (revisar)", "SAP sin cruce", "Banco sin cruce"])

        with sub1:
            mult = [(s, r['cruces'][s['idx']]) for s in r['mayor']
                    if s['idx'] in r['cruces'] and r['cruces'][s['idx']]['nivel'] in ('MULTIPLES', 'DP_MULTIPLES')]
            if mult:
                df = pd.DataFrame([{
                    'Nº SAP': s['ndoc'], 'Fecha': s['fecha'],
                    'Descripción': s['nombre'] or s['comentario'],
                    'Importe': s['importe'], 'Motivo': info['motivo'],
                } for s, info in mult])
                st.dataframe(df, width='stretch', hide_index=True)
            else:
                st.success("No hay casos múltiples pendientes.")

        with sub2:
            if r['sin_sap']:
                filas = []
                for s in r['sin_sap']:
                    sk    = r['sap_key_fn'](s)
                    dias  = _edad_label(s['fecha'])
                    nota  = _notas_dict.get(sk, {}).get('nota', '')
                    filas.append({
                        '': _semaforo(dias),
                        'Tipo': s.get('tipo_doc', ''),
                        'Nº SAP': s['ndoc'],
                        'Origen': s.get('periodo_origen', ''),
                        'Fecha': s['fecha'],
                        'Vcto': s.get('fecha_vcto') or None,
                        'Días': dias,
                        'Descripción': (s['nombre'] or s['comentario'])[:45],
                        'Importe': s['importe'],
                        'Causa probable': r.get('causas_sap', {}).get(s['idx'], ''),
                        'Nota': nota,
                    })
                filas.sort(key=lambda x: x['Días'], reverse=True)
                st.dataframe(pd.DataFrame(filas), width='stretch', hide_index=True)

                st.markdown("**Agregar nota a una partida SAP**")
                opciones_sap = {
                    f"{s['ndoc']} · {s['fecha']} · ${s['importe']:,.2f}": r['sap_key_fn'](s)
                    for s in r['sin_sap']
                }
                sel_sap = st.selectbox("Partida", ["-- elegir --"] + list(opciones_sap), key="nota_sap_sel")
                txt_nota_sap = st.text_input("Nota", key="nota_sap_txt",
                                              placeholder="Ej: cheque entregado, pendiente de presentación al banco")
                if st.button("💬 Guardar nota", key="btn_nota_sap",
                              disabled=sel_sap == "-- elegir --" or not txt_nota_sap.strip()):
                    nt.guardar_nota(opciones_sap[sel_sap], txt_nota_sap, usuario=_usuario_logueado)
                    st.success("Nota guardada.")
                    st.rerun()
            else:
                st.success("Todo el Mayor SAP está cruzado.")

        with sub3:
            if r['sin_bco']:
                filas = []
                for e in r['sin_bco']:
                    bk   = r['bco_key_fn'](e)
                    dias = _edad_label(e['fecha'])
                    nota = _notas_dict.get(bk, {}).get('nota', '')
                    filas.append({
                        '': _semaforo(dias),
                        'Fecha': e['fecha'],
                        'Origen': e.get('periodo_origen', ''),
                        'Días': dias,
                        'Tipo': 'Débito' if e['importe'] < 0 else 'Crédito',
                        'Importe': e['importe'],
                        'Concepto': e['concepto'][:50],
                        'Causa probable': r.get('causas_bco', {}).get(e['idx'], ''),
                        'Nota': nota,
                    })
                filas.sort(key=lambda x: x['Días'], reverse=True)
                st.dataframe(pd.DataFrame(filas), width='stretch', hide_index=True)

                st.markdown("**Agregar nota a un movimiento banco**")
                opciones_bco = {
                    f"{e['fecha']} · ${e['importe']:,.2f} · {e['concepto'][:40]}": r['bco_key_fn'](e)
                    for e in r['sin_bco']
                }
                sel_bco = st.selectbox("Movimiento", ["-- elegir --"] + list(opciones_bco), key="nota_bco_sel")
                txt_nota_bco = st.text_input("Nota", key="nota_bco_txt",
                                              placeholder="Ej: comisión bancaria del mes, ya contabilizada")
                if st.button("💬 Guardar nota", key="btn_nota_bco",
                              disabled=sel_bco == "-- elegir --" or not txt_nota_bco.strip()):
                    nt.guardar_nota(opciones_bco[sel_bco], txt_nota_bco, usuario=_usuario_logueado)
                    st.success("Nota guardada.")
                    st.rerun()
            else:
                st.success("Todo el extracto está cruzado.")

# ══════════════════════════════════════════════════════════════════════
# TAB 3 — CORREGIR (el corazón del feedback loop)
# ══════════════════════════════════════════════════════════════════════
with tab_corregir:
    r = st.session_state.resultado
    if not r:
        st.info("Primero hacé una conciliación en la pestaña Cargar.")
    else:
        st.subheader("Corregí lo que el motor no resolvió solo")
        st.caption(
            "Cada corrección que hagas acá queda guardada. Periódicamente se revisa "
            "ese historial (con ayuda de Claude) para mejorar las reglas del motor."
        )

        usuario = _usuario_logueado

        # ── A. Resolver MÚLTIPLES: revisión en tabla + acciones en lote ──
        st.markdown("### 1. Casos MÚLTIPLES sin decidir")
        filas_all = rv.filas_multiples(r, r['sap_key_fn'], r['bco_key_fn'])
        n_dp_mult = sum(1 for v in r['cruces'].values() if v['nivel'] == 'DP_MULTIPLES')

        if not filas_all and not n_dp_mult:
            st.success("No hay MÚLTIPLES pendientes de decisión.")
        if filas_all:
            st.caption("Revisá en tabla, filtrá, seleccioná filas y decidí en lote. "
                       "Cada decisión queda registrada y se aplica al instante.")
            f1, f2, f3, f4 = st.columns([2, 1, 1, 2])
            with f1:
                cat_sel = st.multiselect("Categoría", rv.CATEGORIAS, key="rv_cat")
            with f2:
                tipo_sel = st.multiselect("Tipo", sorted({f['Tipo'] for f in filas_all}), key="rv_tipo")
            with f3:
                mes_sel = st.multiselect("Mes", sorted({f['Mes'] for f in filas_all}), key="rv_mes")
            with f4:
                txt_sel = st.text_input("Buscar (Nº, descripción, banco)", key="rv_txt")
            g1, g2 = st.columns(2)
            with g1:
                max_d = st.slider("Solo sugeridos a ≤ N días de la fecha SAP (0 = sin límite)", 0, 60, 0, key="rv_dias")
            with g2:
                un_cand = st.checkbox("Solo casos con un único candidato", key="rv_unico")
            filas = rv.filtrar(filas_all, cat_sel, tipo_sel, mes_sel, txt_sel,
                               max_dias=max_d if max_d else None, solo_un_candidato=un_cand)

            resumen = pd.DataFrame(filas_all).groupby('Categoría').size().rename('Casos').reset_index() \
                if filas_all else None
            st.caption(f"{len(filas)} de {len(filas_all)} casos con los filtros actuales. Por categoría: "
                       + " · ".join(f"{a}: {b}" for a, b in zip(resumen['Categoría'], resumen['Casos'])))

            cols_vis = ['Categoría', 'Tipo', 'Nº SAP', 'Fecha', 'Importe', 'Descripción',
                        'Candidatos', 'Sugerido (banco)', 'Días', 'Por qué']
            df_rv = pd.DataFrame(filas)[cols_vis] if filas else pd.DataFrame(columns=cols_vis)
            evento = st.dataframe(df_rv, hide_index=True, width='stretch', on_select='rerun',
                                  selection_mode='multi-row', key='rv_tabla',
                                  column_config={'Importe': st.column_config.NumberColumn(format="$ %.2f"),
                                                 'Fecha': st.column_config.DateColumn(format="DD/MM/YYYY")})
            sel = [filas[i] for i in evento.selection.rows] if filas else []

            a1, a2, a3 = st.columns(3)
            if a1.button(f"✅ Aceptar sugerido ({len(sel)} seleccionadas)", disabled=not sel, type="primary",
                         key="rv_acept_sel"):
                ok_, omit = rv.aceptar_lote(sel, fb, usuario)
                _recalcular()
                st.session_state['rv_msg'] = f"Aceptadas {ok_}. Omitidas por compartir el mismo movimiento de banco: {len(omit)}."
                st.rerun()
            if a2.button(f"🚫 Sin contraparte ({len(sel)} seleccionadas)", disabled=not sel, key="rv_desc_sel"):
                n = rv.descartar_lote(sel, fb, usuario)
                _recalcular()
                st.session_state['rv_msg'] = f"{n} casos confirmados sin contraparte."
                st.rerun()
            with a3:
                conf = st.checkbox(f"Confirmo aceptar el sugerido en las {len(filas)} filtradas", key="rv_conf")
                if st.button("✅✅ Aceptar todas las filtradas", disabled=not (conf and filas), key="rv_acept_todas"):
                    ok_, omit = rv.aceptar_lote(filas, fb, usuario)
                    _recalcular()
                    st.session_state['rv_msg'] = f"Aceptadas {ok_}. Omitidas por compartir el mismo movimiento de banco: {len(omit)}."
                    st.rerun()
            if st.session_state.get('rv_msg'):
                st.success(st.session_state.pop('rv_msg'))
            if filas:
                buf_rv = io.BytesIO()
                pd.DataFrame(filas)[cols_vis].to_excel(buf_rv, index=False, sheet_name='MULTIPLES')
                st.download_button("⬇️ Exportar lo filtrado (Excel)", buf_rv.getvalue(),
                                   file_name="multiples_filtrados.xlsx", key="rv_export")

            # Detalle de una sola fila seleccionada: elegir otro candidato del banco
            if len(sel) == 1:
                f = sel[0]
                s = next(x for x in r['mayor'] if x['idx'] == f['_sidx'])
                info = r['cruces'][s['idx']]
                st.markdown(f"**Detalle de {s['ndoc']} · {s['fecha']:%d/%m/%Y} · ${s['importe']:,.2f}** — elegí otro movimiento si el sugerido no es")
                cands = [e for e in info.get('candidatos', []) if (e['importe'] > 0) == (s['importe'] > 0)] or \
                        [e for e in r['extracto'] if not e['gasto'] and abs(abs(e['importe']) - abs(s['importe'])) < 1.0]
                opciones = {f"{e['fecha']:%d/%m/%Y} · ${e['importe']:,.2f} · {e['concepto'][:70]}": e for e in cands}
                el = st.selectbox("Movimiento del banco", ["-- elegir --"] + list(opciones), key=f"rv_det_{s['idx']}")
                mot = st.text_input("¿Por qué? (queda registrado)", key=f"rv_mot_{s['idx']}")
                if st.button("Confirmar este cruce", disabled=el == "-- elegir --", key=f"rv_ok_{s['idx']}"):
                    e = opciones[el]
                    fb.registrar_correccion(tipo='cruce_manual', sap_key=r['sap_key_fn'](s), bco_key=r['bco_key_fn'](e),
                                            sap_desc=s['nombre'] or s['comentario'], bco_desc=e['concepto'],
                                            motivo_operador=mot, usuario=usuario)
                    _recalcular()
                    st.rerun()

        # DP con varias combinaciones posibles: se resuelven de a uno
        for s in [x for x in r['mayor'] if r['cruces'].get(x['idx'], {}).get('nivel') == 'DP_MULTIPLES']:
            info = r['cruces'][s['idx']]
            with st.expander(f"DP · {s['ndoc']} · {s['fecha']} · ${s['importe']:,.2f} — varias combinaciones posibles"):
                st.caption(info['motivo'])
                combos = info.get('candidatos', [])
                opc_dp = {" + ".join(f"{e['fecha']:%d/%m} ${e['importe']:,.2f}" for e in c): c for c in combos}
                el_dp = st.selectbox("¿Qué combinación de acreditaciones es la correcta?",
                                      ["-- elegir --"] + list(opc_dp), key=f"seldp_{s['idx']}")
                mot_dp = st.text_input("¿Por qué? (queda registrado)", key=f"motdp_{s['idx']}")
                if st.button("✅ Confirmar combinación", key=f"btn_dp_{s['idx']}", disabled=el_dp == "-- elegir --"):
                    c = opc_dp[el_dp]
                    fb.registrar_correccion(
                        tipo='cruce_manual', sap_key=r['sap_key_fn'](s),
                        bco_key=r['bco_key_fn'](c[0]), bco_keys=[r['bco_key_fn'](e) for e in c],
                        sap_desc=s['nombre'] or s['comentario'], bco_desc=f"{len(c)} acreditaciones",
                        motivo_operador=mot_dp, usuario=usuario)
                    _recalcular()
                    st.rerun()

        st.divider()

        # ── B. Marcar cruces del motor que están MAL ──────────────────
        st.markdown("### 2. Marcar un cruce automático como incorrecto")
        st.caption("Si ves un EXACTO/FECHA/DP mal hecho, marcalo acá para que se revise la regla.")
        cruces_reales = [(s, r['cruces'][s['idx']]) for s in r['mayor']
                          if s['idx'] in r['cruces']
                          and r['cruces'][s['idx']]['nivel'] not in ('REVERSION', 'CANCELACION', 'SIN_CRUCE_CONFIRMADO',
                                                                       'MULTIPLES', 'DP_MULTIPLES')]
        if cruces_reales:
            opciones_c = {f"{info.get('id', '')} · {s['ndoc']} · {s['fecha']} · ${s['importe']:,.2f} · {info['nivel']}": (s, info)
                          for s, info in cruces_reales}
            elegido_c = st.selectbox("Elegí el cruce a marcar como incorrecto",
                                      options=["-- elegir --"] + list(opciones_c.keys()))
            if elegido_c != "-- elegir --":
                s_sel, info_sel = opciones_c[elegido_c]
                st.write(f"Cruzado con: {info_sel['bco']['concepto'] if info_sel.get('bco') else '(múltiples líneas)'}")
                motivo3 = st.text_area("¿Por qué está mal? ¿Cuál sería el correcto?")
                if st.button("🚩 Marcar como incorrecto"):
                    fb.registrar_correccion(
                        tipo='cruce_incorrecto',
                        sap_key=r['sap_key_fn'](s_sel),
                        bco_key=r['bco_key_fn'](info_sel['bco']) if info_sel.get('bco') else None,
                        sap_desc=s_sel['nombre'] or s_sel['comentario'],
                        motivo_operador=motivo3, usuario=usuario,
                    )
                    st.success("Guardado para revisión.")

        st.divider()

        # ── B2. Control por muestreo de cruces por fecha ───────────────
        st.markdown("### 2b. Control por muestreo (cruces por fecha)")
        _muestra, _total_f = tb.muestra_fecha(r, n=15)
        st.caption(f"Hay {_total_f} cruces con mismo importe y fecha distinta. Revisá una muestra fija de {len(_muestra)}; "
                   "si alguno está mal, marcalo y el motor no vuelve a proponer ese par.")
        if _muestra:
            _dfm = pd.DataFrame([{ 'ID': f['id'], 'Importe': f['importe'], 'SAP': f['sap_fecha'].strftime('%d/%m/%Y'),
                                   'Banco': f['bco_fecha'].strftime('%d/%m/%Y'), 'Días': f['dias'],
                                   'Detalle SAP': f['sap'], 'Detalle banco': f['banco']} for f in _muestra])
            _sel = st.dataframe(_dfm, hide_index=True, width='stretch', on_select='rerun',
                                selection_mode='multi-row', key='tabla_muestra')
            _rows = _sel.selection.rows if _sel and _sel.selection else []
            if _rows and st.button(f"🚩 Marcar {len(_rows)} como incorrectos", key='btn_muestra_mal'):
                for i in _rows:
                    f = _muestra[i]
                    fb.registrar_correccion(tipo='cruce_incorrecto', sap_key=f['sap_key'], bco_key=f['bco_key'],
                                            sap_desc=f['sap_desc'], bco_desc=f['bco_desc'],
                                            motivo_operador='Marcado en control por muestreo', usuario=usuario)
                _recalcular()
                st.rerun()

        st.divider()

        # ── B3. Historial de correcciones y deshacer ───────────────────
        st.markdown("### 2c. Historial de correcciones (deshacer)")
        _act = list(reversed(fb.cargar_feedback_activo()))[:30]
        if not _act:
            st.caption("Todavía no hay correcciones vigentes.")
        else:
            st.caption("Últimas correcciones vigentes. Deshacer no borra nada: queda registrada la anulación.")
            for _i, _c in enumerate(_act):
                _cols = st.columns([5, 1])
                _cols[0].write(f"`{_c['timestamp'][:16]}` · {_c.get('usuario') or '—'} · **{_c['tipo']}** · "
                               f"{(_c.get('sap_desc') or _c.get('motivo_operador') or '')[:70]}")
                if _c['tipo'] != 'patron_nuevo' and _cols[1].button("↩️ Deshacer", key=f"undo_{_i}_{_c['timestamp']}"):
                    fb.deshacer(_c['timestamp'], usuario=usuario)
                    _recalcular()
                    st.rerun()

        st.divider()

        # ── C. Patrón nuevo / comentario libre ─────────────────────────
        st.markdown("### 3. Reportar un patrón nuevo")
        st.caption("Por ejemplo: un tipo de gasto bancario que no se detectó, un proveedor con lógica especial, etc.")
        patron_txt = st.text_area("Describí el patrón nuevo", key="patron_libre")
        if st.button("📝 Guardar patrón nuevo"):
            fb.registrar_correccion(tipo='patron_nuevo', motivo_operador=patron_txt, usuario=usuario)
            st.success("Guardado para revisión.")

# ══════════════════════════════════════════════════════════════════════
# TAB 4 — DESCARGAR
# ══════════════════════════════════════════════════════════════════════
with tab_descargar:
    r = st.session_state.resultado
    if not r:
        st.info("Primero hacé una conciliación.")
    else:
        st.subheader("Descargar Excel de resultado")
        st.caption("7 solapas: RESUMEN, PENDIENTES, CRUCES, REVERSIONES, GASTOS BANCARIOS, MAYOR, EXTRACTO")

        wb = excel_export.generar_excel(r, banco_nombre=st.session_state.banco_nombre)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        nombre_archivo = f"{st.session_state.banco_nombre}_CONCILIACION_{datetime.now().strftime('%Y%m%d')}.xlsx"
        st.download_button(
            "⬇️ Descargar Excel", data=buf, file_name=nombre_archivo,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
        )

        if abs(r['dif_sin_explicar']) < 1:
            st.success("✓ La conciliación cierra en cero.")
        else:
            st.warning(f"⚠ Diferencia de ${r['dif_sin_explicar']:,.2f} — revisá los pendientes antes de cerrar el período.")

# ══════════════════════════════════════════════════════════════════════
# SIDEBAR — resumen de feedback acumulado
# ══════════════════════════════════════════════════════════════════════
with st.sidebar:
    st.write(f"👤 **{st.session_state.get('name', '')}**")
    authenticator.logout("Cerrar sesión", "sidebar")
    st.divider()
    st.header("📋 Feedback acumulado")
    registros = fb.cargar_feedback_activo()
    st.metric("Total de correcciones registradas", len(registros))
    pendiente_revision = fb.resumen_feedback_pendiente_revision()
    st.metric("Pendientes de revisar (patrones/errores)", len(pendiente_revision))
    st.caption(
        "Este archivo (`feedback/feedback.jsonl`) es lo que se lleva a una "
        "sesión de Claude cada tanto para mejorar las reglas del motor. "
        "La app en sí no usa IA — es reglas fijas + corrección manual."
    )
    if registros:
        with st.expander("Ver últimas 10 correcciones"):
            for reg in registros[-10:]:
                st.text(f"[{reg['tipo']}] {reg.get('motivo_operador','')[:80]}")
