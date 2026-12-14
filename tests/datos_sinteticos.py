"""Genera un MAYOR.csv y un EXTRACTO.csv sintéticos con formato Credicoop / SAP B1
que cubren todos los patrones conocidos. Los saldos son consistentes, así que
el cuadro de conciliación debe cerrar en 0 exacto."""
from datetime import date, timedelta

HDR_MAYOR = ("Fecha de contabilización;Fecha de vencimiento;Serie;Nº documento;Folio;Cuenta;"
             "Código de transacción;Proyecto;Comentarios;No sec.;Cuenta asociada;Indicador;"
             "Nombre de cuenta de contrapartida;Cargo/Abono (ML);Saldo acumulado (ML)")


def _ar(v):
    s = f"{abs(v):,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
    return ('-' if v < 0 else '') + s


def movimientos():
    d = date(2026, 3, 2)
    D = lambda n: d + timedelta(days=n)
    sap, bco = [], []   # sap: (fecha, vcto, ndoc, coment, nombre, importe) ; bco: (fecha, concepto, info, importe)
    # 1 PR con CUIT
    sap.append((D(0), None, 'PR 7001', 'Cobro cliente 30712345678', 'ACME SA', 152340.55))
    bco.append((D(0), 'Transf. Interbanking - Distinto Titular 30712345678', 'ACME SA', 152340.55))
    # 2 PP con vencimiento = ECHEQ debitado al vencimiento
    sap.append((D(1), D(20), 'PP 5001', 'Pago proveedor', 'MURESCO S.A.', -88412.10))
    bco.append((D(20), 'ECHEQ PAGADO NRO 123 MURESCO SOCIEDAD ANONIMA', '', -88412.10))
    # 3 DP con dos acreditaciones del mismo depósito
    sap.append((D(2), None, 'DP 300', 'Depósito cheques', '', 500000.00))
    bco.append((D(3), 'ECHQ Acreditacion Dep:1739939418', '', 300000.00))
    bco.append((D(3), 'ECHQ Acreditacion Dep:1739939418', '', 200000.00))
    # 4 Dos SAP mismo importe redondo, mismo día, sin CUIT -> NO debe adivinar
    sap.append((D(4), None, 'PR 7002', 'Cobro', 'CLIENTE UNO', 50000.00))
    sap.append((D(4), None, 'PR 7003', 'Cobro', 'CLIENTE DOS', 50000.00))
    bco.append((D(4), 'Transferencia inmediata', '', 50000.00))
    bco.append((D(4), 'Transferencia inmediata', '', 50000.00))
    # 5 Cancelación contable (PP cargado y revertido)
    sap.append((D(5), None, 'PP 5002', 'Pago anulado', 'PROVEEDOR X', -12000.00))
    sap.append((D(5), None, 'PP 5002', 'Pago anulado', 'PROVEEDOR X', 12000.00))
    # 6 Sueldos: AS 100 y su duplicado AS 99 (número menor es el original -> 99)
    for nom, imp in [('PEREZ', -812345.67), ('GOMEZ', -765432.10)]:
        sap.append((D(6), None, 'AS 99', 'Sueldos a pagar', 'Sueldos a pagar', imp))
        sap.append((D(6), None, 'AS 100', 'Sueldos a pagar', 'Sueldos a pagar', imp))
        bco.append((D(6), f'Transf-HAB-{nom}', '', imp))
    # 7 Multi-SAP: 3 pólizas = 1 débito automático
    for n, imp in [('PP 5010', -100000.01), ('PP 5011', -200000.02), ('PP 5012', -503398.02)]:
        sap.append((D(7), None, n, 'Poliza', 'INTEGRITY SEGUROS', imp))
    bco.append((D(9), 'Debito automatico INTEGRITY SEGUROS', '', -803398.05))
    # 8 Gastos bancarios + asiento de gastos en SAP por el total del mes
    gastos = [(D(1), 'Impuesto Ley 25.413 Ali Gral s/Debitos', -530.47),
              (D(8), 'Percepcion Ingresos Brutos SIRCREB', -1210.33),
              (D(15), 'IVA Alicuota Comision', -88.20),
              (D(15), 'Comision por mantenimiento de cuenta', -420.00)]
    for f, c, imp in gastos:
        bco.append((f, c, '', imp))
    sap.append((D(25), None, 'PP 5020', 'Gastos bancarios marzo', 'BANCO CREDICOOP', round(sum(g[2] for g in gastos), 2)))
    # 9 Trampa de orden: dos SAP mismo importe con nombres distintos
    sap.append((D(10), None, 'PR 7010', 'Cobro', 'LOPEZ HERMANOS SRL', 23456.78))
    sap.append((D(12), None, 'PR 7011', 'Cobro', 'FERRETERIA SUR', 23456.78))
    bco.append((D(12), 'Transf. Inmediata FERRETERIA SUR', '', 23456.78))
    bco.append((D(10), 'Transf. Inmediata LOPEZ HERMANOS', '', 23456.78))
    # 10 Pendientes genuinos
    sap.append((D(27), None, 'PR 7020', 'Cobro en tránsito', 'CLIENTE TRES', 77777.77))      # en tránsito
    sap.append((D(14), D(60), 'PP 5030', 'Cheque diferido', 'PROVEEDOR Y', -45000.50))     # vence después
    bco.append((D(16), 'Transf. Interbanking 30799999998', 'DESCONOCIDO', 61000.40))        # cobro no registrado
    bco.append((D(17), 'Debito automatico TELEFONICA', '', -15999.99))                       # débito no registrado
    # 11 Importe igual fuera de tolerancia (transferencia, 3 días de tolerancia)
    sap.append((D(2), None, 'PR 7030', 'Cobro', 'CLIENTE CUATRO', 9876.54))
    bco.append((D(14), 'Transferencia inmediata', '', 9876.54))
    return sap, bco


def escribir(dir_, formato_fecha_bco='yyyymmdd'):
    sap, bco = movimientos()
    sap = sorted(sap, key=lambda x: (x[0], x[2]))
    bco = sorted(bco, key=lambda x: x[0])
    saldo = 0.0
    lineas = [HDR_MAYOR, "Activo;;;;;;;;Saldo de apertura;;;;;0,00;0,00"]
    for f, v, n, com, nom, imp in sap:
        saldo = round(saldo + imp, 2)
        lineas.append(';'.join([f.strftime('%d/%m/%Y'), v.strftime('%d/%m/%Y') if v else f.strftime('%d/%m/%Y'),
                                'Primario', n, '', '1.1.010.20.110', '', '', com, '', '', '', nom, _ar(imp), _ar(saldo)]))
    pm = dir_ / 'MAYOR.csv'
    pm.write_bytes('\n'.join(lineas).encode('cp1252'))
    sb = 0.0
    lb = ['Fecha;Concepto;Nro. Cpbte.;Débito;Crédito;Saldo;Información complementaria']
    lb.append('20260301;SALDO INICIAL;;;;0,00;')
    for f, c, info, imp in bco:
        sb = round(sb + imp, 2)
        fs = f.strftime('%Y%m%d') if formato_fecha_bco == 'yyyymmdd' else f"{f.month}/{f.day}/{f.year}"
        lb.append(';'.join([fs, c, '', _ar(-imp) if imp < 0 else '', _ar(imp) if imp > 0 else '', _ar(sb), info]))
    pb = dir_ / 'EXTRACTO.csv'
    pb.write_bytes('\n'.join(lb).encode('utf-8-sig'))
    return pm, pb, saldo, sb
