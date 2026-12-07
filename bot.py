import json
import os
import re
from typing import Any, Dict, Optional

import discord
from discord.ext import commands

CONFIG_FILE = "config.json"
URL_REGEX = re.compile(r"https?://\S+", re.IGNORECASE)

DEFAULT_CONFIG: Dict[str, Any] = {
    "token": "ВАШ_ТОКЕН_БОТА",
    "admin_dm_id": 1108312202429091871,
    "target_channel_id": None,
    "link_reply_text": "Ссылка получена!",
    "link_reaction": "👍",
    "reply_to_links": True,
    "react_to_links": True,
}


def load_config() -> Dict[str, Any]:
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_CONFIG)
        merged.update(data)
        return merged
    except (json.JSONDecodeError, OSError):
        return dict(DEFAULT_CONFIG)


def save_config(data: Dict[str, Any]) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


config = load_config()


def get_admin_dm_id() -> Optional[int]:
    val = config.get("admin_dm_id")
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def get_bot_token() -> str:
    cfg_token = str(config.get("token") or "").strip()
    if cfg_token and cfg_token != "ВАШ_ТОКЕН_БОТА":
        return cfg_token
    return (os.getenv("DISCORD_BOT_TOKEN") or "").strip()


intents = discord.Intents.default()
intents.messages = True
intents.message_content = True
intents.dm_messages = True
intents.reactions = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


def is_owner_dm(message: discord.Message) -> bool:
    admin_id = get_admin_dm_id()
    return (
        admin_id is not None
        and isinstance(message.channel, discord.DMChannel)
        and message.author.id == admin_id
        and not message.author.bot
    )


async def get_target_channel() -> Optional[discord.abc.Messageable]:
    channel_id = config.get("target_channel_id")
    if not channel_id:
        return None
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except discord.HTTPException:
            return None
    return channel


async def send_help_dm(message: discord.Message) -> None:
    help_text = (
        "**Все команды бота в ЛС (только для админа ЛС):**\n\n"
        "**1. Отправка в канал:**\n"
        "• `!say <текст>` (алиас: `!сказать`) — отправить сообщение в выбранный канал от имени бота\n\n"
        "**2. Конфигурация (`!cfg`, алиасы: `!config`, `!кфг`):**\n"
        "• `!cfg` — показать текущие настройки канала, реакции и ответа\n"
        "• `!cfg channel <id_канала>` (алиасы: `канал`, `ch`) — задать ID канала для `!say`\n"
        "• `!cfg reaction <смайлик | off | on>` (алиасы: `реакция`, `react`, `emoji`) — задать смайлик реакции на ссылку либо включить/выключить реакцию\n"
        "• `!cfg reply <текст | off | on>` (алиасы: `ответ`, `text`) — задать текст ответа на ссылку либо включить/выключить ответ\n\n"
        "**3. Справка:**\n"
        "• `!help` (алиас: `!помощь`) — показать этот список команд\n\n"
        "**Автообработка ссылок в ЛС:**\n"
        "Отправьте обычное сообщение со ссылкой (`http://` или `https://`) — бот поставит реакцию и/или ответит по текущему конфигу."
    )
    await message.channel.send(help_text)


async def handle_config_command(message: discord.Message, arg: str) -> None:
    if not arg:
        ch_id = config.get("target_channel_id")
        admin_id = get_admin_dm_id()
        lines = [
            "**Текущий конфиг:**",
            f"• **Админ ЛС (`admin_dm_id`):** `{admin_id}`" if admin_id else "• **Админ ЛС (`admin_dm_id`):** не задан",
            f"• **Канал (`channel`):** `{ch_id}`" if ch_id else "• **Канал (`channel`):** не задан",
            f"• **Ответ на ссылку (`reply`):** `{\'вкл\' if config[\'reply_to_links\'] else \'выкл\'}` — {config[\'link_reply_text\']}",
            f"• **Реакция на ссылку (`reaction`):** `{\'вкл\' if config[\'react_to_links\'] else \'выкл\'}` — {config[\'link_reaction\']}",
            "",
            "Полный список команд: `!help`",
        ]
        await message.channel.send("\n".join(lines))
        return

    sub_parts = arg.split(maxsplit=1)
    sub_cmd = sub_parts[0].lower()
    sub_val = sub_parts[1].strip() if len(sub_parts) > 1 else ""

    if sub_cmd in ("channel", "канал", "ch"):
        if not sub_val.isdigit():
            await message.channel.send("Укажите ID канала: `!cfg channel 123456789012345678`")
            return
        ch_id = int(sub_val)
        try:
            ch = await bot.fetch_channel(ch_id)
        except discord.HTTPException:
            await message.channel.send("Канал не найден или нет доступа.")
            return
        config["target_channel_id"] = ch_id
        save_config(config)
        await message.channel.send(f"Канал сохранён: **{getattr(ch, \'name\', ch_id)}** (`{ch_id}`).")
        return

    if sub_cmd in ("reaction", "реакция", "react", "emoji"):
        if not sub_val:
            await message.channel.send("Укажите смайлик, `off` или `on`. Пример: `!cfg reaction 🔥`")
            return
        low = sub_val.lower()
        if low in ("off", "выкл", "none"):
            config["react_to_links"] = False
            save_config(config)
            await message.channel.send("Реакция на ссылки выключена.")
            return
        if low in ("on", "вкл"):
            config["react_to_links"] = True
            save_config(config)
            await message.channel.send(f"Реакция на ссылки включена ({config[\'link_reaction\']}).")
            return
        config["link_reaction"] = sub_val
        config["react_to_links"] = True
        save_config(config)
        await message.channel.send(f"Реакция на ссылки задана: {sub_val} (включена).")
        return

    if sub_cmd in ("reply", "ответ", "text"):
        if not sub_val:
            await message.channel.send("Укажите текст ответа, `off` или `on`. Пример: `!cfg reply Ссылка принята!`")
            return
        low = sub_val.lower()
        if low in ("off", "выкл", "none"):
            config["reply_to_links"] = False
            save_config(config)
            await message.channel.send("Ответ на ссылки выключен.")
            return
        if low in ("on", "вкл"):
            config["reply_to_links"] = True
            save_config(config)
            await message.channel.send(f"Ответ на ссылки включён («{config[\'link_reply_text\']}»).")
            return
        config["link_reply_text"] = sub_val
        config["reply_to_links"] = True
        save_config(config)
        await message.channel.send(f"Ответ на ссылки задан: {sub_val} (включён).")
        return

    await message.channel.send("Неизвестный параметр конфига. Напишите `!help` для списка всех команд.")


async def handle_dm_command(message: discord.Message) -> None:
    content = message.content.strip()
    if not content:
        return

    parts = content.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("!help", "!помощь"):
        await send_help_dm(message)
        return

    if cmd in ("!cfg", "!config", "!кфг"):
        await handle_config_command(message, arg)
        return

    if cmd in ("!say", "!сказать"):
        if not arg:
            await message.channel.send("Введите текст: `!say Привет!`")
            return
        channel = await get_target_channel()
        if channel is None:
            await message.channel.send("Сначала укажите канал: `!cfg channel <id_канала>`")
            return
        try:
            await channel.send(arg)
            await message.channel.send("Отправлено в канал.")
        except discord.Forbidden:
            await message.channel.send("Нет прав на отправку сообщений в этом канале.")
        except discord.HTTPException as e:
            await message.channel.send(f"Ошибка отправки: {e}")
        return

    await message.channel.send("Неизвестная команда. Напишите `!help`.")


@bot.event
async def on_ready() -> None:
    print(f"Бот запущен как {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return

    if is_owner_dm(message):
        text = message.content.strip()
        if text.startswith("!"):
            await handle_dm_command(message)
            return

        if URL_REGEX.search(text):
            if config.get("react_to_links") and config.get("link_reaction"):
                try:
                    await message.add_reaction(config["link_reaction"])
                except discord.HTTPException as e:
                    await message.channel.send(f"Не удалось поставить реакцию `{config[\'link_reaction\']}`: {e}")

            if config.get("reply_to_links") and config.get("link_reply_text"):
                try:
                    await message.reply(config["link_reply_text"], mention_author=False)
                except discord.HTTPException as e:
                    await message.channel.send(f"Не удалось ответить: {e}")
            return


if __name__ == "__main__":
    token = get_bot_token()
    if not token:
        raise RuntimeError("Не задан токен бота: укажите поле 'token' в config.json или переменную окружения DISCORD_BOT_TOKEN.")
    bot.run(token)
