"""URL routing for monitor app.
"""
from django.urls import path
from . import views

urlpatterns = [
    path("", views.index_view, name="dashboard"),
    path("api/time/", views.server_time_api, name="server_time"),
    # Video APIs
    path("api/videos/", views.video_list_api, name="video_list"),
    path("api/videos/upload/", views.video_upload_api, name="video_upload"),
    path("api/videos/<str:filename>/stream/", views.video_stream_api, name="video_stream"),
    path("api/videos/<str:filename>/snapshot/", views.video_snapshot_api, name="video_snapshot"),
    # Scene Config APIs
    path("api/scene-configs/", views.scene_configs_api, name="scene_configs"),
    path("api/scene-configs/auto-detect/", views.scene_auto_detect_api, name="scene_auto_detect"),
    # Arduino Signal API
    path("api/arduino/signal/", views.arduino_signal_api, name="arduino_signal"),
    # Events APIs
    path("api/events/", views.events_list_api, name="events_list"),
    path("api/events/<str:event_id>/review/", views.event_review_api, name="event_review"),
    # DroidCam Live APIs
    path("api/live/connect/", views.live_connect_api, name="live_connect"),
    path("api/live/preview/", views.live_preview_api, name="live_preview"),
    path("api/live/stream/", views.live_stream_api, name="live_stream"),
    path("api/live/status/", views.live_status_api, name="live_status"),
    path("api/live/processing/", views.live_processing_api, name="live_processing"),
    path("api/live/phase/", views.live_phase_api, name="live_phase"),
    path("api/live/playback/", views.live_playback_api, name="live_playback"),
]
