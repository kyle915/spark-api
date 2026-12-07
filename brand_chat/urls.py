from django.urls import path

from .views import brand_chat_stream

urlpatterns = [
    path("stream", brand_chat_stream, name="brand_chat.stream"),
]
