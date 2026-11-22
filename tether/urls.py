from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth.decorators import login_not_required
from django.contrib.staticfiles.views import serve
from django.urls import include, path

from tether.views import health
from workspaces.views import index

urlpatterns = [
    path('', index, name='index'),
    path('', include('accounts.urls')),
    path('', include('workspaces.urls')),
    path('', include('chat.urls')),
    path('api/v1/', include('api.urls')),
    path('health/', health, name='health'),
    path('admin/', admin.site.urls),
]

# uvicorn doesn't serve static files the way runserver does. `static()` returns
# nothing unless DEBUG is on. The view is exempt from LoginRequiredMiddleware, or
# CSS and JS on the login page would redirect to the login page.
urlpatterns += static(settings.STATIC_URL, view=login_not_required(serve))

if 'django_browser_reload' in settings.INSTALLED_APPS:
    urlpatterns += [path('__reload__/', include('django_browser_reload.urls'))]

if 'debug_toolbar' in settings.INSTALLED_APPS:
    from debug_toolbar.toolbar import debug_toolbar_urls

    urlpatterns += debug_toolbar_urls()
