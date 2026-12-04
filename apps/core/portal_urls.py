"""
Portal URL configuration.
"""
from django.urls import path
from . import portal_views as views

app_name = 'portal'

urlpatterns = [
    # Dashboard
    path('', views.dashboard, name='dashboard'),
    path('maquina/', views.maquina, name='maquina'),

    # Users
    path('users/', views.users_list, name='users'),
    path('users/create/', views.user_create, name='user_create'),
    path('users/<int:user_id>/', views.user_edit, name='user_edit'),
    path('users/<int:user_id>/devices/', views.user_devices, name='user_devices'),
    path('users/<int:user_id>/renew/', views.user_renew, name='user_renew'),
    path('users/<int:user_id>/delete/', views.user_delete, name='user_delete'),

    # Devices
    # Tecnicos (usuarios del panel con permisos recortados)
    path('tecnicos/', views.tecnicos_list, name='tecnicos'),
    path('tecnicos/<int:user_id>/', views.tecnico_edit, name='tecnico_edit'),
    path('tecnicos/<int:user_id>/delete/', views.tecnico_delete, name='tecnico_delete'),

    path('devices/', views.devices_list, name='devices'),
    path('devices/create/', views.device_create, name='device_create'),
    path('devices/<int:device_id>/', views.device_edit, name='device_edit'),
    path('devices/<int:device_id>/refresh-token/', views.device_refresh_token, name='device_refresh_token'),
    path('devices/<int:device_id>/evento/', views.device_evento, name='device_evento'),
    path('devices/<int:device_id>/firmware/', views.device_firmware, name='device_firmware'),
    path('devices/recargar-todos/', views.devices_recargar_todos, name='devices_recargar_todos'),
    path('devices/<int:device_id>/delete/', views.device_delete, name='device_delete'),
    path('devices/<int:device_id>/activo/', views.device_activo, name='device_activo'),
    path('users/buscar/', views.buscar_usuarios, name='buscar_usuarios'),

    # Channels
    path('channels/', views.channels_list, name='channels'),
    path('channels/create/', views.channel_create, name='channel_create'),
    path('channels/import/', views.channels_import, name='channels_import'),
    path('channels/<int:channel_id>/', views.channel_edit, name='channel_edit'),
    path('channels/<int:channel_id>/delete/', views.channel_delete, name='channel_delete'),

    # Categories
    path('categories/', views.categories_list, name='categories'),

    # Tariffs
    path('tariffs/', views.tariffs_list, name='tariffs'),
    path('tariffs/create/', views.tariff_create, name='tariff_create'),
    path('tariffs/<int:tariff_id>/', views.tariff_edit, name='tariff_edit'),
    path('tariffs/<int:tariff_id>/delete/', views.tariff_delete, name='tariff_delete'),

    # Servidores
    path('servidores/', views.servidores_list, name='servidores'),

    # Grabaciones y archivo
    path('grabaciones/', views.grabaciones, name='grabaciones'),
    path('ultimos-7-dias/', views.ultimos7, name='ultimos7'),

    # CDNs
    path('cdns/', views.cdns_list, name='cdns'),
    path('cdns/<int:cdn_id>/delete/', views.cdn_delete, name='cdn_delete'),
    path('cdns/<int:cdn_id>/detect/', views.cdn_detect, name='cdn_detect'),
    path('cdns/channel/<int:channel_id>/restart/', views.cdn_channel_restart,
         name='cdn_channel_restart'),

    # EPG
    path('epg/', views.epg_list, name='epg'),
    path('epg/<int:source_id>/update/', views.epg_source_update, name='epg_source_update'),
    path('epg/<int:source_id>/toggle/', views.epg_source_toggle, name='epg_source_toggle'),
    path('epg/<int:source_id>/delete/', views.epg_source_delete, name='epg_source_delete'),

    # VOD
    path('vod/', views.vod_list, name='vod'),

    # Novedades y ayuda del portal
    path('ayuda/', views.ayuda_list, name='ayuda'),
    path('ayuda/<int:aviso_id>/', views.ayuda_edit, name='ayuda_edit'),
    path('ayuda/<int:aviso_id>/reset/', views.ayuda_reset, name='ayuda_reset'),
    path('ayuda/<int:aviso_id>/delete/', views.ayuda_delete, name='ayuda_delete'),

    # Streams
    path('streams/', views.streams_list, name='streams'),

    # Logs
    path('logs/', views.logs_list, name='logs'),
    path('cortes/', views.cortes_list, name='cortes'),
    path('incidencias/', views.incidencias_list, name='incidencias'),

    # Settings
    path('settings/', views.settings_view, name='settings'),
]
