"""
Device/STB models.
"""
import secrets
from django.db import models
from django.utils import timezone
from apps.core.models import TimeStampedModel, ActivableModel


class DeviceType(models.TextChoices):
    MAG = 'mag', 'MAG STB'
    ANDROID = 'android', 'Android'
    IOS = 'ios', 'iOS'
    LG = 'lg', 'LG TV'
    SAMSUNG = 'samsung', 'Samsung TV'
    SMART_TV = 'smart_tv', 'Smart TV'
    WEB = 'web', 'Web Browser'
    OTHER = 'other', 'Other'


class Device(TimeStampedModel, ActivableModel):
    """Registered device/STB."""
    user = models.ForeignKey(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='devices'
    )
    mac_address = models.CharField(
        max_length=17,
        unique=True,
        db_index=True,
        help_text='Format: XX:XX:XX:XX:XX:XX'
    )
    serial_number = models.CharField(max_length=100, blank=True)
    device_type = models.CharField(
        max_length=20,
        choices=DeviceType.choices,
        default=DeviceType.MAG
    )
    name = models.CharField(max_length=100, blank=True)
    uid = models.CharField(
        max_length=64,
        blank=True,
        db_index=True,
        help_text='Identificador propio del aparato, para los que no tienen MAC '
                  '(la app de LG, el navegador). Permite distinguir dos teles del '
                  'mismo usuario en vez de que compartan ficha.'
    )
    model = models.CharField(max_length=100, blank=True)
    firmware_version = models.CharField(max_length=50, blank=True)

    # Authentication
    token = models.CharField(max_length=64, unique=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)

    # Status
    last_seen = models.DateTimeField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    last_channel = models.ForeignKey(
        'channels.Channel',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='last_watched_by'
    )

    # Todo aparato que se da de alta aqui pide el video por https. Este campo
    # es la excepcion, y por eso viene desactivado: se marca a mano en los decos
    # antiguos que se arrastren de la plataforma vieja y cuyo TLS no llegue,
    # para que sigan pidiendo el puerto 1500 en claro mientras se sustituyen.
    #
    # No es por tipo de aparato a proposito: dos MAG del mismo modelo pueden
    # tener firmware distinto, y lo que decide es si ESE aparato puede o no.
    usa_http_legacy = models.BooleanField(
        default=False,
        verbose_name='Pedir el video sin cifrar (aparato antiguo)',
        help_text='Solo para decos viejos que no pueden con HTTPS. Un aparato '
                  'nuevo nunca lleva esto marcado: todos entran por HTTPS.'
    )

    # Settings
    timezone = models.CharField(max_length=50, default='Europe/Madrid')
    language = models.CharField(max_length=5, default='es')
    volume = models.PositiveIntegerField(default=50)
    brightness = models.PositiveIntegerField(default=100)
    # La forma de la imagen (gSTB.SetAspect): 16 ajustar (lo normal), 0
    # expandir, 48 combinado, 64 ampliar, 80 optimo. Vacio = lo normal. En
    # Ministra cada cliente la elegia con el mando, canal a canal; aqui se
    # guarda la que tenia en la mayoria de los canales. Sin esto, un cliente
    # con la tele en modo antiguo veia la imagen con franjas negras arriba y
    # abajo y estirada (00:1A:79:73:74:74, 18/11/2026).
    aspecto = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = 'Device'
        verbose_name_plural = 'Devices'
        ordering = ['-last_seen']

    def __str__(self):
        return f"{self.mac_address} ({self.user.username})"

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = self.generate_token()
        # Normalize MAC address
        self.mac_address = self.mac_address.upper().replace('-', ':')
        super().save(*args, **kwargs)

    @staticmethod
    def generate_token():
        return secrets.token_hex(32)

    def refresh_token(self, hours=24):
        """Generate new token with expiration."""
        self.token = self.generate_token()
        self.token_expires = timezone.now() + timezone.timedelta(hours=hours)
        self.save(update_fields=['token', 'token_expires'])
        return self.token

    def update_activity(self, ip_address=None, channel=None):
        """Update last seen timestamp."""
        self.last_seen = timezone.now()
        if ip_address:
            self.last_ip = ip_address
        if channel:
            self.last_channel = channel
        self.save(update_fields=['last_seen', 'last_ip', 'last_channel'])

    @property
    def is_online(self):
        if not self.last_seen:
            return False
        threshold = timezone.now() - timezone.timedelta(minutes=5)
        return self.last_seen > threshold


class DeviceMessage(TimeStampedModel):
    """Messages to be sent to devices."""
    device = models.ForeignKey(
        Device,
        on_delete=models.CASCADE,
        related_name='messages',
        null=True,
        blank=True,
        help_text='Leave empty to send to all devices'
    )
    user = models.ForeignKey(
        'accounts.User',
        on_delete=models.CASCADE,
        related_name='device_messages',
        null=True,
        blank=True,
        help_text='Send to all devices of this user'
    )
    title = models.CharField(max_length=200)
    message = models.TextField()
    message_type = models.CharField(
        max_length=20,
        choices=[
            ('info', 'Information'),
            ('warning', 'Warning'),
            ('error', 'Error'),
            ('reload', 'Reload Portal'),
        ],
        default='info'
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    is_read = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'Device Message'
        verbose_name_plural = 'Device Messages'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title} - {self.device or 'All devices'}"


class Aviso(TimeStampedModel):
    """
    Novedades y guias de uso para los aparatos (Ayuda en el menu del portal).

    Lo que se marca "al arrancar" sale en pantalla al encender la app o el
    deco, entre las fechas que se pongan y como mucho las veces que se diga
    por aparato; ademas se puede pulsar "No volver a mostrar". Lo que se marca
    "en Ayuda" se queda en esa seccion para consultarlo cuando se quiera.
    """
    titulo = models.CharField(max_length=120)
    texto = models.TextField(blank=True)
    imagen = models.ImageField(upload_to='ayuda/', blank=True)
    # Un mp4 o un m3u8 que el aparato pueda abrir directamente.
    video_url = models.CharField(max_length=500, blank=True)
    al_iniciar = models.BooleanField(default=True)
    en_ayuda = models.BooleanField(default=True)
    desde = models.DateTimeField(null=True, blank=True)
    hasta = models.DateTimeField(null=True, blank=True)
    # Cuantas veces sale al arrancar en cada aparato; 0 = siempre.
    veces = models.PositiveIntegerField(default=3)
    orden = models.IntegerField(default=0)
    activo = models.BooleanField(default=True)

    class Meta:
        ordering = ['orden', '-created_at']

    def __str__(self):
        return self.titulo


class AvisoVisto(models.Model):
    """Cuantas veces ha salido un aviso en un aparato, y si no quiere verlo mas."""
    aviso = models.ForeignKey(Aviso, on_delete=models.CASCADE, related_name='vistos')
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='+')
    veces = models.PositiveIntegerField(default=0)
    no_mostrar = models.BooleanField(default=False)
    ultimo = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('aviso', 'device')


class CorteConexion(models.Model):
    """
    Cada vez que a un aparato se le corta la conexion con el portal (le sale
    "Se ha perdido la conexion"). Se guarda para siempre, para que soporte
    vea a quien le pasa, cuando y cuanto (apps/devices/cortes.py).
    """
    ORIGENES = [
        # Lo cuenta el propio portal al volver la red: hora y duracion exactas.
        ('aparato', 'Lo avisa el aparato'),
        # Sacado del registro de nginx (peticiones que el aparato dejo de
        # esperar): para los cortes de antes y los aparatos que aun no avisan.
        ('registro', 'Registro del servidor'),
    ]
    device = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name='cortes')
    inicio = models.DateTimeField(db_index=True)
    duracion = models.PositiveIntegerField(help_text='segundos')
    ip = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    origen = models.CharField(max_length=10, choices=ORIGENES, default='aparato')
    # Se apagó o reinició el aparato antes de volver la red.
    reinicio = models.BooleanField(default=False)
    # Muchos aparatos a la vez: fue nuestro (servidor o red), no del cliente.
    general = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ['-inicio']
        verbose_name = 'corte de conexion'
        verbose_name_plural = 'cortes de conexion'

    def __str__(self):
        return '%s %s %ss' % (self.device_id or self.ip, self.inicio, self.duracion)


class IncidenciaEquipo(models.Model):
    """
    Lo que le pasa al aparato aparte de los cortes de conexion: la tele que
    se desconecta por HDMI, que se enciende o se reinicia, la imagen que se
    corta, que sale en SD... (apps/devices/incidencias.py). Lo pidio Sergio el
    04/12/2026: "tendrian que aparecer en los dispositivos, igual que los
    cortes". Las seguidas del mismo tipo van en una fila (veces).
    """
    TIPOS = [
        ('hdmi', 'Tele desconectada (HDMI)'),
        ('hdmi_parpadeo', 'Parpadeo del HDMI'),
        ('arranque', 'Encendido o reinicio'),
        ('imagen', 'Corte de imagen'),
        ('sd', 'Salida en SD (576i/480i)'),
        ('firmware', 'Firmware'),
    ]
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='incidencias')
    tipo = models.CharField(max_length=20, choices=TIPOS, db_index=True)
    inicio = models.DateTimeField(db_index=True)
    fin = models.DateTimeField()
    veces = models.PositiveIntegerField(default=1)
    detalle = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['-fin']
        verbose_name = 'incidencia del equipo'
        verbose_name_plural = 'incidencias del equipo'
        indexes = [models.Index(fields=['device', 'tipo', '-fin'], name='devices_incid_dev_tipo_fin')]

    def __str__(self):
        return '%s %s %s x%d' % (self.device_id, self.tipo, self.inicio, self.veces)
