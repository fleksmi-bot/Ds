import asyncio
import json
import os
import re
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data" if Path("/app/data").exists() else "."))
LIBS_DIR = DATA_DIR / "py_libs"
if LIBS_DIR.exists():
    sys.path.insert(0, str(LIBS_DIR))

try:
    import discord
    from discord import app_commands
    from discord.ext import tasks
    from mcstatus import JavaServer
except ModuleNotFoundError:
    print("[StatusBot] Installing discord.py and mcstatus into persistent volume...")
    LIBS_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.check_call(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--target",
            str(LIBS_DIR),
            "discord.py>=2.3.2",
            "mcstatus>=11.1.1",
        ]
    )
    sys.path.insert(0, str(LIBS_DIR))
    import discord
    from discord import app_commands
    from discord.ext import tasks
    from mcstatus import JavaServer

# === НАСТРОЙКИ (все данные задаются через переменные окружения) ===
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MC_SERVER = os.getenv("MC_SERVER", "")

RCON_HOST = os.getenv("RCON_HOST", "")
RCON_PORT = os.getenv("RCON_PORT", "")
RCON_PASSWORD = os.getenv("RCON_PASSWORD", "")

UPDATE_INTERVAL = int(os.getenv("UPDATE_INTERVAL", "30"))  # интервал обновления в секундах
DATA_FILE = Path(os.getenv("DATA_FILE", str(DATA_DIR / "status_messages.json")))

COLOR_CODE_RE = re.compile(r"§[0-9a-fk-orx]|[\x1b]\[[0-9;]*m", re.IGNORECASE)


def strip_colors(text: str) -> str:
    return COLOR_CODE_RE.sub("", text)


def load_targets() -> dict[str, dict[str, int]]:
    """Загружает сохранённые сообщения: {guild_id: {'channel_id': int, 'message_id': int}}."""
    if not DATA_FILE.exists():
        return {}
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_targets(targets: dict[str, dict[str, int]]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(targets, indent=2), encoding="utf-8")


async def rcon_command(host: str, port: int, password: str, command: str, timeout: float = 5.0) -> str:
    """Выполняет RCON-команду и собирает все пакеты многострочного ответа."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    try:
        async def send_pkt(req_id: int, pkt_type: int, payload: str) -> None:
            body = struct.pack("<ii", req_id, pkt_type) + payload.encode("utf-8") + b"\x00\x00"
            writer.write(struct.pack("<i", len(body)) + body)
            await writer.drain()

        async def recv_pkt() -> tuple[int, int, str]:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
            (length,) = struct.unpack("<i", raw_len)
            data = await asyncio.wait_for(reader.readexactly(length), timeout=timeout)
            req_id, pkt_type = struct.unpack("<ii", data[:8])
            payload = data[8:-2].decode("utf-8", errors="replace")
            return req_id, pkt_type, payload

        await send_pkt(1, 3, password)  # AUTH
        req_id, _, _ = await recv_pkt()
        if req_id == -1:
            raise PermissionError("Неверный RCON-пароль")

        await send_pkt(2, 2, command)  # EXECCOMMAND
        await send_pkt(3, 0, "")       # Маркер конца ответа (RESPONSE_VALUE)

        chunks: list[str] = []
        while True:
            try:
                rid, _, payload = await asyncio.wait_for(recv_pkt(), timeout=2.0)
            except asyncio.TimeoutError:
                break
            if rid == 3:
                break
            if payload:
                chunks.append(payload)

        return strip_colors("\n".join(chunks))
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def parse_spark_health(text: str) -> tuple[str, str, str, str]:
    """Извлекает TPS, MSPT, RAM_USAGE, RAM_MAX из вывода `spark health`."""
    tps = "Н/Д"
    mspt = "Н/Д"
    ram_used = "?"
    ram_max = "?"

    tps_match = re.search(r"TPS from last[^\n]*\n[^\d*]*\*?(\d+(?:\.\d+)?)", text)
    if tps_match:
        tps = f"{float(tps_match.group(1)):.1f}"

    mspt_match = re.search(
        r"Tick durations[^\n]*\n[^\d]*(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)",
        text,
    )
    if mspt_match:
        mspt = f"{float(mspt_match.group(2)):.1f}"

    ram_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(MB|GB)\s*/\s*(\d+(?:\.\d+)?)\s*(MB|GB)",
        text,
        re.IGNORECASE,
    )
    if ram_match:
        used_val = float(ram_match.group(1))
        used_unit = ram_match.group(2).upper()
        max_val = float(ram_match.group(3))
        max_unit = ram_match.group(4).upper()
        if used_unit == "MB":
            used_val /= 1024.0
        if max_unit == "MB":
            max_val /= 1024.0
        ram_used = f"{used_val:.1f}"
        ram_max = f"{max_val:.1f}"

    return tps, mspt, ram_used, ram_max


def parse_rcon_list(text: str) -> str | None:
    """Извлекает список игроков из ответа команды `list`."""
    match = re.search(r"players online:\s*(.*)$", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    raw_names = match.group(1).strip()
    if not raw_names:
        return "Нет игроков онлайн"
    names = [n.strip() for n in raw_names.split(",") if n.strip()]
    return ", ".join(f"`{n}`" for n in names) if names else "Нет игроков онлайн"


def tps_to_color(tps_str: str) -> int:
    try:
        tps_val = float(tps_str)
    except ValueError:
        return 0x00FF88
    if tps_val >= 18.0:
        return 0x00FF88
    if tps_val >= 15.0:
        return 0xFFAA00
    return 0xFF3355


async def build_status_embed() -> discord.Embed:
    now = datetime.now(timezone.utc)
    try:
        server = await JavaServer.async_lookup(MC_SERVER, timeout=5)
        status = await server.async_status()
        online = status.players.online
        max_players = status.players.max
    except Exception:
        embed = discord.Embed(title="Статус сервера", color=0xFF3355, timestamp=now)
        embed.add_field(name="Статус", value="❌ Офлайн", inline=True)
        embed.add_field(name="TPS", value="0.0", inline=True)
        embed.add_field(name="MSPT (задержка тика)", value="Н/Д", inline=True)
        embed.add_field(name="Игроки онлайн (0/0)", value="Сервер выключен или перезагружается", inline=False)
        embed.add_field(name="Память (RAM)", value="0/0 ГБ", inline=True)
        embed.set_footer(text="👥 0/0 | 📊 TPS: 0.0 | 💾 0/0 ГБ")
        return embed

    tps, mspt, ram_used, ram_max = "Н/Д", "Н/Д", "?", "?"
    players_text = None

    if RCON_HOST and RCON_PORT and RCON_PASSWORD:
        try:
            rcon_port = int(RCON_PORT)
            health_out = await rcon_command(RCON_HOST, rcon_port, RCON_PASSWORD, "spark health")
            tps, mspt, ram_used, ram_max = parse_spark_health(health_out)
            if tps == "Н/Д":
                print(f"[StatusBot] Spark health raw output: {health_out!r}")
            list_out = await rcon_command(RCON_HOST, rcon_port, RCON_PASSWORD, "list")
            players_text = parse_rcon_list(list_out)
        except Exception as e:
            print(f"[StatusBot] RCON error: {e}")
    else:
        print("[StatusBot] RCON отключён: не заданы RCON_HOST/RCON_PORT/RCON_PASSWORD")

    if players_text is None:
        if status.players.sample:
            names = [p.name for p in status.players.sample if p.name]
            players_text = ", ".join(f"`{n}`" for n in names) if names else "Нет игроков онлайн"
            if online > len(names):
                players_text += f" *и ещё {online - len(names)}*"
        elif online > 0:
            players_text = f"В сети: {online} (включите RCON для полного списка)"
        else:
            players_text = "Нет игроков онлайн"

    embed = discord.Embed(
        title="Статус сервера",
        color=tps_to_color(tps),
        timestamp=now,
    )
    embed.add_field(name="Статус", value="✅ Онлайн", inline=True)
    embed.add_field(name="TPS", value=tps, inline=True)
    embed.add_field(name="MSPT (задержка тика)", value=f"{mspt} мс" if mspt != "Н/Д" else "Н/Д", inline=True)
    embed.add_field(
        name=f"Игроки онлайн ({online}/{max_players})",
        value=players_text[:1024],
        inline=False,
    )
    embed.add_field(name="Память (RAM)", value=f"{ram_used}/{ram_max} ГБ", inline=True)
    embed.set_footer(text=f"👥 {online}/{max_players} | 📊 TPS: {tps} | 💾 {ram_used}/{ram_max} ГБ")
    return embed


class StatusBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.data_lock = asyncio.Lock()

    async def setup_hook(self) -> None:
        await self.tree.sync()
        self.update_status_loop.start()

    async def on_ready(self) -> None:
        print(f"[StatusBot] Logged in as {self.user} (ID: {self.user.id})")
        print(f"[StatusBot] Monitoring Minecraft server: {MC_SERVER}")

    @tasks.loop(seconds=UPDATE_INTERVAL)
    async def update_status_loop(self) -> None:
        async with self.data_lock:
            targets = load_targets()

        if not targets:
            return

        embed = await build_status_embed()
        removed_guilds: list[str] = []

        for guild_id, info in targets.items():
            channel_id = info.get("channel_id")
            message_id = info.get("message_id")
            if not channel_id or not message_id:
                removed_guilds.append(guild_id)
                continue

            try:
                channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
                message = await channel.fetch_message(message_id)
                await message.edit(embed=embed)
            except discord.NotFound:
                removed_guilds.append(guild_id)
            except discord.HTTPException as e:
                print(f"[StatusBot] Failed to update guild {guild_id}: {e}")

        if removed_guilds:
            async with self.data_lock:
                fresh = load_targets()
                for gid in removed_guilds:
                    fresh.pop(gid, None)
                save_targets(fresh)

    @update_status_loop.before_loop
    async def before_update_loop(self) -> None:
        await self.wait_until_ready()


bot = StatusBot()


@bot.tree.command(name="status", description="Создать или обновить авто-карточку статуса Minecraft-сервера")
@app_commands.default_permissions(manage_guild=True)
async def status_command(interaction: discord.Interaction) -> None:
    if interaction.guild is None or interaction.channel is None:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    embed = await build_status_embed()

    try:
        sent_msg = await interaction.channel.send(embed=embed)
    except discord.Forbidden:
        await interaction.followup.send("У бота нет прав отправлять сообщения и Embed в этот канал.", ephemeral=True)
        return

    async with bot.data_lock:
        targets = load_targets()
        targets[str(interaction.guild.id)] = {
            "channel_id": interaction.channel.id,
            "message_id": sent_msg.id,
        }
        save_targets(targets)

    await interaction.followup.send(
        f"Карточка статуса привязана к этому каналу и будет обновляться каждые {UPDATE_INTERVAL} сек.",
        ephemeral=True,
    )


if __name__ == "__main__":
    if not BOT_TOKEN.strip():
        raise SystemExit("Укажите BOT_TOKEN в переменных окружения!")
    if not MC_SERVER.strip():
        raise SystemExit("Укажите MC_SERVER в переменных окружения!")
    bot.run(BOT_TOKEN)
