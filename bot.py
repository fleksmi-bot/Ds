import asyncio
import json
import re
import struct
from datetime import datetime
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands, tasks
from mcstatus import JavaServer

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            f"Не найден файл {CONFIG_PATH}. Скопируйте config.example.json в config.json и заполните настройки."
        )
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


config = load_config()
BOT_CFG = config.get("bot", {})
MC_CFG = config.get("minecraft", {})
RCON_CFG = config.get("rcon", {})
FALLBACK_CFG = config.get("fallback_metrics", {})
EMBED_CFG = config.get("embed", {})

STATE_PATH = BASE_DIR / str(BOT_CFG.get("state_file", "status_state.json"))
PREFIX = str(BOT_CFG.get("prefix", "/"))
STATUS_CMD_NAME = str(BOT_CFG.get("status_command_name", "status")).strip() or "status"


def parse_hex_color(hex_str: str, default: discord.Color) -> discord.Color:
    cleaned = str(hex_str).strip().lstrip("#")
    try:
        return discord.Color(int(cleaned, 16))
    except Exception:
        return default


def load_saved_message_id() -> int | None:
    if not STATE_PATH.exists():
        return None
    try:
        with STATE_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        msg_id = data.get("status_message_id")
        return int(msg_id) if msg_id is not None else None
    except Exception:
        return None


def save_message_id(msg_id: int | None) -> None:
    with STATE_PATH.open("w", encoding="utf-8") as f:
        json.dump({"status_message_id": msg_id}, f, ensure_ascii=False, indent=2)


def strip_mc_colors(text: str) -> str:
    return re.sub(r"§[0-9a-fk-orx]|&[0-9a-fk-orx]", "", text, flags=re.IGNORECASE)


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents)
status_message_id: int | None = load_saved_message_id()
last_errors: list[str] = []


class AsyncRconClient:
    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _send_packet(self, req_id: int, pkt_type: int, payload: str) -> None:
        assert self.writer is not None
        data = payload.encode("utf-8") + b"\x00\x00"
        length = 4 + 4 + len(data)
        packet = struct.pack("<iii", length, req_id, pkt_type) + data
        self.writer.write(packet)
        await asyncio.wait_for(self.writer.drain(), timeout=self.timeout)

    async def _read_packet(self) -> tuple[int, int, str]:
        assert self.reader is not None
        header = await asyncio.wait_for(self.reader.readexactly(4), timeout=self.timeout)
        (length,) = struct.unpack("<i", header)
        body = await asyncio.wait_for(self.reader.readexactly(length), timeout=self.timeout)
        req_id, pkt_type = struct.unpack("<ii", body[:8])
        payload = body[8:-2].decode("utf-8", errors="replace")
        return req_id, pkt_type, payload

    async def connect(self) -> None:
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=self.timeout,
        )
        auth_id = self._next_id()
        await self._send_packet(auth_id, 3, self.password)
        resp_id, _, _ = await self._read_packet()
        if resp_id == -1:
            raise PermissionError("Неверный RCON-пароль")

    async def command(self, cmd: str) -> str:
        cmd_id = self._next_id()
        await self._send_packet(cmd_id, 2, cmd)
        _, _, payload = await self._read_packet()
        return payload

    async def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:
                pass


def parse_rcon_list(raw_response: str) -> tuple[int | None, int | None, list[str]]:
    clean = strip_mc_colors(raw_response).strip()
    if not clean:
        return None, None, []

    online_num: int | None = None
    max_num: int | None = None

    count_match = re.search(r"(\d+)\s*(?:out of|/)\s*(\d+)", clean, flags=re.IGNORECASE)
    if count_match:
        online_num = int(count_match.group(1))
        max_num = int(count_match.group(2))

    players: list[str] = []
    if ":" in clean:
        after_colon = clean.split(":", 1)[1].strip()
        if after_colon:
            for item in after_colon.split(","):
                name = item.strip()
                name = re.sub(r"\s*[\[\(].*?[\]\)]\s*", "", name).strip()
                if name and re.fullmatch(r"[A-Za-z0-9_]{1,20}", name):
                    players.append(name)

    return online_num, max_num, players


def parse_rcon_performance(raw_response: str) -> dict[str, Any]:
    clean = strip_mc_colors(raw_response)
    result: dict[str, Any] = {
        "tps": None,
        "mspt": None,
        "ram_used_gb": None,
        "ram_total_gb": None,
    }

    tps_match = re.search(r"tps[^0-9\n]*([0-9]+(?:\.[0-9]+)?)", clean, flags=re.IGNORECASE)
    if tps_match:
        try:
            tps_val = min(20.0, float(tps_match.group(1)))
            result["tps"] = f"{tps_val:.2f}"
        except ValueError:
            pass

    mspt_match = re.search(
        r"(?:mspt|tick\s*ping|mean\s*tick\s*time)[^0-9\n]*([0-9]+(?:\.[0-9]+)?)\s*(?:ms)?",
        clean,
        flags=re.IGNORECASE,
    )
    if mspt_match:
        result["mspt"] = f"{mspt_match.group(1)} ms"

    ram_match = re.search(
        r"([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*(GB|MB)",
        clean,
        flags=re.IGNORECASE,
    )
    if ram_match:
        used_val = float(ram_match.group(1))
        total_val = float(ram_match.group(2))
        unit = ram_match.group(3).upper()
        if unit == "MB":
            used_val = round(used_val / 1024, 1)
            total_val = round(total_val / 1024, 1)
        else:
            used_val = round(used_val, 1)
            total_val = round(total_val, 1)
        result["ram_used_gb"] = used_val
        result["ram_total_gb"] = total_val

    return result


async def query_rcon_async() -> dict[str, Any]:
    rcon_host = str(RCON_CFG.get("host") or MC_CFG.get("host") or "127.0.0.1").strip()
    rcon_port = int(RCON_CFG.get("port", 25575))
    rcon_password = str(RCON_CFG.get("password", ""))
    rcon_timeout = float(RCON_CFG.get("timeout", 5))
    tps_cmd = str(RCON_CFG.get("tps_command", "tps")).strip()
    list_cmd = str(RCON_CFG.get("list_command", "list")).strip()

    out: dict[str, Any] = {
        "rcon_ok": False,
        "error": None,
        "online": None,
        "max": None,
        "players": [],
        "tps": None,
        "mspt": None,
        "ram_used_gb": None,
        "ram_total_gb": None,
    }

    if not rcon_password or rcon_password in {"ВАШ_RCON_ПАРОЛЬ", "YOUR_RCON_PASSWORD"}:
        out["error"] = "RCON: не указан пароль в config.json"
        return out

    client = AsyncRconClient(rcon_host, rcon_port, rcon_password, timeout=rcon_timeout)
    try:
        await client.connect()
        out["rcon_ok"] = True

        if list_cmd:
            list_resp = await client.command(list_cmd)
            online_num, max_num, players = parse_rcon_list(list_resp)
            out["online"] = online_num
            out["max"] = max_num
            out["players"] = players

        if tps_cmd:
            tps_resp = await client.command(tps_cmd)
            perf = parse_rcon_performance(tps_resp)
            out.update(perf)
    except Exception as exc:
        out["rcon_ok"] = False
        out["error"] = f"RCON ({rcon_host}:{rcon_port}): {exc}"
    finally:
        await client.close()

    return out


async def report_errors_to_channel(errors: list[str]) -> None:
    if not errors:
        return
    err_channel_id = int(BOT_CFG.get("error_channel_id", 0))
    if not err_channel_id or err_channel_id == 123456789012345678:
        return

    channel = bot.get_channel(err_channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(err_channel_id)
        except Exception:
            return

    if not isinstance(channel, discord.TextChannel):
        return

    now_str = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    embed = discord.Embed(
        title="⚠️ Лог ошибок мониторинга",
        description="\n".join(f"• {err}" for err in errors),
        color=discord.Color.orange(),
    )
    embed.set_footer(text=f"Время проверки: {now_str}")
    try:
        await channel.send(embed=embed)
    except Exception:
        pass


async def fetch_server_status(notify_error_channel: bool = False) -> dict[str, Any]:
    global last_errors
    host = str(MC_CFG.get("host", "127.0.0.1")).strip()
    port = int(MC_CFG.get("port", 25565))
    timeout = float(MC_CFG.get("timeout", 5))

    errors: list[str] = []
    server = JavaServer(host, port, timeout=timeout)
    slp_online = False
    players_online = 0
    players_max = 0
    latency_ms: float | None = None
    player_names: list[str] = []

    try:
        status = await server.async_status()
        slp_online = True
        players_online = status.players.online
        players_max = status.players.max
        latency_ms = round(status.latency, 1)

        if status.players.sample:
            for sample_player in status.players.sample:
                if sample_player.name:
                    player_names.append(sample_player.name)
    except Exception as exc:
        slp_online = False
        errors.append(f"Minecraft Ping ({host}:{port}): {exc}")

    rcon_data: dict[str, Any] = {}
    if RCON_CFG.get("enabled", False):
        rcon_data = await query_rcon_async()
        if rcon_data.get("error"):
            errors.append(str(rcon_data["error"]))

    last_errors = errors
    if errors and notify_error_channel:
        await report_errors_to_channel(errors)

    is_online = slp_online or bool(rcon_data.get("rcon_ok"))
    if not is_online:
        return {
            "online": False,
            "errors": errors,
            "players_online": 0,
            "players_max": 0,
            "latency_ms": None,
            "player_names": [],
            "rcon_used": False,
            "tps": None,
            "mspt": None,
            "ram_used_gb": None,
            "ram_total_gb": None,
        }

    if rcon_data.get("rcon_ok"):
        if rcon_data.get("online") is not None:
            players_online = int(rcon_data["online"])
        if rcon_data.get("max") is not None:
            players_max = int(rcon_data["max"])
        if rcon_data.get("players"):
            player_names = list(rcon_data["players"])
        elif players_online == 0:
            player_names = []

    rcon_used = bool(RCON_CFG.get("enabled", False) and rcon_data.get("rcon_ok"))
    tps_val = rcon_data.get("tps") or (FALLBACK_CFG.get("tps") if rcon_used else None)
    mspt_val = rcon_data.get("mspt") or (FALLBACK_CFG.get("mspt") if rcon_used else None)
    ram_used = (
        rcon_data.get("ram_used_gb")
        if rcon_data.get("ram_used_gb") is not None
        else (FALLBACK_CFG.get("ram_used_gb") if rcon_used else None)
    )
    ram_total = (
        rcon_data.get("ram_total_gb")
        if rcon_data.get("ram_total_gb") is not None
        else (FALLBACK_CFG.get("ram_total_gb") if rcon_used else None)
    )

    return {
        "online": True,
        "errors": errors,
        "players_online": players_online,
        "players_max": players_max,
        "latency_ms": latency_ms,
        "player_names": player_names,
        "rcon_used": rcon_used,
        "tps": tps_val,
        "mspt": mspt_val,
        "ram_used_gb": ram_used,
        "ram_total_gb": ram_total,
    }


def build_status_embed(data: dict[str, Any]) -> discord.Embed:
    time_fmt = str(EMBED_CFG.get("time_format", "Сегодня, в %H:%M"))
    now_str = datetime.now().strftime(time_fmt)
    title_text = str(EMBED_CFG.get("title", "Server Status"))
    status_field_name = str(EMBED_CFG.get("status_field_name", "Status"))

    if not data["online"]:
        offline_color = parse_hex_color(
            EMBED_CFG.get("color_offline_hex", "#E74C3C"),
            discord.Color.red(),
        )
        embed = discord.Embed(title=title_text, color=offline_color)
        embed.add_field(
            name=status_field_name,
            value=str(EMBED_CFG.get("status_offline_text", "❌ Offline")),
            inline=False,
        )
        embed.set_footer(text=f"0/0 | {now_str}")
        return embed

    online_color = parse_hex_color(
        EMBED_CFG.get("color_online_hex", "#2ECC71"),
        discord.Color.green(),
    )
    embed = discord.Embed(title=title_text, color=online_color)
    embed.add_field(
        name=status_field_name,
        value=str(EMBED_CFG.get("status_online_text", "✅ Online")),
        inline=False,
    )

    if data.get("tps") is not None:
        embed.add_field(
            name=str(EMBED_CFG.get("tps_field_name", "TPS")),
            value=str(data["tps"]),
            inline=False,
        )
    if data.get("mspt") is not None:
        embed.add_field(
            name=str(EMBED_CFG.get("mspt_field_name", "MSPT (Tick Ping)")),
            value=str(data["mspt"]),
            inline=False,
        )

    online_count = data["players_online"]
    max_count = data["players_max"]
    players_tpl = str(EMBED_CFG.get("players_field_template", "Players Online ({online}/{max})"))
    players_header = players_tpl.format(online=online_count, max=max_count)

    if MC_CFG.get("show_player_list", True):
        max_display = int(MC_CFG.get("max_players_display", 25))
        names = data["player_names"]
        if names:
            shown = names[:max_display]
            players_body = ", ".join(shown)
            if len(names) > max_display:
                players_body += f" ... (+{len(names) - max_display})"
        elif online_count > 0:
            players_body = str(EMBED_CFG.get("players_hidden_text", "Список игроков скрыт сервером"))
        else:
            players_body = str(EMBED_CFG.get("players_empty_text", "Никого нет на сервере"))
        embed.add_field(name=players_header, value=players_body, inline=False)
    else:
        embed.add_field(name=players_header, value="—", inline=False)

    footer_parts = [f"👥 {online_count}/{max_count}"]
    if data.get("tps") is not None:
        footer_parts.append(f"📈 TPS: {data['tps']}")
    if data.get("ram_used_gb") is not None and data.get("ram_total_gb") is not None:
        ram_used = data["ram_used_gb"]
        ram_total = data["ram_total_gb"]
        embed.add_field(
            name=str(EMBED_CFG.get("ram_field_name", "RAM")),
            value=f"{ram_used}/{ram_total} GB",
            inline=False,
        )
        footer_parts.append(f"💾 {ram_used}/{ram_total}GB")
    elif data.get("latency_ms") is not None:
        footer_parts.append(f"📶 Ping: {data['latency_ms']} ms")

    footer_parts.append(now_str)
    embed.set_footer(text=" | ".join(footer_parts))
    return embed


class StatusControlView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        refresh_label = str(EMBED_CFG.get("refresh_button_label", "🔄 Обновить статус"))
        error_label = str(EMBED_CFG.get("error_button_label", "⚠️ Ошибки"))

        refresh_btn = discord.ui.Button(
            label=refresh_label,
            style=discord.ButtonStyle.success,
            custom_id="mc_status:refresh",
        )
        refresh_btn.callback = self.refresh_callback
        self.add_item(refresh_btn)

        error_btn = discord.ui.Button(
            label=error_label,
            style=discord.ButtonStyle.danger,
            custom_id="mc_status:errors",
        )
        error_btn.callback = self.errors_callback
        self.add_item(error_btn)

    async def refresh_callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        data = await fetch_server_status(notify_error_channel=True)
        embed = build_status_embed(data)
        await interaction.edit_original_response(embed=embed, view=self)

    async def errors_callback(self, interaction: discord.Interaction) -> None:
        err_channel_id = int(BOT_CFG.get("error_channel_id", 0))
        channel_mention = (
            f"<#{err_channel_id}>"
            if err_channel_id and err_channel_id != 123456789012345678
            else "не указан в config.json"
        )

        if last_errors:
            details = "\n".join(f"• `{e}`" for e in last_errors)
            text = f"**Последние ошибки подключения:**\n{details}\n\nКанал логов ошибок: {channel_mention}"
        else:
            text = f"✅ Ошибок при последней проверке не обнаружено.\nКанал логов ошибок: {channel_mention}"

        await interaction.response.send_message(text, ephemeral=True)


async def push_channel_status() -> None:
    global status_message_id
    channel_id = int(BOT_CFG.get("status_channel_id", 0))
    if not channel_id:
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            return

    if not isinstance(channel, discord.TextChannel):
        return

    data = await fetch_server_status(notify_error_channel=True)
    embed = build_status_embed(data)
    view = StatusControlView()

    if status_message_id is not None:
        try:
            msg = await channel.fetch_message(status_message_id)
            await msg.edit(embed=embed, view=view)
            return
        except Exception:
            status_message_id = None
            save_message_id(None)

    sent = await channel.send(embed=embed, view=view)
    status_message_id = sent.id
    save_message_id(status_message_id)


@bot.tree.command(name=STATUS_CMD_NAME, description="Проверить статус сервера Minecraft")
async def slash_status_command(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    data = await fetch_server_status(notify_error_channel=True)
    embed = build_status_embed(data)
    await interaction.followup.send(embed=embed, view=StatusControlView())


@bot.command(name=STATUS_CMD_NAME)
async def prefix_status_command(ctx: commands.Context) -> None:
    data = await fetch_server_status(notify_error_channel=True)
    embed = build_status_embed(data)
    await ctx.send(embed=embed, view=StatusControlView())


@bot.event
async def on_ready() -> None:
    bot.add_view(StatusControlView())
    try:
        synced = await bot.tree.sync()
        print(f"Синхронизировано слеш-команд: {len(synced)}")
    except Exception as exc:
        print(f"Ошибка синхронизации команд: {exc}")

    print(f"Бот запущен как {bot.user} (ID: {bot.user.id})")
    channel_id = int(BOT_CFG.get("status_channel_id", 0))
    if channel_id and not auto_status_loop.is_running():
        min_sec = int(BOT_CFG.get("min_update_seconds", 10))
        interval = max(min_sec, int(BOT_CFG.get("auto_update_seconds", 60)))
        auto_status_loop.change_interval(seconds=interval)
        auto_status_loop.start()


@tasks.loop(seconds=60)
async def auto_status_loop() -> None:
    await push_channel_status()


async def main() -> None:
    token = str(BOT_CFG.get("discord_token", "")).strip()
    if not token or token in {"ВСТАВЬТЕ_ВАШ_DISCORD_ТОКЕН", "YOUR_DISCORD_BOT_TOKEN"}:
        raise ValueError("Укажите корректный bot.discord_token в файле config.json")
    async with bot:
        await bot.start(token)


if __name__ == "__main__":
    asyncio.run(main())
