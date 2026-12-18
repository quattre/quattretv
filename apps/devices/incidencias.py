"""
Incidencias del equipo: lo que le pasa al aparato aparte de los cortes de
conexion (esos estan en cortes.py), para la ficha del panel y la lista de
Dispositivos.

Lo pidio Sergio el 04/12/2026: la tele LG de la oficina se quedaba sin
señal, un cliente veia cortes que eran parpadeos del HDMI... y nada de eso se
veia en el panel; habia que buscarlo en el registro del servidor.

Sale de lo que el portal ya cuenta con type=stb&action=log (handle_log):
  - "hdmi fuera" / "hdmi vuelve ..."   la tele se desconecta del deco o
                                        parpadea (eventos 33 y 32 del MAG)
  - "equipo encendido"                  el portal arranca en un navegador
                                        nuevo: se ha encendido, reiniciado o
                                        desenchufado (no cuenta salir de reposo)
  - "repro evento 5 N ms CANAL ["       la imagen se corta despues de N ms
                                        viendo el canal (el portal la vuelve a
                                        pedir sola)
  - "ventana=... vmode=576i ..."        el deco saca SD: hay teles (la LG de
                                        la oficina) que se quedan sin señal
  - "equipo modelo=... ver=N"           cambio de firmware
Las seguidas del mismo tipo (menos de JUNTAS entre una y otra) van en la
misma fila, con cuantas veces.
"""
import re
from datetime import timedelta

from django.utils import timezone

from .models import IncidenciaEquipo

JUNTAS = timedelta(minutes=15)
PROBLEMAS = ('imagen', 'hdmi_parpadeo', 'sd')     # lo demas lo hace el cliente o es normal
CORTE_MINIMO = 10000          # ms viendo el canal: menos es zapping o no arrancar
COLORES = {
    'hdmi': 'bg-orange-100 text-orange-800',
    'hdmi_parpadeo': 'bg-yellow-100 text-yellow-800',
    'arranque': 'bg-blue-100 text-blue-800',
    'imagen': 'bg-red-100 text-red-800',
    'sd': 'bg-purple-100 text-purple-800',
    'firmware': 'bg-green-100 text-green-800',
}


def apuntar(device, tipo, detalle='', juntas=JUNTAS, ahora=None):
    """Una incidencia; si hay una igual hace poco, suma una vez mas a esa."""
    ahora = ahora or timezone.now()
    ultima = (IncidenciaEquipo.objects
              .filter(device=device, tipo=tipo, fin__gte=ahora - juntas)
              .order_by('-fin').first())
    if ultima:
        ultima.veces += 1
        ultima.fin = ahora
        if detalle:
            ultima.detalle = detalle[:200]
        ultima.save(update_fields=['veces', 'fin', 'detalle'])
        return ultima
    return IncidenciaEquipo.objects.create(device=device, tipo=tipo, inicio=ahora, fin=ahora,
                                           detalle=detalle[:200])


# La fila "hdmi" de cada aparato pasa por estos estados (en su detalle):
FUERA = 'La tele se ha apagado o desconectado del deco (HDMI)'          # ahora no hay tele
VOLVIO = FUERA + '; volvio tras '                                       # + cuanto estuvo fuera
PARPADEO = 'El HDMI se fue un momento y volvio enseguida (ver Parpadeo del HDMI)'
APAGADA = ('La tele esta apagada o en reposo con el deco encendido: avisa de que se va y vuelve '
           'cada pocos segundos (normal en algunas teles)')
SERIE = timedelta(minutes=5)       # sin avisos durante esto, la tanda de la tele apagada se acaba
LARGO = 5000                       # ms fuera: menos es un parpadeo
# De 5 s a 1 min fuera, y sin otro aviso en los 15 min siguientes (si lo hay
# es la tele apagada que avisa una y otra vez y pasa a APAGADA), casi nunca es
# apagar la tele: es un negro que el cliente ve (18/12/2026, deco 930 "se
# queja de pantallazos en negro" y no salia nada en "Solo problemas").
CORTO_MAX = 60000
CORTO = ' (si nadie ha tocado la tele, el cliente ha visto negro: cable, entrada o ahorro de energia de la tele)'
AL_ENCENDER = ', al encender el deco'       # la tele y el deco se conectan al arrancar: es normal
RX_CORTO = r'volvio tras [0-9]+ s( \(|$)'   # los de 5 s a 1 min, sin AL_ENCENDER


def _recien_encendido(device, ahora):
    return IncidenciaEquipo.objects.filter(device=device, tipo='arranque',
                                           fin__gte=ahora - timedelta(minutes=2)).exists()


def _ultima_hdmi(device):
    return IncidenciaEquipo.objects.filter(device=device, tipo='hdmi').order_by('-fin').first()


def _en_tanda(u, ahora):
    return bool(u and u.detalle == APAGADA and ahora - u.fin <= SERIE)


def tele_apagada(device, ahora=None):
    """
    La tele no esta: se ha ido y no ha vuelto, o esta en una tanda de
    "fuera/vuelve". Hay teles que, apagadas con el deco encendido, sueltan y
    cogen el HDMI cada 10-30 s toda la noche: 1.420 "tele desconectada" en un
    deco en 15 h (07/12/2026, "hay cosas que no tienen sentido"). Mientras
    dura, ni los parpadeos ni los cortes de imagen son de nadie mirando.
    """
    ahora = ahora or timezone.now()
    u = _ultima_hdmi(device)
    if not u:
        return False
    if u.detalle == FUERA:
        return ahora - u.fin <= timedelta(hours=12)
    return _en_tanda(u, ahora)


def _tele_fuera(device):
    """
    Una fila por cada vez que se apaga la tele, aunque avise cien veces: si
    hace poco que volvio de un apagado de verdad (5 s o mas) y se vuelve a ir,
    es la tele apagada que avisa una y otra vez (APAGADA). Tras un parpadeo se
    reutiliza la fila: los parpadeos se cuentan en la suya.
    """
    ahora = timezone.now()
    u = _ultima_hdmi(device)
    reciente = u and u.fin >= ahora - JUNTAS
    if reciente and (u.detalle == APAGADA or u.detalle.startswith(VOLVIO)):
        u.detalle = APAGADA
    elif reciente and u.detalle in (PARPADEO, FUERA):
        u.detalle = FUERA
    else:
        return IncidenciaEquipo.objects.create(device=device, tipo='hdmi', inicio=ahora, fin=ahora, detalle=FUERA)
    u.fin = ahora
    u.save(update_fields=['fin', 'detalle'])
    return u


def _tele_vuelve(device, ms):
    """Devuelve True si es un parpadeo con la tele encendida (hay que apuntarlo)."""
    ahora = timezone.now()
    u = _ultima_hdmi(device)
    if not u or ahora - u.fin > timedelta(hours=12):
        return ms < LARGO
    if _en_tanda(u, ahora):
        u.fin = ahora
        u.save(update_fields=['fin'])
        return False
    if ms >= LARGO:
        u.detalle = VOLVIO + _minutos(ms)
        if ms < CORTO_MAX:
            u.detalle += AL_ENCENDER if _recien_encendido(device, ahora) else CORTO
    else:
        u.detalle = PARPADEO
    u.fin = ahora
    u.save(update_fields=['detalle', 'fin'])
    return ms < LARGO


def _salida_sd(device, antes, sd, ts):
    """
    Una fila por cada vez que se queda en SD. Hay decos que dicen 1080p y 576i
    alternando cada 30 s durante horas (el 338, MAG540, 07-08/12/2026: 1.581
    cambios); eso es una sola incidencia que dura, no 790.
    """
    ahora = timezone.now()
    u = (IncidenciaEquipo.objects.filter(device=device, tipo='sd', fin__gte=ahora - timedelta(hours=1))
         .order_by('-fin').first())
    if not u:
        return IncidenciaEquipo.objects.create(
            device=device, tipo='sd', inicio=ahora, fin=ahora,
            detalle=('Saca %s por HDMI (estaba en %s, configurado %s): imagen peor, y hay teles que se quedan '
                     'sin señal. Arreglo: Recuperar imagen, o desenchufarlo con la tele encendida' % (sd, antes, ts))[:200])
    if ahora - u.fin <= timedelta(minutes=2):
        u.detalle = ('Salta entre %s y %s una y otra vez (configurado %s): la tele o el cable HDMI. '
                     'Probar otro cable u otra entrada de la tele' % (antes, sd, ts))[:200]
    elif ahora - u.fin >= timedelta(minutes=10):
        u.veces += 1
    u.fin = ahora
    u.save(update_fields=['veces', 'fin', 'detalle'])
    return u


def _minutos(ms):
    s = ms // 1000
    if s < 60:
        return '%d s' % s
    if s < 3600:
        return '%d min' % (s // 60)
    return '%d h %02d min' % (s // 3600, s % 3600 // 60)


def desde_diag(device, datos, equipo_antes=None):
    """Mira una linea que manda el portal y apunta la incidencia, si la hay."""
    if not device or not datos:
        return
    if datos.startswith('hdmi fuera'):
        _tele_fuera(device)
        return
    if datos.startswith('hdmi vuelve'):
        m = re.search(r'tras (\d+) ms', datos)
        if not m:
            # "sin 33": el deco repite que hay tele sin haberla perdido (los
            # MAG540 cada 13 s en algunas teles). La imagen no se va: no es nada.
            return
        ms = int(m.group(1))
        if _tele_vuelve(device, ms) and not _recien_encendido(device, timezone.now()):
            apuntar(device, 'hdmi_parpadeo',
                    'El HDMI ha parpadeado (%d ms) con la tele encendida: cable, entrada o ahorro de energia de la tele' % ms)
        return
    if datos.startswith('salida cambia'):
        m = re.search(r'(\S+) -> ((?:576|480)[ip]).*?tvsystem=(\S*)', datos)
        # Sin tele el deco baja solo a 576i/480i unos segundos despues del
        # "hdmi fuera": eso es apagar la tele, no una salida en SD (17/12/2026,
        # "Salida en SD" y "Tele desconectada" a la vez en el mismo minuto).
        if m and not tele_apagada(device):
            _salida_sd(device, m.group(1).replace('?', 'arranque'), m.group(2), m.group(3) or '?')
        return
    if datos.startswith('hdmi tras renegociar'):
        m = re.search(r'vmode=(\S+) \(antes (\S+)\)', datos)
        if m:
            apuntar(device, 'sd', 'Sacaba %s; el portal lo ha puesto 3 s en reposo y ahora saca %s' % (m.group(2), m.group(1)))
        return
    if datos.startswith('equipo encendido'):
        fila = apuntar(device, 'arranque', 'Se ha encendido, reiniciado o desenchufado', juntas=timedelta(minutes=2))
        _reinicios_seguidos(device, fila)
        return
    m = re.match(r'repro evento 5 (\d+) ms (.*?) \[', datos)
    if m:
        ms = int(m.group(1))
        if ms >= CORTE_MINIMO and not tele_apagada(device):
            apuntar(device, 'imagen', 'Se corto la imagen en %s tras %s en ese canal; el portal lo vuelve a pedir'
                    % (m.group(2)[:60], _minutos(ms)))
        return
    # La linea "ventana=" del arranque no sirve: en reposo el deco tambien
    # dice 576i. La salida en SD llega con "salida cambia" (portal, solo con
    # la tele puesta y el deco encendido).
    if datos.startswith('equipo ') and equipo_antes is not None:
        ver = re.search(r' ver=(\d+)', datos)
        antes = str((equipo_antes or {}).get('version') or '')
        if ver and antes and ver.group(1) != antes:
            apuntar(device, 'firmware', 'Firmware cambiado: %s → %s' % (antes, ver.group(1)),
                    juntas=timedelta(seconds=0))


def de(device, dias=7, cuantas=60):
    desde = timezone.now() - timedelta(days=dias)
    qs = IncidenciaEquipo.objects.filter(device=device, fin__gte=desde).order_by('-fin')
    filas = []
    for i in qs[:cuantas]:
        filas.append({'inicio': i.inicio, 'fin': i.fin, 'veces': i.veces, 'detalle': i.detalle,
                      'tipo': i.get_tipo_display(), 'color': COLORES.get(i.tipo, 'bg-gray-100 text-gray-700')})
    hace24 = timezone.now() - timedelta(hours=24)
    return {'lista': filas, 'en_24h': sum(i.veces for i in qs.filter(fin__gte=hace24)), 'dias': dias}


# Encender o desenchufar el deco es normal; que se reinicie solo muchas veces
# no (fuente de alimentacion, o el deco se cuelga). 17/12/2026, Sergio.
REINICIOS = 'Se ha reiniciado '          # + "N veces en 6 h..."
REINICIOS_N = 3
REINICIOS_EN = timedelta(hours=6)


def _reinicios_seguidos(device, fila):
    desde = timezone.now() - REINICIOS_EN
    n = IncidenciaEquipo.objects.filter(device=device, tipo='arranque', fin__gte=desde).count()
    if n >= REINICIOS_N and fila:
        fila.detalle = ('%s%d veces en 6 h: si nadie lo ha desenchufado, la fuente de alimentacion '
                        'o el deco se cuelga' % (REINICIOS, n))[:200]
        fila.save(update_fields=['detalle'])


# Un deco cuenta como problema con 3 o mas en el periodo: un corte suelto que
# el portal arregla solo, o un parpadeo, le pasa a cualquiera de vez en cuando.
MINIMO_APARATO = 3


def q_problemas():
    """
    Las que son un problema. No cuentan el firmware ni los encendidos
    (desenchufar es normal) salvo los reinicios seguidos, ni apagar la tele de
    vez en cuando: la desconexion HDMI solo cuenta si se repite (3 o mas
    seguidas, la tele o el cable fallan) y no es la tele apagada que avisa una
    y otra vez (APAGADA), o si se fue de 5 s a 1 min con la tele encendida
    (RX_CORTO: un negro).
    """
    from django.db.models import Q
    return (Q(tipo__in=PROBLEMAS) | (Q(tipo='hdmi', veces__gte=3) & ~Q(detalle=APAGADA)) |
            Q(tipo='hdmi', detalle__regex=RX_CORTO) |
            Q(tipo='arranque', detalle__startswith=REINICIOS))


def aparatos_con_problemas(qs):
    """Ids de los aparatos con MINIMO_APARATO o mas problemas en qs."""
    from django.db.models import Sum
    return (qs.filter(q_problemas()).order_by().values('device')
            .annotate(n=Sum('veces')).filter(n__gte=MINIMO_APARATO).values('device'))


def cuantas_24h(ids=None):
    """{device_id: veces en 24 h} de los aparatos con problemas, para el aviso de la lista."""
    from django.db.models import Sum
    qs = IncidenciaEquipo.objects.filter(fin__gte=timezone.now() - timedelta(hours=24)).filter(q_problemas())
    if ids is not None:
        qs = qs.filter(device_id__in=ids)
    return {r['device_id']: r['n'] for r in qs.order_by().values('device_id').annotate(n=Sum('veces'))
            if r['n'] >= MINIMO_APARATO}


A_LA_VEZ_DECOS = 5
A_LA_VEZ_VENTANA = timedelta(minutes=5)
_CANAL = re.compile(r'Se corto la imagen en (.*?) tras ')


def cortes_a_la_vez(qs):
    """
    Cortes de imagen en el mismo canal en muchos decos a la vez: eso es el
    canal o el CDN, no la casa del cliente. Devuelve [{canal, inicio, fin,
    decos}] de los tramos con A_LA_VEZ_DECOS o mas decos distintos en
    A_LA_VEZ_VENTANA, lo mas reciente primero.
    """
    por_canal = {}
    for inicio, device_id, detalle in qs.filter(tipo='imagen').values_list('inicio', 'device_id', 'detalle'):
        m = _CANAL.match(detalle or '')
        if m:
            por_canal.setdefault(m.group(1), []).append((inicio, device_id))
    tramos = []
    for canal, cortes in por_canal.items():
        cortes.sort()
        actual = None
        for i in range(len(cortes)):
            j = i
            decos = set()
            while j < len(cortes) and cortes[j][0] - cortes[i][0] <= A_LA_VEZ_VENTANA:
                decos.add(cortes[j][1])
                j += 1
            if len(decos) < A_LA_VEZ_DECOS:
                continue
            ini, fin = cortes[i][0], cortes[j - 1][0]
            if actual and ini <= actual['fin']:
                actual['fin'] = max(actual['fin'], fin)
                actual['ids'] |= decos
            else:
                actual = {'canal': canal, 'inicio': ini, 'fin': fin, 'ids': set(decos)}
                tramos.append(actual)
    for t in tramos:
        t['decos'] = len(t.pop('ids'))
    return sorted(tramos, key=lambda t: t['inicio'], reverse=True)


def resumen():
    """Para la tarjeta del dashboard: aparatos con incidencias que son un problema en 24 h."""
    c = cuantas_24h()
    return {'aparatos': len(c), 'veces': sum(c.values())}


def de_lista(devices):
    return cuantas_24h([d.id for d in devices])
