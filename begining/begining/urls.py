"""begining URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/3.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from aftn_national.views import confirmation_msg_events, confirmation_msg_status


urlpatterns = [
    path('confirmation-msg/status/', confirmation_msg_status, name='confirmation-msg-status'),
    path('confirmation-msg/events/', confirmation_msg_events, name='confirmation-msg-events'),
    path('', include('aftn_national.urls')),
    path('admin/', admin.site.urls),
    path('aftn/', include('aftn_national.urls')),
    path('aftn/about/', include('django.contrib.flatpages.urls')),
    path('routes/', include('routes.urls')),
    path('statistics/', include('traffic_stats.urls')),
]
