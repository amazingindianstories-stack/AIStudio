from django.urls import path
from . import enqueue_views as views
from .cancel_views import cancel

urlpatterns = [
    path('api/generate/image/thread', views.image_thread),
    path('api/generate/image/follow-up', views.image_followup),
    path('api/generate/image/follow-up/quote', views.image_followup, {'quote': True}),
    path('api/generate/cancel', cancel),
    path('api/generate/image/quote', views.image_quote),
    path('api/generate/image',views.generate,{'kind':'image'}),
    path('api/generate/video',views.generate,{'kind':'video'}),
    path('api/generate/video/finalize',views.finalize),
    path('api/generate/video/status',views.video_status),
    path('api/generate/upscale',views.upscale),
    path('api/generate/upscale/status',views.upscale_status),
]
