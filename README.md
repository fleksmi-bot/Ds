# Minecraft Discord Status Bot

Discord-бот на Python для отслеживания статуса Minecraft-сервера (`mcstatus` + асинхронный RCON) с автообновлением сообщения каждые 60 секунд, слеш-командой `/status` и кнопками обновления/просмотра ошибок.

## Файлы репозитория

* `bot.py` — основной код бота (включая нативный `AsyncRconClient` без `mcrcon` и `signal` в потоках)
* `config.example.json` — пример конфигурации (скопируйте в `config.json` и заполните свои данные)
* `requirements.txt` — зависимости Python
* `.gitignore` — исключает секреты (`config.json`), кэш и файл состояния

## Быстрый старт

1. Установите зависимости:
   ```bash
   pip install -r requirements.txt
   ```
2. Скопируйте `config.example.json` в `config.json` и укажите `discord_token`, `status_channel_id`, адрес и порт сервера.
3. В Discord Developer Portal включите **Message Content Intent**.
4. Запустите бота:
   ```bash
   python bot.py
   ```
