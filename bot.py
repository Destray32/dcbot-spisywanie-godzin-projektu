import os
import re
import io
import asyncio
from datetime import date, datetime
from typing import Optional, List

import pandas as pd
from dateutil import parser as dateparser

import discord
from discord import app_commands
from discord.ext import commands

# ---- INTENTS: tylko to, co potrzebne do odczytu treści ----
INTENTS = discord.Intents.default()
INTENTS.message_content = True  # Włącz w Developer Portal: MESSAGE CONTENT INTENT
# INTENTS.members = False  # niepotrzebne
# INTENTS.guilds = True    # domyślnie True w default()

# ---- Wzorzec wpisu ----
ENTRY_RE = re.compile(
    r"""
    ^\s*
    (?:\[(?P<date>\d{4}-\d{2}-\d{2})\]\s*)?      # [YYYY-MM-DD] (opcjonalne)
    (?:(?P<tag>\#[\w\-]+)\s*\|\s*)?              # #TAG | (opcjonalne)
    (?P<duration>(?:\d+(?:[.,]\d+)?h)?\s*(?:\d+m)?)  # 2h30m | 1.5h | 90m | 2h | 45m
    (?:\s*\|\s*(?P<desc>.+))?                    # | opis (opcjonalne)
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

def parse_duration_to_hours(s: str) -> float:
    s = s.lower().replace(",", ".").strip()
    total_minutes = 0.0
    mh = re.search(r"(\d+(?:\.\d+)?)h", s)      # ułamkowe godziny, np. 1.5h
    if mh:
        total_minutes += float(mh.group(1)) * 60
    mm = re.search(r"(\d+)m", s)                # minuty, np. 30m, 90m
    if mm:
        total_minutes += float(mm.group(1))
    # Sama liczba bez sufiksu → godziny
    if not re.search(r"[hm]", s):
        try:
            total_minutes += float(s) * 60
        except ValueError:
            pass
    return round(total_minutes / 60.0, 2)

def parse_entry(content: str, fallback_dt: datetime):
    m = ENTRY_RE.match(content)
    if not m:
        return None
    # data
    if m.group("date"):
        try:
            d = dateparser.parse(m.group("date")).date()
        except Exception:
            d = fallback_dt.date()
    else:
        d = fallback_dt.date()
    # czas
    hours = parse_duration_to_hours(m.group("duration") or "")
    if hours <= 0:
        return None
    return {
        "Date": d.isoformat(),
        "Task": (m.group("tag") or "").strip(),
        "Hours": hours,
        "Description": (m.group("desc") or "").strip(),
    }

class SimpleReportBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=INTENTS)
        #self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # rejestrujemy slash commands globalnie
        print("Synchronizacja slash commands...")
        try:
            synced = await self.tree.sync()
            print(f"Zsynchronizowano {len(synced)} komend")
        except Exception as e:
            print(f"Błąd synchronizacji: {e}")

bot = SimpleReportBot()

@bot.event
async def on_ready():
    print(f"Zalogowano jako {bot.user} (id: {bot.user.id})")

def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    try:
        return dateparser.parse(s).date()
    except Exception:
        return None

async def collect_messages_from_channel(
    channel: discord.TextChannel,
    include_threads: bool,
    after_date: Optional[date],
    before_date: Optional[date],
) -> List[discord.Message]:
    msgs: List[discord.Message] = []

    async for msg in channel.history(limit=None, oldest_first=True):
        # Filtr po dacie (na podstawie daty wiadomości)
        msg_d = msg.created_at.date()
        if after_date and msg_d < after_date:
            continue
        if before_date and msg_d > before_date:
            continue
        msgs.append(msg)

    if include_threads:
        # aktywne + zarchiwizowane wątki
        async for thread in channel.archived_threads(limit=None):
            async for msg in thread.history(limit=None, oldest_first=True):
                msg_d = msg.created_at.date()
                if after_date and msg_d < after_date:
                    continue
                if before_date and msg_d > before_date:
                    continue
                msgs.append(msg)
        for thread in channel.threads:
            async for msg in thread.history(limit=None, oldest_first=True):
                msg_d = msg.created_at.date()
                if after_date and msg_d < after_date:
                    continue
                if before_date and msg_d > before_date:
                    continue
                msgs.append(msg)

    return msgs

@bot.tree.command(name="raport", description="Skanuje wiadomości w kanale i tworzy raport Excel (bez bazy).")
@app_commands.describe(
    od="Data od (np. 2025-08-01) — opcjonalnie",
    do="Data do (np. 2025-08-31) — opcjonalnie",
    watki="Czy uwzględniać wątki kanału? (domyślnie: nie)"
)
async def raport(interaction: discord.Interaction, od: Optional[str] = None, do: Optional[str] = None, watki: Optional[bool] = False):
    # Domyślnie działa w bieżącym kanale tekstowym
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("Użyj tej komendy w **kanale tekstowym** projektu.", ephemeral=True)
        return

    d_from = _parse_date(od)
    d_to = _parse_date(do)

    await interaction.response.defer(ephemeral=False, thinking=True)

    channel: discord.TextChannel = interaction.channel
    messages = await collect_messages_from_channel(channel, include_threads=bool(watki), after_date=d_from, before_date=d_to)

    rows = []
    for msg in messages:
        if msg.author.bot:
            continue  # pomijamy boty
        entry = parse_entry(msg.content, msg.created_at)
        if entry:
            rows.append({
                "User": msg.author.display_name,
                **entry,
                "JumpURL": msg.jump_url
            })

    if not rows:
        await interaction.followup.send("Brak pasujących wpisów w tym zakresie lub w tym kanale.")
        return

    df = pd.DataFrame(rows, columns=["User", "Date", "Task", "Hours", "Description", "JumpURL"])

    # Agregaty
    by_user = df.groupby("User", as_index=False)["Hours"].sum().sort_values("Hours", ascending=False)
    by_day = df.groupby("Date", as_index=False)["Hours"].sum().sort_values("Date")
    by_task = df.groupby("Task", as_index=False)["Hours"].sum().sort_values("Hours", ascending=False)

    # Dodaj wiersze z sumą całkowitą do arkuszy agregatów
    total_user = pd.DataFrame({"User": ["Total"], "Hours": [by_user["Hours"].sum()]})
    by_user = pd.concat([by_user, total_user], ignore_index=True)

    total_day = pd.DataFrame({"Date": ["Total"], "Hours": [by_day["Hours"].sum()]})
    by_day = pd.concat([by_day, total_day], ignore_index=True)

    total_task = pd.DataFrame({"Task": ["Total"], "Hours": [by_task["Hours"].sum()]})
    by_task = pd.concat([by_task, total_task], ignore_index=True)

    # Excel do pamięci
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Entries")
        by_user.to_excel(writer, index=False, sheet_name="Sum by user")
        by_day.to_excel(writer, index=False, sheet_name="Sum by day")
        by_task.to_excel(writer, index=False, sheet_name="Sum by task")
    output.seek(0)

    filename = f"raport_{channel.name}_{(od or 'ALL')}_{(do or 'ALL')}.xlsx".replace(" ", "_")
    await interaction.followup.send(content=f"Gotowy raport dla **#{channel.name}** ✅", file=discord.File(fp=output, filename=filename))

@bot.tree.command(name="wpis", description="Dodaj wpis godzin w poprawnym formacie")
@app_commands.describe(
    czas="Czas pracy (np. 2h30m, 1.5h, 90m)",
    data="Data (YYYY-MM-DD) - opcjonalnie, domyślnie dzisiaj",
    tag="Tag zadania (np. #backend, #frontend) - opcjonalnie", 
    opis="Opis wykonanej pracy - opcjonalnie"
)
async def wpis(
    interaction: discord.Interaction, 
    czas: str,
    data: Optional[str] = None,
    tag: Optional[str] = None, 
    opis: Optional[str] = None
):
    # Walidacja czasu
    if not re.search(r'\d+(?:[.,]\d+)?h|\d+m', czas.lower()):
        await interaction.response.send_message(
            "❌ **Niepoprawny format czasu!**\n"
            "Przykłady poprawnych formatów:\n"
            "• `2h30m` - 2 godziny 30 minut\n"
            "• `1.5h` - 1,5 godziny\n" 
            "• `90m` - 90 minut\n"
            "• `2h` - 2 godziny",
            ephemeral=True
        )
        return
    
    # Walidacja daty jeśli podana
    parsed_date = None
    if data:
        parsed_date = _parse_date(data)
        if not parsed_date:
            await interaction.response.send_message(
                "❌ **Niepoprawny format daty!**\n"
                "Użyj formatu: `YYYY-MM-DD` (np. 2025-08-28)",
                ephemeral=True
            )
            return
    
    # Walidacja tagu
    if tag and not tag.startswith('#'):
        tag = f"#{tag}"
    
    # Budowanie wpisu
    entry_parts = []
    
    # Data
    if parsed_date:
        entry_parts.append(f"[{parsed_date.isoformat()}]")
    
    # Tag
    if tag:
        entry_parts.append(f"{tag} |")
    
    # Czas (zawsze wymagany)
    entry_parts.append(czas)
    
    # Opis
    if opis:
        entry_parts.append(f"| {opis}")
    
    # Składanie wpisu
    final_entry = " ".join(entry_parts)
    
    # Testowanie czy wpis jest poprawny
    test_entry = parse_entry(final_entry, datetime.now())
    if not test_entry:
        await interaction.response.send_message(
            "❌ **Błąd w tworzeniu wpisu!** Spróbuj ponownie.",
            ephemeral=True
        )
        return
    
    # Wysłanie wpisu na kanał
    await interaction.response.send_message(
        f"✅ **Oczekiwany format**\n```{final_entry}```\n",
        ephemeral=True
    )

def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Brak zmiennej środowiskowej DISCORD_TOKEN")
    bot.run(token)

if __name__ == "__main__":
    main()
