"""
ASGI config for tether project.

It exposes the ASGI callable as a module-level variable named ``application``.

Django's ASGI handler doesn't handle `lifespan` events, so `application` wraps it: on startup it
starts the scheduler (chat.scheduler, if settings.SCHEDULER), on shutdown it cancels it, and
every other scope goes to Django.

For more information on this file, see
https://docs.djangoproject.com/en/6.1/howto/deployment/asgi/
"""

import asyncio
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tether.settings')

django_application = get_asgi_application()


def with_lifespan(app):
    async def application(scope, receive, send):
        if scope['type'] != 'lifespan':
            return await app(scope, receive, send)
        from django.conf import settings

        task = None
        while True:
            message = await receive()
            if message['type'] == 'lifespan.startup':
                if settings.SCHEDULER:
                    from chat import scheduler

                    task = asyncio.create_task(scheduler.run(), name='tether-scheduler')
                await send({'type': 'lifespan.startup.complete'})
            elif message['type'] == 'lifespan.shutdown':
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await send({'type': 'lifespan.shutdown.complete'})
                return

    return application


application = with_lifespan(django_application)
