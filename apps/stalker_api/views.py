"""
Stalker Portal compatible API views.
"""
import hashlib
import logging
import re
import time
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny
from apps.devices.models import Device
from apps.core.maquina import apuntar_muestra
from apps.channels.models import Channel, Category
from apps.epg.models import Program
from apps.vod.models import Movie, Series, VodCategory
from .authentication import MACAuthentication

logger_equipos = logging.getLogger(__name__)


@never_cache
def stb_portal_app(request):
    """
    Serve the main STB portal application.
    This is loaded after successful authentication.
    """
    return render(request, 'stb/portal.html')


@never_cache
def stb_loader_page(request, registrar=False, mac_detectada=''):
    """
    Pantalla de acceso.

    `registrar` se activa cuando el aparato ha llegado con una MAC que no
    tenemos dada de alta: entonces hay que pedir usuario y contrasena en vez de
    volver a leer la MAC, que es lo que dejaba al deco dando vueltas sin llegar
    nunca al formulario.
    """
    return render(request, 'stb/loader.html', {
        'registrar': registrar,
        'mac_detectada': mac_detectada,
    })


@csrf_exempt
@api_view(['GET', 'POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def portal_handler(request):
    """
    Main handler for Stalker portal requests.
    Routes to appropriate handler based on 'type' and 'action' params.
    """
    request_type = request.GET.get('type', request.POST.get('type', ''))
    action = request.GET.get('action', request.POST.get('action', ''))

    # Reset/logout endpoint
    if request.GET.get('logout') == '1':
        response = stb_loader_page(request)
        response.delete_cookie('mac')
        return response

    # If no params, serve appropriate page
    if not request_type and not action:
        mac = request.COOKIES.get('mac')
        if not mac:
            return stb_loader_page(request)

        # Verify MAC is valid (device exists)
        from .authentication import MACAuthentication
        normalized_mac = MACAuthentication.normalize_mac(mac)
        if normalized_mac:
            device_exists = Device.objects.filter(mac_address=normalized_mac, is_active=True).exists()
            if device_exists:
                return stb_portal_app(request)

        # MAC no registrada: se pide usuario y contrasena para darla de alta.
        # No se borra la cookie, porque el aparato volveria a mandar la misma
        # MAC y entraria en bucle sin enseñar nunca el formulario.
        return stb_loader_page(request, registrar=True,
                               mac_detectada=normalized_mac or '')

    # Route to appropriate handler
    handlers = {
        'stb': handle_stb,
        'itv': handle_itv,
        'vod': handle_vod,
        'series': handle_series,
        'epg': handle_epg,
        'tv_archive': handle_tv_archive,
        'pvr': handle_pvr,
        'records': handle_pvr,
        'watchdog': handle_watchdog,
        'account_info': handle_account_info,
        'ayuda': handle_ayuda,
    }

    handler = handlers.get(request_type, handle_unknown)
    return handler(request, action)


def stalker_response(data, js_callback=True):
    """Format response in Stalker portal format."""
    response_data = {
        'js': data
    }
    return JsonResponse(response_data)


# ============== Control parental ==============

PARENTAL_UNLOCK_SECONDS = 1800


def parental_unlocked(device):
    """
    True si este aparato ha metido el PIN hace poco.

    Si la cache no responde se responde que no: un control parental que se
    desactiva solo cuando se cae Redis no es un control parental. El precio es
    que mientras la cache este caida los canales de adultos no se ven.
    """
    if not device:
        return False
    try:
        return bool(cache.get(f'parental:{device.id}'))
    except Exception:
        return False


def parental_blocked(device, channel):
    """
    Un canal marcado como adulto pide PIN.

    Si el usuario no tiene PIN configurado no se bloquea nada: el control se
    activa poniendo la contrasena parental en su ficha.
    """
    if not channel.is_adult:
        return False
    if not device:
        return True
    if not device.user.parental_password:
        return False
    return not parental_unlocked(device)


def handle_check_pin(request):
    """Comprobar el PIN parental. El PIN nunca viaja al aparato."""
    from .throttle import too_many_attempts

    device = get_device_from_request(request)
    if not device:
        return stalker_response({'error': 'Not authenticated'})

    if too_many_attempts(request, scope='pin'):
        return stalker_response({'error': 'Demasiados intentos, espera unos minutos'})

    esperado = device.user.parental_password
    if not esperado:
        return stalker_response({'result': True, 'sin_pin': True})

    if request.GET.get('pin', '') != esperado:
        return stalker_response({'result': False, 'error': 'PIN incorrecto'})

    try:
        cache.set(f'parental:{device.id}', 1, PARENTAL_UNLOCK_SECONDS)
    except Exception:
        return stalker_response({'result': False, 'error': 'No se pudo desbloquear'})

    return stalker_response({'result': True})


def limite_simultaneos_superado(device):
    """
    ¿Este aparato se pasa del numero de equipos simultaneos de su tarifa?

    Se cuenta por el latido que manda el portal, asi que un aparato apagado
    libera su plaza a los tres minutos sin que nadie tenga que hacer nada.
    Devuelve (superado, mensaje).
    """
    if not device:
        return False, ''

    limite = device.user.limite_simultaneos
    if not limite:
        return False, ''

    en_uso = device.user.equipos_en_uso(excluir=device).count()
    if en_uso >= limite:
        return True, (
            f'Ya tienes {en_uso} equipo(s) viendo la tele y tu tarifa permite '
            f'{limite} a la vez. Cierra uno para seguir aqui.'
        )
    return False, ''


DIAS_PARA_RETIRAR = 90


def retirar_equipos_fantasma(user):
    """
    Da de baja los aparatos que llevan mas de DIAS_PARA_RETIRAR sin aparecer.

    Devuelve cuantos ha retirado. No borra nada: los marca como inactivos, asi
    que el historial se conserva y se puede volver a activar desde el portal.

    Noventa dias es deliberadamente largo: una television que se usa aunque sea
    una vez al trimestre no se toca, y un fantasma — que por definicion no
    vuelve nunca — desaparece solo.
    """
    from datetime import timedelta

    corte = timezone.now() - timedelta(days=DIAS_PARA_RETIRAR)
    viejos = user.devices.filter(is_active=True).filter(
        Q(last_seen__lt=corte) | Q(last_seen__isnull=True, created_at__lt=corte)
    )
    return viejos.update(is_active=False)


def get_device_from_request(request):
    """Get authenticated device from request."""
    auth = MACAuthentication()
    try:
        result = auth.authenticate(request)
        if result:
            device = result[1]
            # Para saber que version de la app de Android pide (abre_ficheros).
            device.agente = request.META.get('HTTP_USER_AGENT', '')
            return device
    except Exception:
        pass
    return None


logger_diag = logging.getLogger('quattretv.diagnostico')


def handle_diag(request):
    """
    Recoge el panel de diagnostico que la app enseña al teclear 0000.

    Existe porque en un televisor que no es nuestro no hay consola ni depurador
    -- el laboratorio remoto de Samsung no deja ni leer registros -- y la unica
    forma de saber que esta pasando era que alguien leyera la pantalla en voz
    alta por telefono. Asi llega solo.

    Sirve igual para soporte: un cliente con un problema teclea 0000 y aqui
    queda escrito que aparato tiene, en que pantalla estaba y que teclas pulso.
    """
    datos = request.GET.get('d', '')[:2000]
    device = get_device_from_request(request)
    logger_diag.warning(
        'DIAGNOSTICO %s | aparato=%s tipo=%s | %s',
        client_ip_diag(request),
        getattr(device, 'mac_address', 'sin identificar'),
        getattr(device, 'device_type', '?'),
        datos.replace('\n', ' / '),
    )
    return stalker_response({'result': True})


def client_ip_diag(request):
    reenviada = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if reenviada:
        return reenviada.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '?')


def aparato_o_error(request):
    """
    Devuelve (aparato, None) si la peticion viene identificada, y
    (None, respuesta_de_error) si no.

    Hace falta porque los handlers pedian el aparato para AFINAR la respuesta
    -- filtrar por la tarifa, marcar los favoritos, esconder lo que ese aparato
    no debe ver -- pero cuando no habia ninguno seguian contestando igual: la
    parrilla entera, con las direcciones de emision dentro. Cualquiera que
    supiera la direccion del portal se llevaba los canales sin ser cliente, y
    esa direccion viaja dentro de la app: en cuanto se publique en la tienda la
    conoce cualquiera que mire el trafico de su television.
    """
    device = get_device_from_request(request)
    if not device:
        return None, stalker_response({'error': 'No autenticado'})
    return device, None


# ============== STB Handlers ==============

def handle_stb(request, action):
    """Handle STB (Set-Top Box) actions."""
    if action == 'handshake':
        return handle_handshake(request)
    elif action == 'get_profile':
        return handle_get_profile(request)
    elif action == 'do_auth':
        return handle_do_auth(request)
    elif action == 'login':
        return handle_login(request)
    elif action == 'diag':
        return handle_diag(request)
    elif action == 'get_localization':
        return handle_get_localization(request)
    elif action == 'get_modules':
        return handle_get_modules(request)
    elif action == 'check_pin':
        return handle_check_pin(request)
    elif action == 'log':
        return handle_log(request)
    elif action in ('set_volume', 'get_volume'):
        return handle_volumen(request, action)
    elif action == 'set_aspect':
        return handle_forma(request)

    return stalker_response({'error': 'Unknown action'})


def handle_volumen(request, action):
    """
    El volumen de cada aparato, para que no se pierda al reiniciar: el deco
    arranca siempre con el de su firmware (audio_initial_volume, 25). Se
    guarda solo si alguien lo ha cambiado; si no, get_volume no dice nada y
    se queda el del deco.
    """
    device = get_device_from_request(request)
    if not device:
        return stalker_response({'volume': None})
    clave = 'volumen:%d' % device.id
    if action == 'set_volume':
        try:
            vol = max(0, min(100, int(request.GET.get('vol', ''))))
        except ValueError:
            return stalker_response({'error': 'vol'})
        cache.set(clave, vol, None)
        if device.volume != vol:
            type(device).objects.filter(pk=device.pk).update(volume=vol)
        return stalker_response({'volume': vol})
    # Forma de la imagen automatica con salida 576i/480i por HDMI (a prueba,
    # 02/12/2026): se dice aqui y no como modulo porque get_volume se pide
    # antes de que lleguen los modulos.
    try:
        fauto = cache.get('forma_auto') or []
    except Exception:
        fauto = []
    auto = device.mac_address in fauto or device.model in fauto or 'todos' in fauto
    return stalker_response({'volume': cache.get(clave), 'aspect': device.aspecto, 'aspect_auto': auto})


def handle_forma(request):
    """
    La forma de la imagen que el cliente elige con la tecla del marco del
    mando (117, como en Ministra). Se guarda en Device.aspecto y el portal la
    pone al arrancar (get_volume la devuelve).
    """
    device = get_device_from_request(request)
    if not device:
        return stalker_response({'aspect': None})
    try:
        forma = int(request.GET.get('aspect', ''))
    except ValueError:
        return stalker_response({'error': 'aspect'})
    if forma not in (0, 16, 32, 48, 64, 80):
        return stalker_response({'error': 'aspect'})
    if device.aspecto != forma:
        type(device).objects.filter(pk=device.pk).update(aspecto=forma)
    return stalker_response({'aspect': forma})


def handle_log(request):
    """
    Recoge lo que el aparato cuenta de si mismo.

    Sirve para dejar de adivinar como dibuja cada modelo: el portal manda al
    arrancar su resolucion y que reproductor tiene, y queda guardado para
    poder mirarlo. Se guarda tambien en la ficha del aparato.
    """
    device = get_device_from_request(request)
    datos = request.GET.get('diag', '')[:400]

    if datos:
        import logging
        logging.getLogger('quattretv.diag').warning(
            'DIAG %s %s', device.mac_address if device else 'sin-aparato', datos)
        # HDMI, encendidos, cortes de imagen, salida en SD, firmware: a las
        # incidencias de su ficha (apps/devices/incidencias.py). Antes que
        # apuntar_equipo, que cambia la version que se compara.
        if device:
            try:
                from apps.devices import incidencias, eventos as _ev
                antes = _ev.equipo_de(device) if datos.startswith('equipo ') else None
                incidencias.desde_diag(device, datos, equipo_antes=antes)
            except Exception:
                import traceback
                logging.getLogger('quattretv.diag').warning(
                    'INCIDENCIA SIN APUNTAR %s %s', datos[:60], traceback.format_exc()[-600:].replace('\n', ' | '))
        # Al arrancar, el deco cuenta su modelo y firmware: a su ficha.
        if device and datos.startswith('equipo '):
            import re as _re
            m = _re.search(r'modelo=(\S*)', datos)
            fw = _re.search(r'fw=(.*?)(?: desc=|$)', datos)
            cambios = {}
            if m and m.group(1):
                cambios['model'] = m.group(1)[:100]
            if fw and fw.group(1).strip():
                cambios['firmware_version'] = fw.group(1).strip()[:50]
            if cambios and any(getattr(device, k) != v for k, v in cambios.items()):
                type(device).objects.filter(pk=device.pk).update(**cambios)
            desc = _re.search(r' desc=(.*)$', datos)
            from apps.devices import eventos
            ver = _re.search(r' ver=(\d+)', datos)
            eventos.apuntar_equipo(device, fw.group(1).strip() if fw else '', desc.group(1).strip() if desc else '',
                                   version=int(ver.group(1)) if ver else None)
        # La version de la imagen instalada, cuando la dice un diagnostico.
        if device and datos.startswith('diagnostico env') and 'Image_Version' in datos:
            import re as _re
            ver = _re.search(r'"Image_Version"\s*:\s*"(\d+)"', datos)
            if ver:
                from apps.devices import eventos
                eventos.apuntar_version(device, ver.group(1))
        # Un corte de conexion que acaba de pasar, para la ficha del panel.
        if device and datos.startswith('corte '):
            import re as _re
            seg = _re.match(r'corte (\d+)', datos)
            if seg:
                from apps.devices import cortes
                cortes.apuntar(device, int(seg.group(1)), client_ip_diag(request),
                               reinicio=' reinicio' in datos, reposo=' reposo' in datos)
        # Lo que va contando al probar un firmware, para la ficha del panel.
        if device and datos.startswith('firmware '):
            from apps.devices import eventos
            eventos.apuntar_prueba(device, datos)
        try:
            cache.set(
                f'diag:{device.mac_address if device else "anonimo"}',
                {'datos': datos, 'cuando': timezone.now().isoformat(),
                 'ua': request.META.get('HTTP_USER_AGENT', '')[:200]},
                60 * 60 * 24)
            recientes = cache.get('diag:recientes') or []
            clave = device.mac_address if device else 'anonimo'
            if clave not in recientes:
                recientes.append(clave)
            cache.set('diag:recientes', recientes[-20:], 60 * 60 * 24)
        except Exception:
            pass

    return stalker_response({'result': True})


def handle_login(request):
    """Handle login with username/password, return device MAC."""
    from django.contrib.auth import authenticate
    from .throttle import reset_attempts, too_many_attempts

    username = request.GET.get('login', request.POST.get('login', ''))
    password = request.GET.get('password', request.POST.get('password', ''))

    if not username:
        return stalker_response({'error': 'Usuario requerido'})

    if too_many_attempts(request):
        return stalker_response({'error': 'Demasiados intentos, espera unos minutos'})

    # Authenticate user
    user = authenticate(username=username, password=password)
    if not user:
        # Antes se aceptaba cualquier usuario existente sin comprobar la
        # contrasena, asi que conocer un nombre de usuario bastaba para entrar
        # y llevarse su MAC (que es la credencial de todo lo demas). Se sigue
        # permitiendo el acceso sin contrasena solo a las cuentas que
        # realmente no tienen ninguna puesta.
        from apps.accounts.models import User
        try:
            candidate = User.objects.get(username=username, is_active=True)
        except User.DoesNotExist:
            return stalker_response({'error': 'Usuario no encontrado'})

        if candidate.has_usable_password():
            return stalker_response({'error': 'Contrasena incorrecta'})

        user = candidate

    # Cada aparato tiene su propia ficha. Antes se devolvia siempre el primero
    # del usuario, asi que dos teles distintas compartian ficha y no habia forma
    # de contar cuantos equipos estaban en marcha ni de limitarlos.
    uid = request.GET.get('device_uid', request.POST.get('device_uid', '')).strip()[:64]
    tipo = request.GET.get('device_type', request.POST.get('device_type', '')).strip()[:20]
    mac_aparato = MACAuthentication.normalize_mac(
        request.GET.get('mac', request.POST.get('mac', '')))

    device = None
    # Si el aparato trae MAC propia (los decos la tienen), esa manda: es su
    # identidad de fabrica y no cambia.
    if mac_aparato:
        device = Device.objects.filter(mac_address=mac_aparato).first()
        if device and device.user_id != user.id:
            return stalker_response({
                'error': 'Este equipo ya esta dado de alta con otro usuario'})
    if not device and uid:
        device = user.devices.filter(uid=uid).first()
    if not device and not uid:
        # Cliente antiguo que no manda identificador: se reutiliza el primero
        # para no dejarlo fuera.
        device = user.devices.filter(is_active=True).first()

    if device and not device.is_active:
        return stalker_response({'error': 'Este equipo esta desactivado'})

    if not device:
        limite = user.limite_equipos
        if limite:
            # Antes de decir que no, se retiran los fantasmas.
            #
            # La app de television identifica cada aparato con un numero que
            # guarda en el propio televisor. Si ese almacenamiento se borra
            # — al reinstalar la app, al resetear la tele, al limpiar datos —
            # la siguiente vez llega como un aparato nuevo y se come una plaza,
            # aunque sea la misma tele de siempre. Sin esto, una familia se
            # quedaria sin plazas sin haber añadido ninguna television.
            #
            # Se retiran solo los que llevan mucho sin dar señales, asi que un
            # aparato en uso no se toca nunca: un fantasma no vuelve a aparecer
            # jamas, y una tele de verdad se conecta sola en cuanto se enciende.
            liberados = retirar_equipos_fantasma(user)
            registrados = user.devices.filter(is_active=True).count()
            if registrados >= limite:
                return stalker_response({
                    'error': f'Has alcanzado el maximo de {limite} equipos. '
                             'Da de baja uno para poder usar este.'
                })
            if liberados:
                logger_equipos.info(
                    'Liberadas %d plazas de %s al registrar un aparato nuevo',
                    liberados, user.username)

        if mac_aparato:
            mac = mac_aparato
        else:
            # Solo para los que no tienen MAC propia (la app de LG, navegador).
            import random
            mac = 'AA:%02X:%02X:%02X:%02X:%02X' % tuple(random.randint(0, 255) for _ in range(5))
        device = Device.objects.create(
            user=user,
            mac_address=mac,
            uid=uid,
            is_active=True,
            name=f'{(tipo or "Equipo").upper()} - {user.username}',
            device_type=tipo if tipo in ('lg', 'samsung', 'mag', 'android', 'ios', 'web') else 'lg',
            # Un deco MAG que entra con usuario y contraseña: video por http,
            # como los demas decos (ver device_create en el panel).
            usa_http_legacy=(tipo == 'mag'),
        )

    reset_attempts(request)

    return stalker_response({
        'status': 1,
        'mac': device.mac_address,
        'user': user.username,
        'equipos': user.devices.filter(is_active=True).count(),
        'max_equipos': user.limite_equipos,
    })


def handle_handshake(request):
    """Initial handshake to get token."""
    device = get_device_from_request(request)

    if device:
        token = device.refresh_token()
    else:
        # Generate temporary token for unregistered device
        token = hashlib.md5(str(time.time()).encode()).hexdigest()

    return stalker_response({
        'token': token,
        'not_valid': 0 if device else 1,
    })


def handle_get_profile(request):
    """Get STB profile and settings."""
    device = get_device_from_request(request)

    if not device:
        return stalker_response({
            'id': 0,
            'name': '',
            'status': 0,
        })

    user = device.user

    return stalker_response({
        'id': device.id,
        'name': user.get_full_name() or user.username,
        'mac': device.mac_address,
        'status': 1 if user.is_subscription_active else 0,
        'tariff_plan_id': user.tariff_id or 0,
        'tariff_expired_date': user.subscription_expires.isoformat() if user.subscription_expires else '',
        'account_balance': str(user.balance),
        'fname': user.first_name,
        'lname': user.last_name,
        'phone': user.phone,
        'login': user.username,
        'ls': str(user.id),
        'max_online': user.max_concurrent_streams,
        'settings': {
            'volume': device.volume,
            'brightness': device.brightness,
            'language': device.language,
            'timezone': device.timezone,
        },
        'now': timezone.now().isoformat(),
    })


def handle_do_auth(request):
    """Authenticate device."""
    device = get_device_from_request(request)
    return stalker_response({
        'status': 1 if device else 0,
    })


def handle_get_localization(request):
    """Get localization strings."""
    return stalker_response({
        'result': {},
    })


def como_deco(device):
    """
    Aparatos que reciben el portal entero, como un MAG: el propio deco y la app
    de Android TV. En Android el archivo y el videoclub de 7 dias van en HLS
    (ARCHIVO_HLS, el .env) y las grabaciones como en el deco.
    """
    return bool(device) and device.device_type in ('mag', 'android')


def handle_get_modules(request):
    """
    Que apartados tiene disponibles este aparato.

    Las grabaciones solo se anuncian si hay un grabador que conteste y la tarifa
    las incluye: es mejor que no salga la opcion a que salga y avise de que no
    esta disponible.
    """
    device = get_device_from_request(request)
    modulos = ['tv', 'epg', 'settings']

    tarifa = device.user.tariff if device else None

    if not tarifa or tarifa.has_vod:
        modulos.append('vod')

    # Que el grabador este dado de alta no significa que grabe: se le pregunta.
    # Es la misma comprobacion que se hace al programar, para que el menu no
    # ofrezca una seccion que luego contesta que no esta disponible.
    # Tambien sale si el cliente ya tiene grabaciones aunque hoy no haya
    # grabador nuestro: las copiadas de Ministra se pueden ver igual.
    if (device and puede_reproducir_grabaciones(device)
            and (not tarifa or tarifa.has_pvr)
            and (device.user.recordings.exists() or hay_grabador_de_clientes())):
        modulos.append('records')

    # "Ultimos 7 dias": el archivo presentado como catalogo. Solo donde el
    # archivo se puede ver (el deco, y la app de Android si ya recibe el archivo
    # en HLS) y la tarifa lo incluye.
    from .storage_views import archivo_hls_para, excluido_de_extras
    if (device and (device.device_type == 'mag' or (como_deco(device) and archivo_hls_para(device)))
            and (not tarifa or tarifa.has_catchup)
            and hay_archivo_en_marcha()):
        modulos.append('semana')

    # La barra lateral del portal (como Netflix), en los decos y en la app de
    # Android TV, que se ve igual que un deco (Sergio, 23/11/2026). LG y
    # Samsung siguen con su menu hasta pasar la revision.
    if como_deco(device):
        modulos.append('lateral')

    # Ayuda, solo si hay algo que enseñar en ella. En Android los videos de
    # ayuda los pone el navegador (<video>, mp4), que si sabe.
    from apps.devices.models import Aviso
    if (como_deco(device) and not excluido_de_extras(device)
            and _avisos_vigentes(Aviso.objects.filter(en_ayuda=True)).exists()):
        modulos.append('ayuda')

    # La vista previa de la lista arranca al dejar de pulsar, no en cada fila:
    # para los decos lentos (el MAG322 tarda 1,5-2 s en arrancar un canal y la
    # lista se arrastraba). Se prueba primero en unos pocos: la cache
    # 'previa_espera' es una lista de MAC o de modelos ('MAG322').
    try:
        lentos = cache.get('previa_espera') or []
    except Exception:
        lentos = []
    if device and (device.mac_address in lentos or device.model in lentos):
        modulos.append('previa_espera')
    # Medir cuanto tarda la lista en moverse (al registro), en los de esta lista.
    try:
        medir = cache.get('medir_lista') or []
    except Exception:
        medir = []
    if device and (device.mac_address in medir or device.model in medir):
        modulos.append('medir_lista')
    # La lista de canales que solo mueve la marca al pulsar, con el video
    # parado mientras se mueve, y arranca el canal al dejar de pulsar. Probado
    # en un MAG322 de la oficina el 25/11/2026 (de 1-6 s por pulsacion a 0,2 s)
    # y puesto en todos los MAG ese dia (Sergio: "si es mas rapido cargara mas
    # rapido"). Las apps de las teles no: estan en revision. La cache
    # 'lista_rapida' añade MAC o modelos para probar.
    try:
        rapida = cache.get('lista_rapida') or []
    except Exception:
        rapida = []
    if device and (device.device_type == 'mag' or device.mac_address in rapida
                   or device.model in rapida):
        modulos.append('lista_rapida')
    try:
        lisa = cache.get('lista_lisa') or []
    except Exception:
        lisa = []
    if device and (device.mac_address in lisa or device.model in lisa):
        modulos.append('lista_lisa')
    try:
        sin_previa = cache.get('sin_preview') or []
    except Exception:
        sin_previa = []
    if device and device.mac_address in sin_previa:
        modulos.append('sin_preview')
    try:
        carga = cache.get('medir_carga') or []
    except Exception:
        carga = []
    if device and device.mac_address in carga:
        modulos.append('medir_carga')
    # Precarga del videoclub de una en una y sin pulsar (a prueba, 26/11/2026).
    try:
        calma = cache.get('precarga_calma') or []
    except Exception:
        calma = []
    if device and (device.mac_address in calma or device.model in calma or 'todos' in calma):
        modulos.append('precarga_calma')
    # Abrir la barra lateral cambiando solo clases (a prueba, 26/11/2026).
    try:
        rrap = cache.get('rail_rapido') or []
    except Exception:
        rrap = []
    if device and (device.mac_address in rrap or device.model in rrap or 'todos' in rrap):
        modulos.append('rail_rapido')
    # Zapping con la barra entera, sin la imagen del programa (a prueba, 26/11/2026).
    try:
        ozap = cache.get('osd_zapping') or []
    except Exception:
        ozap = []
    if device and (device.mac_address in ozap or device.model in ozap or 'todos' in ozap):
        modulos.append('osd_zapping')
    # La tecla del marco del mando (117) cambia la forma de la imagen (a prueba, 01/12/2026).
    try:
        fmando = cache.get('forma_mando') or []
    except Exception:
        fmando = []
    if device and (device.mac_address in fmando or device.model in fmando or 'todos' in fmando):
        modulos.append('forma_mando')
    # El directo con el reproductor ffmpeg del deco, como Ministra (a prueba,
    # 03/12/2026): el HLS propio de la 2.20.12 del MAG540 se queda atras.
    try:
        rff = cache.get('reproductor_ffmpeg') or []
    except Exception:
        rff = []
    if device and (device.mac_address in rff or device.model in rff or 'todos' in rff):
        modulos.append('reproductor_ffmpeg')
    # Audio en español en las grabaciones cuyo fichero no dice el idioma de
    # las pistas (a prueba en la oficina, 02/12/2026; ver pistas.py).
    try:
        agr = cache.get('audio_grabacion') or []
    except Exception:
        agr = []
    if device and (device.mac_address in agr or device.model in agr or 'todos' in agr):
        modulos.append('audio_grabacion')
    # Vista previa mas pequeña y letra mas grande en la informacion del canal
    # (debajo del video y a pantalla completa), para gente mayor que no la
    # leia (a prueba en la oficina, 30/11/2026).
    # Para todos desde el 02/12/2026 (Sergio): fijo, sin depender de la cache.
    if device:
        modulos.append('letra_grande')
    # Aviso en el videoclub de que la peli puede empezar mas tarde (a prueba, 26/11/2026).
    try:
        avi = cache.get('aviso_inicio') or []
    except Exception:
        avi = []
    if device and (device.mac_address in avi or device.model in avi or 'todos' in avi):
        modulos.append('aviso_inicio')
    # Videoclub: arriba y abajo moviendo solo las filas (a prueba, 26/11/2026).
    try:
        sfil = cache.get('semana_filas') or []
    except Exception:
        sfil = []
    if device and (device.mac_address in sfil or device.model in sfil or 'todos' in sfil):
        modulos.append('semana_filas')
    # Videoclub: el cursor recorre las tarjetas y la fila corre en el borde (a prueba, 26/11/2026).
    try:
        scur = cache.get('semana_cursor') or []
    except Exception:
        scur = []
    if device and (device.mac_address in scur or device.model in scur or 'todos' in scur):
        modulos.append('semana_cursor')
    try:
        ffrt = cache.get('probar_ffrt') or []
    except Exception:
        ffrt = []
    if device and device.mac_address in ffrt:
        modulos.append('probar_ffrt')
    try:
        previa3 = cache.get('previa_3s') or []
    except Exception:
        previa3 = []
    if device and device.mac_address in previa3:
        modulos.append('previa_3s')
    try:
        previa2 = cache.get('previa_2s') or []
    except Exception:
        previa2 = []
    if device and (device.mac_address in previa2 or 'todos' in previa2):
        modulos.append('previa_2s')
    try:
        ligero = cache.get('modo_ligero') or []
    except Exception:
        ligero = []
    if device and device.mac_address in ligero:
        modulos.append('modo_ligero')
    try:
        opaca = cache.get('pagina_opaca') or []
    except Exception:
        opaca = []
    if device and device.mac_address in opaca:
        modulos.append('pagina_opaca')
    # El aviso al grabar un programa ya empezado y el "grabada desde" de la
    # lista: a prueba primero en los decos de esta lista (25/11/2026).
    try:
        tarde = cache.get('grabar_tarde') or []
    except Exception:
        tarde = []
    if device and (device.mac_address in tarde or 'todos' in tarde):
        modulos.append('grabar_tarde')
    try:
        corta = cache.get('precarga_corta') or []
    except Exception:
        corta = []
    if device and (device.mac_address in corta or device.model in corta):
        modulos.append('precarga_corta')
    try:
        dsem = cache.get('diag_semana') or []
    except Exception:
        dsem = []
    if device and device.mac_address in dsem:
        modulos.append('diag_semana')
    try:
        ttr = cache.get('tarjetas_transform') or []
    except Exception:
        ttr = []
    if device and (device.mac_address in ttr or device.model in ttr):
        modulos.append('tarjetas_transform')
    try:
        timg = cache.get('tarjetas_img') or []
    except Exception:
        timg = []
    if device and (device.mac_address in timg or device.model in timg):
        modulos.append('tarjetas_img')
    try:
        boton = cache.get('boton_videoclub') or []
    except Exception:
        boton = []
    if device and (device.mac_address in boton or 'todos' in boton):
        modulos.append('boton_videoclub')
    try:
        ppint = cache.get('prueba_pintado') or []
    except Exception:
        ppint = []
    if device and device.mac_address in ppint:
        modulos.append('prueba_pintado')
    try:
        autop = cache.get('auto_prueba') or []
    except Exception:
        autop = []
    if device and device.mac_address in autop:
        modulos.append('auto_prueba')
    try:
        rfirma = cache.get('rail_firma') or []
    except Exception:
        rfirma = []
    if device and (device.mac_address in rfirma or device.model in rfirma or 'todos' in rfirma):
        modulos.append('rail_firma')
    try:
        srap = cache.get('semana_rapida') or []
    except Exception:
        srap = []
    if device and (device.mac_address in srap or device.model in srap or 'todos' in srap):
        modulos.append('semana_rapida')
    try:
        slig = cache.get('semana_ligera') or []
    except Exception:
        slig = []
    if device and device.mac_address in slig:
        modulos.append('semana_ligera')
    try:
        sparar = cache.get('sin_parar') or []
    except Exception:
        sparar = []
    if device and (device.mac_address in sparar or 'todos' in sparar):
        modulos.append('sin_parar')
    try:
        sfund = cache.get('sin_fundido') or []
    except Exception:
        sfund = []
    if device and (device.mac_address in sfund or 'todos' in sfund):
        modulos.append('sin_fundido')
    try:
        zap = cache.get('zapping_rapido') or []
    except Exception:
        zap = []
    if device and (device.mac_address in zap or 'todos' in zap):
        modulos.append('zapping_rapido')
    try:
        mprim = cache.get('menu_primero') or []
    except Exception:
        mprim = []
    if device and (device.mac_address in mprim or 'todos' in mprim):
        modulos.append('menu_primero')
    try:
        osdl = cache.get('osd_ligera') or []
    except Exception:
        osdl = []
    if device and (device.mac_address in osdl or 'todos' in osdl):
        modulos.append('osd_ligera')
    try:
        omini = cache.get('osd_mini') or []
    except Exception:
        omini = []
    if device and (device.mac_address in omini or 'todos' in omini):
        modulos.append('osd_mini')
    # El deco que se queda en 576i estando en HD: el portal lo renegocia solo
    # (portal.html, vigilarSalida). A prueba en la oficina desde el 04/12/2026.
    try:
        hauto = cache.get('hdmi_auto') or []
    except Exception:
        hauto = []
    if device and (device.mac_address in hauto or 'todos' in hauto):
        modulos.append('hdmi_auto')
    # Tele fuera -> deco a reposo; tele vuelve -> se enciende (como Ministra con
    # standby_on_hdmi_off). A prueba desde el 09/12/2026 (portal.html, hdmiFueraReposo).
    try:
        rhdmi = cache.get('reposo_hdmi') or []
    except Exception:
        rhdmi = []
    if device and (device.mac_address in rhdmi or 'todos' in rhdmi):
        modulos.append('reposo_hdmi')
    # No forzar StandByMode = 1 al poner en reposo (Ministra no lo tocaba).
    # A prueba desde el 10/12/2026 (portal.html, modoReposo).
    try:
        rmin = cache.get('reposo_ministra') or []
    except Exception:
        rmin = []
    if device and (device.mac_address in rmin or 'todos' in rmin):
        modulos.append('reposo_ministra')

    # Lo probado en el MAG322 de la oficina el 25/11/2026 y puesto a todos ese
    # dia (Sergio: "aplicalo a todos"). En el portal, lo que es solo para los
    # decos lentos (322, 254/256, 420) lo decide decoLento(); aqui va fijo
    # para no depender de la cache.
    # reproductor_ffmpeg estuvo en esta lista el 03/12/2026 unas horas: los dos
    # reproductores van igual y Sergio prefiere el nativo ("si va igual mejor el
    # nativo"). El problema del MAG540 era su firmware 213, no el reproductor.
    # Sigue disponible por deco con la cache reproductor_ffmpeg de arriba.
    if device and device.device_type == 'mag':
        for m in ('rail_firma', 'previa_2s', 'zapping_rapido', 'osd_mini',
                  'menu_primero', 'sin_fundido', 'osd_ligera', 'semana_rapida',
                  'precarga_calma', 'rail_rapido', 'osd_zapping', 'semana_filas', 'semana_cursor'):
            if m not in modulos:
                modulos.append(m)
        if device.model in ('MAG322', 'MAG324') and 'tarjetas_img' not in modulos:
            modulos.append('tarjetas_img')
    if como_deco(device):
        for m in ('grabar_tarde', 'boton_videoclub', 'aviso_inicio'):
            if m not in modulos:
                modulos.append(m)

    return stalker_response({
        'result': {
            'all_modules': modulos,
            'disabled_modules': [],
        }
    })


# ============== ITV (Live TV) Handlers ==============

def handle_itv(request, action):
    """Handle ITV (Live TV) actions."""
    if action == 'get_all_channels':
        return handle_get_all_channels(request)
    elif action == 'get_ordered_list':
        return handle_get_ordered_list(request)
    elif action == 'get_genres':
        return handle_get_genres(request)
    elif action == 'get_url':
        return handle_get_url(request)
    elif action == 'get_short_epg':
        return handle_get_short_epg(request)
    elif action == 'get_epg_now':
        return handle_get_epg_now(request)
    elif action == 'set_fav':
        return handle_set_favorite(request)
    elif action == 'create_link':
        return handle_create_link(request)

    return stalker_response({'error': 'Unknown action'})


def handle_get_genres(request):
    """Get channel categories/genres."""
    _, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    categories = Category.objects.filter(is_active=True).order_by('order')

    data = []
    for cat in categories:
        data.append({
            'id': str(cat.id),
            'title': cat.name,
            'alias': cat.alias,
            'active_sub': True,
            'censored': cat.is_adult,
        })

    return stalker_response(data)


def handle_get_all_channels(request):
    """Get all channels."""
    return handle_get_ordered_list(request)


EMPTY_EPG = {
    'cur_playing': '',
    'epg_start': '',
    'epg_end': '',
    'epg_progress': 0,
    'epg_next': '',
    'epg_next_start': '',
    # Los tres siguientes, [[hora, titulo], ...]: el portal los enseña debajo
    # de la imagen y en la barra del canal. epg_next se deja para los decos
    # que no son nuestro portal.
    'epg_luego': [],
    'epg_cur_start': '',
    'epg_cur_end': '',
    # La caratula del programa. Los decos de Infomir ignoran las claves que no
    # conocen, asi que va en la misma respuesta sin romper nada.
    'epg_icon': '',
    # Cuando acaba lo de ahora, en segundos unix: el portal vuelve a pedir
    # el ahora/despues a esa hora (ver handle_get_epg_now).
    'epg_end_ts': 0,
}

EPG_CACHE_SECONDS = 60


def epg_now_next(channel_ids):
    """
    Ahora/despues de un grupo de canales, ya en el formato que espera el deco.

    Es identico para todos los usuarios, y get_ordered_list es lo que piden
    todos los aparatos al arrancar, asi que se cachea: era la parte mas cara de
    la respuesta. El progreso puede quedarse hasta un minuto desfasado, que en
    una barra no se nota.
    """
    if not channel_ids:
        return {}

    key = 'epg_nownext:' + hashlib.md5(
        ','.join(str(c) for c in sorted(channel_ids)).encode()
    ).hexdigest()
    try:
        cached = cache.get(key)
    except Exception:
        cached = None
    if cached is not None:
        return cached

    now = timezone.now()
    result = {}

    # Con las horas que se enseñan (la real o con el retraso del canal): con
    # las de la guia, en Veo7 la lista decia que ya habia empezado el programa
    # siguiente media hora antes de que empezara. Acotado a unas horas: sin
    # limite se traian dias de programas de 50 canales.
    from apps.epg.eit import horas_vistas, progreso, RETRASO_MAX
    margen = RETRASO_MAX + timezone.timedelta(minutes=15)
    progs = horas_vistas(list(Program.objects.filter(
        channel_id__in=channel_ids,
        end_time__gte=now - margen,
        start_time__lte=now + timezone.timedelta(hours=6),
    )))
    progs.sort(key=lambda x: (x.channel_id, x.ver_ini))
    for p in progs:
        if p.ver_ini <= now < p.ver_fin and p.channel_id not in result:
            result[p.channel_id] = dict(
                EMPTY_EPG,
                epg_luego=[],
                cur_playing=p.title,
                epg_start=p.ver_ini.isoformat(),
                epg_end=p.ver_fin.isoformat(),
                epg_progress=progreso(p, now),
                epg_cur_start=timezone.localtime(p.ver_ini).strftime('%H:%M'),
                epg_cur_end=timezone.localtime(p.ver_fin).strftime('%H:%M'),
                epg_icon=p.icon or '',
                epg_end_ts=int(p.ver_fin.timestamp()),
            )
    for p in progs:
        if p.ver_ini <= now:
            continue
        entry = result.setdefault(p.channel_id, dict(EMPTY_EPG, epg_luego=[]))
        if not entry['epg_next']:
            entry['epg_next'] = p.title
            entry['epg_next_start'] = timezone.localtime(p.ver_ini).strftime('%H:%M')
        if len(entry['epg_luego']) < 3:
            entry['epg_luego'].append([timezone.localtime(p.ver_ini).strftime('%H:%M'), p.title])

    try:
        cache.set(key, result, EPG_CACHE_SECONDS)
    except Exception:
        pass

    return result


# El grabador pide sus tareas de archivo cada 5 minutos; 15 sin aparecer es que
# esta parado. Mismo criterio que /health y que comprobar_grabadores.
ARCHIVO_SIN_CONTACTO_MIN = 15


def ventanas_de_archivo():
    """
    Qué canales tienen archivo que se pueda servir ahora mismo, y desde cuándo.

    Devuelve None si un grabador nuestro esta pidiendo sus tareas (entonces
    graba justo los canales con catchup), o un diccionario {id en el archivo:
    {'desde', 'hasta', 'grabando'}} si el archivo lo sigue escribiendo Ministra
    y lo servimos con nuestra copia de get.php. Un diccionario vacio es que no
    hay archivo que ofrecer.

    Que el grabador este dado de alta no basta: anunciar un archivo que no
    existe acaba con el usuario pulsando sobre un programa ya emitido y
    llevandose un "Archivo no disponible", que es peor que no ofrecerlo.
    """
    from datetime import timedelta
    from apps.pvr import archivo
    from apps.pvr.models import StorageServer, StorageRole

    try:
        cacheado = cache.get('archivo:ventanas')
        if cacheado is not None:
            return None if cacheado == 'todos' else cacheado
    except Exception:
        pass

    de_archivo = StorageServer.objects.filter(
        is_active=True, role__in=[StorageRole.ARCHIVE, StorageRole.BOTH])
    limite = timezone.now() - timedelta(minutes=ARCHIVO_SIN_CONTACTO_MIN)

    # Un grabador nuestro que pide tareas y cuyo disco no se puede mirar se da
    # por bueno para todo. Los que se miran por SSH (storage1n, que solo
    # archiva los canales que tiene asignados) no: cuenta lo que hay en disco.
    if de_archivo.filter(last_sync__gte=limite, ssh_host='').exists():
        resultado = None
    else:
        sirve = de_archivo.filter(controlado_por_ministra=False).exists()
        de_ministra = de_archivo.filter(controlado_por_ministra=True).exclude(ssh_host='').first()
        resultado = {}
        if sirve and de_ministra:
            resultado = {k: v for k, v in (archivo.ventanas(de_ministra) or {}).items()
                         if v['grabando']}
        # Lo que archivan nuestros grabadores (Channel.archivo_en), mirado en su
        # disco; va con el numero del grabador delante (clave_archivo).
        propios = StorageServer.objects.filter(
            is_active=True, controlado_por_ministra=False,
            canales_archivados__isnull=False).exclude(ssh_host='').distinct()
        for propio in propios:
            for carpeta, ventana in (archivo.ventanas(propio) or {}).items():
                if ventana['grabando']:
                    resultado['%s:%s' % (propio.id, carpeta)] = ventana

    try:
        cache.set('archivo:ventanas', 'todos' if resultado is None else resultado, 60)
    except Exception:
        pass
    return resultado


def hay_archivo_en_marcha():
    return ventanas_de_archivo() != {}


def puede_ver_archivo(device, channel):
    """
    El archivo de Ministra es MPEG-TS crudo y solo lo abre el deco. Una tele
    solo lo ve en los canales que ya se archivan en HLS.
    """
    from .storage_views import archivo_hls_para
    if device and (device.device_type == 'mag' or archivo_hls_para(device)):
        return True
    return bool(channel.archive_hls_since)


def archivo_del_canal(channel, device, ventanas):
    """
    (tiene archivo, horas que se pueden ver) para este canal y este aparato.
    """
    from .storage_views import archivo_hls_para, clave_archivo

    # El archivo en HLS lo graba otro proceso desde el multicast del CDN; el de
    # Ministra necesita su direccion.
    origen = channel.origen_para_grabar or (channel.archive_hls_since and channel.multicast_url)
    anterior = channel.archivo_anterior and channel.archivo_anterior_hasta
    if not (channel.has_catchup and (origen or anterior)):
        return False, 0
    if not puede_ver_archivo(device, channel):
        return False, 0
    ahora = timezone.now()
    inicios = []
    if origen:
        if ventanas is None:
            inicios.append(ahora - timezone.timedelta(hours=channel.timeshift_hours))
        elif ventanas.get(clave_archivo(channel)):
            inicios.append(ventanas[clave_archivo(channel)]['desde'])
    if anterior and ventanas and ventanas.get(channel.archivo_anterior):
        desde = ventanas[channel.archivo_anterior]['desde']
        if desde < channel.archivo_anterior_hasta:
            inicios.append(desde)
    # Lo grabado en HLS (desde archive_hls_since) se ve en todo; lo de antes,
    # en MPEG-TS, solo en el deco. Y cuando el TS caduque, la ventana del canal
    # sale de aqui y no de la del grabador antiguo, que ya no graba.
    if channel.archive_hls_since:
        hls = max(channel.archive_hls_since,
                  ahora - timezone.timedelta(hours=channel.timeshift_hours or 168))
        if device and (device.device_type == 'mag' or archivo_hls_para(device)):
            inicios.append(hls)
        else:
            inicios = [hls]
    if not inicios:
        return False, 0
    desde = min(inicios)
    if channel.archivo_desde:
        desde = max(desde, channel.archivo_desde)
    horas = int((ahora - desde).total_seconds() // 3600)
    return True, max(1, horas)


def limites_archivo(channel, ventanas):
    """
    (desde, hasta) de lo que hay en el archivo de este canal; None = sin limite.

    Cuando una señal cambia de canal (Channel.archivo_desde/archivo_anterior),
    el archivo tiene antes del cambio un canal y despues otro. Atreseries tiene
    lo de antes en la carpeta de La Séptima y, mientras no se grabe su señal
    nueva, nada despues: ofrecerlo seria poner La Séptima.
    """
    from .storage_views import clave_archivo

    hasta = None
    if channel.archivo_anterior and channel.archivo_anterior_hasta:
        propio = ventanas.get(clave_archivo(channel)) if ventanas is not None \
            else channel.origen_para_grabar
        if not propio:
            hasta = channel.archivo_anterior_hasta
    return channel.archivo_desde, hasta


def canales_visibles(qs, device):
    """
    Quita los canales que no deben llegar a ESTE tipo de aparato.

    La tarifa dice que canales tiene contratados el cliente; esto dice en que
    aparatos se pueden ver, que no es lo mismo. Un mismo cliente puede tener un
    MAG en el salon y una LG en la habitacion con la misma tarifa.

    El caso que lo motiva: LG no admite aplicaciones con contenido para adultos
    sin un contrato aparte con LG Electronics, asi que el canal +18 no puede
    viajar a sus televisores aunque el cliente lo tenga pagado.

    Se filtra en la consulta y no despues porque la lista va paginada de 50 en
    50: filtrar en Python descuadraria el total y dejaria paginas cortas.
    """
    if not device:
        return qs
    tipo = getattr(device, 'device_type', None)
    if tipo:
        qs = qs.exclude(oculto_para__contains=',%s,' % tipo)
    return canales_de_la_tarifa(qs, device.user.tariff)


def canales_de_la_tarifa(qs, tarifa):
    """
    Quita los canales que el cliente no tiene contratados.

    Un canal sin paquete es de todos. Un canal metido en algun paquete solo lo
    ve la tarifa que lleve uno de esos paquetes: asi el canal de adultos va en
    el paquete "Adultos" y la tarifa "Completa sin adultos" no lo lleva.

    Va aqui, con el filtro por aparato, para que valga igual en la lista, al
    pedir el canal por su numero y en el archivo. Antes solo estaba en la
    lista. Se excluye por subconsulta y no con un join para no duplicar filas.
    """
    if not tarifa:
        return qs
    suyos = tarifa.channel_packages.values_list('id', flat=True)
    ajenos = Channel.objects.filter(packages__isnull=False).exclude(packages__id__in=suyos)
    return qs.exclude(id__in=ajenos.values('id'))


def handle_get_ordered_list(request):
    """Get ordered channel list."""
    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    genre_id = request.GET.get('genre', '*')
    page = int(request.GET.get('p', 0))
    per_page = 50

    channels = canales_visibles(
        Channel.objects.filter(is_active=True).order_by('number'), device
    )

    if genre_id and genre_id != '*':
        channels = channels.filter(category_id=genre_id)

    total = channels.count()
    channels = channels[page * per_page:(page + 1) * per_page]

    epg = epg_now_next([ch.id for ch in channels])

    favorites = set()
    if device:
        from apps.channels.models import Favorite
        favorites = set(
            Favorite.objects.filter(user=device.user).values_list('channel_id', flat=True)
        )

    # Se resuelve una vez y no por canal: mirar la cache 50 veces por peticion
    # no tiene sentido.
    tiene_pin = bool(device and device.user.parental_password)
    desbloqueado = parental_unlocked(device) if tiene_pin else True
    # Lo mismo: una sola vez por peticion en vez de una por canal.
    ventanas = ventanas_de_archivo()

    # Lo que este cliente esta grabando ahora, para marcarlo en la lista:
    # {canal: hasta cuando}. Las programadas que ya han empezado cuentan.
    # Si este aparato puede grabar algo: tarifa, tipo de aparato y un grabador
    # que conteste. Luego cada canal dice si se puede grabar en el.
    puede_grabar = bool(
        device and puede_reproducir_grabaciones(device)
        and (not device.user.tariff or device.user.tariff.has_pvr)
        and hay_grabador_de_clientes()
    )

    grabando = {}
    if device and puede_reproducir_grabaciones(device):
        from apps.pvr.models import Recording, RecordingStatus
        ahora = timezone.now()
        for rec in Recording.objects.filter(
            user=device.user, start_time__lte=ahora, end_time__gte=ahora,
            status__in=[RecordingStatus.RECORDING, RecordingStatus.SCHEDULED],
        ):
            hasta = int(rec.actual_end_time.timestamp())
            if hasta > grabando.get(rec.channel_id, (0, 0))[0]:
                grabando[rec.channel_id] = (hasta, int(inicio_real(rec).timestamp()))

    data = []
    for ch in channels:
        # Solo se anuncia archivo cuando hay un grabador que pueda servirlo de
        # verdad: hace falta el catchup activado en el canal, un multicast del
        # que grabarlo, y un grabador que este dando señales de vida. Faltaba lo
        # ultimo, y por eso 81 canales anunciaban un archivo que no existia.
        has_archive, horas_archivo = archivo_del_canal(ch, device, ventanas)
        # Un canal de adultos bloqueado no viaja con su URL: si se mandara,
        # pedir el PIN en pantalla seria un adorno que cualquiera se salta.
        bloqueado = bool(ch.is_adult and tiene_pin and not desbloqueado)
        entry = {
            'id': str(ch.id),
            'name': ch.name,
            'number': ch.number,
            'cmd': '' if bloqueado else url_para_dispositivo(ch.stream_url, device),
            'locked': 1 if bloqueado else 0,
            'logo': ch.logo_display_url,
            'censored': ch.is_adult,
            'hd': 1 if ch.is_hd else 0,
            # Un canal de radio no trae imagen. El aparato tiene que saberlo
            # para no quedarse en negro, que es lo que hacia hasta ahora.
            'radio': 1 if ch.is_radio else 0,
            'fav': 1 if ch.id in favorites else 0,
            'archive': 1 if has_archive else 0,
            'archive_range': horas_archivo,
            # Lo de despues no esta en el archivo de este canal (limites_archivo).
            'archive_until': int(limites_archivo(ch, ventanas)[1].timestamp())
            if has_archive and limites_archivo(ch, ventanas)[1] else 0,
            # Hasta cuando esta grabando este cliente el canal (0 = nada).
            'rec_until': grabando.get(ch.id, (0, 0))[0],
            'rec_from': grabando.get(ch.id, (0, 0))[1],
            # Si se puede grabar en este canal desde este aparato.
            'pvr': 1 if (puede_grabar and ch.has_recording and ch.origen_para_grabar) else 0,
            'genre_id': str(ch.category_id) if ch.category_id else '',
        }
        entry.update(epg.get(ch.id, EMPTY_EPG))
        data.append(entry)

    return stalker_response({
        'total_items': total,
        'max_page_items': per_page,
        'data': data,
    })


def handle_get_url(request):
    """Get stream URL for a channel."""
    cmd = request.GET.get('cmd', '')
    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso

    # cmd could be channel ID or direct URL
    if cmd.isdigit():
        # Se pasa por el mismo filtro que la lista. Si no, esconder un canal
        # seria solo no enseñarlo: bastaria con pedir su numero para verlo, y
        # el aparato ya sabe pedir por id.
        channel = canales_visibles(
            Channel.objects.filter(id=cmd, is_active=True), device
        ).first()
        if not channel:
            return stalker_response({'error': 'Channel not found'})

        if parental_blocked(device, channel):
            return stalker_response({'error': 'Canal bloqueado, introduce el PIN'})

        superado, aviso = limite_simultaneos_superado(device)
        if superado:
            return stalker_response({'error': aviso})

        stream_url = url_para_dispositivo(channel.stream_url, device)
    else:
        stream_url = cmd

    # Add authentication token if needed
    if device:
        separator = '&' if '?' in stream_url else '?'
        stream_url = f"{stream_url}{separator}token={device.token}"

    return stalker_response({
        'cmd': stream_url,
    })


def handle_create_link(request):
    """Create streaming link (alias for get_url)."""
    return handle_get_url(request)


def handle_get_epg_now(request):
    """
    Solo el ahora/despues de todos los canales, para refrescar la lista sin
    pedirla entera. El portal lo cargaba al arrancar y no lo volvia a pedir:
    a las 21:16 Clan seguia diciendo "Los Casagrande, hasta 21:04". Es igual
    para todos los aparatos, asi que sale de la cache de epg_now_next.
    """
    _, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    ids = list(Channel.objects.filter(is_active=True).values_list('id', flat=True))
    datos = epg_now_next(ids)
    return stalker_response({'data': {str(k): v for k, v in datos.items()},
                             'now': int(timezone.now().timestamp())})


def handle_get_short_epg(request):
    """Get short EPG for channel."""
    _, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    channel_id = request.GET.get('ch_id')
    if not channel_id:
        return stalker_response({'data': []})

    from apps.epg.eit import horas_vistas, RETRASO_MAX
    now = timezone.now()
    programs = [p for p in horas_vistas(list(Program.objects.filter(
        channel_id=channel_id,
        end_time__gte=now - RETRASO_MAX
    ).order_by('start_time')[:12])) if p.ver_fin >= now][:10]

    # Que grabaciones tiene ya programadas este usuario de estos programas: sin
    # esto la ficha ofreceria grabar algo que ya esta grabandose.
    device = get_device_from_request(request)
    programadas = set()
    if device and programs:
        from apps.pvr.models import Recording
        programadas = set(
            Recording.objects.filter(
                user=device.user, program__in=programs, status__in=GRABACION_VIVA
            ).values_list('program_id', flat=True)
        )

    # La descripcion va entera: la ficha del programa la enseña completa.
    data = [programa_epg(prog, now, programadas) for prog in programs]

    return stalker_response({'data': data})


def handle_set_favorite(request):
    """Set channel as favorite."""
    device = get_device_from_request(request)
    if not device:
        return stalker_response({'error': 'Not authenticated'})

    ch_id = request.GET.get('ch_id')
    fav = request.GET.get('fav', '1')

    from apps.channels.models import Favorite

    if fav == '1':
        Favorite.objects.get_or_create(
            user=device.user,
            channel_id=ch_id
        )
    else:
        Favorite.objects.filter(
            user=device.user,
            channel_id=ch_id
        ).delete()

    return stalker_response({'result': True})


# ============== VOD Handlers ==============

def handle_vod(request, action):
    """Handle VOD actions."""
    if action == 'get_categories':
        return handle_vod_categories(request)
    elif action == 'get_ordered_list':
        return handle_vod_list(request)
    elif action == 'create_link':
        return handle_vod_link(request)

    return stalker_response({'error': 'Unknown action'})


def vod_disponible(request):
    """
    Comprueba que el aparato puede ver VOD.

    Devuelve (device, respuesta_de_error). La tarifa manda: hasta ahora el
    catalogo se servia sin mirar si estaba incluido.
    """
    device = get_device_from_request(request)
    if not device:
        return None, stalker_response({'error': 'Not authenticated'})
    if device.user.tariff and not device.user.tariff.has_vod:
        return None, stalker_response({'error': 'Videoclub no incluido en tu tarifa'})
    return device, None


def vod_adulto_bloqueado(device, obj):
    """Las peliculas y series +18 piden el mismo PIN que los canales."""
    if not getattr(obj, 'is_adult', False):
        return False
    if not device:
        return True
    if not device.user.parental_password:
        return False
    return not parental_unlocked(device)


def handle_vod_categories(request):
    """Get VOD categories."""
    categories = VodCategory.objects.filter(is_active=True).order_by('order')

    data = []
    for cat in categories:
        data.append({
            'id': str(cat.id),
            'title': cat.name,
            'alias': cat.alias,
            'censored': cat.is_adult,
        })

    return stalker_response(data)


def handle_vod_list(request):
    """Get VOD list."""
    device, error = vod_disponible(request)
    if error:
        return error

    category_id = request.GET.get('category')
    page = int(request.GET.get('p', 0))
    per_page = 50

    movies = Movie.objects.filter(is_active=True)

    if category_id and category_id != '*':
        movies = movies.filter(category_id=category_id)

    busqueda = request.GET.get('search', '').strip()
    if busqueda:
        movies = movies.filter(title__icontains=busqueda)

    total = movies.count()
    movies = movies[page * per_page:(page + 1) * per_page]

    data = []
    for movie in movies:
        bloqueada = vod_adulto_bloqueado(device, movie)
        data.append({
            'locked': 1 if bloqueada else 0,
            'id': str(movie.id),
            'name': movie.title,
            'o_name': movie.original_title,
            'description': movie.description[:500] if movie.description else '',
            'director': movie.director,
            'actors': movie.cast,
            'year': str(movie.year) if movie.year else '',
            'rating_imdb': str(movie.rating) if movie.rating else '',
            'time': str(movie.duration) if movie.duration else '',
            'screenshot_uri': movie.poster_url or '',
            'hd': 1 if movie.is_hd else 0,
            'genres': movie.genres,
            # Como en los canales: si esta bloqueada no viaja la URL.
            'cmd': '' if bloqueada else url_para_dispositivo(movie.stream_url, device),
        })

    return stalker_response({
        'total_items': total,
        'max_page_items': per_page,
        'data': data,
    })


def handle_vod_link(request):
    """Get VOD stream link."""
    cmd = request.GET.get('cmd', '')
    device, error = vod_disponible(request)
    if error:
        return error

    if cmd.isdigit():
        try:
            movie = Movie.objects.get(id=cmd, is_active=True)
        except Movie.DoesNotExist:
            return stalker_response({'error': 'Movie not found'})

        if vod_adulto_bloqueado(device, movie):
            return stalker_response({'error': 'Contenido bloqueado, introduce el PIN'})

        superado, aviso = limite_simultaneos_superado(device)
        if superado:
            return stalker_response({'error': aviso})

        stream_url = url_para_dispositivo(movie.stream_url, device)
    else:
        stream_url = cmd

    if device:
        separator = '&' if '?' in stream_url else '?'
        stream_url = f"{stream_url}{separator}token={device.token}"

    return stalker_response({'cmd': stream_url})


# ============== Series Handlers ==============

def handle_series(request, action):
    """Handle Series actions."""
    if action == 'get_categories':
        return handle_vod_categories(request)
    elif action == 'get_ordered_list':
        return handle_series_list(request)
    elif action in ('get_episodes', 'get_seasons'):
        return handle_series_episodes(request)
    elif action == 'create_link':
        return handle_series_link(request)

    return stalker_response({'error': 'Unknown action'})


def handle_series_episodes(request):
    """
    Capitulos de una serie, en una sola lista ordenada por temporada.

    Sin esto se podia listar el catalogo de series pero no llegar a ver nada:
    no habia forma de pedir los capitulos.
    """
    from apps.vod.models import Episode

    device, error = vod_disponible(request)
    if error:
        return error

    series_id = request.GET.get('series_id') or request.GET.get('cmd')
    try:
        serie = Series.objects.get(id=series_id, is_active=True)
    except (Series.DoesNotExist, ValueError, TypeError):
        return stalker_response({'error': 'Serie no encontrada'})

    bloqueada = vod_adulto_bloqueado(device, serie)

    episodios = Episode.objects.filter(
        season__series=serie, is_active=True
    ).select_related('season').order_by('season__number', 'number')

    data = []
    for ep in episodios:
        data.append({
            'id': str(ep.id),
            'season': ep.season.number,
            'episode': ep.number,
            'name': ep.title,
            'label': f'T{ep.season.number}E{ep.number:02d} {ep.title}',
            'description': ep.description[:500] if ep.description else '',
            'time': str(ep.duration) if ep.duration else '',
            'screenshot_uri': ep.poster_url or '',
            'locked': 1 if bloqueada else 0,
            'cmd': '' if bloqueada else str(ep.id),
        })

    return stalker_response({
        'series': serie.title,
        'total_items': len(data),
        'data': data,
    })


def handle_series_link(request):
    """URL de reproduccion de un capitulo."""
    from apps.vod.models import Episode

    device, error = vod_disponible(request)
    if error:
        return error

    cmd = request.GET.get('cmd', '')
    try:
        episodio = Episode.objects.select_related('season__series').get(
            id=cmd, is_active=True
        )
    except (Episode.DoesNotExist, ValueError):
        return stalker_response({'error': 'Capitulo no encontrado'})

    if vod_adulto_bloqueado(device, episodio.season.series):
        return stalker_response({'error': 'Contenido bloqueado, introduce el PIN'})

    superado, aviso = limite_simultaneos_superado(device)
    if superado:
        return stalker_response({'error': aviso})

    stream_url = episodio.stream_url
    if device:
        separator = '&' if '?' in stream_url else '?'
        stream_url = f"{stream_url}{separator}token={device.token}"

    return stalker_response({'cmd': stream_url})


def handle_series_list(request):
    """Get series list."""
    device, error = vod_disponible(request)
    if error:
        return error

    category_id = request.GET.get('category')
    page = int(request.GET.get('p', 0))
    per_page = 50

    series = Series.objects.filter(is_active=True)

    if category_id and category_id != '*':
        series = series.filter(category_id=category_id)

    busqueda = request.GET.get('search', '').strip()
    if busqueda:
        series = series.filter(title__icontains=busqueda)

    total = series.count()
    series_list = series[page * per_page:(page + 1) * per_page]

    data = []
    for s in series_list:
        data.append({
            'locked': 1 if vod_adulto_bloqueado(device, s) else 0,
            'id': str(s.id),
            'name': s.title,
            'o_name': s.original_title,
            'description': s.description[:500] if s.description else '',
            'actors': s.cast,
            'year': str(s.year_start) if s.year_start else '',
            'rating_imdb': str(s.rating) if s.rating else '',
            'screenshot_uri': s.poster_url or '',
            'series': s.seasons.count(),
        })

    return stalker_response({
        'total_items': total,
        'max_page_items': per_page,
        'data': data,
    })


# ============== EPG Handlers ==============

# Dias que guarda el archivo (los dumpstream van con -n168, 7 dias de piezas
# de una hora): de mas atras no se puede ver nada, asi que la guia no baja mas.
ARCHIVO_DIAS = 7


def handle_epg(request, action):
    """Handle EPG actions."""
    if action == 'get_simple_data_table':
        return handle_epg_table(request)
    elif action == 'get_week':
        return handle_epg_week(request)
    elif action == 'get_data_table':
        return handle_epg_rejilla(request)

    return stalker_response({'error': 'Unknown action'})


def programa_epg(prog, now, grabaciones, descr=None):
    """Un programa como lo esperan la guia, la parrilla y la ficha, con las
    horas que se enseñan (eit.horas_vistas ya aplicado)."""
    from apps.epg.eit import progreso
    texto = prog.description or ''
    return {
        'id': str(prog.id),
        't_time': timezone.localtime(prog.ver_ini).strftime('%H:%M'),
        't_time_end': timezone.localtime(prog.ver_fin).strftime('%H:%M'),
        'name': prog.title,
        'descr': texto[:descr] if descr else texto,
        'category': prog.category or '',
        'year': str(prog.year) if prog.year else '',
        'icon': prog.icon or '',
        'ch_id': str(prog.channel_id),
        'start_timestamp': int(prog.ver_ini.timestamp()),
        'stop_timestamp': int(prog.ver_fin.timestamp()),
        'progress': progreso(prog, now),
        'past': 1 if prog.ver_fin < now else 0,
        'current': 1 if prog.ver_ini <= now < prog.ver_fin else 0,
        'rec': 1 if prog.id in grabaciones else 0,
    }


def handle_epg_table(request):
    """Get EPG data table."""
    channel_id = request.GET.get('ch_id')
    date = request.GET.get('date')

    if not channel_id:
        return stalker_response({'data': []})

    from datetime import datetime, timedelta

    # El dia en hora de Madrid: timezone.now().date() es el de UTC, y entre
    # las 00:00 y las 02:00 la guia enseñaba el dia de antes. Con "dia" (-1
    # ayer, 1 mañana) se piden otros dias sin depender del reloj del aparato.
    hoy = timezone.localdate()
    day = hoy
    if date:
        try:
            day = datetime.strptime(date, '%Y-%m-%d').date()
        except ValueError:
            pass
    elif request.GET.get('dia'):
        try:
            day = hoy + timedelta(days=max(-14, min(14, int(request.GET['dia']))))
        except ValueError:
            pass

    programs = Program.objects.filter(
        channel_id=channel_id,
        start_time__date=day
    ).order_by('start_time')

    device = get_device_from_request(request)
    scheduled = set()
    if device:
        from apps.pvr.models import Recording
        scheduled = set(
            Recording.objects.filter(
                user=device.user, program__in=programs, status__in=GRABACION_VIVA
            ).values_list('program_id', flat=True)
        )

    from apps.epg.eit import horas_vistas
    now = timezone.now()
    data = [programa_epg(prog, now, scheduled) for prog in horas_vistas(list(programs))]

    # Hasta donde se puede ir: atras, lo que guarda el archivo; adelante,
    # mientras haya guia.
    hay_antes = (hoy - day).days < ARCHIVO_DIAS
    hay_despues = Program.objects.filter(
        channel_id=channel_id, start_time__date__gt=day).exists()
    return stalker_response({'data': data, 'dia': (day - hoy).days,
                             'fecha': day.isoformat(),
                             'antes': 1 if hay_antes else 0,
                             'despues': 1 if hay_despues else 0})


def handle_epg_rejilla(request):
    """
    La parrilla: lo que dan varios canales entre dos horas. ch_ids son los
    canales separados por comas (como mucho 30) y from/to, segundos unix.
    Devuelve {ch_id: [programas]} con los mismos campos que la guia de un
    canal, para que el portal use con ellos lo mismo (ficha, grabar, archivo).
    """
    from datetime import datetime, timedelta, timezone as tz

    ids = [i for i in request.GET.get('ch_ids', '').split(',') if i.strip().isdigit()][:30]
    if not ids:
        return stalker_response({'data': {}})
    now = timezone.now()
    try:
        desde = datetime.fromtimestamp(int(request.GET.get('from')), tz.utc)
        hasta = datetime.fromtimestamp(int(request.GET.get('to')), tz.utc)
    except (TypeError, ValueError):
        desde, hasta = now - timedelta(hours=1), now + timedelta(hours=3)
    # Que nadie pida un mes entero de golpe.
    hasta = min(hasta, desde + timedelta(hours=24))

    from apps.epg.eit import horas_vistas, RETRASO_MAX
    programs = [p for p in horas_vistas(list(Program.objects.filter(
        channel_id__in=ids, end_time__gt=desde - RETRASO_MAX, start_time__lt=hasta
    ))) if p.ver_fin > desde and p.ver_ini < hasta]
    programs.sort(key=lambda p: (p.channel_id, p.ver_ini))

    scheduled = set()
    device = get_device_from_request(request)
    if device and programs:
        from apps.pvr.models import Recording
        scheduled = set(Recording.objects.filter(
            user=device.user, program__in=programs,
            status__in=GRABACION_VIVA).values_list('program_id', flat=True))

    data = {i: [] for i in ids}
    for prog in programs:
        data.setdefault(str(prog.channel_id), []).append(programa_epg(prog, now, scheduled, 700))
    return stalker_response({'data': data, 'from': int(desde.timestamp()),
                             'to': int(hasta.timestamp()), 'now': int(now.timestamp())})


def handle_epg_week(request):
    """Get EPG for a week."""
    channel_id = request.GET.get('ch_id')
    if not channel_id:
        return stalker_response({'data': []})

    now = timezone.now()
    week_ago = now - timezone.timedelta(days=7)
    week_ahead = now + timezone.timedelta(days=7)

    programs = Program.objects.filter(
        channel_id=channel_id,
        start_time__gte=week_ago,
        start_time__lte=week_ahead
    ).order_by('start_time')

    data = {}
    for prog in programs:
        day_key = timezone.localtime(prog.start_time).strftime('%Y-%m-%d')
        if day_key not in data:
            data[day_key] = []

        data[day_key].append({
            'id': str(prog.id),
            't_time': timezone.localtime(prog.start_time).strftime('%H:%M'),
            't_time_end': timezone.localtime(prog.end_time).strftime('%H:%M'),
            'name': prog.title,
            'descr': prog.description[:200] if prog.description else '',
            'icon': prog.icon or '',
        })

    return stalker_response({'data': data})


# ============== TV Archive / Timeshift Handlers ==============

def handle_tv_archive(request, action):
    """Handle TV archive/timeshift actions."""
    if action == 'create_link':
        return handle_archive_link(request)
    if action == 'get_catalog':
        return handle_archive_catalog(request)
    if action == 'get_title':
        return handle_archive_title(request)
    if action == 'get_row':
        return handle_archive_row(request)
    if action == 'get_similar':
        return handle_archive_similar(request)
    if action == 'search':
        return handle_archive_search(request)
    if action == 'get_cast':
        return handle_archive_cast(request)
    if action == 'set_progress':
        return handle_archive_progress(request)

    return stalker_response({'error': 'Unknown action'})


def handle_archive_cast(request):
    """El reparto con foto para la ficha del videoclub (ver reparto.py)."""
    from . import reparto
    from .caratulas import GRUPOS
    if not get_device_from_request(request):
        return stalker_response({'error': 'Not authenticated'})
    titulo = request.GET.get('title', '')
    anio = request.GET.get('year', '')
    tipo = GRUPOS.get(request.GET.get('group', ''), 'movie')
    res = reparto.pedir(titulo, anio if anio.isdigit() else '', tipo)
    # None: se esta buscando; el deco vuelve a preguntar en unos segundos.
    return stalker_response({'pendiente': 1} if res is None else res)


def handle_archive_catalog(request):
    """
    Una pestaña del videoclub (Inicio, Peliculas, Series...) con sus filas, y
    la lista de pestañas.
    """
    from . import semana

    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    pestanas = semana.pestanas(semana.catalogo(device))
    tab = request.GET.get('tab', 'inicio')
    if tab not in [p for p, _ in pestanas]:
        tab = 'inicio'
    return stalker_response({'data': {
        'pestanas': pestanas,
        'pestana': tab,
        'filas': semana.primeras(semana.pestana(device, tab)),
    }})


def handle_archive_row(request):
    """Mas tarjetas de una fila, a medida que el deco avanza por ella."""
    from . import semana

    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    try:
        desde = max(0, int(request.GET.get('from', 0)))
    except ValueError:
        desde = 0
    return stalker_response({'data': semana.mas_de_fila(
        device, request.GET.get('tab', 'inicio'), request.GET.get('group', ''), desde)})


def handle_archive_similar(request):
    """"Mas como esta", para la ficha de un titulo."""
    from . import semana

    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    return stalker_response({'data': semana.similares(
        device, request.GET.get('group', ''), request.GET.get('title', ''))})


def handle_archive_search(request):
    """El buscador del videoclub: lo que lleva en el titulo lo escrito."""
    from . import semana

    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    return stalker_response({'data': semana.buscar(device, request.GET.get('q', '')[:60])})


def handle_archive_progress(request):
    """Por donde va el aparato en un programa del archivo: "Seguir viendo"."""
    from . import semana

    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    try:
        datos = [int(float(request.GET.get(k, ''))) for k in ('ch_id', 'ini', 'pos', 'dur')]
    except ValueError:
        return stalker_response({'error': 'ch_id, ini, pos y dur'})
    return stalker_response({'data': semana.guardar_progreso(device, *datos)})


def handle_archive_title(request):
    """Todas las emisiones de un titulo, para elegir capitulo."""
    from . import semana

    device, sin_permiso = aparato_o_error(request)
    if sin_permiso:
        return sin_permiso
    grupo = request.GET.get('group', '')
    titulo = request.GET.get('title', '')
    if not titulo:
        return stalker_response({'error': 'title required'})
    return stalker_response({'data': semana.emisiones_de(device, grupo, titulo)})


def handle_archive_link(request):
    """
    Create a timeshift/archive link.

    The archive lives on the storage server as hourly MPEG-TS pieces, served by
    its get.php. Pointing at the CDN's live HLS with an ?utc= parameter never
    worked: that server has no archive, it only holds seconds of stream in RAM.
    """
    from datetime import datetime, timezone as dt_timezone
    from .storage_views import build_catchup_url

    device = get_device_from_request(request)

    channel_id = request.GET.get('ch_id')
    utc = request.GET.get('utc')
    lutc = request.GET.get('lutc')

    if not channel_id:
        return stalker_response({'error': 'Channel ID required'})

    channel = canales_visibles(
        Channel.objects.filter(id=channel_id, is_active=True), device
    ).first()
    if not channel:
        return stalker_response({'error': 'Channel not found'})

    if parental_blocked(device, channel):
        return stalker_response({'error': 'Canal bloqueado, introduce el PIN'})

    if not channel.has_catchup:
        return stalker_response({'error': 'Archivo no disponible para este canal'})

    # La lista de canales ya no lo ofrece si no hay grabador vivo, pero el deco
    # puede pedirlo igual con una lista que tuviera en memoria.
    ventanas = ventanas_de_archivo()
    tiene_archivo, horas_archivo = archivo_del_canal(channel, device, ventanas)
    if not tiene_archivo:
        return stalker_response({'error': 'Archivo no disponible en este momento'})

    if device and device.user.tariff and not device.user.tariff.has_catchup:
        return stalker_response({'error': 'Archivo no incluido en tu tarifa'})

    if not utc:
        return stalker_response({'error': 'utc required'})

    try:
        start = datetime.fromtimestamp(int(utc), tz=dt_timezone.utc)
    except (TypeError, ValueError):
        return stalker_response({'error': 'utc invalid'})

    # Do not serve beyond what the recorder keeps.
    oldest = timezone.now() - timezone.timedelta(hours=horas_archivo)
    if start < oldest:
        return stalker_response({'error': 'El programa ya no está en el archivo'})
    _, hasta_archivo = limites_archivo(channel, ventanas)
    if hasta_archivo and start >= hasta_archivo:
        return stalker_response({'error': 'El programa no está en el archivo'})

    duration = 3600
    if lutc:
        try:
            duration = max(60, int(lutc) - int(utc))
        except (TypeError, ValueError):
            pass

    # "Ver desde el principio" pide la hora de la guia, que a menudo no es la
    # de verdad. Si la EIT de la emision dijo cuando empezo y acabo de verdad
    # (apps/epg/eit.py), se arranca ahi y no se corta antes del final. En
    # pantalla sigue la hora de la guia: el deco solo se entera por "desde".
    from apps.epg.eit import tramo_real
    from apps.epg.models import Program
    # El deco manda la hora que se enseña (eit.horas_vistas), que puede ser la
    # real o la de la guia con retraso: se busca por las tres.
    programa = (Program.objects.filter(channel=channel, start_time=start).first()
                or Program.objects.filter(channel=channel, inicio_real=start).first())
    if programa:
        inicio_real, fin_real = tramo_real(programa)
        fin = start + timezone.timedelta(seconds=duration)
        if fin_real > programa.end_time:
            fin = max(fin, min(fin_real + timezone.timedelta(minutes=2),
                               timezone.now() - timezone.timedelta(minutes=1)))
        if inicio_real >= oldest:
            start = inicio_real
        duration = max(60, int((fin - start).total_seconds()))

    # Que no se pase al canal que vino despues por la misma señal.
    if hasta_archivo:
        duration = max(60, min(duration, int((hasta_archivo - start).total_seconds())))

    url = build_catchup_url(channel, start, duration, device)
    if not url:
        return stalker_response({'error': 'No hay servidor de archivo configurado'})


    respuesta = {'cmd': url, 'desde': int(start.timestamp())}
    # El videoclub cuenta el tiempo desde el principio de la peli y no da la
    # hora de emision: le hace falta saber cuando empezo y acabo de verdad,
    # tambien al seguir viendo a medias. 'ini' es la hora de la guia.
    ini = request.GET.get('ini')
    if ini and ini.isdigit():
        guia = Program.objects.filter(
            channel=channel, start_time=datetime.fromtimestamp(int(ini), tz=dt_timezone.utc)).first()
        if guia:
            cero, final = tramo_real(guia)
            respuesta['real_ini'] = int(cero.timestamp())
            respuesta['real_fin'] = int(final.timestamp())
    return stalker_response(respuesta)


# ============== PVR (Recordings) Handlers ==============

# Las grabaciones que cuentan como "se esta grabando / se va a grabar". Una
# parada a mano queda completada y deja de marcar el programa con REC: antes lo
# seguia marcando, el rojo seguia diciendo "Parar" y parecia que no paraba.
GRABACION_VIVA = ('scheduled', 'recording')


def handle_pvr(request, action):
    """Handle recording actions coming from MAG boxes."""
    if action in ('get_ordered_list', 'get_recordings', 'get_list'):
        return handle_pvr_list(request)
    elif action in ('create_task', 'add_task', 'record'):
        return handle_pvr_create(request)
    elif action == 'stop_task':
        return handle_pvr_stop(request)
    elif action in ('delete_task', 'remove'):
        return handle_pvr_delete(request)
    elif action == 'create_link':
        return handle_pvr_link(request)

    return stalker_response({'error': 'Unknown action'})


ESPERA_GRABADOR = 2      # segundos que se le dan al grabador para contestar


def url_para_dispositivo(url, device):
    """
    La direccion del canal tal y como la tiene que recibir este aparato.

    **Todo el que se da de alta aqui pide el video por https.** Los canales se
    guardan asi y es lo que recibe cualquier aparato nuevo, sea un deco, una
    television o un navegador. No hay que hacer nada para que sea asi.

    La unica excepcion son los decos antiguos que se arrastren de la plataforma
    vieja y cuyo TLS no llegue: se les marca `usa_http_legacy` a mano y siguen
    pidiendo el puerto 1500 en claro hasta que se sustituyan. Como el CDN sirve
    las dos puertas a la vez desde el mismo sitio, conviven sin problema.

    Se marca por aparato y no por tipo a proposito: dos decos del mismo modelo
    pueden llevar firmware distinto, y lo que decide es si **ese** aparato puede.

    Con STREAMS_SOLO_HTTPS=True se ignora hasta la excepcion, para el dia que ya
    no quede ningun aparato antiguo y se pueda cerrar el 1500.
    """
    if not url or not device:
        return url
    if settings.QUATTRETV.get('STREAMS_SOLO_HTTPS'):
        return url
    if not getattr(device, 'usa_http_legacy', False):
        return url
    return re.sub(r'^https://([a-z0-9.-]+)/', r'http://\1:1500/', url)


def hay_grabador_de_clientes():
    """
    Si hay ahora mismo un grabador de clientes que conteste.

    Estar dado de alta no basta, y esta es exactamente la trampa en la que se
    cayo: record1b figura en el panel para poder vigilarlo, asi que un exists()
    decia que si, y el portal contestaba "Grabacion programada" a algo que no
    iba a grabar nadie. Su direccion es interna y la plataforma nueva dejo de
    alcanzarla al salir a la IP publica.

    Aqui no sirve el truco del archivo — mirar last_sync — porque el grabador de
    clientes **no viene a pedir tareas, recibe ordenes**: su last_sync seria
    nulo para siempre aunque funcionase de maravilla. Hay que preguntarle.

    Se cachea un minuto, en positivo y en negativo, para no llamar a la puerta
    del grabador en cada pulsacion del mando.
    """
    import requests
    from apps.pvr.models import StorageServer, StorageRole

    try:
        cacheado = cache.get('grabador:responde')
        if cacheado is not None:
            return bool(cacheado)
    except Exception:
        pass

    hay = False
    for storage in StorageServer.objects.filter(
        is_active=True, role__in=[StorageRole.RECORDS, StorageRole.BOTH],
        controlado_por_ministra=False,
    ):
        try:
            respuesta = requests.get(
                storage.build_url('', public=True), timeout=ESPERA_GRABADOR
            )
            # Cualquier respuesta vale: un 401 significa que hay alguien ahi
            # detras pidiendo credenciales, que es justo lo que queremos saber.
            if respuesta.status_code:
                hay = True
                break
        except Exception:
            continue

    try:
        cache.set('grabador:responde', 1 if hay else 0, 60)
    except Exception:
        pass
    return hay


def puede_reproducir_grabaciones(device):
    """
    Si este aparato sabe reproducir lo que graban nuestros grabadores.

    Hoy graban MPEG-TS crudo, que solo entiende el deco: la tele de LG o de
    Samsung recibiria un fichero que no abre. Hasta que el grabador escriba
    HLS (records_hls), a las teles se les dice que no hay grabaciones, que es
    lo que ya veian, en vez de dejarles grabar algo que no podran ver.
    """
    from apps.pvr.models import StorageServer

    if device.device_type == 'mag':
        return True
    # La app de Android TV abre el fichero MPEG-TS de una grabacion desde la
    # 1.1.0. Con la de antes no se ofrecen: la app no tiene por que
    # actualizarse para todo lo demas (Sergio, 24/11/2026).
    # Y con la de antes tambien, en HLS (grabacion_hls), si record1 lo sirve.
    # Como el videoclub y el archivo, solo a los aparatos de ARCHIVO_HLS (.env):
    # la app de la tienda lo trae todo, pero se enciende desde aqui cuando se
    # quiera (Sergio, 24/11/2026: primero solo arreglos, luego se activa).
    from .storage_views import archivo_hls_para
    if (device.device_type == 'android' and archivo_hls_para(device)
            and (abre_ficheros(device) or grabaciones_hls())):
        return True
    return StorageServer.objects.filter(
        is_active=True, records_hls=True, controlado_por_ministra=False
    ).exists()


def grabaciones_hls():
    """Si record1 sirve las grabaciones en HLS (deploy/record/grabaciones_hls.sh)."""
    return bool(settings.QUATTRETV.get('GRABACIONES_HLS_SECRETO'))


def grabacion_hls(recording, desde=0, device=None):
    """
    La lista .m3u8 de una grabacion, de grabacion.php en record1, firmada para
    unas horas. `desde` (segundos) la empieza mas adelante: asi avanza un
    aparato que no sabe saltar dentro del video.
    """
    import hashlib
    import hmac
    import time
    from urllib.parse import quote

    base = (recording.storage.playback_url or '').rstrip('/')
    if '/' not in base or not recording.filename:
        return None
    raiz, carpeta = base.rsplit('/', 1)          # .../quattretv_grab, nuevas|ministra
    fichero = recording.filename.rsplit('/', 1)[-1]
    caduca = int(time.time()) + 12 * 3600
    firma = hmac.new(settings.QUATTRETV['GRABACIONES_HLS_SECRETO'].encode(),
                     f'{carpeta}/{fichero}/{caduca}'.encode(), hashlib.sha256).hexdigest()[:32]
    from .storage_views import base_https, por_https
    # Por https a traves de iptv2 a quien solo admite https (la app de Android);
    # los trozos van relativos a la lista, asi que siguen el mismo camino.
    pagina = base_https('grabaciones_hls/grabacion.php') if por_https(device) else f'{raiz}/hls/grabacion.php'
    url = f'{pagina}?d={quote(carpeta)}&f={quote(fichero)}&e={caduca}&s={firma}'
    if desde > 0:
        url += f'&desde={int(desde)}'
    return url


def abre_ficheros(device):
    """Si la app de Android de este aparato reproduce ficheros (1.1.0 o mas)."""
    import re
    m = re.search(r'QuattreTV-AndroidTV/(\d+)\.(\d+)', getattr(device, 'agente', '') or '')
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (1, 1)


def _pvr_device(request, exige_grabador=False):
    device = get_device_from_request(request)
    if not device:
        return None, stalker_response({'error': 'Not authenticated'})
    if device.user.tariff and not device.user.tariff.has_pvr:
        return None, stalker_response({'error': 'Grabaciones no incluidas en tu tarifa'})
    if not puede_reproducir_grabaciones(device):
        return None, stalker_response({
            'error': 'Las grabaciones no estan disponibles todavia'})

    if exige_grabador and not hay_grabador_de_clientes():
        return None, stalker_response({
            'error': 'Las grabaciones no estan disponibles todavia'})

    return device, None


def inicio_real(rec):
    """
    Desde cuando se graba de verdad. Al grabar un programa que ya ha empezado,
    la grabacion lleva la hora de inicio del programa, pero el grabador arranca
    al pulsar: contar desde el principio del programa diria que lleva grabado
    lo que no se grabo, y gastaria cuota de mas.
    """
    if rec.ministra_id or not rec.created_at:
        return rec.actual_start_time
    return max(rec.actual_start_time, rec.created_at)


def minutos_grabados(user):
    """
    Cuanto ocupa ya un cliente, en minutos, contando como Ministra: todas sus
    grabaciones guardadas, programadas y en curso, por lo que duran o duraran.
    Las que fallaron no cuentan.
    """
    from apps.pvr.models import Recording, RecordingStatus

    total = 0
    for rec in Recording.objects.filter(user=user).exclude(
            status__in=[RecordingStatus.FAILED, RecordingStatus.CANCELLED]):
        if rec.status == RecordingStatus.COMPLETED and rec.duration:
            total += rec.duration
        else:
            total += max(0, int((rec.actual_end_time - inicio_real(rec)).total_seconds()))
    return total // 60


def recortar_grabacion(user, inicio, fin):
    """
    Aplica los limites de grabacion. Devuelve (fin, None) con el fin recortado
    a la duracion maxima, o (None, mensaje) si no le cabe en su cuota.
    """
    from datetime import timedelta

    from apps.pvr.models import AjustesGrabacion

    ajustes = AjustesGrabacion.actual()
    maximo = ajustes['max_minutos']
    cuota = ajustes['cuota_minutos']
    desde = max(inicio, timezone.now())
    if maximo and fin - desde > timedelta(minutes=maximo):
        fin = desde + timedelta(minutes=maximo)
    if cuota:
        quedan = cuota - minutos_grabados(user)
        pide = int((fin - desde).total_seconds() // 60)
        if quedan <= 0 or pide > quedan:
            return None, (f'Has llegado al limite de {cuota // 60} horas de grabaciones. '
                          'Borra alguna para hacer sitio.')
    return fin, None


def handle_pvr_list(request):
    """List the user's recordings."""
    from datetime import timedelta
    from apps.pvr.models import AjustesGrabacion, Recording

    device, error = _pvr_device(request)
    if error:
        return error

    recordings = Recording.objects.filter(
        user=device.user
    ).select_related('channel').order_by('-start_time')

    data = []
    ahora = timezone.now()
    for rec in recordings:
        caduca = rec.caduca if rec.status == 'completed' else None
        # Si se le dio a grabar con el programa ya empezado, desde cuando se
        # grabo de verdad: en la lista salia la hora del programa y parecia
        # que se habia perdido el principio (25/11/2026). Las programadas
        # antes de empezar no llevan nada: se graban enteras.
        desde = inicio_real(rec)
        tarde = (not rec.ministra_id and rec.created_at
                 and rec.created_at > rec.start_time + timedelta(minutes=1))
        data.append({
            'desde_hhmm': timezone.localtime(desde).strftime('%H:%M') if tarde else '',
            # Cuando se borra sola, para enseñarlo en la lista.
            'caduca': timezone.localtime(caduca).strftime('%d/%m/%Y') if caduca else '',
            'caduca_dias': max(0, (caduca - ahora).days) if caduca else -1,
            'id': str(rec.id),
            'name': rec.title,
            'ch_id': str(rec.channel_id),
            'ch_name': rec.channel.name,
            'start_time': timezone.localtime(rec.start_time).strftime('%Y-%m-%d %H:%M'),
            'end_time': timezone.localtime(rec.end_time).strftime('%Y-%m-%d %H:%M'),
            'status': rec.status,
            'end_hhmm': timezone.localtime(rec.actual_end_time).strftime('%H:%M'),
            'start_ts': int(rec.start_time.timestamp()),
            'rec_from': int(inicio_real(rec).timestamp()),
            'rec_until': int(rec.actual_end_time.timestamp()),
            'end_ts': int(rec.end_time.timestamp()),
            'descr': rec.description or '',
            'ready': 1 if rec.status == 'completed' else 0,
            'length': rec.duration or 0,
            'cmd': str(rec.id),
        })

    return stalker_response({
        'total_items': len(data),
        'max_page_items': len(data),
        'data': data,
        # Lo que lleva gastado de su cuota, para enseñarselo.
        'used_min': minutos_grabados(device.user),
        'quota_min': AjustesGrabacion.actual()['cuota_minutos'],
    })


# Minutos de mas al grabar un programa de la guia.
MARGEN_ANTES, MARGEN_DESPUES = 2, 10


def handle_pvr_create(request):
    """Schedule a recording, either from an EPG program or a raw time range."""
    from datetime import datetime, timedelta, timezone as dt_timezone
    from apps.pvr.models import Recording

    device, error = _pvr_device(request, exige_grabador=True)
    if error:
        return error

    program_id = request.GET.get('program_id') or request.GET.get('epg_id')
    channel_id = request.GET.get('ch_id')

    if program_id:
        try:
            program = Program.objects.select_related('channel').get(id=program_id)
        except Program.DoesNotExist:
            return stalker_response({'error': 'Programa no encontrado'})

        if not program.channel.has_recording:
            return stalker_response({'error': 'Este canal no se puede grabar'})

        # Una que se paro a mano ya no cuenta: se puede volver a grabar el programa.
        if Recording.objects.filter(user=device.user, program=program,
                                    status__in=GRABACION_VIVA).exists():
            return stalker_response({'error': 'Ya está programada'})

        # Con margen, como Ministra: las cadenas no empiezan ni acaban a la
        # hora de la guia, y lo que se pierde es justo el final. El margen
        # cuenta para las horas del cliente y para el tope por grabacion.
        desde = program.start_time - timedelta(minutes=MARGEN_ANTES)
        fin, error = recortar_grabacion(device.user, desde,
                                        program.end_time + timedelta(minutes=MARGEN_DESPUES))
        if error:
            return stalker_response({'error': error})

        recording = Recording.objects.create(
            user=device.user,
            channel=program.channel,
            program=program,
            title=program.title,
            description=program.description,
            start_time=program.start_time,
            end_time=min(program.end_time, fin),
            pre_padding=MARGEN_ANTES,
            post_padding=max(0, int((fin - program.end_time).total_seconds() // 60)),
        )
        return stalker_response({'id': recording.id, 'result': True})

    if not channel_id:
        return stalker_response({'error': 'ch_id o program_id requerido'})

    channel = canales_visibles(
        Channel.objects.filter(id=channel_id, is_active=True), device
    ).first()
    if not channel:
        return stalker_response({'error': 'Canal no encontrado'})
    if not channel.has_recording:
        return stalker_response({'error': 'Este canal no se puede grabar'})

    try:
        start = datetime.fromtimestamp(int(request.GET.get('start', 0)), tz=dt_timezone.utc)
        end = datetime.fromtimestamp(int(request.GET.get('end', 0)), tz=dt_timezone.utc)
    except (TypeError, ValueError):
        return stalker_response({'error': 'start/end inválidos'})

    if end <= start:
        return stalker_response({'error': 'Rango de tiempo inválido'})

    end, error = recortar_grabacion(device.user, start, end)
    if error:
        return stalker_response({'error': error})

    recording = Recording.objects.create(
        user=device.user,
        channel=channel,
        title=request.GET.get('name', channel.name),
        start_time=start,
        end_time=end,
    )
    return stalker_response({'id': recording.id, 'result': True})


def handle_pvr_delete(request):
    """Cancel a scheduled recording or delete a finished one."""
    from apps.pvr.models import Recording, RecordingStatus
    from apps.pvr import storage_client

    device, error = _pvr_device(request)
    if error:
        return error

    # Se puede quitar por id de grabacion o por el programa de la guia, que es
    # como lo pide el mando: el mismo boton pone y quita.
    program_id = request.GET.get('program_id')
    rec_id = request.GET.get('id') or request.GET.get('cmd')

    if program_id:
        recording = Recording.objects.filter(
            user=device.user, program_id=program_id).first()
        if not recording:
            return stalker_response({'error': 'Ese programa no estaba grabandose'})
    else:
        try:
            recording = Recording.objects.get(id=rec_id, user=device.user)
        except (Recording.DoesNotExist, ValueError):
            return stalker_response({'error': 'Grabación no encontrada'})

    if recording.storage and recording.storage.controlado_por_ministra:
        # Grabacion traida de Ministra. Antes se mandaba al cliente a borrarla
        # "desde la plataforma antigua", pero desde el 19/11/2026 ningun deco
        # entra alli y no tenia donde hacerlo. Se quita de su lista y nada mas:
        # a ese grabador no se le dan ordenes, asi que el fichero se queda en
        # el disco. Queda apuntado para poder devolverla o limpiar despues.
        # (No se vuelve a traer sola: importar_ministra ya no se lanza con
        # grabaciones.)
        logger_equipos.warning(
            'Grabacion de Ministra quitada por el cliente: id=%s ministra=%s cuenta=%s '
            'grabador=%s fichero=%s inicio=%s titulo=%s',
            recording.id, recording.ministra_id, device.user.username,
            recording.storage.name, recording.filename,
            recording.start_time.isoformat() if recording.start_time else '', recording.title)
        recording.delete()
        return stalker_response({'result': True})

    if recording.status == RecordingStatus.RECORDING and recording.storage:
        try:
            storage_client.stop_recording(recording.storage, recording.id)
        except storage_client.StorageError:
            pass

    if recording.storage and recording.filename:
        try:
            storage_client.delete_recording_file(recording.storage, recording.filename)
        except storage_client.StorageError:
            pass

    recording.delete()
    return stalker_response({'result': True})


def handle_pvr_stop(request):
    """
    Para una grabacion en curso y se queda con lo grabado hasta ahora.

    Es lo que espera quien pulsa el rojo en un canal que se esta grabando:
    antes, el mismo boton borraba la grabacion entera, fichero incluido.
    Una grabacion que aun no ha empezado no tiene nada que conservar: se quita.
    """
    from apps.pvr.models import Recording, RecordingStatus
    from apps.pvr import storage_client

    device, error = _pvr_device(request)
    if error:
        return error

    program_id = request.GET.get('program_id')
    rec_id = request.GET.get('id') or request.GET.get('cmd')
    recordings = Recording.objects.filter(user=device.user)
    if program_id:
        # La que esta viva, si la hay: de un mismo programa puede quedar otra ya
        # parada, y esa no es la que se quiere parar.
        recording = (recordings.filter(program_id=program_id, status__in=GRABACION_VIVA).first()
                     or recordings.filter(program_id=program_id).order_by('-id').first())
    else:
        recording = recordings.filter(id=rec_id).first() if str(rec_id).isdigit() else None
    if not recording:
        return stalker_response({'error': 'Grabación no encontrada'})

    if recording.storage and recording.storage.controlado_por_ministra:
        return stalker_response({
            'error': 'Esta grabacion se gestiona desde la plataforma antigua'})

    # Ya terminada o parada: no hay nada que parar, y borrarla aqui se llevaba
    # por delante lo grabado si se pulsaba el rojo dos veces.
    if recording.status not in GRABACION_VIVA:
        return stalker_response({'result': True, 'kept': 1})
    if recording.status != RecordingStatus.RECORDING:
        recording.delete()
        return stalker_response({'result': True, 'kept': 0})

    if recording.storage:
        try:
            storage_client.stop_recording(recording.storage, recording.id)
        except storage_client.StorageError:
            pass

    # Al pararlo a mano, dumpstream muere sin mandar el aviso de fin: se cierra
    # aqui, con lo que dure lo grabado.
    ahora = timezone.now()
    recording.end_time = max(recording.start_time, ahora)
    recording.post_padding = 0
    recording.duration = int((ahora - inicio_real(recording)).total_seconds())
    recording.status = RecordingStatus.COMPLETED
    if recording.filename and recording.storage and not recording.stream_url:
        recording.stream_url = recording.storage.build_url(recording.filename, public=True)
    recording.save(update_fields=['end_time', 'post_padding', 'duration', 'status', 'stream_url'])
    return stalker_response({'result': True, 'kept': 1})


def handle_pvr_link(request):
    """Return the playback URL of a finished recording."""
    from apps.pvr.models import Recording, RecordingStatus

    device, error = _pvr_device(request)
    if error:
        return error

    rec_id = request.GET.get('cmd') or request.GET.get('id')
    try:
        recording = Recording.objects.get(id=rec_id, user=device.user)
    except (Recording.DoesNotExist, ValueError):
        return stalker_response({'error': 'Grabación no encontrada'})

    if recording.status != RecordingStatus.COMPLETED:
        return stalker_response({'error': 'La grabación aún no está lista'})

    # Lo que no es un deco y no abre ficheros (la app de Android de antes) la
    # recibe en HLS, con el mismo video.
    if (device.device_type != 'mag' and not abre_ficheros(device) and grabaciones_hls()
            and recording.storage and recording.filename):
        desde = request.GET.get('desde', '')
        url = grabacion_hls(recording, int(desde) if desde.isdigit() else 0, device)
        if url:
            return stalker_response({'cmd': url})

    url = recording.stream_url
    if recording.storage and recording.filename and (
            recording.storage.secure_link_secret or not url):
        # El nginx de los grabadores solo sirve el fichero con un enlace
        # firmado para la IP de quien lo pide, asi que se firma en cada
        # peticion y no se guarda.
        from .throttle import client_ip
        url = recording.storage.enlace_firmado(recording.filename, client_ip(request))

    if not url:
        return stalker_response({'error': 'Grabación sin fichero'})

    respuesta = {'cmd': url}
    # La señal de los grabadores no dice el idioma de cada pista y el deco
    # ponia la primera (ingles en National Geographic): va el orden de idiomas
    # del directo para que el portal elija el español (ver pistas.py). Para
    # todos desde el 02/12/2026 (Sergio: "aplicamos a todos").
    from .pistas import idiomas_audio
    respuesta['audio'] = idiomas_audio(recording.channel)
    return stalker_response(respuesta)


# ============== Other Handlers ==============

def marca_canales():
    """Cambia cuando se toca algun canal: cuantos hay y el ultimo cambio."""
    from django.core.cache import cache
    from django.db.models import Count, Max

    marca = cache.get('canales:marca')
    if marca is None:
        datos = Channel.objects.filter(is_active=True).aggregate(n=Count('id'), u=Max('updated_at'))
        marca = '%s-%s' % (datos['n'], int(datos['u'].timestamp()) if datos['u'] else 0)
        cache.set('canales:marca', marca, 60)
    return marca


def handle_watchdog(request, action):
    """
    Handle watchdog/keepalive.

    La actividad ya se anota (agrupada) al autenticar, que es por donde pasan
    todas las peticiones del aparato. Aqui solo se guarda el canal que esta
    viendo, que es lo que hace falta para la pantalla de streams activos: sin
    esto un aparato que lleva media hora con un canal puesto no vuelve a pedir
    nada y parece apagado.
    """
    from apps.devices import eventos

    device = get_device_from_request(request)
    respuesta = {'result': True}

    if device and 'JsHttpRequest' in request.GET:
        # Un deco recien pasado desde Ministra (deploy/ministra/redirigir_decos.sh)
        # sigue con el portal de alli cargado hasta que se reinicia, y su latido
        # ya llega aqui. Ese portal (el nuestro nunca manda JsHttpRequest) solo
        # entiende los eventos de Ministra: se le pide que recargue y vuelve con
        # el nuestro.
        #
        # Pasa sobre todo al encenderlo: la redireccion va por la cookie "mac",
        # que la pone el propio portal, asi que la primera pagina tras
        # reiniciar sale de Ministra y lo demas viene aqui. El primer latido
        # (init=1) se lo salta ese portal, y gastar ahi la orden lo dejaba
        # colgado en la pantalla de "cortado". Se repite cada 2 minutos por si
        # una recarga vuelve a caer en el viejo.
        if request.GET.get('init') == '1':
            # Arranque nuevo del portal de alli (el deco se ha reiniciado): que
            # el latido que viene detras reciba la recarga ya, sin esperar los
            # 2 minutos. Un deco que se reiniciaba cada poco se pasaba hasta
            # minuto y medio de cada arranque en la pantalla de "cortado" de
            # Ministra (19/11/2026). Con tope, por si una recarga cae otra vez
            # en el viejo: a partir de 8 en 10 minutos vuelve la espera.
            clave_n = f'evento:ministra:n:{device.id}'
            cache.add(clave_n, 0, 600)
            try:
                seguidas = cache.incr(clave_n)
            except ValueError:
                seguidas = 1
            if seguidas <= 8:
                cache.delete(f'evento:ministra:{device.id}')
            return stalker_response({'data': {'msgs': 0}})
        if cache.add(f'evento:ministra:{device.id}', 1, 120):
            logger_equipos.warning('Deco %s con el portal de Ministra: recargar', device.mac_address)
            return stalker_response({'data': {
                'msgs': 1, 'id': int(timezone.now().timestamp()), 'event': 'reload_portal',
                'need_confirm': 0, 'msg': '', 'reboot_after_ok': 0,
                'auto_hide_timeout': 0, 'param1': '',
            }})
        return stalker_response({'data': {'msgs': 0}})

    if not device and request.GET.get('cargado', '').isdigit():
        # Nuestro portal cargado pero sin identificar: ha perdido la cookie
        # "mac". Le paso a un MAG256 que arranco con el reloj en 1970: la
        # entrada puso la cookie con un año de vida, el deco se puso en hora
        # dos segundos despues y la cookie ya estaba caducada. Se quedo una
        # hora con el portal a la vista y sin canales (19/11/2026). Recargando
        # vuelve a pasar por la entrada, que la pone otra vez. Con tope, por
        # si no se le queda: dos veces en diez minutos por direccion y carga.
        clave = 'sincookie:%s:%s' % (client_ip_diag(request), request.GET['cargado'])
        cache.add(clave, 0, 600)
        try:
            veces = cache.incr(clave)
        except ValueError:
            veces = 1
        if veces <= 2:
            logger_equipos.warning('Portal sin identificar desde %s (cargado=%s): recargar',
                                   client_ip_diag(request), request.GET['cargado'])
            respuesta['event'] = 'recargar'
        return stalker_response(respuesta)

    if device:
        ch_id = request.GET.get('ch_id', '')
        if ch_id.isdigit() and str(device.last_channel_id or '') != ch_id:
            canal = Channel.objects.filter(id=ch_id, is_active=True).first()
            if canal:
                device.update_activity(channel=canal)

        # Ordenes del panel (recargar, reiniciar): ver apps/devices/eventos.py.
        # Solo se entregan en el latido, que es el que lleva "cargado": el aviso
        # de cambio de canal tambien pasa por aqui y no mira la respuesta, asi
        # que haciendo zapping se comia las ordenes sin ejecutarlas.
        cargado = request.GET.get('cargado', '')
        # Que esta viendo cuando no es la tele en directo (videoclub, archivo,
        # grabacion): para la grafica del panel.
        if cargado.isdigit() and 'viendo' in request.GET:
            from apps.core.maquina import apuntar_viendo
            apuntar_viendo(device.id, request.GET.get('viendo'))
        # La lista de canales cambia (un canal nuevo, otro numero): el deco
        # compara esta marca con la de la vez anterior y, si cambia, la vuelve
        # a pedir por detras. Antes habia que recargar el portal o reiniciar.
        if cargado.isdigit():
            respuesta['canales'] = marca_canales()
        apuntar_muestra()
        evento = None
        if cargado.isdigit():
            evento = eventos.recoger(device, int(cargado))
        if isinstance(evento, dict) and evento.get('tipo') == 'firmware':
            respuesta['event'] = 'firmware'
            respuesta['firmware'] = {'url': evento.get('url', ''),
                                     'instalar': bool(evento.get('instalar'))}
        elif isinstance(evento, dict) and evento.get('tipo') == 'diagnostico':
            respuesta['event'] = 'diagnostico'
            respuesta['diagnostico'] = {'variables': evento.get('variables', [])}
        elif isinstance(evento, dict) and evento.get('tipo') == 'entorno':
            respuesta['event'] = 'entorno'
            respuesta['entorno'] = {'variables': evento.get('variables', {}),
                                    'reiniciar': bool(evento.get('reiniciar'))}
        elif isinstance(evento, dict):
            respuesta['event'] = 'mensaje'
            respuesta['msg'] = {'titulo': evento.get('titulo', ''),
                                'texto': evento.get('texto', '')}
        elif evento:
            respuesta['event'] = evento

    return stalker_response(respuesta)


def handle_account_info(request, action):
    """Handle account info requests."""
    device = get_device_from_request(request)
    if not device:
        return stalker_response({'error': 'Not authenticated'})

    user = device.user
    return stalker_response({
        'id': user.id,
        'login': user.username,
        'fname': user.first_name,
        'lname': user.last_name,
        'tariff_plan': user.tariff.name if user.tariff else '',
        'tariff_expired_date': user.subscription_expires.isoformat() if user.subscription_expires else '',
        'account_balance': str(user.balance),
    })


def _avisos_vigentes(avisos):
    """Los activos que ya han empezado (desde). El fin (hasta) solo cuenta para arrancar."""
    from django.db.models import Q
    return avisos.filter(activo=True).filter(Q(desde__isnull=True) | Q(desde__lte=timezone.now()))


def _aviso_json(aviso, host='', http=False):
    local = aviso.video_url and not aviso.video_url.startswith('http')
    return {
        'id': aviso.id,
        'titulo': aviso.titulo,
        'texto': aviso.texto,
        # Por esta misma direccion y no por /media/: hay decos que entran por
        # el puerto 80, que lo manda todo a Django y no sirve /media/.
        'img': ('?type=ayuda&action=imagen&id=%d&v=%d' % (aviso.id, aviso.updated_at.timestamp())
                if aviso.imagen else ''),
        # Un video subido al panel se sirve, como la imagen, por esta misma
        # direccion: asi llega tambien a los decos que van por http.
        'video': ((aviso.video_url if aviso.video_url.startswith('http') else
                   '?type=ayuda&action=video&id=%d&v=%d' % (aviso.id, aviso.updated_at.timestamp()))
                  if aviso.video_url else ''),
        # Para el reproductor del deco (su navegador no reproduce video): el
        # fichero tal cual, que nginx sirve sin pasar por Django. Por https,
        # salvo a los decos que aun ven los canales por http (usa_http_legacy):
        # su reproductor no llega a conectar por https ni con el certificado
        # RSA (probado el 29/10/2026), y para ellos la carpeta va tambien por
        # http (deploy/nginx/http_ayuda.sh).
        'video_http': ('%s://%s/media/%s' % ('http' if http else 'https', host, aviso.video_url)
                       if local and host else
                       (aviso.video_url if aviso.video_url.startswith('http') else '')),
    }


def _clave_caducan(device):
    # Una por semana: "no volver a mostrar" calla el aviso de estas, no el de
    # las que caduquen mas adelante.
    return 'caducan:%d:%s' % (device.id, timezone.localdate().strftime('%G-%V'))


def _aviso_caducan(device):
    """
    Aviso al arrancar de las grabaciones que se borran en los proximos dias
    (AjustesGrabacion.dias_aviso). No es un Aviso de la base de datos: sale solo mientras
    haya alguna a punto de borrarse.
    """
    from datetime import timedelta
    from apps.pvr.models import AjustesGrabacion, Recording, RecordingStatus

    ajustes = AjustesGrabacion.actual()
    dias = ajustes['conservar_dias']
    avisar = ajustes['avisar_dias']
    if not dias or not avisar or not device.user_id or cache.get(_clave_caducan(device)):
        return None
    ahora = timezone.now()
    limite = ahora + timedelta(days=avisar)
    pronto = [r for r in Recording.objects.filter(
                  user_id=device.user_id, status=RecordingStatus.COMPLETED,
                  end_time__lt=limite - timedelta(days=dias)).select_related('storage')
              if r.caduca and r.caduca <= limite
              and not (r.storage and r.storage.controlado_por_ministra)]
    if not pronto:
        return None
    pronto.sort(key=lambda r: r.caduca)
    lineas = ['·  %s — se borra el %s' % (r.title, timezone.localtime(r.caduca).strftime('%d/%m'))
              for r in pronto[:5]]
    if len(pronto) > 5:
        lineas.append('·  y %d mas' % (len(pronto) - 5))
    meses = dias // 30
    return {
        'id': 'caducan', 'img': '', 'video': '', 'video_http': '',
        'titulo': ('Una grabacion se borra pronto' if len(pronto) == 1
                   else '%d grabaciones se borran pronto' % len(pronto)),
        'texto': ('Las grabaciones se guardan %s. Si quieres ver estas, '
                  'hazlo antes de que se borren:\n\n%s\n\n'
                  'Las tienes en el menu, en Mis grabaciones.') % (
                      '%d meses' % meses if meses > 1 else '%d dias' % dias, '\n'.join(lineas)),
    }


def cargador_ministra(request):
    """
    El cargador de JavaScript del portal de Ministra (server/api/load_js.php).

    Al pasar un deco se le manda recargar. Lo normal es que vuelva a pedir la
    pagina y, como ya manda la cookie mac, reciba la nuestra. Pero la pagina de
    Ministra (c/index.html) se sirve con 30 dias de cache, y hay decos que
    recargan con la copia guardada: esa pagina pide este fichero, aqui no
    existia (404) y el deco se quedaba con la pantalla en blanco y sin volver a
    llamar a nadie (dos de 25 clientes el 16/11/2026). Se le contesta con un
    salto a nuestro portal, con un parametro para que no tire otra vez de la
    cache. loadRequiredFiles es lo que esa pagina llama a continuacion.
    """
    logger_equipos.warning('Deco %s con la pagina de Ministra en cache: salto al portal',
                           request.COOKIES.get('mac', '?'))
    respuesta = HttpResponse(
        "this.loadRequiredFiles = function () {};\n"
        "window.location.replace('/stalker_portal/c/?nuevo=' + new Date().getTime());\n",
        content_type='application/javascript')
    respuesta['Cache-Control'] = 'no-store'
    return respuesta


def handle_ayuda(request, action):
    """
    Novedades al arrancar y la seccion Ayuda (ver Aviso en apps/devices/models.py).

    inicio: lo que hay que enseñar ahora mismo a este aparato.
    lista: lo que va en Ayuda.
    visto / no_mostrar: lo apunta el portal al enseñarlo y si se pide no verlo mas.
    imagen: la imagen de un aviso.
    """
    from django.db.models import Q
    from django.http import FileResponse, Http404
    from apps.devices.models import Aviso, AvisoVisto

    if action == 'imagen':
        aviso = Aviso.objects.filter(id=request.GET.get('id') or 0, activo=True).first()
        if not aviso or not aviso.imagen:
            raise Http404
        respuesta = FileResponse(aviso.imagen.open('rb'))
        respuesta['Cache-Control'] = 'max-age=604800'
        return respuesta

    if action == 'video':
        from django.core.files.storage import default_storage
        aviso = Aviso.objects.filter(id=request.GET.get('id') or 0, activo=True).first()
        if not aviso or not aviso.video_url or aviso.video_url.startswith('http') \
                or not default_storage.exists(aviso.video_url):
            raise Http404
        return FileResponse(default_storage.open(aviso.video_url, 'rb'), content_type='video/mp4')

    device, error = aparato_o_error(request)
    if error:
        return error
    # De momento solo los decos: las apps de las tiendas, como estaban, que
    # una pantalla que sale sola al arrancar puede no pasar su revision.
    # Ni la cuenta del revisor de Google Play (ARCHIVO_HLS con '-').
    from .storage_views import excluido_de_extras
    if (not como_deco(device) or excluido_de_extras(device)) and action in ('lista', 'inicio'):
        return stalker_response({'data': []})

    if action == 'lista':
        return stalker_response({'data': [_aviso_json(a, request.get_host(), device.usa_http_legacy) for a in
                                          _avisos_vigentes(Aviso.objects.filter(en_ayuda=True))]})

    if action == 'inicio':
        avisos = _avisos_vigentes(Aviso.objects.filter(al_iniciar=True)) \
            .filter(Q(hasta__isnull=True) | Q(hasta__gte=timezone.now()))
        vistos = {v.aviso_id: v for v in AvisoVisto.objects.filter(device=device, aviso__in=avisos)}
        datos = []
        for a in avisos:
            v = vistos.get(a.id)
            if v and (v.no_mostrar or (a.veces and v.veces >= a.veces)):
                continue
            datos.append(_aviso_json(a, request.get_host(), device.usa_http_legacy))
        caducan = _aviso_caducan(device)
        if caducan:
            datos.insert(0, caducan)
        return stalker_response({'data': datos})

    if action in ('visto', 'no_mostrar'):
        if request.GET.get('id') == 'caducan':
            if action == 'no_mostrar':
                cache.set(_clave_caducan(device), 1, 8 * 86400)
            return stalker_response({'result': True})
        aviso = Aviso.objects.filter(id=request.GET.get('id') or 0).first()
        if not aviso:
            return stalker_response({'result': False})
        visto, _ = AvisoVisto.objects.get_or_create(aviso=aviso, device=device)
        if action == 'visto':
            visto.veces += 1
        else:
            visto.no_mostrar = True
        visto.save()
        return stalker_response({'result': True})

    return stalker_response({'error': 'Unknown action'})


def handle_unknown(request, action):
    """Handle unknown request types."""
    return stalker_response({
        'error': f'Unknown type/action: {request.GET.get("type")}/{action}'
    })
