from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from database.actions import init_db, shutdown_db
from asyncio import run
from handlers import routers
import logging
import settings
import sys


def create_bot() -> Bot:
    return Bot(
        settings.TOKEN,
        session=AiohttpSession(proxy=settings.PROXY),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )


async def on_startup(bot: Bot, dispatcher: Dispatcher) -> None:
    await bot.set_webhook(
        f"{settings.BASE_WEBHOOK_URL}/{settings.WEBHOOK_PATH}",
        secret_token=settings.WEBHOOK_SECRET,
        allowed_updates=dispatcher.resolve_used_update_types(),
    )


async def ping(request):
    return web.Response(text='OK')


def run_with_webhooks() -> None:
    dp = Dispatcher()
    
    dp.startup.register(on_startup)
    
    dp.include_routers(*routers)
    bot = create_bot()
    
    app = web.Application()
    
    app.router.add_get('/ping', ping)
    app.router.add_get('/ping/', ping)
    
    webhook_requests_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=settings.WEBHOOK_SECRET,
    )
    webhook_requests_handler.register(app, path=f'/{settings.WEBHOOK_PATH}')
    
    setup_application(app, dp, bot=bot)
    web.run_app(
        app,
        host=settings.WEB_SERVER_HOST,
        port=settings.WEB_SERVER_PORT,
    )


async def run_with_polling() -> None:
    bot = create_bot()
    
    dp = Dispatcher()
    dp.include_routers(*routers)
    
    await init_db()
    
    try:
        await dp.start_polling(bot)
    finally:
        await shutdown_db()


if __name__ == '__main__':
    logging.basicConfig(
        level=logging.INFO if settings.DEBUG else logging.WARNING,
        stream=sys.stdout,
    )
    if settings.USE_WEBHOOK:
        run(init_db())
        run_with_webhooks()
    else:
        run(run_with_polling())
