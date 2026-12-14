"""Simulación a escala real (≈880 SAP vs ≈1.300 banco por semana) con verdad
conocida: mide que el motor no produzca cruces falsos."""
import random
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import motor  # noqa: E402

NOMBRES = ['ACME', 'MURESCO', 'FERRETERIA SUR', 'LOPEZ HNOS', 'DISTRIBUIDORA NORTE', 'ELECTRO SA',
           'CONSTRUCTORA ANDES', 'LUMINARIAS DEL PLATA', 'CABLES ARGENTINOS', 'OBRAS Y SERVICIOS']


def _simular(seed, n_pares=800, n_ruido_bco=400, n_ruido_sap=60, n_dp=20):
    rnd = random.Random(seed)
    d0 = date(2026, 3, 2)
    mayor, extracto, verdad = [], [], {}
    i_s = i_b = 0

    def sap(f, ndoc, nombre, imp, coment='', vcto=None):
        nonlocal i_s
        i_s += 1
        mayor.append({'idx': i_s, 'fecha': f, 'fecha_vcto': vcto, 'ndoc': ndoc, 'nro_doc': ndoc,
                      'tipo_doc': ndoc[:2], 'folio': '', 'comentario': coment, 'nombre': nombre,
                      'importe': round(imp, 2), 'saldo': 0.0})
        return i_s

    def bco(f, conc, imp, info=''):
        nonlocal i_b
        i_b += 1
        extracto.append({'idx': i_b, 'fecha': f, 'concepto': conc, 'info': info, 'debito': 0, 'credito': 0,
                         'saldo': 0, 'importe': round(imp, 2), 'gasto': motor.es_gasto(conc)})
        return i_b

    for k in range(n_pares):
        f = d0 + timedelta(days=rnd.randint(0, 6))
        nombre = rnd.choice(NOMBRES)
        redondo = rnd.random() < 0.25
        imp = rnd.choice([10000, 25000, 50000, 100000, 150000]) if redondo else rnd.randint(1000, 2_000_000) + rnd.randint(1, 99) / 100
        if rnd.random() < 0.5:
            si = sap(f, f'PR {7000 + k}', nombre, imp)
            conc = rnd.choice([f'Transf. Inmediata {nombre}', 'Transferencia inmediata', 'Credito inmediato DEBIN'])
            bi = bco(f + timedelta(days=rnd.randint(0, 2)), conc, imp)
        else:
            si = sap(f, f'PP {5000 + k}', nombre, -imp)
            conc = rnd.choice([f'Transf. a {nombre}', 'Transferencia a terceros', f'Debito automatico {nombre}'])
            bi = bco(f + timedelta(days=rnd.randint(0, 2)), conc, -imp)
        verdad[si] = {bi}
    for k in range(n_dp):
        f = d0 + timedelta(days=rnd.randint(0, 6))
        partes = [rnd.randint(5000, 400000) + rnd.randint(0, 99) / 100 for _ in range(rnd.randint(1, 4))]
        si = sap(f, f'DP {300 + k}', '', sum(partes), 'Deposito cheques')
        verdad[si] = {bco(f + timedelta(days=rnd.randint(0, 2)), 'ECHQ Acreditacion', p) for p in partes}
    # ruido: movimientos sin contraparte, con importes que a veces coinciden con otros
    imps = [abs(s['importe']) for s in mayor]
    for _ in range(n_ruido_bco):
        imp = rnd.choice(imps) if rnd.random() < 0.15 else rnd.randint(1000, 900000) + rnd.randint(0, 99) / 100
        sign = rnd.choice([1, -1])
        bco(d0 + timedelta(days=rnd.randint(0, 8)), rnd.choice(['Transferencia inmediata', 'ECHQ Acreditacion',
                                                                'Debito automatico VARIOS']), sign * imp)
    for k in range(n_ruido_sap):
        imp = rnd.choice(imps) if rnd.random() < 0.15 else rnd.randint(1000, 900000) + rnd.randint(0, 99) / 100
        sap(d0 + timedelta(days=rnd.randint(0, 6)), f'PP {9000 + k}', rnd.choice(NOMBRES), -imp)
    return mayor, extracto, verdad


def test_cero_cruces_falsos_a_escala():
    for seed in range(8):
        mayor, extracto, verdad = _simular(seed)
        r = motor.conciliar(mayor, extracto, 0.0)
        falsos, correctos, coincidencias = [], 0, 0
        duenos = set().union(*verdad.values())
        for s in mayor:
            info = r['cruces'].get(s['idx'])
            if not info or info['nivel'] in motor.NIVELES_PENDIENTES or not info.get('bco'):
                continue
            got = {e['idx'] for e in (info.get('bco_list') or [info['bco']])}
            if got == verdad.get(s['idx']):
                correctos += 1
            elif s['idx'] not in verdad and not (got & duenos):
                # partida de ruido cruzada con una línea de ruido por coincidencia exacta
                # de importe y fecha: indetectable sin más datos, queda como nivel FECHA
                assert info['nivel'] == 'FECHA'
                coincidencias += 1
            else:
                # un cruce entre dos líneas indistinguibles (mismo importe, fecha y texto) no es falso
                esperado = verdad.get(s['idx'], set())
                gemelas = all(any(abs(e['importe'] - x['importe']) < 0.01 and e['fecha'] == x['fecha']
                                  and e['concepto'] == x['concepto']
                                  for x in extracto if x['idx'] in esperado)
                              for e in extracto if e['idx'] in got)
                if not gemelas:
                    falsos.append((s['ndoc'], info['nivel'], info['motivo']))
        cobertura = correctos / len(verdad)
        print(f"seed {seed}: correctos={correctos}/{len(verdad)} ({cobertura:.0%}) falsos={len(falsos)} coincidencias={coincidencias} "
              f"multiples={r['stats']['multiples']}")
        assert not falsos, falsos[:5]
        assert cobertura > 0.70
