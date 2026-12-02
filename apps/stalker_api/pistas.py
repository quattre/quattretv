"""
En que orden van los idiomas del audio de un canal, leido del directo.

Las grabaciones de clientes vienen de otra señal (la que reciben los
grabadores, `Channel.origen_grabador`) y esa no dice el idioma de cada pista.
Sin la etiqueta el deco pone la primera, y en National Geographic la primera es
el ingles: la grabacion salia en ingles aunque el directo sale en español
(02/12/2026). Las pistas son las mismas y en el mismo orden (mismos PID y
mismas tasas, medido con ffprobe), solo falta la etiqueta.

El directo de los CDN si la trae, en la PMT de cada trozo HLS. Aqui se lee la
PMT de un trozo y se devuelve la lista de idiomas del audio en orden, p. ej.
['eng', 'spa', 'qad']; el portal elige con ella la pista española de la
grabacion, solo cuando el fichero no dice nada.
"""
import logging

import requests
from django.core.cache import cache

logger = logging.getLogger(__name__)

DURA = 24 * 3600        # los idiomas de un canal casi nunca cambian
DURA_FALLO = 3600
LEER = 400 * 1024       # con el principio del trozo sobra para ver la PMT

# Tipos de flujo de audio en la PMT (MPEG-1/2, AAC, LATM, AC-3, DTS, E-AC-3).
AUDIO = {0x03, 0x04, 0x0f, 0x11, 0x81, 0x82, 0x87}


def _secciones(datos, pid):
    """La primera seccion completa (PSI) que va en el PID dado."""
    buf = b''
    for i in range(0, len(datos) - 187, 188):
        p = datos[i:i + 188]
        if p[0] != 0x47:
            continue
        if ((p[1] & 0x1f) << 8 | p[2]) != pid:
            continue
        inicio = p[1] & 0x40
        afc = (p[3] >> 4) & 3
        carga = p[4:]
        if afc == 2:
            continue
        if afc == 3:
            carga = carga[1 + carga[0]:]
        if inicio:
            buf = carga[1 + carga[0]:]
        elif buf:
            buf += carga
        else:
            continue
        if len(buf) >= 3:
            largo = ((buf[1] & 0x0f) << 8 | buf[2]) + 3
            if len(buf) >= largo:
                return buf[:largo]
    return None


def idiomas_de_ts(datos):
    """['eng', 'spa', ...] del audio del primer programa, o None."""
    pat = _secciones(datos, 0)
    if not pat or pat[0] != 0x00:
        return None
    pmt_pid = None
    fin = len(pat) - 4
    for j in range(8, fin, 4):
        programa = pat[j] << 8 | pat[j + 1]
        if programa:
            pmt_pid = (pat[j + 2] & 0x1f) << 8 | pat[j + 3]
            break
    if pmt_pid is None:
        return None
    pmt = _secciones(datos, pmt_pid)
    if not pmt or pmt[0] != 0x02:
        return None
    fin = len(pmt) - 4
    j = 12 + ((pmt[10] & 0x0f) << 8 | pmt[11])
    idiomas = []
    while j + 5 <= fin:
        tipo = pmt[j]
        largo = (pmt[j + 3] & 0x0f) << 8 | pmt[j + 4]
        desc = pmt[j + 5:j + 5 + largo]
        lang, ac3, otro = '', False, False
        k = 0
        while k + 2 <= len(desc):
            tag, n = desc[k], desc[k + 1]
            if tag == 0x0a and n >= 3:
                lang = desc[k + 2:k + 5].decode('latin-1').lower()
            elif tag in (0x6a, 0x7a, 0x7b):
                ac3 = True
            elif tag in (0x56, 0x59):      # teletexto, subtitulos
                otro = True
            k += 2 + n
        if tipo in AUDIO or (tipo == 0x06 and (ac3 or (lang and not otro))):
            idiomas.append(lang)
        j += 5 + largo
    return idiomas


def _trozo(url):
    """La direccion de un trozo del directo a partir de su lista HLS."""
    for _ in range(2):          # una lista maestra lleva a la de verdad
        r = requests.get(url, timeout=3)
        r.raise_for_status()
        lineas = [l.strip() for l in r.text.splitlines() if l.strip() and not l.startswith('#')]
        if not lineas:
            return None
        siguiente = requests.compat.urljoin(r.url, lineas[-1])
        if '.m3u8' not in siguiente.split('?')[0]:
            return siguiente
        url = siguiente
    return None


def idiomas_audio(channel):
    """Idiomas del audio del directo del canal, en orden; [] si no se sabe."""
    if not channel or not channel.stream_url:
        return []
    clave = 'audio:idiomas:%s' % channel.pk
    try:
        hay = cache.get(clave)
        if hay is not None:
            return hay
    except Exception:
        pass
    idiomas = []
    try:
        url = channel.stream_url
        if '.m3u8' in url.split('?')[0]:
            url = _trozo(url)
        if url:
            r = requests.get(url, timeout=4, stream=True, headers={'Range': 'bytes=0-%d' % (LEER - 1)})
            datos = b''
            for trozo in r.iter_content(64 * 1024):
                datos += trozo
                if len(datos) >= LEER:
                    break
            r.close()
            idiomas = idiomas_de_ts(datos) or []
    except Exception as err:
        logger.info('idiomas del audio de %s: %s', channel, err)
    try:
        cache.set(clave, idiomas, DURA if idiomas else DURA_FALLO)
    except Exception:
        pass
    return idiomas
